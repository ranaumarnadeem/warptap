// Fixture for the two-state boundary register on inout pads: a 1-bit pad and a 2-bit data bus the
// design drives through the standard `assign io = oe ? value : 1'bz;` idiom (which Yosys lowers
// to a $mux with a `z` operand) and reads back, so a tester that drives the pad while the
// design's driver is off reaches `sensed`. There is no flop: every output is a function of the
// pins.
module two_state_pad (
    input  wire [1:0] a,
    input  wire       oe,
    inout  wire       pad,
    inout  wire [1:0] dq,
    output wire       sensed
);
    assign pad = oe ? a[0] : 1'bz;
    assign dq = oe ? a : 2'bzz;
    assign sensed = pad ^ dq[0] ^ dq[1];
endmodule
