"""What TDO shows, cycle by cycle, when a WRITE instrument's committed value is read back
through a selected ScanMuxNode arm, on real RTL. Mirrors test_sib_insert_scan_mux_cross_sim.py's
`sib_insert.py`-driven fixture pattern (not test_scan_mux_cell_cross_sim.py's standalone-
primitive style), so the stimulus comes from `PDLInterpreter.iApply`'s real op emission.

Uses `tests/fixtures/wide_signal.v` (a multi-bit sibling of `real_signal.v`, kept separate:
see its own module docstring for why) so a committed value's own bit pattern is actually
distinguishable from a single stuck bit, which the existing 1-bit `real_signal.v`-based tests
structurally cannot demonstrate (their `check_reads()` results agree on `passed=True`/`False`
for a *masked* comparison, but never establish *which* raw cycle each bit should land on).

A read scan through a selected arm shows the mux's select register first, bit 0 first (it
shifts toward bit 0, like the IR), then the arm's content, last bit first: the order the
emitted ICL and `sib_layout` give. Up to 0.0.7 the RTL's `so` passed the arm's scan-out around
the select register, so the content came first. These tests then wrote 0b101 and checked only
the first three cycles, which read 1, 0, 1 under either RTL; they now write 0b011, which reads
differently in either bit order, and check every cycle. They assert against the raw per-cycle
TDO trace, never through `pdl_verify.check_reads()`/`PDLInterpreter._target_layout`, so the
expectation doesn't come from the code that builds PDL read expectations.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from tdo_trace import tdo_bit

from warptap.icl_model import InstrumentDirection, ModuleInstance, ScanArm, ScanMuxNode, PhysicalGraph, SignalBinding
from warptap.icl_model import InstrumentNode
from warptap.netlist import Netlist
from warptap.pdl_interpreter import PDLInterpreter
from warptap.sib_insert import insert_sib_network
from warptap.sim_io import run_verilog_testbench
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR
from warptap.tap_ir_play import shift_op_ranges, to_cycles
from warptap.tap_model import OPCODE_IJTAG_ACCESS
from warptap.yosys_io import ingest, write_verilog_from_json

IR_WIDTH = 4
_RESET_LEAD_IN = [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 1, 1)]


def _select_ijtag_access_ops() -> list:
    """Load IJTAG_ACCESS, the instruction that selects the network of a TAP inserted with the
    defaults."""
    return [
        GotoState(TapState.SHIFT_IR),
        ShiftIR(IR_WIDTH, tdi=OPCODE_IJTAG_ACCESS),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


def _mux_graph_and_root() -> tuple[PhysicalGraph, ModuleInstance]:
    """arm0 (values=(1,), WRITE width 3, bound to wide_signal's ctrl_in[2:0]) and arm1
    (values=(2,), WRITE width 2, bound to ctrl2_in[1:0]) -- the exact shape (select_width=2,
    width=3/2) that first reproduced the bug in the Python model."""
    mux = ScanMuxNode(
        "mux_a", select_width=2,
        arms=(
            ScanArm(
                values=(1,),
                instrument=InstrumentNode(
                    name="arm0", width=3, capture_value=0,
                    direction=InstrumentDirection.WRITE,
                    signal_bits=(
                        SignalBinding("ctrl_in", 0),
                        SignalBinding("ctrl_in", 1),
                        SignalBinding("ctrl_in", 2),
                    ),
                ),
            ),
            ScanArm(
                values=(2,),
                instrument=InstrumentNode(
                    name="arm1", width=2, capture_value=0,
                    direction=InstrumentDirection.WRITE,
                    signal_bits=(
                        SignalBinding("ctrl2_in", 0),
                        SignalBinding("ctrl2_in", 1),
                    ),
                ),
            ),
        ),
    )
    graph = PhysicalGraph(chain=(mux,))
    root = ModuleInstance("wide_signal", children=(ModuleInstance("arm0"), ModuleInstance("arm1")))
    return graph, root


def _build_and_insert(fixtures_dir, yosys_command):
    raw = ingest([fixtures_dir / "wide_signal.v"], "wide_signal", yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    graph, root = _mux_graph_and_root()
    insert_sib_network(netlist, "wide_signal", graph, yosys_command=yosys_command)
    return netlist, graph, root


def _render_stimulus(rows) -> str:
    return "\n".join(" ".join(str(v) for v in row) for row in rows) + "\n"


def _run_rtl_raw(fixtures_dir, yosys_command, iverilog_command, vvp_command, netlist, ir_ops):
    """Like test_sib_insert_scan_mux_cross_sim.py's own run_on_rtl, but returns the RAW
    per-cycle tdo trace (one int per TCK cycle during a shift) rather than collapsing it into
    one int per ShiftDR/ShiftIR op -- this spike needs to inspect individual cycles, not just
    each op's own combined value."""
    cycles = to_cycles(ir_ops)
    rows = _RESET_LEAD_IN + [(tms, tdi, 1, 1) for tms, tdi in cycles]

    inserted_verilog = write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)
    with tempfile.TemporaryDirectory(prefix="warptap-mux-write-readback-spike-") as tmpdir:
        path = Path(tmpdir) / "wide_signal_sib_inserted.v"
        path.write_text(inserted_verilog, encoding="utf-8")
        stdout = run_verilog_testbench(
            [path, fixtures_dir / "tb_wide_signal.v"],
            extra_inputs={"stimulus.txt": _render_stimulus(rows)},
            iverilog_command=iverilog_command,
            vvp_command=vvp_command,
        )

    tdo_by_cycle = []
    for line in stdout.splitlines():
        if not line.startswith("TRACE,"):
            continue
        _, state, _instr, _cap, _shift, _upd, tdo, _status = line.split(",")
        tdo_by_cycle.append(tdo_bit(state, tdo))
    return tdo_by_cycle[len(_RESET_LEAD_IN):]


