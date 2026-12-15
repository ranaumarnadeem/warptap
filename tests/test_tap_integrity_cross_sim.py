"""Integrity programs played on real inserted RTL (tap_integrity's own oracle is the Python
model; this is where it meets tap_core.v and the SIB/mux/instrument cells).

Positive: the program for a network passes on that network's RTL, with EXTEST or with
IJTAG_ACCESS selecting it: flat with a live READ instrument (real_signal.v's status_out,
masked), nested, a ScanMux with that instrument in an arm, and a ScanMux with stub arms, whose
every bit is compared. Then always-on registers (bare InstrumentNodes in a chain): at the top
level, a WRITE one driving a design input and a trailing run with a live READ one on a design
signal, which SAMPLE/PRELOAD shifts when EXTEST selects the network; a READ and a WRITE one in
a SIB's segment beside a SIB and a WRITE one in a mux arm; and a network of nothing else, whose
run SAMPLE/PRELOAD feeds from TDI. Negative: a program built for a different network (wrong
width, swapped order, a missing SIB, a missing always-on register or one of another width) or
a different TAP (IDCODE value, IR width, the other network instruction) fails, naming the
first test that sees the difference. And one bad bit in a WRITE register's commit or capture
gate, which shows only on the edge that closes its SIB or arm: write_gate finds it.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Optional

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
    iter_instruments,
    validate_physical_graph,
)
from warptap.netlist import Netlist
from warptap.sib_insert import insert_sib_network
from warptap.sib_plan import HierarchySpec, InstrumentSpec, build_sib_plan
from warptap.sim_io import run_verilog_testbench
from warptap.tap_integrity import (
    IntegrityProgram,
    TapConfig,
    build_integrity_program,
    check_integrity,
)
from warptap.tap_model import IDCODE_VALUE, OPCODE_IJTAG_ACCESS
from warptap.yosys_io import ingest, write_verilog_from_json

_CTRL = InstrumentSpec(
    "ctrl_write", width=1, capture_value=0,
    direction=InstrumentDirection.WRITE,
    signal_bits=(SignalBinding("ctrl_in", 0),),
)
_STATUS = InstrumentSpec(
    "status_read", width=1, capture_value=0,
    direction=InstrumentDirection.READ,
    signal_bits=(SignalBinding("status_out", 0),),
)


def _mux_graph() -> tuple[PhysicalGraph, ModuleInstance]:
    mux = ScanMuxNode(
        "mux_a", select_width=2,
        arms=(
            ScanArm(values=(1,), instrument=InstrumentNode(
                "ctrl_write", 1, 0, InstrumentDirection.WRITE, (SignalBinding("ctrl_in", 0),),
            )),
            ScanArm(values=(2,), instrument=InstrumentNode(
                "status_read", 1, 0, InstrumentDirection.READ, (SignalBinding("status_out", 0),),
            )),
        ),
    )
    root = ModuleInstance(
        "real_signal", children=(ModuleInstance("ctrl_write"), ModuleInstance("status_read"))
    )
    return PhysicalGraph(chain=(mux,)), root


def _mux_stub_graph() -> tuple[PhysicalGraph, ModuleInstance]:
    """A ScanMux whose arms are stubs: nothing is live, so every bit the program shifts out is
    compared, the network's tail under SAMPLE/PRELOAD included (the last probe leaves the mux
    on value 3)."""
    mux = ScanMuxNode(
        "mux_a", select_width=2,
        arms=(
            ScanArm(values=(2,), instrument=InstrumentNode("a", 1, 1)),
            ScanArm(values=(3,), instrument=InstrumentNode("b", 2, 0b01)),
        ),
    )
    root = ModuleInstance("real_signal", children=(ModuleInstance("a"), ModuleInstance("b")))
    return PhysicalGraph(chain=(mux,)), root


def _mux_value_0_graph() -> tuple[PhysicalGraph, ModuleInstance]:
    """_mux_graph with the WRITE arm on value 0: on the path with the network all closed."""
    graph, root = _mux_graph()
    mux = graph.chain[0]
    arms = (mux.arms[0]._replace(values=(0,)), mux.arms[1])
    return PhysicalGraph(chain=(mux._replace(arms=arms),)), root


def _inserted(
    fixtures_dir, yosys_command, design: str, graph: PhysicalGraph, **options
) -> str:
    raw = ingest([fixtures_dir / f"{design}.v"], design, yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    insert_sib_network(netlist, design, graph, yosys_command=yosys_command, **options)
    return write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)


# Each design's testbench, and the stimulus columns it takes after tms, tdi, trst_n and rst_n.
_TESTBENCHES = {
    "real_signal": ("tb_real_signal.v", ""),
    "wide_signal": ("tb_wide_signal.v", ""),
    "trivial": ("tb_sib_trivial.v", " 0 0"),
}


def _observed_tdo(
    fixtures_dir, iverilog_command, vvp_command, design: str, verilog: str,
    program: IntegrityProgram,
) -> list[Optional[int]]:
    """One TDO per program cycle, sampled before the rising edge (``None`` outside the
    shift states, where the pin is released). The design's own reset follows TRST;
    trivial's a/b inputs stay 0."""
    testbench, extra = _TESTBENCHES[design]
    rows = [f"{c.tms} {c.tdi} {c.trst_n} {c.trst_n}{extra}" for c in program.cycles]
    with tempfile.TemporaryDirectory(prefix="warptap-integrity-cross-sim-") as tmpdir:
        path = Path(tmpdir) / f"{design}_inserted.v"
        path.write_text(verilog, encoding="utf-8")
        stdout = run_verilog_testbench(
            [path, fixtures_dir / testbench],
            extra_inputs={"stimulus.txt": "\n".join(rows) + "\n"},
            iverilog_command=iverilog_command,
            vvp_command=vvp_command,
        )
    rows = [line.split(",") for line in stdout.splitlines() if line.startswith("TRACE,")]
    assert len(rows) == len(program.cycles)
    return [tdo_bit(row[1], row[6]) for row in rows]


