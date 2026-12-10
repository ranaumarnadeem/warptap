// Boundary-scan cell of a two-state output (BSDL BC_2, function output2): capture + shift flop
// and the update stage. The mode mux is not part of the cell: bsr_mode_mux.v is a cell of its
// own between the design's output and the pin, so the functional path stays separate from the
// test logic around it.
//
// `pin` is the pin side of that mux, so Capture-DR reads, as BC_2 specifies, the value in the
// update stage under EXTEST (the mux drives it) and the design's value under SAMPLE.
//
// capture_dr/shift_dr/update_dr are the strobes bsr_decode.v gates to EXTEST and SAMPLE/PRELOAD:
// under any other instruction the cell holds.
module bc2_output2 (
    input  wire pin,           // the pin side of the mode mux: what Capture-DR reads
    input  wire si,            // serial input, chained from the previous cell (toward TDI)
    output wire so,            // serial output, chained to the next cell (toward TDO)
    output wire po,            // the update stage: what EXTEST drives
    input  wire capture_dr,
    input  wire shift_dr,
    input  wire update_dr,
    input  wire tck,
    input  wire trst_n
);
    reg shift_ff;
    reg po_ff;

    // Both reset to 0, tap_core's own discipline: EXTEST after a reset drives 0 until a
    // PRELOAD.
    always @(posedge tck or negedge trst_n) begin
        if (!trst_n) begin
            shift_ff <= 1'b0;
            po_ff <= 1'b0;
        end else begin
            if (capture_dr)
                shift_ff <= pin;
            else if (shift_dr)
                shift_ff <= si;
            if (update_dr)
                po_ff <= shift_ff;
        end
    end

    assign so = shift_ff;
    assign po = po_ff;
endmodule
