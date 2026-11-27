"""IJTAG_ACCESS (``insert_sib_network``'s ``ijtag_access_opcode``) on real inserted RTL, as
``insert_sib_network`` inserts it by default.

The network moves only under IJTAG_ACCESS. EXTEST, SAMPLE and PRELOAD select the 1-bit BYPASS
register (there is no boundary register), so a board-level EXTEST and its DR scans leave the
network, and the signal a WRITE instrument drives, untouched. Same design and checks as
``test_sib_insert_extest_select_cross_sim.py`` (the EXTEST mode, ``ijtag_access_opcode=None``):
real_signal.v with a WRITE instrument driving ``ctrl_in`` (``status_out`` shows any commit one
clock later), against TapModel(ijtag_access_opcode) with the network registered under
IJTAG_ACCESS; each run ends with an IJTAG_ACCESS readout scan, so the network's state is compared
too. A random walk then compares every TCK cycle.

The always-on cases run the same checks on a network with always-on WRITE registers, which have
no SIB of their own: one at the top level, which commits on every Update-DR of a network scan,
one in a SIB's segment and one in a mux arm's nested chain. Its design is control_bus.v, and
``test_sib_insert_always_on_cross_sim._cross_simulate`` compares the RTL with the model on every
cycle, each WRITE register's driven value included.
"""

from __future__ import annotations

import random
import re
import tempfile
from pathlib import Path

import pytest
from bsdl_reader import parse_bsdl
from tdo_trace import model_tdo, tdo_bit
from test_sib_insert_always_on_cross_sim import _cross_simulate, _insert, _read, _write
from test_sib_insert_extest_select_cross_sim import (
    _ALL_ONES,
    _SPECS,
    _TMS_RESET,
    _dr_scan,
    _run_on_rtl,
    _select,
)
from test_tap_integrity_cross_sim import _observed_tdo

from warptap.bsdl_emit import to_bsdl
from warptap.icl_emit import to_icl
from warptap.icl_model import ScanArm, ScanMuxNode, SibNode
from warptap.netlist import Netlist
from warptap.pipeline import insert_test_access
from warptap.sib_insert import SibInsertError, insert_sib_network
from warptap.sib_model import SibNetworkRegister
from warptap.sib_plan import build_sib_plan
from warptap.sim_io import run_verilog_testbench
from warptap.tap_fsm import TapState, next_state
from warptap.tap_integrity import build_integrity_program, check_integrity, select_instruction
from warptap.tap_ir import GotoState, ShiftDR, bits_from_int
from warptap.tap_ir_play import play, to_cycles
from warptap.tap_ir_svf import to_svf
from warptap.tap_model import (
    OPCODE_EXTEST,
    OPCODE_IDCODE,
    OPCODE_IJTAG_ACCESS,
    OPCODE_SAMPLE_PRELOAD,
    TapModel,
    bypass_opcode,
)
from warptap.yosys_io import ingest, write_verilog_from_json

IR_WIDTH = 4
_BYPASS = bypass_opcode(IR_WIDTH)
_READOUT = _select(OPCODE_IJTAG_ACCESS) + _dr_scan(0)
_RESET_LEAD_IN = [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 1, 1)]  # tb_real_signal.v rows


def _netlist(fixtures_dir, yosys_command, **options) -> tuple[Netlist, object]:
    raw = ingest([fixtures_dir / "real_signal.v"], "real_signal", yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    graph, _root = build_sib_plan(_SPECS)
    insert_sib_network(netlist, "real_signal", graph, yosys_command=yosys_command, **options)
    return netlist, graph


@pytest.fixture(scope="module")
def inserted(fixtures_dir, yosys_command):
    """Inserted with the defaults: IJTAG_ACCESS at OPCODE_IJTAG_ACCESS."""
    netlist, graph = _netlist(fixtures_dir, yosys_command)
    return graph, write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)


