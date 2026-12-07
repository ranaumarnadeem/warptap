// tap_core.v with one more instruction, IJTAG_ACCESS, for a TAP that carries both a
// boundary-scan register and an IJTAG network: EXTEST and SAMPLE/PRELOAD keep the boundary
// register, and the network has an instruction of its own. Everything else -- the state
// machine, the IR, BYPASS, IDCODE, the falling-edge TDO and tdo_oe -- is tap_core.v's, which
// tests/test_boundary_ijtag.py checks against warptap.tap_model.TapModel (has_boundary).
//
// It is a separate module, not a parameter of tap_core, so the TAP of a design without the
// combination comes out exactly as before. external_dr_tdo is the data register of EXTEST,
// SAMPLE/PRELOAD and IJTAG_ACCESS; bsr_decode.v picks which register's tail drives it.
module tap_core_access #(
    parameter IR_WIDTH = 4,
    parameter [IR_WIDTH-1:0] OPCODE_EXTEST = 4'b0000,
    parameter [IR_WIDTH-1:0] OPCODE_SAMPLE_PRELOAD = 4'b0010,
    parameter [IR_WIDTH-1:0] OPCODE_IDCODE = 4'b0001,
    parameter [IR_WIDTH-1:0] OPCODE_IJTAG_ACCESS = 4'b1100,
    parameter HAS_IDCODE = 1,
    parameter [31:0] IDCODE_VALUE = 32'h1A5A5003
) (
    input  wire tck,
    input  wire tms,
    input  wire tdi,
    input  wire trst_n,
    output reg  tdo,
    output reg  tdo_oe,

    output wire [3:0] tap_state,
    output wire [IR_WIDTH-1:0] current_instruction,
    output wire capture_dr,
    output wire shift_dr,
    output wire update_dr,

    input  wire external_dr_tdo
);
    localparam [3:0]
        TEST_LOGIC_RESET = 4'h0, RUN_TEST_IDLE   = 4'h1, SELECT_DR_SCAN = 4'h2,
        CAPTURE_DR       = 4'h3, SHIFT_DR        = 4'h4, EXIT1_DR       = 4'h5,
        PAUSE_DR         = 4'h6, EXIT2_DR        = 4'h7, UPDATE_DR      = 4'h8,
        SELECT_IR_SCAN   = 4'h9, CAPTURE_IR      = 4'hA, SHIFT_IR       = 4'hB,
        EXIT1_IR         = 4'hC, PAUSE_IR        = 4'hD, EXIT2_IR       = 4'hE,
        UPDATE_IR        = 4'hF;

    localparam [IR_WIDTH-1:0] BYPASS_OPCODE = {IR_WIDTH{1'b1}};
    localparam [IR_WIDTH-1:0] CAPTURE_IR_PATTERN = OPCODE_IDCODE;

    reg [3:0] state;
    reg [IR_WIDTH-1:0] ir_shift;
    reg [IR_WIDTH-1:0] current_instruction_r;
    reg [31:0] idcode_shift;
    reg bypass_bit;

    assign tap_state = state;
    assign current_instruction = current_instruction_r;
    assign capture_dr = (state == CAPTURE_DR);
    assign shift_dr   = (state == SHIFT_DR);
    assign update_dr  = (state == UPDATE_DR);

    reg [3:0] next_state_c;
    always @(*) begin
        case (state)
            TEST_LOGIC_RESET: next_state_c = tms ? TEST_LOGIC_RESET : RUN_TEST_IDLE;
            RUN_TEST_IDLE:    next_state_c = tms ? SELECT_DR_SCAN   : RUN_TEST_IDLE;
            SELECT_DR_SCAN:   next_state_c = tms ? SELECT_IR_SCAN   : CAPTURE_DR;
            CAPTURE_DR:       next_state_c = tms ? EXIT1_DR         : SHIFT_DR;
            SHIFT_DR:         next_state_c = tms ? EXIT1_DR         : SHIFT_DR;
            EXIT1_DR:         next_state_c = tms ? UPDATE_DR        : PAUSE_DR;
            PAUSE_DR:         next_state_c = tms ? EXIT2_DR         : PAUSE_DR;
            EXIT2_DR:         next_state_c = tms ? UPDATE_DR        : SHIFT_DR;
            UPDATE_DR:        next_state_c = tms ? SELECT_DR_SCAN   : RUN_TEST_IDLE;
            SELECT_IR_SCAN:   next_state_c = tms ? TEST_LOGIC_RESET : CAPTURE_IR;
            CAPTURE_IR:       next_state_c = tms ? EXIT1_IR         : SHIFT_IR;
            SHIFT_IR:         next_state_c = tms ? EXIT1_IR         : SHIFT_IR;
            EXIT1_IR:         next_state_c = tms ? UPDATE_IR        : PAUSE_IR;
            PAUSE_IR:         next_state_c = tms ? EXIT2_IR         : PAUSE_IR;
            EXIT2_IR:         next_state_c = tms ? UPDATE_IR        : SHIFT_IR;
            UPDATE_IR:        next_state_c = tms ? SELECT_DR_SCAN   : RUN_TEST_IDLE;
            default:          next_state_c = TEST_LOGIC_RESET;
        endcase
    end

    always @(posedge tck or negedge trst_n) begin
        if (!trst_n) begin
            state <= TEST_LOGIC_RESET;
            ir_shift <= {IR_WIDTH{1'b0}};
            current_instruction_r <= HAS_IDCODE ? OPCODE_IDCODE : BYPASS_OPCODE;
            idcode_shift <= 32'b0;
            bypass_bit <= 1'b0;
        end else begin
            case (state)
                TEST_LOGIC_RESET:
                    current_instruction_r <= HAS_IDCODE ? OPCODE_IDCODE : BYPASS_OPCODE;
                CAPTURE_IR: ir_shift <= CAPTURE_IR_PATTERN;
                SHIFT_IR:   ir_shift <= {tdi, ir_shift[IR_WIDTH-1:1]};
                UPDATE_IR: begin
                    if (ir_shift == OPCODE_EXTEST)
                        current_instruction_r <= OPCODE_EXTEST;
                    else if (ir_shift == OPCODE_SAMPLE_PRELOAD)
                        current_instruction_r <= OPCODE_SAMPLE_PRELOAD;
                    else if (ir_shift == OPCODE_IJTAG_ACCESS)
                        current_instruction_r <= OPCODE_IJTAG_ACCESS;
                    else if (HAS_IDCODE && ir_shift == OPCODE_IDCODE)
                        current_instruction_r <= OPCODE_IDCODE;
                    else
                        current_instruction_r <= BYPASS_OPCODE;
                end
                CAPTURE_DR: begin
                    if (HAS_IDCODE && current_instruction_r == OPCODE_IDCODE)
                        idcode_shift <= IDCODE_VALUE;
                    else if (current_instruction_r == BYPASS_OPCODE)
                        bypass_bit <= 1'b0;
                end
                SHIFT_DR: begin
                    if (HAS_IDCODE && current_instruction_r == OPCODE_IDCODE)
                        idcode_shift <= {tdi, idcode_shift[31:1]};
                    else if (current_instruction_r == BYPASS_OPCODE)
                        bypass_bit <= tdi;
                end
                default: ;
            endcase
            state <= next_state_c;
        end
    end

    reg tdo_next;
    always @(*) begin
        if (state == SHIFT_IR) begin
            tdo_next = ir_shift[0];
        end else if (state == SHIFT_DR) begin
            if (HAS_IDCODE && current_instruction_r == OPCODE_IDCODE)
                tdo_next = idcode_shift[0];
            else if (current_instruction_r == BYPASS_OPCODE)
                tdo_next = bypass_bit;
            else
                tdo_next = external_dr_tdo;
        end else begin
            tdo_next = 1'b0;
        end
    end

    always @(negedge tck or negedge trst_n) begin
        if (!trst_n) begin
            tdo <= 1'b0;
            tdo_oe <= 1'b0;
        end else begin
            tdo <= tdo_next;
            tdo_oe <= (state == SHIFT_IR) || (state == SHIFT_DR);
        end
    end

endmodule