@pytest.mark.parametrize("ijtag_access_opcode", [None, OPCODE_IJTAG_ACCESS], ids=["extest", "ijtag"])
@pytest.mark.parametrize("network", ["flat", "nested", "mux", "mux_stub", "mux_value_0"])
def test_the_program_passes_on_its_own_network(
    network, ijtag_access_opcode, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    if network == "flat":
        graph, root = build_sib_plan([_CTRL, _STATUS], top_name="real_signal")
    elif network == "nested":
        graph, root = build_sib_plan(
            [HierarchySpec("bank", children=[_CTRL]), _STATUS], top_name="real_signal"
        )
    elif network == "mux":
        graph, root = _mux_graph()
    elif network == "mux_value_0":
        graph, root = _mux_value_0_graph()
    else:
        graph, root = _mux_stub_graph()
    tap = TapConfig(ijtag_access_opcode=ijtag_access_opcode)
    program = build_integrity_program(graph, root, tap=tap)
    verilog = _inserted(
        fixtures_dir, yosys_command, "real_signal", graph,
        ijtag_access_opcode=ijtag_access_opcode,
    )

    observed = _observed_tdo(
        fixtures_dir, iverilog_command, vvp_command, "real_signal", verilog, program
    )
    result = check_integrity(program, observed)

    assert result.passed, result.failures
    assert result.compared > 200
    if network == "mux_stub":
        # Nothing is live: every bit shifted out was compared.
        assert all(c.care for c in program.cycles if c.shift)
    else:
        # Not vacuous: status_read is live, so some of its bits were don't-care.
        assert any(c.shift and not c.care for c in program.cycles)


_A = InstrumentSpec("a", width=1, capture_value=1)
_B = InstrumentSpec("b", width=3, capture_value=0b101)
_C = InstrumentSpec("c", width=2, capture_value=0b10)
_B2 = InstrumentSpec("b", width=2, capture_value=0b01)


@pytest.mark.parametrize(
    ("built", "inserted"),
    [([_A, _B2], [_A, _B]), ([_B, _A], [_A, _B]), ([_A, _B], [_A, _B, _C])],
    ids=["wrong_width", "swapped_order", "missing_sib"],
)
def test_a_program_for_another_network_fails_in_the_network_tests(
    built, inserted, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    graph, root = build_sib_plan(built, top_name="trivial")
    program = build_integrity_program(graph, root)
    actual, _ = build_sib_plan(inserted, top_name="trivial")
    verilog = _inserted(fixtures_dir, yosys_command, "trivial", actual)

    result = check_integrity(
        program,
        _observed_tdo(fixtures_dir, iverilog_command, vvp_command, "trivial", verilog, program),
    )

    assert not result.passed
    network_tests = (
        "network_closed", "open_", "sample_preload", "network_hold", "write_readback_"
    )
    assert all(f.test.startswith(network_tests) for f in result.failures)


@pytest.mark.parametrize(
    ("tap", "first_failure"),
    [
        (TapConfig(idcode_value=IDCODE_VALUE ^ 0x100), "reset_instruction"),
        (TapConfig(ir_width=5), "instruction_register"),
    ],
    ids=["idcode_value", "ir_width"],
)
def test_a_program_for_another_tap_fails_in_the_tap_tests(
    tap, first_failure, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    graph, root = build_sib_plan([_A, _B], top_name="trivial")
    program = build_integrity_program(graph, root, tap=tap)
    verilog = _inserted(fixtures_dir, yosys_command, "trivial", graph)

    result = check_integrity(
        program,
        _observed_tdo(fixtures_dir, iverilog_command, vvp_command, "trivial", verilog, program),
    )

    assert result.failures[0].test == first_failure


@pytest.mark.parametrize(
    ("program_opcode", "rtl_opcode", "first_failure"),
    [(None, OPCODE_IJTAG_ACCESS, "opcode_1100"), (OPCODE_IJTAG_ACCESS, None, "opcode_0000")],
    ids=["extest_program_on_ijtag_rtl", "ijtag_program_on_extest_rtl"],
)
def test_a_program_for_the_other_network_instruction_fails_at_its_opcode(
    program_opcode, rtl_opcode, first_failure,
    fixtures_dir, yosys_command, iverilog_command, vvp_command,
):
    """Each TAP selects the network under an opcode the other program expects to be BYPASS:
    the first opcode test that loads it fails."""
    graph, root = build_sib_plan([_A, _B], top_name="trivial")
    program = build_integrity_program(
        graph, root, tap=TapConfig(ijtag_access_opcode=program_opcode)
    )
    verilog = _inserted(
        fixtures_dir, yosys_command, "trivial", graph, ijtag_access_opcode=rtl_opcode
    )

    result = check_integrity(
        program,
        _observed_tdo(fixtures_dir, iverilog_command, vvp_command, "trivial", verilog, program),
    )

    assert result.failures[0].test == first_failure


# --- always-on registers ------------------------------------------------------------------------


def _bound(port: str, width: int) -> tuple[SignalBinding, ...]:
    return tuple(SignalBinding(port, k) for k in range(width))


def _write(name: str, port: str, width: int) -> InstrumentNode:
    return InstrumentNode(name, width, 0, InstrumentDirection.WRITE, _bound(port, width))


def _live_read(name: str, port: str, width: int) -> InstrumentNode:
    return InstrumentNode(name, width, 0, InstrumentDirection.READ, _bound(port, width))


# (design, chain). wide_signal's status_out[2:0] is its ctrl_in[2:0] one clock later, so a
# network that reads status_out drives all of ctrl_in (an undriven bit reads x); nothing in
# the design reads ctrl2_in[1:0].
_ALWAYS_ON = {
    # A WRITE register at the head, then a SIB, then a trailing run: the live register and a
    # stub. With EXTEST selecting the network, SAMPLE/PRELOAD shifts the run, fed by the SIB's
    # frozen bit.
    "top_level": ("wide_signal", (
        _write("ctrl", "ctrl_in", 3),
        SibNode("sib_stub", InstrumentNode("stub", 2, 0b10)),
        _live_read("status", "status_out", 3),
        InstrumentNode("tail_stub", 2, 0b01),
    )),
    # The live register and a WRITE one in sib_h's segment, beside sib_x; a WRITE one beside
    # sib_y in mux_m arm 1's nested chain.
    "in_segments": ("wide_signal", (
        SibNode("sib_h", None, nested=(
            SibNode("sib_x", InstrumentNode("x", 1, 1)),
            _live_read("status", "status_out", 3),
            _write("ctrl", "ctrl_in", 3),
        )),
        ScanMuxNode("mux_m", select_width=2, arms=(
            ScanArm(values=(1,), nested=(
                _write("ctrl2", "ctrl2_in", 2), SibNode("sib_y", InstrumentNode("y", 1, 0)),
            )),
            ScanArm(values=(2,), instrument=InstrumentNode("z", 2, 0b10)),
        )),
    )),
    # Nothing but always-on registers: the whole chain is the run SAMPLE/PRELOAD shifts, fed
    # from TDI.
    "always_on_only": ("real_signal", (
        _write("ctrl_write", "ctrl_in", 1),
        InstrumentNode("stub", 3, 0b101),
        _live_read("status_read", "status_out", 1),
    )),
}


def _always_on_network(network: str) -> tuple[str, PhysicalGraph, ModuleInstance]:
    design, chain = _ALWAYS_ON[network]
    graph = PhysicalGraph(chain=chain)
    validate_physical_graph(graph)
    root = ModuleInstance(
        design, children=tuple(ModuleInstance(i.name) for i in iter_instruments(chain))
    )
    return design, graph, root


@pytest.mark.parametrize("ijtag_access_opcode", [None, OPCODE_IJTAG_ACCESS], ids=["extest", "ijtag"])
@pytest.mark.parametrize("network", list(_ALWAYS_ON))
def test_the_program_passes_on_always_on_rtl(
    network, ijtag_access_opcode, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """Each always-on network's program passes on its RTL, the live register's bits masked and
    every always-on WRITE register written and read back. With EXTEST selecting the network
    and a trailing run, sample_preload compares the run's other bits and its feed, 0s and 1s
    both: the run moves on the RTL as in the model."""
    design, graph, root = _always_on_network(network)
    tap = TapConfig(ijtag_access_opcode=ijtag_access_opcode)
    program = build_integrity_program(graph, root, tap=tap)
    verilog = _inserted(
        fixtures_dir, yosys_command, design, graph, ijtag_access_opcode=ijtag_access_opcode
    )

    observed = _observed_tdo(fixtures_dir, iverilog_command, vvp_command, design, verilog, program)
    result = check_integrity(program, observed)

    assert result.passed, result.failures
    assert result.compared > 200
    assert any(c.shift and not c.care for c in program.cycles)
    writes = [
        f"write_readback_{i.name}"
        for i in iter_instruments(graph.chain)
        if i.direction is InstrumentDirection.WRITE
    ]
    assert [t.name for t in program.tests if t.name.startswith("write_readback_")] == writes
    if ijtag_access_opcode is None and network != "in_segments":
        scan = [c for c in program.cycles if c.test == "sample_preload" and c.shift][4:]
        assert any(not c.care for c in scan)
        assert {c.tdo for c in scan if c.care} == {0, 1}


_HEAD = InstrumentNode("h", 2, 0b10)
_SIB_A = SibNode("sib_a", InstrumentNode("a", 1, 1))
_TAIL = InstrumentNode("t", 3, 0b011)
_SIB_X = SibNode("sib_x", InstrumentNode("x", 2, 0b01))
_SIB_Y = SibNode("sib_y", InstrumentNode("y", 1, 0))
_SEGMENT = InstrumentNode("m", 2, 0b10)


@pytest.mark.parametrize(
    ("built", "inserted", "first_failure"),
    [
        ((_SIB_A, _TAIL), (_HEAD, _SIB_A, _TAIL), "network_closed"),
        (
            (SibNode("sib_s", None, nested=(_SIB_X, _SIB_Y)),),
            (SibNode("sib_s", None, nested=(_SIB_X, _SEGMENT, _SIB_Y)),),
            "open_sib_s",
        ),
        ((_HEAD, _SIB_A, _TAIL._replace(width=2, capture_value=0b11)), (_HEAD, _SIB_A, _TAIL),
         "network_closed"),
        (
            (SibNode("sib_s", None, nested=(_SIB_X, _SEGMENT._replace(width=3))),),
            (SibNode("sib_s", None, nested=(_SIB_X, _SEGMENT)),),
            "open_sib_s",
        ),
    ],
    ids=["missing_at_the_top_level", "missing_in_a_segment", "top_level_width", "segment_width"],
)
def test_a_program_without_an_always_on_register_fails_where_it_is_first_scanned(
    built, inserted, first_failure, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """A program built for the network without one of its always-on registers, or with one of
    another width, fails first in the first test that scans through that register's segment:
    network_closed for a top-level one, the probe that opens the SIB for one in its segment.
    Every test before it passes."""
    graph = PhysicalGraph(chain=built)
    root = ModuleInstance(
        "trivial", children=tuple(ModuleInstance(i.name) for i in iter_instruments(built))
    )
    program = build_integrity_program(graph, root)
    verilog = _inserted(fixtures_dir, yosys_command, "trivial", PhysicalGraph(chain=inserted))

    result = check_integrity(
        program,
        _observed_tdo(fixtures_dir, iverilog_command, vvp_command, "trivial", verilog, program),
    )

    assert not result.passed
    assert result.failures[0].test == first_failure


# --- one bad bit in a WRITE register -------------------------------------------------------------

_WIDE = 12
# wide_signal with a 12-bit ctrl_in: longer than the scans that open its register, so most of
# its bits never see a stray fed bit. Same ports and testbench.
_WIDE_DESIGN = f"""
module wide_signal (
    input  wire clk,
    input  wire rst_n,
    input  wire [{_WIDE - 1}:0] ctrl_in,
    output wire [2:0] status_out
);
    reg [{_WIDE - 1}:0] ctrl_latched;
    always @(posedge clk or negedge rst_n)
        if (!rst_n) ctrl_latched <= 0;
        else ctrl_latched <= ctrl_in;
    assign status_out = ctrl_latched[2:0];
endmodule
"""
_CAPTURE = "if (capture_dr) shift_ff <= po; else if (shift_dr) shift_ff <= si;"
_COMMIT = "if (update_dr && select) po <= shift_ff;"
# instrument_write.v's clocked block, whole and with one input of its gates stuck.
_WRITE_CELL_FAULTS = {
    "none": (_CAPTURE, _COMMIT),
    "select_stuck_1": (_CAPTURE, "if (update_dr) po <= shift_ff;"),
    "update_dr_stuck_1": (_CAPTURE, "if (select) po <= shift_ff;"),
    "capture_dr_stuck_0": ("if (shift_dr) shift_ff <= si;", _COMMIT),
}


def _with_faulty_bit(verilog: str, instance: str, fault: str) -> str:
    """``verilog`` with the instrument_write cell ``instance`` replaced by a faulty one."""
    healthy = f"  instrument_write {instance} ("
    assert verilog.count(healthy) == 1
    capture, commit = _WRITE_CELL_FAULTS[fault]
    return verilog.replace(healthy, f"  instrument_write_faulty {instance} (") + f"""
module instrument_write_faulty (
    input wire si, output wire so, output wire pin_out, input wire select,
    input wire capture_dr, input wire shift_dr, input wire update_dr,
    input wire tck, input wire trst_n
);
    reg shift_ff, po;
    always @(posedge tck or negedge trst_n)
        if (!trst_n) begin shift_ff <= 0; po <= 0; end
        else begin
            {capture}
            {commit}
        end
    assign so = shift_ff;
    assign pin_out = po;
endmodule
"""


@pytest.fixture(scope="module", params=["flat", "nested", "mux"])
def wide_register(request, tmp_path_factory, yosys_command):
    """(program, inserted RTL, the gating slot's name) for a 12-bit WRITE register behind a
    SIB, behind a SIB in a branch beside another, and in a ScanMux arm."""
    ctrl = InstrumentSpec(
        "ctrl", width=_WIDE, capture_value=0, direction=InstrumentDirection.WRITE,
        signal_bits=_bound("ctrl_in", _WIDE),
    )
    status = InstrumentSpec(
        "status", width=3, capture_value=0, direction=InstrumentDirection.READ,
        signal_bits=_bound("status_out", 3),
    )
    if request.param == "mux":
        mux = ScanMuxNode("mux_m", select_width=2, arms=(
            ScanArm(values=(1,), instrument=_write("ctrl", "ctrl_in", _WIDE)),
            ScanArm(values=(2,), instrument=_live_read("status", "status_out", 3)),
        ))
        graph = PhysicalGraph(chain=(mux,))
        root = ModuleInstance("wide_signal", children=(
            ModuleInstance("ctrl"), ModuleInstance("status"),
        ))
    else:
        specs = [ctrl, status]
        if request.param == "nested":
            specs = [HierarchySpec("bank", children=(status, ctrl))]
        graph, root = build_sib_plan(specs, top_name="wide_signal")
    folder = tmp_path_factory.mktemp("wide_register")
    (folder / "wide_signal.v").write_text(_WIDE_DESIGN, encoding="utf-8")
    verilog = _inserted(folder, yosys_command, "wide_signal", graph)
    return build_integrity_program(graph, root), verilog


@pytest.mark.parametrize("bit", [0, 1, 6, _WIDE - 1])
@pytest.mark.parametrize("fault", list(_WRITE_CELL_FAULTS))
def test_one_bad_bit_in_a_write_registers_gates_fails_the_program(
    fault, bit, wide_register, fixtures_dir, iverilog_command, vvp_command
):
    """A bit that commits when it shouldn't, or doesn't capture, behaves as a healthy one in
    every scan that writes the register: its two flops hold the same value. Only the edge that
    closes the register's SIB, fed the other value, tells them apart."""
    program, verilog = wide_register
    names = re.findall(rf"  instrument_write (\S*_inst_{bit}) \(", verilog)
    assert len(names) == 1
    observed = _observed_tdo(
        fixtures_dir, iverilog_command, vvp_command, "wide_signal",
        _with_faulty_bit(verilog, names[0], fault), program,
    )
    result = check_integrity(program, observed)

    assert result.passed == (fault == "none"), result.failures
