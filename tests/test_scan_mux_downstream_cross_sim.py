"""RTL/Python cross-simulation for what follows a selected ScanMux toward TDO.

Every other mux cross-sim ends its chain at the mux. Here a SIB follows it: with an arm
selected, the scan path runs through the arm's cells, then the mux's select register, then the
SIB's segment and the SIB's own bit. That is the order the emitted ICL gives
(``ScanRegister SELREG { ScanInSource MUX; }``, ``ScanOutPort SO { Source SELREG[0]; }``) and
the one ``sib_layout`` counts. Uses ``tests/fixtures/wide_signal.v``: arm0 drives
``ctrl_in[2:0]``, arm1 ``ctrl2_in[1:0]``, and the READ instrument behind ``sib_after`` observes
``status_out[2:0]``, which is ``ctrl_in`` one clock later.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from tdo_trace import tdo_bit

from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    SignalBinding,
)
from warptap.netlist import Netlist
from warptap.pdl_interpreter import PDLInterpreter
from warptap.pdl_verify import check_reads
from warptap.sib_insert import insert_sib_network
from warptap.sib_layout import layout_bit_length
from warptap.sib_model import SibNetworkRegister
from warptap.sib_overshift import build_overshift_ops, default_sentinel_pattern
from warptap.sim_io import run_verilog_testbench
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftIR, bits_from_int, bits_to_int
from warptap.tap_ir_play import play, shift_op_ranges, to_cycles
from warptap.tap_model import OPCODE_IJTAG_ACCESS, Instruction, TapModel
from warptap.yosys_io import ingest, write_verilog_from_json

IR_WIDTH = 4
MARGIN = 8

_RESET_LEAD_IN = [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 1, 1)]

_PASSTHROUGH = pytest.mark.xfail(
    strict=True,
    reason="scan_mux_cell's so bypasses its select register while an arm is selected",
)


def _select_ijtag_access_ops() -> list:
    """Load IJTAG_ACCESS, the instruction that selects the network of a TAP inserted with the
    defaults."""
    return [
        GotoState(TapState.SHIFT_IR),
        ShiftIR(IR_WIDTH, tdi=OPCODE_IJTAG_ACCESS),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


def _bits(port: str, width: int) -> tuple[SignalBinding, ...]:
    return tuple(SignalBinding(port, k) for k in range(width))


def _graph_and_root() -> tuple[PhysicalGraph, ModuleInstance]:
    mux = ScanMuxNode(
        "mux_a", select_width=2,
        arms=(
            ScanArm(
                values=(1,),
                instrument=InstrumentNode(
                    name="arm0", width=3, capture_value=0,
                    direction=InstrumentDirection.WRITE, signal_bits=_bits("ctrl_in", 3),
                ),
            ),
            ScanArm(
                values=(2,),
                instrument=InstrumentNode(
                    name="arm1", width=2, capture_value=0,
                    direction=InstrumentDirection.WRITE, signal_bits=_bits("ctrl2_in", 2),
                ),
            ),
        ),
    )
    after = SibNode(
        "sib_after",
        InstrumentNode(
            # What status_out holds once arm0 has committed 0b011: the model captures
            # capture_value, the test author's prediction of the signal.
            name="after", width=3, capture_value=0b011,
            direction=InstrumentDirection.READ, signal_bits=_bits("status_out", 3),
        ),
    )
    root = ModuleInstance(
        "wide_signal",
        children=(ModuleInstance("arm0"), ModuleInstance("arm1"), ModuleInstance("after")),
    )
    return PhysicalGraph(chain=(mux, after)), root


def _build_and_insert(fixtures_dir, yosys_command):
    raw = ingest([fixtures_dir / "wide_signal.v"], "wide_signal", yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    graph, root = _graph_and_root()
    insert_sib_network(netlist, "wide_signal", graph, yosys_command=yosys_command)
    return netlist, graph, root


def _render_stimulus(rows) -> str:
    return "\n".join(" ".join(str(v) for v in row) for row in rows) + "\n"


def run_on_python(graph, ir_ops) -> tuple[list[int], SibNetworkRegister]:
    model = TapModel(has_idcode=True, ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    reg = SibNetworkRegister(graph)
    model.register_data_register(Instruction.IJTAG_ACCESS, reg)
    model.reset()
    reg.reset()
    model.tick(0, 0)  # TEST_LOGIC_RESET -> RUN_TEST_IDLE settle
    return play(model, ir_ops), reg


def _rtl_tdo_trace(fixtures_dir, yosys_command, iverilog_command, vvp_command, netlist, ir_ops):
    """TDO per TCK cycle of ``ir_ops`` on the inserted RTL, ``None`` outside the shift
    states."""
    rows = _RESET_LEAD_IN + [(tms, tdi, 1, 1) for tms, tdi in to_cycles(ir_ops)]
    inserted_verilog = write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)
    with tempfile.TemporaryDirectory(prefix="warptap-scan-mux-downstream-") as tmpdir:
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


@_PASSTHROUGH
def test_a_sib_after_a_selected_mux_opens_and_reads_what_the_arm_drives(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """arm0 writes 0b011 to ctrl_in. The next iApply's first scan deselects mux_a and opens
    sib_after, whose bit it reaches through arm0 and mux_a's select register; its second reads
    status_out. The read passing on RTL shows that sib_after opened and that arm0 drove
    ctrl_in."""
    netlist, graph, root = _build_and_insert(fixtures_dir, yosys_command)
    pdl = PDLInterpreter(graph, root)
    pdl.iTarget("arm0")
    pdl.iWrite(0b011)
    pdl.iApply()
    pdl.iRunLoop(3)  # >= wide_signal.v's one-cycle ctrl_in -> status_out latency
    pdl.iTarget("after")
    pdl.iRead(0b011)
    pdl.iApply()

    ir_ops = _select_ijtag_access_ops() + pdl.program
    python_observed, reg = run_on_python(graph, ir_ops)
    trace = _rtl_tdo_trace(
        fixtures_dir, yosys_command, iverilog_command, vvp_command, netlist, ir_ops
    )
    rtl_observed = [
        bits_to_int(trace[start : start + bits]) for start, bits in shift_op_ranges(ir_ops)
    ]

    assert rtl_observed == python_observed
    assert [r.passed for r in check_reads(ir_ops, rtl_observed)] == [True]
    assert reg._slots[1].sib_po == 1


@_PASSTHROUGH
def test_the_overshift_sentinel_returns_after_the_select_register(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """Model-free: with arm0 selected and sib_after open, the path is arm0 (3), mux_a's select
    register (2), after (3) and sib_after's bit (1). The sentinel fed first must come back at
    TDO after exactly those 9 bits, behind what the scan captured."""
    netlist, graph, _root = _build_and_insert(fixtures_dir, yosys_command)
    opened = {"mux_a": 1, "sib_after": 1}
    ir_ops = _select_ijtag_access_ops() + build_overshift_ops(graph, opened, margin=MARGIN)
    trace = _rtl_tdo_trace(
        fixtures_dir, yosys_command, iverilog_command, vvp_command, netlist, ir_ops
    )

    ranges = shift_op_ranges(ir_ops)
    assert len(ranges) == 3  # the IR load, one scan opening both, the probe
    start, bits = ranges[-1]
    length = layout_bit_length(graph, opened)
    assert length == 3 + 2 + 3 + 1
    assert bits == length + MARGIN
    raw = trace[start : start + bits]

    assert raw[length:] == bits_from_int(default_sentinel_pattern(MARGIN), MARGIN), raw
    # What the probe's Capture-DR loaded, TDO end first: sib_after's bit (open), after's
    # status_out[2:0] (still 0, nothing written), mux_a's select register (1, bit 0 first),
    # then arm0's committed value (0).
    assert raw[:length] == [1] + [0, 0, 0] + [1, 0] + [0, 0, 0], raw