def test_write_then_reread_same_arm_shows_the_select_register_then_the_content(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """Write 0b011 to arm0 (opened from a cold start), then re-target arm0 with no intervening
    different target, so the second iApply is its phase 2 alone (no phase-1 round), and decode
    that scan by hand rather than through check_reads()."""
    netlist, graph, root = _build_and_insert(fixtures_dir, yosys_command)
    pdl = PDLInterpreter(graph, root)
    pdl.iTarget("arm0")
    pdl.iWrite(0b011)
    first_ops = pdl.iApply()

    pdl.iTarget("arm0")  # SAME arm again, no intervening different target
    pdl.iRead(0b011)
    second_ops = pdl.iApply()

    ir_ops = _select_ijtag_access_ops() + first_ops + second_ops
    tdo_by_cycle = _run_rtl_raw(
        fixtures_dir, yosys_command, iverilog_command, vvp_command, netlist, ir_ops
    )

    ranges = shift_op_ranges(ir_ops)
    # ir_ops = [select_ijtag_access (1 shift), first_ops (phase1 1 round + phase2 1 round = 2
    # shifts), second_ops (phase1 0 rounds + phase2 1 round = 1 shift)] -- 4 shift ops total.
    assert len(ranges) == 4
    second_apply_start, second_apply_bits = ranges[-1]
    assert second_apply_bits == 3 + 2  # arm0 width + mux select_width, confirmed length
    raw = tdo_by_cycle[second_apply_start : second_apply_start + second_apply_bits]

    # mux_a's select register at 1 (bit 0, then bit 1), then arm0's 0b011, bit 2 first.
    assert raw == [1, 0] + [0, 1, 1], f"second apply's raw trace: {raw!r}"


def test_write_then_switch_arms_then_switch_back_shows_the_select_register_then_the_content(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """The same read after the mux SWITCHES arms rather than re-targeting the same one: write
    arm0=0b011, switch directly to arm1 (write 0b11), switch directly back to arm0 and read.
    The switch-back round still carries the abandoned arm's own width (already established,
    test_scan_mux_cell_cross_sim.py), and arm0's value survives the round trip."""
    netlist, graph, root = _build_and_insert(fixtures_dir, yosys_command)
    pdl = PDLInterpreter(graph, root)
    pdl.iTarget("arm0")
    pdl.iWrite(0b011)
    first_ops = pdl.iApply()

    pdl.iTarget("arm1")
    pdl.iWrite(0b11)
    second_ops = pdl.iApply()  # arm0 -> arm1 directly

    pdl.iTarget("arm0")
    pdl.iRead(0b011)
    third_ops = pdl.iApply()  # arm1 -> arm0 directly, read back arm0's still-committed value

    ir_ops = _select_ijtag_access_ops() + first_ops + second_ops + third_ops
    tdo_by_cycle = _run_rtl_raw(
        fixtures_dir, yosys_command, iverilog_command, vvp_command, netlist, ir_ops
    )

    ranges = shift_op_ranges(ir_ops)
    # select_ijtag_access(1) + first_ops(phase1=1,phase2=1) + second_ops(phase1=1,phase2=1) +
    # third_ops(phase1=1,phase2=1) = 7 shift ops total (every apply here is a top-level mux
    # switch/re-target, so phase1 is always exactly 1 round -- confirmed by this count itself).
    assert len(ranges) == 7
    switch_back_start, switch_back_bits = ranges[-2]
    assert switch_back_bits == 2 + 2  # arm1's own width (still matched) + select_width
    raw = tdo_by_cycle[switch_back_start : switch_back_start + switch_back_bits]
    # The switch-back round captures mux_a at 2 (bit 0, then bit 1) and arm1's 0b11.
    assert raw == [0, 1] + [1, 1], f"third apply's phase-1 raw trace: {raw!r}"

    third_apply_phase2_start, third_apply_phase2_bits = ranges[-1]
    assert third_apply_phase2_bits == 3 + 2  # arm0's own width (matched arm) + select_width
    raw = tdo_by_cycle[third_apply_phase2_start : third_apply_phase2_start + third_apply_phase2_bits]
    # mux_a's select register back at 1, then arm0's still-committed 0b011, bit 2 first.
    assert raw == [1, 0] + [0, 1, 1], f"third apply's phase-2 raw trace: {raw!r}"