def _model(graph) -> TapModel:
    model = TapModel(has_idcode=True, ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    reg = SibNetworkRegister(graph)
    model.register_data_register(model.network_instruction, reg)
    model.reset()
    reg.reset()
    model.tick(0, 0)  # TEST_LOGIC_RESET -> RUN_TEST_IDLE, as the lead-in's last row
    return model


def _run_on_python(graph, segments) -> list[int]:
    """One observed TDO int per ShiftIR/ShiftDR op, as _run_on_rtl returns them."""
    model = _model(graph)
    observed: list[int] = []
    for kind, body in segments:
        if kind == "ops":
            observed += play(model, body)
        else:
            for tms, tdi in body:
                model.tick(tms, tdi)
    return observed


def _rtl(fixtures_dir, iverilog_command, vvp_command, verilog, segments):
    return _run_on_rtl(fixtures_dir, iverilog_command, vvp_command, verilog, segments)


@pytest.mark.parametrize(
    "loaded",
    [_select(OPCODE_EXTEST), _select(OPCODE_SAMPLE_PRELOAD), [], _select(_BYPASS)],
    ids=["extest", "sample_preload", "idcode_after_reset", "bypass"],
)
def test_dr_scans_under_board_instructions_leave_the_network_untouched(
    loaded, inserted, fixtures_dir, iverilog_command, vvp_command
):
    """Two all-ones DR scans would open both SIBs and commit 1 into ctrl_write under the
    network's instruction; under EXTEST, SAMPLE/PRELOAD, IDCODE or BYPASS they do nothing."""
    graph, verilog = inserted
    segments = [("ops", loaded + _dr_scan(_ALL_ONES) + _dr_scan(_ALL_ONES) + _READOUT)]

    python_observed = _run_on_python(graph, segments)
    rtl_observed, instr, status = _rtl(fixtures_dir, iverilog_command, vvp_command, verilog, segments)

    assert rtl_observed == python_observed
    assert python_observed[-1] == 0  # both SIBs still closed, both captured 0
    assert set(status) == {0}  # ctrl_write never committed
    if loaded:
        assert instr[len(to_cycles(loaded))] == _BYPASS  # Update-IR loaded BYPASS


@pytest.mark.parametrize("opcode", [OPCODE_EXTEST, OPCODE_SAMPLE_PRELOAD])
def test_extest_and_sample_preload_shift_through_one_bypass_bit(
    opcode, inserted, fixtures_dir, iverilog_command, vvp_command
):
    graph, verilog = inserted
    pattern = 0b1011_0010
    segments = [("ops", _select(opcode) + _dr_scan(pattern))]

    python_observed = _run_on_python(graph, segments)
    rtl_observed, instr, _status = _rtl(
        fixtures_dir, iverilog_command, vvp_command, verilog, segments
    )

    assert rtl_observed == python_observed
    assert rtl_observed[-1] == (pattern << 1) & 0xFF  # captured 0, then one bit of delay
    assert instr[len(to_cycles(_select(opcode)))] == _BYPASS  # Update-IR loaded BYPASS


def test_the_same_scans_under_ijtag_access_open_and_commit(
    inserted, fixtures_dir, iverilog_command, vvp_command
):
    """Positive control: the gate is on IJTAG_ACCESS, not stuck off."""
    graph, verilog = inserted
    ijtag = _select(OPCODE_IJTAG_ACCESS)
    segments = [("ops", ijtag + _dr_scan(_ALL_ONES) + _dr_scan(_ALL_ONES) + _READOUT)]

    python_observed = _run_on_python(graph, segments)
    rtl_observed, instr, status = _rtl(
        fixtures_dir, iverilog_command, vvp_command, verilog, segments
    )

    assert rtl_observed == python_observed
    assert instr[len(to_cycles(ijtag))] == OPCODE_IJTAG_ACCESS
    assert python_observed[-1] != 0  # the readout sees the opened network
    assert status[-1] == 1  # ctrl_write committed 1 into ctrl_in


def test_test_logic_reset_deselects_ijtag_access(
    inserted, fixtures_dir, iverilog_command, vvp_command
):
    graph, verilog = inserted
    segments = [
        ("ops", _select(OPCODE_IJTAG_ACCESS) + _dr_scan(_ALL_ONES)),  # opens both SIBs
        ("raw", _TMS_RESET),
        ("ops", _dr_scan(_ALL_ONES) + _READOUT),
    ]

    python_observed = _run_on_python(graph, segments)
    rtl_observed, instr, status = _rtl(
        fixtures_dir, iverilog_command, vvp_command, verilog, segments
    )

    assert rtl_observed == python_observed
    tms_reset_start = len(to_cycles(segments[0][1]))
    assert instr[tms_reset_start] == OPCODE_IJTAG_ACCESS
    assert instr[tms_reset_start + len(_TMS_RESET)] == OPCODE_IDCODE
    assert python_observed[-1] != 0  # the SIBs opened before TLR are still open
    assert set(status) == {0}


def _walk(seed: int, cycles: int) -> list[tuple[int, int]]:
    """A random TMS/TDI walk from Run-Test/Idle. Each visit to Shift-IR shifts a whole opcode
    and leaves on its last bit, so Update-IR loads a chosen one: IJTAG_ACCESS half the time,
    else EXTEST, SAMPLE/PRELOAD, IDCODE, BYPASS or any opcode at all. TMS=1 is one cycle in
    ten in Shift-DR (DR scans long enough to move the network) and in Select-IR-Scan, one in
    five in Test-Logic-Reset (whose reload of IDCODE would otherwise undo most loads), and one
    in two elsewhere."""
    tms_odds = {
        TapState.SHIFT_DR: 0.1,
        TapState.SELECT_IR_SCAN: 0.1,
        TapState.TEST_LOGIC_RESET: 0.2,
    }
    rng = random.Random(seed)
    state, rows, forced = TapState.RUN_TEST_IDLE, [], []
    while len(rows) < cycles:
        if state is TapState.SHIFT_IR and not forced:
            board = [OPCODE_EXTEST, OPCODE_SAMPLE_PRELOAD, OPCODE_IDCODE, _BYPASS]
            opcode = rng.choice([OPCODE_IJTAG_ACCESS] * 5 + board + [rng.randrange(16)])
            forced = [(int(k == IR_WIDTH - 1), (opcode >> k) & 1) for k in range(IR_WIDTH)]
        if forced:
            tms, tdi = forced.pop(0)
        else:
            tms, tdi = int(rng.random() < tms_odds.get(state, 0.5)), rng.randint(0, 1)
        rows.append((tms, tdi))
        state = next_state(state, tms)
    return rows


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_random_walk_matches_the_model_every_cycle(
    seed, inserted, fixtures_dir, iverilog_command, vvp_command
):
    """State, instruction, strobes and TDO on every TCK cycle, IJTAG_ACCESS scans (moving the
    network) mixed with scans under every other instruction."""
    graph, verilog = inserted
    walk = _walk(seed, 600)
    model = _model(graph)
    expected = []
    for tms, tdi in walk:
        state = model.state
        row = (
            state.value,
            model.instruction_opcode(),
            int(state is TapState.CAPTURE_DR),
            int(state is TapState.SHIFT_DR),
            int(state is TapState.UPDATE_DR),
        )
        expected.append((*row, model_tdo(state, model.tick(tms, tdi))))

    rows = _RESET_LEAD_IN + [(tms, tdi, 1, 1) for tms, tdi in walk]
    with tempfile.TemporaryDirectory(prefix="warptap-ijtag-access-walk-") as tmpdir:
        path = Path(tmpdir) / "real_signal_inserted.v"
        path.write_text(verilog, encoding="utf-8")
        stdout = run_verilog_testbench(
            [path, fixtures_dir / "tb_real_signal.v"],
            extra_inputs={"stimulus.txt": "\n".join(" ".join(map(str, r)) for r in rows) + "\n"},
            iverilog_command=iverilog_command,
            vvp_command=vvp_command,
        )
    trace = [line.split(",")[1:7] for line in stdout.splitlines() if line.startswith("TRACE,")]
    observed = [
        (*(int(v) for v in t[:5]), tdo_bit(t[0], t[5])) for t in trace[len(_RESET_LEAD_IN):]
    ]

    assert observed == expected
    loaded = [row[1] for row in expected]
    assert OPCODE_IJTAG_ACCESS in loaded and _BYPASS in loaded  # both kinds really ran
    under_ijtag = [row for row in expected if row[1] == OPCODE_IJTAG_ACCESS]
    assert sum(row[3] for row in under_ijtag) > 50  # the network shifted ...
    assert sum(row[4] for row in under_ijtag) >= 3  # ... and updated


def test_only_the_decode_and_tap_core_change(fixtures_dir, yosys_command):
    """The decode compares with IJTAG_ACCESS's opcode, under its own name, by default; with
    ijtag_access_opcode=None it is the EXTEST decode it always was."""
    explicit, _ = _netlist(fixtures_dir, yosys_command, ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    default, _ = _netlist(fixtures_dir, yosys_command)
    assert default.to_json() == explicit.to_json()
    cells = explicit.to_json()["modules"]["real_signal"]["cells"]
    assert "warptap_ijtag_extest_decode" not in cells
    assert cells["warptap_ijtag_access_decode"]["connections"]["B"] == ["0", "0", "1", "1"]

    netlist, _ = _netlist(fixtures_dir, yosys_command, ijtag_access_opcode=None)
    cells = netlist.to_json()["modules"]["real_signal"]["cells"]
    assert "warptap_ijtag_access_decode" not in cells
    assert cells["warptap_ijtag_extest_decode"]["connections"]["B"] == ["0", "0", "0", "0"]


@pytest.mark.parametrize("opcode", [OPCODE_EXTEST, OPCODE_IDCODE, _BYPASS, 0b10000])
def test_an_opcode_no_tap_can_give_ijtag_access_is_refused(opcode, fixtures_dir, yosys_command):
    with pytest.raises(SibInsertError, match="IJTAG_ACCESS opcode"):
        _netlist(fixtures_dir, yosys_command, ijtag_access_opcode=opcode)


def test_insert_test_access_refuses_it_before_ingesting(fixtures_dir):
    with pytest.raises(SibInsertError, match="SAMPLE/PRELOAD"):
        insert_test_access(
            [fixtures_dir / "real_signal.v"], "real_signal", _SPECS,
            ijtag_access_opcode=OPCODE_SAMPLE_PRELOAD,
            yosys_command="no-such-yosys",
        )


@pytest.mark.parametrize(
    ("options", "decode"),
    [
        ({}, "4'hc"),  # the default
        ({"ijtag_access_opcode": OPCODE_IJTAG_ACCESS}, "4'hc"),
        ({"ijtag_access_opcode": 0b0110}, "4'h6"),
        ({"ijtag_access_opcode": None}, "4'h0"),  # EXTEST
    ],
    ids=["default", "explicit", "other_opcode", "extest"],
)
def test_insert_test_access_passes_the_opcode_through(options, decode, fixtures_dir, yosys_command):
    verilog, _graph, _root = insert_test_access(
        [fixtures_dir / "real_signal.v"], "real_signal", _SPECS,
        yosys_command=yosys_command, **options,
    )
    assert f"assign warptap_ijtag_select = warptap_current_instruction == {decode};" in verilog


def test_with_every_default_the_tap_bsdl_icl_and_patterns_agree(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """insert_test_access, to_icl, to_bsdl and build_integrity_program, each with its defaults:
    the AccessLink names IJTAG_ACCESS, the BSDL declares it at 1100, the RTL decodes that opcode
    into the network's select, an SVF load of it is SIR 1100, and the default integrity
    program, which selects the network with it, passes on the RTL."""
    verilog, graph, root = insert_test_access(
        [fixtures_dir / "real_signal.v"], "real_signal", _SPECS, yosys_command=yosys_command
    )
    (instruction,) = re.findall(r"^\s+(\w+) \{ ScanInterface \{", to_icl(graph, root), re.MULTILINE)
    bsdl = parse_bsdl(to_bsdl(root.name, tck_max_freq_hz=10e6))
    opcode = int(bsdl.opcodes[instruction][0], 2)
    assert (instruction, opcode) == ("IJTAG_ACCESS", OPCODE_IJTAG_ACCESS)
    assert f"warptap_current_instruction == 4'h{opcode:x};" in verilog
    assert "SIR 4 TDI (C);" in to_svf(select_instruction(opcode))

    program = build_integrity_program(graph, root)
    assert program.tap.network_opcode() == opcode
    observed = _observed_tdo(
        fixtures_dir, iverilog_command, vvp_command, "real_signal", verilog, program
    )
    result = check_integrity(program, observed)
    assert result.passed, result.failures
    assert result.compared > 200


# --- always-on WRITE registers -------------------------------------------------------------------

_AON_SCAN_BITS = 16  # longer than the fully open always-on network, 14 bits
_AON_ALL_ONES = (1 << _AON_SCAN_BITS) - 1


def _aon_dr_scan(tdi: int) -> list:
    return [
        GotoState(TapState.SHIFT_DR),
        ShiftDR(_AON_SCAN_BITS, tdi=tdi),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


_AON_READOUT = _select(OPCODE_IJTAG_ACCESS) + _aon_dr_scan(0)


def _aon_chain() -> tuple:
    """Always-on WRITE registers at the top level (aon_top), in sib_h's segment (aon_seg) and in
    the nested chain of mux_a's arm 3 (aon_arm), each driving bits of control_bus.v's ctrl_in,
    beside always-on READ stubs. 3 is the value an all-ones scan shifts into mux_a's select
    register."""
    return (
        _write("aon_top", 0, 1),
        SibNode("sib_h", None, nested=(_write("aon_seg", 2, 3), _read("seg_r", 2, 0b10))),
        ScanMuxNode("mux_a", 2, arms=(
            ScanArm((1,), instrument=_read("m1", 1, 1)),
            ScanArm((3,), nested=(_write("aon_arm", 4, 5), _read("arm_r", 1, 1))),
        )),
        _read("aon_tail", 2, 0b01),
    )


@pytest.fixture(scope="module")
def aon_inserted(fixtures_dir, yosys_command):
    """control_bus.v with the always-on network inserted with the defaults."""
    return _insert(fixtures_dir, yosys_command, _aon_chain())


@pytest.mark.parametrize(
    "loaded",
    [_select(OPCODE_EXTEST), _select(OPCODE_SAMPLE_PRELOAD), [], _select(_BYPASS)],
    ids=["extest", "sample_preload", "idcode_after_reset", "bypass"],
)
def test_dr_scans_under_board_instructions_leave_always_on_writes_alone(
    loaded, aon_inserted, fixtures_dir, iverilog_command, vvp_command
):
    """Under IJTAG_ACCESS two all-ones DR scans commit 1s into every always-on WRITE register
    (the next test). Under EXTEST, SAMPLE/PRELOAD, IDCODE or BYPASS they commit nothing: every
    WRITE register drives 0 on every cycle, and the readout finds the network as the reset left
    it, aon_tail's 0b01, last bit first, then 0s (aon_top 0, mux_a bypassed, sib_h closed)."""
    ops = loaded + _aon_dr_scan(_AON_ALL_ONES) + _aon_dr_scan(_AON_ALL_ONES) + _AON_READOUT

    run = _cross_simulate(
        aon_inserted, [("ops", ops)], fixtures_dir, iverilog_command, vvp_command
    )

    assert {tuple(row.values()) for row in run.committed} == {(0, 0, 0)}
    assert run.observed[-1] == 0b10
    if loaded:
        assert run.samples[len(to_cycles(loaded))].tap[1] == _BYPASS  # Update-IR loaded BYPASS


def test_the_same_scans_under_ijtag_access_commit_always_on_writes(
    aon_inserted, fixtures_dir, iverilog_command, vvp_command
):
    """Positive control. The first all-ones scan, through the closed network, commits 1s into
    aon_top, opens sib_h and puts mux_a on arm 3. The second, through all of it, commits 1s into
    aon_top again, and into aon_seg and aon_arm, whose segments stay live across it. The
    readout's 0s commit into aon_top alone: they close sib_h and bypass mux_a, edges the other
    two don't commit on."""
    ijtag = _select(OPCODE_IJTAG_ACCESS)
    first = ijtag + _aon_dr_scan(_AON_ALL_ONES)
    second = first + _aon_dr_scan(_AON_ALL_ONES)

    run = _cross_simulate(
        aon_inserted, [("ops", second + _AON_READOUT)], fixtures_dir, iverilog_command, vvp_command
    )

    assert run.samples[len(to_cycles(ijtag))].tap[1] == OPCODE_IJTAG_ACCESS
    assert run.committed[len(to_cycles(first))] == {"aon_top": 0b11, "aon_seg": 0, "aon_arm": 0}
    assert run.committed[len(to_cycles(second))] == {
        "aon_top": 0b11, "aon_seg": 0b11, "aon_arm": 0b11,
    }
    assert run.committed[-1] == {"aon_top": 0, "aon_seg": 0b11, "aon_arm": 0b11}
    # The readout, TDO end first: aon_tail (0b01), mux_a's select register (3), arm 3's chain
    # (arm_r, aon_arm), sib_h's bit (open), sib_h's segment (seg_r 0b10, aon_seg), aon_top,
    # then two of the readout's own 0s.
    assert bits_from_int(run.observed[-1], _AON_SCAN_BITS) == (
        [0, 1] + [1, 1] + [1] + [1, 1] + [1] + [1, 0] + [1, 1] + [1, 1] + [0, 0]
    )


def test_test_logic_reset_deselects_ijtag_access_for_always_on_writes(
    aon_inserted, fixtures_dir, iverilog_command, vvp_command
):
    """Five TMS=1 cycles reload IDCODE (no TRST pulse), so the all-ones scan after them, which
    under IJTAG_ACCESS would commit into all three always-on WRITE registers, commits nothing:
    aon_top keeps the 0b11 the scan before the reset committed, and aon_seg and aon_arm stay 0.
    Test-Logic-Reset doesn't reset the network either: the readout finds sib_h open and mux_a
    on arm 3."""
    before = _select(OPCODE_IJTAG_ACCESS) + _aon_dr_scan(_AON_ALL_ONES)
    tms_reset = [(tms, tdi, 1, 1) for tms, tdi in _TMS_RESET]
    after = _aon_dr_scan(_AON_ALL_ONES) + _AON_READOUT

    run = _cross_simulate(
        aon_inserted, [("ops", before), ("raw", tms_reset), ("ops", after)],
        fixtures_dir, iverilog_command, vvp_command,
    )

    reset_start = len(to_cycles(before))
    assert run.samples[reset_start].tap[1] == OPCODE_IJTAG_ACCESS  # loaded going in
    assert run.samples[reset_start + len(tms_reset)].tap[1] == OPCODE_IDCODE
    assert {tuple(row.values()) for row in run.committed[reset_start:-1]} == {(0b11, 0, 0)}
    # The readout, TDO end first: aon_tail, mux_a's select register (3), arm_r and aon_arm (0),
    # sib_h's bit (open), seg_r and aon_seg (0), aon_top (0b11), two of the readout's 0s. Its
    # own Update-DR commits its 0s into aon_top.
    assert bits_from_int(run.observed[-1], _AON_SCAN_BITS) == (
        [0, 1] + [1, 1] + [1] + [0, 0] + [1] + [1, 0] + [0, 0] + [1, 1] + [0, 0]
    )
    assert run.committed[-1] == {"aon_top": 0, "aon_seg": 0, "aon_arm": 0}


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_random_walk_with_always_on_registers_matches_the_model_every_cycle(
    seed, aon_inserted, fixtures_dir, iverilog_command, vvp_command
):
    """The random walk above, on the always-on network: on every TCK cycle the state,
    instruction, strobes and TDO match the model, and so does every always-on WRITE register's
    driven value, while IJTAG_ACCESS scans commit into them and scans under every other
    instruction don't."""
    walk = [(tms, tdi, 1, 1) for tms, tdi in _walk(seed, 600)]

    run = _cross_simulate(
        aon_inserted, [("raw", walk)], fixtures_dir, iverilog_command, vvp_command
    )

    loaded = {sample.tap[1] for sample in run.samples}
    assert OPCODE_IJTAG_ACCESS in loaded and _BYPASS in loaded  # both kinds really ran
    under_ijtag = [sample.tap for sample in run.samples if sample.tap[1] == OPCODE_IJTAG_ACCESS]
    assert sum(tap[3] for tap in under_ijtag) > 50  # the network shifted ...
    assert sum(tap[4] for tap in under_ijtag) >= 3  # ... and updated
    assert len({row["aon_top"] for row in run.committed}) > 1  # ... committing into aon_top
