// The mode mux of a two-state boundary output: the design drives the pin, except under
// EXTEST (`mode`), when the cell's update stage does. A module of its own, instantiated once
// per output bit, so a flow can keep it apart from the test logic: it sits on the
// functional path.
module bsr_mode_mux (
    input  wire func,          // what the design drives
    input  wire test,          // the boundary cell's update stage
    input  wire mode,          // 1 while EXTEST is the current instruction
    output wire pin
);
    assign pin = mode ? test : func;
endmodule
