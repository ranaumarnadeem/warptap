"""Plain JTAG data registers on real RTL (``insert_tdr_access`` into
``tests/fixtures/control_bus.v``, driven by ``tb_control_bus.v``), against the Python model
on every TCK: TAP state, instruction, strobes, TDO, and what every WRITE cell drives
(``ctrl_seen``). Each TDR is selected by its own instruction; there is no SIB.
"""

from __future__ import annotations

import pytest
from tdo_trace import model_tdo, tdo_bit

from warptap.icl_model import InstrumentDirection, SignalBinding
from warptap.pdl_verify import check_reads
from warptap.sib_plan import InstrumentSpec
from warptap.sim_io import run_verilog_testbench
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR, bits_to_int
from warptap.tap_ir_play import shift_op_ranges, to_cycles
from warptap.tdr_access import TdrSpec, insert_tdr_access

_TOP = "control_bus"
_RESET_LEAD_IN = [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 1, 1)]
_W = InstrumentDirection.WRITE


def _write(name: str, *bits: int) -> InstrumentSpec:
    return InstrumentSpec(
        name, len(bits), 0, _W, signal_bits=tuple(SignalBinding("ctrl_in", b) for b in bits)
    )


def _status(name: str, *bits: int, capture: int = 0, sync: bool = False) -> InstrumentSpec:
    return InstrumentSpec(
        name, len(bits), capture,
        signal_bits=tuple(SignalBinding("status_out", b) for b in bits), capture_sync=sync,
    )


def _registers(sync: bool = False) -> list[TdrSpec]:
    """Register a: a 2-bit WRITE on ctrl_in[1:0] and a 2-bit READ of status_out[1:0], which is
    ctrl_in[1:0] one clock later. Register b: a 3-bit WRITE on ctrl_in[6:4] and a stub READ."""
    return [
        TdrSpec("rega", (_write("wa", 0, 1), _status("ra", 0, 1, sync=sync))),
        TdrSpec("regb", (_write("wb", 4, 5, 6), InstrumentSpec("rb", 2, 0b10))),
    ]


def _insert(fixtures_dir, yosys_command, registers=None, **options):
    return insert_tdr_access(
        [fixtures_dir / f"{_TOP}.v"], _TOP, registers or _registers(),
        yosys_command=yosys_command, **options,
    )


def _simulate(verilog, rows, fixtures_dir, iverilog_command, vvp_command, tmp_path):
    path = tmp_path / f"{_TOP}_tdr.v"
    path.write_text(verilog, encoding="utf-8")
    stdout = run_verilog_testbench(
        [path, fixtures_dir / "tb_control_bus.v"],
        extra_inputs={"stimulus.txt": "\n".join(" ".join(map(str, r)) for r in rows) + "\n"},
        iverilog_command=iverilog_command, vvp_command=vvp_command,
    )
    out = []
    for line in stdout.splitlines():
        if line.startswith("TRACE,"):
            _, state, instr, cap, shift, upd, tdo, status, bus = line.split(",")
            out.append(((int(state), int(instr), int(cap), int(shift), int(upd)), tdo_bit(state, tdo), bus))
    assert len(out) == len(rows)
    return out


def _driven(bus: str, spec: InstrumentSpec) -> int:
    return sum(int(bus[len(bus) - 1 - b.bit]) << k for k, b in enumerate(spec.signal_bits))


