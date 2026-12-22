// Fixture for tests/test_wsp_tap_cross_sim.py: two IEEE 1500 wrappers' WSPs, u_a then u_b,
// chained WSI -> u_a -> u_b -> WSO with the other WSP signals shared, as a SoC's glue chains
// them. Each has the WSP's registers: the WIR, a 3-bit shift stage (WSI into bit 0, reset by
// WRSTN) and an update stage on WRCK's falling edge, the 1-bit WBY, and a 2-cell boundary
// register (an input cell then an output cell, WSI side first, not reset), which WSO shows
// under a serial instruction (WS_EXTEST 001, WS_INTEST 100). The cells behave as
// warptap.wsp1500_model's: shifting in a serial instruction while ShiftWR is 1 and the WIR
// deselected; else a cell holds where its mode holds it (an input cell in INTEST, an output
// cell in EXTEST) and, in a serial instruction, unless CaptureWR is 1 with the WIR
// deselected, and takes its functional input (CFI, fixed here) otherwise. wir_a/wir_b show
// the update stages, the instruction in force. wrst is active high: the wrappers' WRSTN is
// its inverse, the case Wsp1500Link.inverted covers.
module wsp_cell #(
    parameter [1:0] CFI = 2'b10
) (
    input  wire wrck,
    input  wire wrstn,
    input  wire selectwir,
    input  wire shiftwr,
    input  wire capturewr,
    input  wire updatewr,
    input  wire wsi,
    output wire wso,
    output reg  [2:0] wir
);
    reg [2:0] shift;
    reg wby;
    reg [1:0] wbr;  // wbr[0] the input cell, nearest WSI; wbr[1] the output cell
    wire serial = (wir == 3'b001) || (wir == 3'b100);
    wire intest = (wir == 3'b010) || (wir == 3'b100);
    wire extest = (wir == 3'b001) || (wir == 3'b011);
    wire capturing = capturewr && !selectwir;
    wire hold_in = intest || (serial && !capturing);
    wire hold_out = extest || (serial && !capturing);

    always @(posedge wrck or negedge wrstn) begin
        if (!wrstn) begin
            shift <= 3'b0;
            wby <= 1'b0;
        end else begin
            if (selectwir && shiftwr)
                shift <= {shift[1:0], wsi};
            if (!selectwir && shiftwr)
                wby <= wsi;
            else if (!selectwir && capturewr)
                wby <= 1'b0;
        end
    end

    always @(posedge wrck) begin
        if (serial && !selectwir && shiftwr)
            wbr <= {wbr[0], wsi};
        else begin
            if (!hold_in)
                wbr[0] <= CFI[0];
            if (!hold_out)
                wbr[1] <= CFI[1];
        end
    end

    always @(negedge wrck or negedge wrstn) begin
        if (!wrstn)
            wir <= 3'b0;
        else if (selectwir && updatewr)
            wir <= shift;
    end

    assign wso = selectwir ? shift[2] : (serial ? wbr[1] : wby);
endmodule

module wsp_chain (
    input  wire wrck,
    input  wire wrst,
    input  wire selectwir,
    input  wire shiftwr,
    input  wire capturewr,
    input  wire updatewr,
    input  wire wsi,
    output wire wso,
    output wire [2:0] wir_a,
    output wire [2:0] wir_b
);
    wire mid;
    wsp_cell u_a (wrck, ~wrst, selectwir, shiftwr, capturewr, updatewr, wsi, mid, wir_a);
    wsp_cell u_b (wrck, ~wrst, selectwir, shiftwr, capturewr, updatewr, mid, wso, wir_b);
endmodule
