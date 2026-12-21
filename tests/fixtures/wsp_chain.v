// Fixture for tests/test_wsp_tap_cross_sim.py: two IEEE 1500 wrappers' WSPs, u_a then u_b,
// chained WSI -> u_a -> u_b -> WSO with the other WSP signals shared, as a SoC's glue chains
// them. Each has the WSP's registers: the WIR, a 3-bit shift stage (WSI into bit 0, reset by
// WRSTN) and an update stage on WRCK's falling edge, the 1-bit WBY, and a 2-bit stand-in for
// the boundary register, which WSO shows under a serial instruction (WS_EXTEST 001,
// WS_INTEST 100): a network that ever committed one would see the wrong length. wir_a/wir_b show
// the update stages, the instruction in force. wrst is active high: the wrappers' WRSTN is
// its inverse, the case Wsp1500Link.inverted covers.
module wsp_cell (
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
    reg [1:0] wbr;
    wire serial = (wir == 3'b001) || (wir == 3'b100);

    always @(posedge wrck or negedge wrstn) begin
        if (!wrstn) begin
            shift <= 3'b0;
            wby <= 1'b0;
        end else begin
            if (selectwir && shiftwr)
                shift <= {shift[1:0], wsi};
            if (!selectwir && shiftwr && serial)
                wbr <= {wbr[0], wsi};
            if (!selectwir && shiftwr)
                wby <= wsi;
            else if (!selectwir && capturewr)
                wby <= 1'b0;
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