def _play(access, ops, fixtures_dir, iverilog_command, vvp_command, tmp_path, verilog):
    """``ops`` on the RTL and on ``access``'s model, compared on every row. Returns the RTL's
    TDO per shift op, and the WRITE values the RTL drove after the last row."""
    rows = _RESET_LEAD_IN + [(tms, tdi, 1, 1) for tms, tdi in to_cycles(ops)] + [(0, 0, 1, 1)]
    samples = _simulate(verilog, rows, fixtures_dir, iverilog_command, vvp_command, tmp_path)
    samples = samples[len(_RESET_LEAD_IN):]
    tap, registers = access.tap_model()
    writes = [s for r in access.specs for s in r.instruments if s.direction is _W]
    # A READ bound to a design signal captures what the model can't know: its register's TDO
    # is left to check_reads, every other row is compared.
    live = {
        r.name for r in access.specs
        if any(s.direction is not _W and s.signal_bits for s in r.instruments)
    }
    rows = rows[len(_RESET_LEAD_IN):]
    for i, ((tms, tdi, _trst, _rst), (strobes, tdo, bus)) in enumerate(zip(rows, samples)):
        on_rtl = {s.name: _driven(bus, s) for s in writes}
        in_model = {
            s.name: registers.committed(s.name) for s in writes
        }
        assert on_rtl == in_model, f"row {i}: RTL {on_rtl}, model {in_model}"
        state = tap.state
        expected = (
            state.value, tap.instruction_opcode(), int(state is TapState.CAPTURE_DR),
            int(state is TapState.SHIFT_DR), int(state is TapState.UPDATE_DR),
        )
        reading_live = state is TapState.SHIFT_DR and tap.instruction in live
        got = model_tdo(state, tap.tick(tms, tdi))
        assert strobes == expected, f"row {i} ({state.name})"
        if not reading_live:
            assert tdo == got, f"row {i} ({state.name}): TDO"
    tdo = [s[1] for s in samples]
    observed = [bits_to_int(tdo[a : a + n]) for a, n in shift_op_ranges(ops)]
    return observed, on_rtl


@pytest.mark.parametrize("has_idcode", [True, False])
def test_two_registers_on_two_instructions_written_and_read_back(
    has_idcode, fixtures_dir, yosys_command, iverilog_command, vvp_command, tmp_path
):
    verilog, access = _insert(fixtures_dir, yosys_command, has_idcode=has_idcode)
    ops = access.select("rega") + access.write("rega", {"wa": 0b10})
    ops += access.select("regb") + access.write("regb", {"wb": 0b101})
    ops += [GotoState(TapState.RUN_TEST_IDLE)]
    # status_out is ctrl_in one clock later: by now it shows wa.
    ops += access.select("rega") + access.read("rega", {"wa": 0b10, "ra": 0b10})
    ops += access.select("regb") + access.read("regb", {"wb": 0b101, "rb": 0b10})
    observed, driven = _play(
        access, ops, fixtures_dir, iverilog_command, vvp_command, tmp_path, verilog
    )
    assert [r.passed for r in check_reads(ops, observed)] == [True, True]
    assert driven == {"wa": 0b10, "wb": 0b101}


def test_a_write_to_one_register_leaves_the_other_unchanged(
    fixtures_dir, yosys_command, iverilog_command, vvp_command, tmp_path
):
    verilog, access = _insert(fixtures_dir, yosys_command)
    ops = access.select("regb") + access.write("regb", {"wb": 0b011})
    for value in (0b01, 0b10, 0b11, 0b00):
        ops += access.select("rega") + access.write("rega", {"wa": value})
    ops += access.select("regb") + access.read("regb", {"wb": 0b011})
    observed, driven = _play(
        access, ops, fixtures_dir, iverilog_command, vvp_command, tmp_path, verilog
    )
    assert [r.passed for r in check_reads(ops, observed)] == [True]
    assert driven["wb"] == 0b011


def test_controls_a_wrong_expectation_fails_and_a_write_under_the_other_instruction_does_nothing(
    fixtures_dir, yosys_command, iverilog_command, vvp_command, tmp_path
):
    """Two controls that must fail: a read expecting the wrong value, and register a's bits
    shifted under register b's instruction, which must not reach register a."""
    verilog, access = _insert(fixtures_dir, yosys_command)
    wrong = access.select("rega") + access.write("rega", {"wa": 0b01})
    wrong += access.read("rega", {"wa": 0b10})
    observed, _ = _play(access, wrong, fixtures_dir, iverilog_command, vvp_command, tmp_path, verilog)
    assert [r.passed for r in check_reads(wrong, observed)] == [False]

    _verilog, fresh = _insert(fixtures_dir, yosys_command)
    a_bits = fresh.dr_value("rega", {"wa": 0b11})
    stray = fresh.select("regb") + [
        GotoState(TapState.SHIFT_DR), ShiftDR(4, tdi=a_bits), GotoState(TapState.RUN_TEST_IDLE)
    ]
    stray += fresh.select("rega") + fresh.read("rega", {"wa": 0b00})
    observed, driven = _play(fresh, stray, fixtures_dir, iverilog_command, vvp_command, tmp_path, verilog)
    assert driven["wa"] == 0
    assert [r.passed for r in check_reads(stray, observed)] == [True]


