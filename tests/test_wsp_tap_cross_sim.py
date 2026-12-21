"""IEEE 1500 wrappers behind the TAP (:mod:`warptap.wsp_tap`): a chain of two wrappers'
WSPs (``tests/fixtures/wsp_chain.v``, its WRSTN pin active high, so inverted) reached through
a SIB of the IJTAG network, cross-simulated cycle by cycle against TapModel +
SibNetworkRegister: on every TCK cycle the RTL and the model agree on the TAP state, the
instruction, the DR strobes and TDO, and each wrapper's instruction in force (its WIR's
update stage, printed by ``tb_wsp_chain.v``) equals the model's committed WIR. The programs
are PDL, ``iWrite u_a.WIR <code>; iApply``, after the IJTAG_ACCESS preamble.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import NamedTuple

import pytest
from tdo_trace import model_tdo, tdo_bit

from warptap.icl_model import (
    ICLModelError,
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    Wsp1500Link,
    validate_physical_graph,
)
from warptap.netlist import Netlist
from warptap.pdl_interpreter import PDLInterpreter
from warptap.pdl_verify import check_reads
from warptap.sib_insert import insert_sib_network
from warptap.sib_model import SibNetworkRegister
from warptap.sim_io import run_verilog_testbench
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftIR, bits_to_int
from warptap.tap_ir_play import shift_op_ranges, to_cycles
from warptap.tap_model import OPCODE_IJTAG_ACCESS, TapModel
from warptap.wsp1500_model import Wrapper1500
from warptap.wsp_tap import WspTapError, check_parallel, wir_name, wsp_segment
from warptap.yosys_io import ingest, write_verilog_from_json

IR_WIDTH = 4
_TOP = "wsp_chain"
_RESET_LEAD_IN = [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 1, 1)]  # tms, tdi, trst_n, rst_n
_IDLE = (0, 0, 1, 1)
_WRAPPERS = (Wrapper1500("u_a", ()), Wrapper1500("u_b", ()))
_LINK = Wsp1500Link(wrstn="wrst", inverted=frozenset({"wrstn"}))


class _Design(NamedTuple):
    graph: PhysicalGraph
    root: ModuleInstance
    verilog: str


def _insert(fixtures_dir, yosys_command) -> _Design:
    sib, tree = wsp_segment("wsp", _WRAPPERS, _LINK)
    graph = PhysicalGraph(chain=(sib,))
    validate_physical_graph(graph)
    root = ModuleInstance(_TOP, children=tree)
    raw = ingest([fixtures_dir / f"{_TOP}.v"], _TOP, yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    insert_sib_network(netlist, _TOP, graph, yosys_command=yosys_command)
    verilog = write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)
    return _Design(graph, root, verilog)


@pytest.fixture(scope="module")
def design(fixtures_dir, yosys_command) -> _Design:
    return _insert(fixtures_dir, yosys_command)


def _select() -> list:
    return [
        GotoState(TapState.SHIFT_IR),
        ShiftIR(IR_WIDTH, tdi=OPCODE_IJTAG_ACCESS),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


def _simulate(design, rows, fixtures_dir, iverilog_command, vvp_command) -> list[tuple]:
    """Per row: (state, instruction, capture, shift, update, TDO), and the WIRs in force
    (None for one that is unknown)."""
    with tempfile.TemporaryDirectory(prefix="warptap-wsp-tap-cross-sim-") as tmpdir:
        path = Path(tmpdir) / f"{_TOP}_inserted.v"
        path.write_text(design.verilog, encoding="utf-8")
        stdout = run_verilog_testbench(
            [path, fixtures_dir / "tb_wsp_chain.v"],
            extra_inputs={
                "stimulus.txt": "\n".join(" ".join(map(str, r)) for r in rows) + "\n"
            },
            iverilog_command=iverilog_command,
            vvp_command=vvp_command,
        )
    samples = []
    for line in stdout.splitlines():
        if not line.startswith("TRACE,"):
            continue
        _, state, instruction, capture, shift, update, tdo, wir_a, wir_b = line.split(",")
        tap = (int(state), int(instruction), int(capture), int(shift), int(update))
        wirs = tuple(int(w, 2) if set(w) <= {"0", "1"} else None for w in (wir_a, wir_b))
        samples.append(((*tap, tdo_bit(state, tdo)), wirs))
    assert len(samples) == len(rows)
    return samples


def _wir_cells(reg: SibNetworkRegister) -> list:
    """The model's WIR cells, u_a's then u_b's (arm 1's always-on registers)."""
    mux = reg._slots[0].children[0]
    arm = next(a for a in mux.arms if 1 in a.values)
    return arm.children


def _cross_simulate(design, ops, fixtures_dir, iverilog_command, vvp_command) -> list[int]:
    """Play ``ops`` after the reset lead-in on the RTL and on the model, row by row; returns
    the RTL's TDO per shift op."""
    rows = [(tms, tdi, 1, 1) for tms, tdi in to_cycles(ops)] + [_IDLE]
    samples = _simulate(
        design, _RESET_LEAD_IN + rows, fixtures_dir, iverilog_command, vvp_command
    )[len(_RESET_LEAD_IN):]
    tap = TapModel(has_idcode=True, ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    reg = SibNetworkRegister(design.graph)
    tap.register_data_register(tap.network_instruction, reg)
    tap.reset()
    reg.reset()
    tap.tick(0, 0)
    wirs = _wir_cells(reg)
    for i, ((tms, tdi, _, _), (rtl_tap, rtl_wirs)) in enumerate(zip(rows, samples)):
        state = tap.state
        expected = (
            state.value,
            tap.instruction_opcode(),
            int(state is TapState.CAPTURE_DR),
            int(state is TapState.SHIFT_DR),
            int(state is TapState.UPDATE_DR),
            model_tdo(state, tap.tick(tms, tdi)),
        )
        assert rtl_tap == expected, f"row {i} ({state.name}): RTL {rtl_tap}, model {expected}"
        # A WIR takes its update on WRCK's falling edge inside Update-DR, half a TCK before
        # the model's update (on the rising edge that leaves it): in an Update-DR row the RTL
        # already shows what the model holds after the row. In any other row the model's tick
        # commits nothing, so the row's sample is the model after its tick, every row.
        in_model = tuple(bits_to_int(list(cells.inst_po)) for cells in wirs)
        assert rtl_wirs == in_model, f"row {i} ({state.name}): RTL {rtl_wirs}, model {in_model}"
    tdo = [sample[0][5] for sample in samples]
    _cross_simulate.last_wirs = samples[-1][1]
    return [bits_to_int(tdo[s : s + n]) for s, n in shift_op_ranges(ops)]


def _program(design, steps) -> tuple[list, PDLInterpreter]:
    """``steps``: per iApply, a dict of wrapper name -> instruction code to write, or of
    instrument name -> (None, expected) to read."""
    pdl = PDLInterpreter(design.graph, design.root)
    ops = list(_select())
    for step in steps:
        for target, value in step.items():
            pdl.iTarget(target)
            if isinstance(value, tuple):
                pdl.iRead(value[1])
            else:
                pdl.iWrite(value)
        ops += pdl.iApply()
    return ops, pdl


def test_each_wrapper_takes_its_instruction(
    design, fixtures_dir, iverilog_command, vvp_command
) -> None:
    ops, _ = _program(design, [{"u_a.WIR": 0b010}, {"u_b.WIR": 0b011}])
    _cross_simulate(design, ops, fixtures_dir, iverilog_command, vvp_command)
    assert _cross_simulate.last_wirs == (0b010, 0b011)  # WP_INTEST in u_a, WP_EXTEST in u_b


def test_both_in_one_apply_then_back_to_bypass(
    design, fixtures_dir, iverilog_command, vvp_command
) -> None:
    ops, _ = _program(
        design,
        [
            {"u_a.WIR": 0b011, "u_b.WIR": 0b010},
            {"u_a.WIR": 0b010},
            {"u_a.WIR": 0b000, "u_b.WIR": 0b000},
        ],
    )
    _cross_simulate(design, ops, fixtures_dir, iverilog_command, vvp_command)
    assert _cross_simulate.last_wirs == (0, 0)


def test_wir_and_wby_read_back(design, fixtures_dir, iverilog_command, vvp_command) -> None:
    ops, pdl = _program(
        design,
        [
            {"u_a.WIR": 0b010, "u_b.WIR": 0b011},
            {"u_a.WIR": (None, 0b010), "u_b.WIR": (None, 0b011)},
            {"u_a.WBY": (None, 0), "u_b.WBY": (None, 0)},
        ],
    )
    observed = _cross_simulate(design, ops, fixtures_dir, iverilog_command, vvp_command)
    results = check_reads(ops, observed)
    assert len(results) == 2 and all(r.passed for r in results), results


def test_a_serial_instruction_is_refused() -> None:
    assert check_parallel(_WRAPPERS[0], "WP_INTEST") == 0b010
    assert check_parallel(_WRAPPERS[0], 0b111) == 0b111  # no instruction: WS_BYPASS
    with pytest.raises(WspTapError, match="WS_EXTEST is serial"):
        check_parallel(_WRAPPERS[0], "WS_EXTEST")


def test_a_linked_mux_holds_external_registers_only() -> None:
    wir = InstrumentNode(wir_name(_WRAPPERS[0]), 3, 0, InstrumentDirection.WRITE)
    wby = InstrumentNode("u_a_WBY", 1, 0, InstrumentDirection.READ, external=True)
    mux = ScanMuxNode(
        "m", 1, (ScanArm((0,), instrument=wby), ScanArm((1,), instrument=wir)), link=_LINK
    )
    with pytest.raises(ICLModelError, match="external instruments"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))
    stray = InstrumentNode("x", 1, 0, external=True)
    with pytest.raises(ICLModelError, match="is external"):
        validate_physical_graph(PhysicalGraph(chain=(stray,)))


