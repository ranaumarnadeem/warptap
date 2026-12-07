// Fixture for the two-state boundary register (and the boundary register + IJTAG network
// on one TAP): vector and scalar ports, a registered path and a combinational one, and a
// 1-bit input (`mode_in`) a WRITE instrument can take over. The core flop resets
// asynchronously and the tests never clock `clk`, so every core output is a known function
// of the inputs.
module two_state (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [1:0] a,
    input  wire       b,
    input  wire       mode_in,
    output wire [1:0] y,
    output wire       z
);
    reg [1:0] r;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n)
            r <= 2'b00;
        else
            r <= a;
    end

    assign y = r ^ a ^ {2{b}};
    assign z = (&a) ^ mode_in;
endmodule