def test_without_idcode_a_scan_after_reset_shows_one_bypass_bit(
    fixtures_dir, yosys_command, iverilog_command, vvp_command, tmp_path
):
    """No IR scan: the reset instruction is BYPASS, a 1-bit register that captures 0."""
    verilog, access = _insert(fixtures_dir, yosys_command, has_idcode=False)
    ops = [GotoState(TapState.SHIFT_DR), ShiftDR(8, tdi=0b10110111), GotoState(TapState.RUN_TEST_IDLE)]
    (observed,), _ = _play(access, ops, fixtures_dir, iverilog_command, vvp_command, tmp_path, verilog)
    assert observed == (0b10110111 << 1) & 0xFF
    _verilog_id, with_id = _insert(fixtures_dir, yosys_command)
    (with_idcode,), _ = _play(with_id, ops, fixtures_dir, iverilog_command, vvp_command, tmp_path, _verilog_id)
    assert with_idcode == with_id.idcode_value & 0xFF


@pytest.mark.parametrize("instruction", ["EXTEST", "SAMPLE/PRELOAD"])
def test_extest_and_sample_preload_select_bypass(
    instruction, fixtures_dir, yosys_command, iverilog_command, vvp_command, tmp_path
):
    verilog, access = _insert(fixtures_dir, yosys_command)
    opcode = {"EXTEST": 0b0000, "SAMPLE/PRELOAD": 0b0010}[instruction]
    ops = [GotoState(TapState.SHIFT_IR), ShiftIR(4, tdi=opcode), GotoState(TapState.RUN_TEST_IDLE)]
    ops += [GotoState(TapState.SHIFT_DR), ShiftDR(8, tdi=0xFF), GotoState(TapState.RUN_TEST_IDLE)]
    (_ir, dr), driven = _play(access, ops, fixtures_dir, iverilog_command, vvp_command, tmp_path, verilog)
    assert dr == 0xFE
    assert driven == {"wa": 0, "wb": 0}


def test_capture_sync_and_chip_reset_build_their_cells(fixtures_dir, yosys_command):
    verilog, _access = _insert(
        fixtures_dir, yosys_command, _registers(sync=True), chip_reset="rst_n"
    )
    assert "bc1_shift_only_sync" in verilog and "instrument_write_clr" in verilog
    assert "tck_reset_sync" in verilog


def test_the_ijtag_insertion_without_idcode_resets_to_one_bypass_bit(
    fixtures_dir, yosys_command, iverilog_command, vvp_command, tmp_path
):
    """has_idcode=False on insert_test_access: the same 1-bit BYPASS after reset, and the
    network still behind IJTAG_ACCESS."""
    from warptap.pipeline import insert_test_access

    verilog, _graph, _root = insert_test_access(
        [fixtures_dir / f"{_TOP}.v"], _TOP, [_write("w", 0)], has_idcode=False,
        yosys_command=yosys_command,
    )
    ops = [GotoState(TapState.SHIFT_DR), ShiftDR(8, tdi=0b10110111), GotoState(TapState.RUN_TEST_IDLE)]
    rows = _RESET_LEAD_IN + [(tms, tdi, 1, 1) for tms, tdi in to_cycles(ops)]
    samples = _simulate(verilog, rows, fixtures_dir, iverilog_command, vvp_command, tmp_path)
    tdo = [s[1] for s in samples[len(_RESET_LEAD_IN):]]
    ((start, bits),) = shift_op_ranges(ops)
    assert bits_to_int(tdo[start : start + bits]) == (0b10110111 << 1) & 0xFF


def test_the_ops_make_a_stil_file(fixtures_dir, yosys_command):
    from warptap.tap_ir_stil import to_stil

    _verilog, access = _insert(fixtures_dir, yosys_command)
    ops = access.select("rega") + access.write("rega", {"wa": 0b10})
    ops += access.read("rega", {"wa": 0b10})
    stil = to_stil(ops, jtag_period="100ns")
    assert "Pattern" in stil and stil.count("V {") > 20