def test_the_integrity_program_passes_and_names_each_register(
    design, fixtures_dir, iverilog_command, vvp_command
) -> None:
    """warptap's integrity program for the network passes on the RTL, and it tests the
    wrappers' registers by name: each WIR is written and read back, its commit gate tried."""
    from warptap.tap_integrity import TapConfig, build_integrity_program, check_integrity

    program = build_integrity_program(
        design.graph, design.root, tap=TapConfig(ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    )
    names = {test.name for test in program.tests}
    for wrapper in ("u_a", "u_b"):
        assert f"write_readback_{wrapper}_WIR" in names, sorted(names)
    rows = [(c.tms, c.tdi, c.trst_n, c.trst_n) for c in program.cycles]
    samples = _simulate(design, rows, fixtures_dir, iverilog_command, vvp_command)
    result = check_integrity(program, [s[0][5] for s in samples])
    assert result.passed, result.failures
    assert result.compared > 100


def test_the_integrity_program_fails_on_a_wrong_link(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
) -> None:
    """The WRSTN pin left uninverted holds both wrappers in reset: their WIRs never take a
    write, and the program says so."""
    from warptap.tap_integrity import TapConfig, build_integrity_program, check_integrity

    sib, tree = wsp_segment("wsp", _WRAPPERS, Wsp1500Link(wrstn="wrst"))
    graph = PhysicalGraph(chain=(sib,))
    raw = ingest([fixtures_dir / f"{_TOP}.v"], _TOP, yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    insert_sib_network(netlist, _TOP, graph, yosys_command=yosys_command)
    wrong = _Design(
        graph,
        ModuleInstance(_TOP, children=tree),
        write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command),
    )
    program = build_integrity_program(
        graph, wrong.root, tap=TapConfig(ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    )
    rows = [(c.tms, c.tdi, c.trst_n, c.trst_n) for c in program.cycles]
    samples = _simulate(wrong, rows, fixtures_dir, iverilog_command, vvp_command)
    result = check_integrity(program, [s[0][5] for s in samples])
    assert not result.passed
    assert any("WIR" in failure.test for failure in result.failures), result.failures


def test_pdl_refuses_a_serial_instruction(design) -> None:
    """A WIR behind the TAP never takes a serial instruction: the WBYs must stay on WSO."""
    from warptap.pdl_interpreter import PDLError

    pdl = PDLInterpreter(design.graph, design.root)
    pdl.iTarget("u_a.WIR")
    with pytest.raises(PDLError, match="must never take 0b1"):
        pdl.iWrite(0b001)  # WS_EXTEST
    with pytest.raises(PDLError, match="must never take 0b100"):
        pdl.iWrite(0b100)  # WS_INTEST
    pdl.iWrite(0b011)  # WP_EXTEST is fine


def test_a_serial_instruction_would_break_the_segment(
    design, fixtures_dir, iverilog_command, vvp_command
) -> None:
    """Why PDL refuses one: with the guard taken off, WS_EXTEST in u_a puts its boundary
    register on WSO, and the RTL no longer matches the model's segment (here its unreset
    boundary register reaches TDO as x)."""
    sib = design.graph.chain[0]
    mux = sib.nested[0]
    arms = tuple(
        arm._replace(nested=tuple(i._replace(forbidden=frozenset()) for i in arm.nested))
        for arm in mux.arms
    )
    graph = PhysicalGraph(chain=(sib._replace(nested=(mux._replace(arms=arms),)),))
    unguarded = design._replace(graph=graph)
    ops, _ = _program(unguarded, [{"u_a.WIR": 0b001}, {"u_a.WBY": (None, 0)}, {"u_b.WIR": 0b010}])
    with pytest.raises(AssertionError, match=r"row \d+ .*: RTL|tdo reads 'x'"):
        _cross_simulate(unguarded, ops, fixtures_dir, iverilog_command, vvp_command)
