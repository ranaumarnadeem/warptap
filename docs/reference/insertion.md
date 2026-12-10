# Insertion

Building a network plan, then actually inserting it into a netlist.

## The TDO pin

`insert_test_access`, `insert_sib_network` and `insert_bsr` all take `tdo_drive`, which says how
the inserted TAP drives its `tdo` pin. In every case TDO changes only on the falling edge of TCK.

| `tdo_drive` | `tdo` outside Shift-IR/Shift-DR | Added ports |
| --- | --- | --- |
| `"tristate"` (default) | high impedance: a `$tribuf` on the pin, enabled by `tap_core`'s `tdo_oe` | none |
| `"low"` | driven low, as in warptap 0.0.6 and earlier; not IEEE 1149.1 conformant | none |
| `"enable_port"` | driven low; the pad that drives the chip's TDO pin does the tri-state | `tdo_oe`, high only in Shift-IR/Shift-DR |

Use `"enable_port"` for a design that is a core rather than the whole chip, where the pad ring is
added later. Give [`to_bsdl`](bsdl.md) the same value: its `DESIGN_WARNING` says how TDO is
driven when it is not tri-stated in the design.

## The network's instruction

The TAP `insert_test_access` and `insert_sib_network` insert selects the IJTAG network with an
instruction of its own, IJTAG_ACCESS, at `ijtag_access_opcode` (default
`warptap.tap_model.OPCODE_IJTAG_ACCESS`, `1100`). EXTEST, SAMPLE and PRELOAD select the 1-bit
BYPASS register, so a board-level EXTEST and its scans leave the network, and every signal a
WRITE instrument drives, untouched. [`to_bsdl`](bsdl.md), [`to_icl`](icl.md) and
[`TapConfig`](integrity.md) describe that TAP by default, and a pattern loads
`select_instruction(OPCODE_IJTAG_ACCESS)` before the PDL program.

`ijtag_access_opcode=None` selects the network with EXTEST instead, as warptap 0.0.6 and earlier
did by default. Describe that TAP with `to_bsdl(..., ijtag_access_opcode=None)`,
`to_icl(..., ijtag_access=False)` and `TapConfig(ijtag_access_opcode=None)`, and load
`select_instruction(OPCODE_EXTEST)`. A boundary-scan design (`insert_bsr`) takes no network by
default: its EXTEST, SAMPLE and PRELOAD select the boundary register. A two-state one can carry
both, below.

## Two-state outputs, and a network on the same TAP

`build_bsr_plan(..., output_style="two_state")` gives each output bit one `BC_2` cell and no
control cell, and `insert_bsr` then adds no tri-state driver for the outputs:

| Cell | Module | What it is |
| --- | --- | --- |
| `warptap_bsr_<n>` | `bc1_shift_only` / `bc2_output2` | cell `n`: an input's, or an output's capture/shift and update stages |
| `warptap_bsr_<n>_mode` | `bsr_mode_mux` | the output's mode mux, a cell of its own on the functional path: the design drives the pin except under EXTEST |
| `warptap_bsr_decode` | `bsr_decode` | the instruction decode and the gated strobes: the cells capture, shift and update only under EXTEST and SAMPLE/PRELOAD |

An output cell captures the pin side of its mux, so under EXTEST it reads back what it drives
and under SAMPLE what the design drives.

An inout gets two cells per bit, in either style: a control cell (`BC_1`, the driver's enable) and
a bidirectional one (`BC_7`, its data), each a `bc2_output2` with a mode mux of its own. The two-state
style keeps the design's own tri-state driver (`assign io = oe ? v : 1'bz;`, the `$mux` with a `z`
operand Yosys makes of it) and feeds it through those muxes -- a new driver cell
`warptap_bsr_<n>_drive` takes their outputs -- so the pad stays the net the design reads. Under EXTEST
the register drives the pad while its control cell holds 1, and releases it at 0; the bidirectional
cell captures the pad itself whoever drives it, and the control cell the enable the driver sees. A
pad nothing in the design drives through such a `$mux` is refused. The integrity program drives a
released pad (an `inout` pin with a `drive` column) and checks a driven one (`care`).

Such a design can carry an IJTAG network on the same TAP:

```python
plan = build_bsr_plan(module, clock_ports=frozenset({"clk"}),
                      excluded_ports=frozenset({"rst_n", "test_mode"}),  # test_mode: a WRITE TDR
                      output_style="two_state")
graph, root = build_sib_plan(specs, top_name="chip")
insert_bsr(netlist, "chip", plan, graph=graph, chip_reset="rst_n")
```

The TAP is `tap_core_access`: IJTAG_ACCESS (`ijtag_access_opcode`, default `1100`) selects the
network alone, and EXTEST, SAMPLE and PRELOAD keep the boundary register. Describe it with
`to_bsdl(..., boundary=plan, ijtag_network=True)` and test it with
`build_integrity_program(..., tap=TapConfig(has_boundary=True), boundary=plan)`. A port a WRITE
instrument drives can't have a boundary cell. Every other insertion builds what it built before.

IEEE 1149.1 asks every system pin to be at least observed. `observe_clocks=True` gives each
port in `clock_ports` an observe-only `BC_4` cell (`bc1_shift_only`: capture and shift, nothing
driven) instead of leaving it out, and a reset pin that isn't excluded gets an input cell like
any other input (the TAP takes it as `chip_reset` either way). Tell the integrity program which
pins reset the chip with `reset_pins`.

::: warptap.sib_plan
    options:
      members: [HierarchySpec, InstrumentSpec, build_sib_plan]

::: warptap.sib_insert
    options:
      members: [SibInsertError, insert_sib_network]

::: warptap.bsr_insert
    options:
      members: [BsrInsertError, insert_bsr]

::: warptap.pipeline
    options:
      members: [insert_test_access]
