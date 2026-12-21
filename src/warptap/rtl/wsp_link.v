// The glue between a ScanMux of the IJTAG network and a chain of IEEE 1500 wrappers it
// reaches (icl_model.Wsp1500Link): the mux is the wrappers' own SelectWIR mux, its select
// register (rtl/scan_mux_cell.v, value 1 the WIRs, 0 the WBYs) drives SelectWIR, and the
// wrappers' WSI..WSO path is both arms. One instance per such mux, imported with its INVERT
// parameter baked in (sib_insert.py), so a host whose WSP pins reach the wrappers through
// an inverter is driven at the right level.
//
// While the mux is in the scan path (select, its enclosing segment live) the TAP's DR strobes
// reach the wrappers: ShiftWR and CaptureWR on Shift-DR and Capture-DR, UpdateWR on Update-DR
// only while the mux stays on the WIRs across the edge (arm_select of value 1, like the commit
// gate of a WRITE register on that arm): a wrapper's WIR takes its shift stage on WRCK's
// falling edge inside Update-DR, before the select register moves on the rising edge that
// leaves it. WRCK is TCK; WRSTN is the network's reset (TRST, and the chip reset when the
// network has one).
//
// INVERT: bit k inverts role k between the network and the host's port, in
// icl_emit_1500.ROLES order: wsi, wso, shiftwr, capturewr, updatewr, selectwir, wrck, wrstn.
module wsp_link #(
    parameter [7:0] INVERT = 8'b0
) (
    input  wire select,          // the mux's own select: its segment is live
    input  wire wir_active,      // the mux's arm_active for value 1: SelectWIR
    input  wire wir_select,      // the mux's arm_select for value 1: stays on the WIRs
    input  wire capture_dr,
    input  wire shift_dr,
    input  wire update_dr,
    input  wire tck,
    input  wire trst_n,
    input  wire clr_n,           // the chip reset's clear, 1 without one
    input  wire nested_si,       // the mux's nested_si: into the first wrapper's WSI
    output wire arm_so,          // the last wrapper's WSO, back to the mux
    output wire wsi,
    input  wire wso,
    output wire shiftwr,
    output wire capturewr,
    output wire updatewr,
    output wire selectwir,
    output wire wrck,
    output wire wrstn
);
    assign wsi       = nested_si ^ INVERT[0];
    assign arm_so    = wso ^ INVERT[1];
    assign shiftwr   = (shift_dr & select) ^ INVERT[2];
    assign capturewr = (capture_dr & select) ^ INVERT[3];
    assign updatewr  = (update_dr & wir_select) ^ INVERT[4];
    assign selectwir = wir_active ^ INVERT[5];
    assign wrck      = tck ^ INVERT[6];
    assign wrstn     = (trst_n & clr_n) ^ INVERT[7];
endmodule
