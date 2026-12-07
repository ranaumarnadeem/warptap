// The instruction decode of a two-state boundary register, and of the IJTAG network that can
// share its TAP, in one module: the test logic's own, apart from the design.
//
// tap_core raises capture_dr/shift_dr/update_dr in every DR scan whatever the instruction, so
// the boundary register gets them only while EXTEST or SAMPLE/PRELOAD, the instructions whose
// data register it is, is current. The network is selected by IJTAG_ACCESS alone
// (`ijtag_select`; a TAP without the instruction never latches that opcode, so it is never
// high there), and `external_dr_tdo` takes the tail of whichever register the instruction
// selects.
module bsr_decode #(
    parameter [3:0] OPCODE_EXTEST = 4'b0000,
    parameter [3:0] OPCODE_SAMPLE_PRELOAD = 4'b0010,
    parameter [3:0] OPCODE_IJTAG_ACCESS = 4'b1100
) (
    input  wire [3:0] current_instruction,
    input  wire capture_dr,
    input  wire shift_dr,
    input  wire update_dr,
    input  wire bsr_tdo,          // the boundary register's last cell
    input  wire ijtag_tdo,        // the IJTAG network's tail
    output wire extest_mode,      // the outputs' mode muxes
    output wire bsr_capture_dr,
    output wire bsr_shift_dr,
    output wire bsr_update_dr,
    output wire ijtag_select,     // the network's top-level SIBs
    output wire external_dr_tdo   // tap_core's input
);
    wire extest = current_instruction == OPCODE_EXTEST;
    wire sample_preload = current_instruction == OPCODE_SAMPLE_PRELOAD;
    wire boundary = extest | sample_preload;

    assign extest_mode = extest;
    assign bsr_capture_dr = capture_dr & boundary;
    assign bsr_shift_dr = shift_dr & boundary;
    assign bsr_update_dr = update_dr & boundary;
    assign ijtag_select = current_instruction == OPCODE_IJTAG_ACCESS;
    assign external_dr_tdo = ijtag_select ? ijtag_tdo : bsr_tdo;
endmodule
