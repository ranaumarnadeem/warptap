// Fixture for the always-on cross-sims (tests/test_sib_insert_always_on_cross_sim.py and the
// always-on cases of tests/test_ijtag_access_cross_sim.py). A 16-bit control bus, ctrl_in, for
// many WRITE instruments, each bound to bits of its own. ctrl_seen passes the bus straight out:
// once sib_insert.py has detached ctrl_in, its old bits, and so ctrl_seen, carry what the WRITE
// cells drive, and tb_control_bus.v prints them on every cycle. status_out is ctrl_in[3:0] one
// clock later, for READ instruments bound to a real signal.
module control_bus (
    input  wire clk,
    input  wire rst_n,
    input  wire [15:0] ctrl_in,
    output wire [15:0] ctrl_seen,
    output wire [3:0] status_out
);
    reg [3:0] ctrl_latched;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n)
            ctrl_latched <= 4'b0;
        else
            ctrl_latched <= ctrl_in[3:0];
    end

    assign ctrl_seen = ctrl_in;
    assign status_out = ctrl_latched;
endmodule
