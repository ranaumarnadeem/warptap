"""Plain JTAG data registers (``warptap.tdr_access``), without RTL: opcodes, the bit order, the
ops ``TdrAccess`` returns, and the BSDL. ``test_tdr_access_cross_sim.py`` plays them on RTL."""

from __future__ import annotations

import pytest
from bsdl_reader import parse_bsdl, strict_problems

from warptap.bsdl_emit import BsdlEmitError, to_bsdl
from warptap.icl_model import InstrumentDirection, SignalBinding
from warptap.sib_plan import InstrumentSpec
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR, bits_to_int
from warptap.tdr_access import TdrAccess, TdrAccessError, TdrSpec, plan_tdr_access

_W = InstrumentDirection.WRITE


def _write(name: str, port: str, width: int = 2) -> InstrumentSpec:
    return InstrumentSpec(
        name, width, 0, _W, signal_bits=tuple(SignalBinding(port, k) for k in range(width))
    )


def _read(name: str, width: int = 2, capture: int = 0) -> InstrumentSpec:
    return InstrumentSpec(name, width, capture)


def _two() -> TdrAccess:
    return plan_tdr_access([
        TdrSpec("mbist1", (_write("go1", "a"), _read("done1", 2, 0b10))),
        TdrSpec("mbist2", (_write("go2", "b", 3), _read("done2", 1, 1))),
    ])


# --- opcodes -------------------------------------------------------------------------------------


def test_opcodes_count_up_from_the_first_free_one():
    access = _two()
    assert [r.opcode for r in access.registers] == [0b0011, 0b0100]


def test_a_given_opcode_is_kept_and_the_next_free_one_skips_it():
    access = plan_tdr_access([
        TdrSpec("x", (_read("x1"),)),
        TdrSpec("y", (_read("y1"),), opcode=0b0011),
    ])
    assert [r.opcode for r in access.registers] == [0b0100, 0b0011]


@pytest.mark.parametrize(
    ("opcode", "clash"),
    [(0b0000, "EXTEST"), (0b0010, "SAMPLE/PRELOAD"), (0b0001, "IDCODE"), (0b1111, "BYPASS"),
     (0b10000, "4-bit"), (-1, "4-bit"), (True, "4-bit")],
)
def test_an_opcode_a_standard_instruction_holds_is_refused(opcode, clash):
    with pytest.raises(TdrAccessError, match=clash):
        plan_tdr_access([TdrSpec("x", (_read("x1"),), opcode=opcode)])


def test_idcodes_opcode_stays_refused_without_idcode():
    """It is the Capture-IR pattern, which every IR scan shifts out first."""
    with pytest.raises(TdrAccessError, match="IDCODE"):
        plan_tdr_access([TdrSpec("x", (_read("x1"),), opcode=0b0001)], has_idcode=False)


def test_two_registers_on_one_opcode_are_refused():
    with pytest.raises(TdrAccessError, match="0101"):
        plan_tdr_access([
            TdrSpec("x", (_read("x1"),), opcode=0b0101),
            TdrSpec("y", (_read("y1"),), opcode=0b0101),
        ])


def test_more_registers_than_opcodes_is_refused_naming_the_limit():
    specs = [TdrSpec(f"r{k}", (_read(f"i{k}"),)) for k in range(13)]
    with pytest.raises(TdrAccessError, match="12"):
        plan_tdr_access(specs)
    assert len(plan_tdr_access(specs[:12]).registers) == 12


@pytest.mark.parametrize(
    ("specs", "problem"),
    [
        ([TdrSpec("x", ())], "no instrument"),
        ([TdrSpec("x", (_read("a"),)), TdrSpec("x", (_read("b"),))], "register name 'x'"),
        ([TdrSpec("x", (_read("a"),)), TdrSpec("y", (_read("a"),))], "instrument name 'a'"),
        ([TdrSpec("bypass", (_read("a"),))], "BYPASS"),
        ([TdrSpec("2x", (_read("a"),))], "identifier"),
        ([TdrSpec("x", (_read("a")._replace(always_on=True),))], "always_on"),
        ([TdrSpec("x", (_write("a", "p")._replace(signal_bits=()),))], "signal_bits"),
        ([], "at least one register"),
    ],
)
def test_bad_specs_are_refused(specs, problem):
    with pytest.raises(TdrAccessError, match=problem):
        plan_tdr_access(specs)


# --- the bit order -------------------------------------------------------------------------------


def test_layout_is_dr_bit_order_last_instruments_top_bit_first():
    """The cells run from TDI in the listed order, each instrument's bit 0 nearest TDI. DR bit
    i is the i-th bit shifted in and the i-th bit out on TDO, the cell i places from TDO."""
    access = _two()
    assert access.layout("mbist1") == [("done1", 1), ("done1", 0), ("go1", 1), ("go1", 0)]
    assert access.layout("mbist2") == [("done2", 0), ("go2", 2), ("go2", 1), ("go2", 0)]


def test_dr_value_puts_each_instrument_where_the_layout_says():
    access = _two()
    # go2 = 0b110: DR bits 1, 2, 3 are go2's bits 2, 1, 0.
    assert access.dr_value("mbist2", {"go2": 0b110, "done2": 1}) == 0b0111


# --- ops -----------------------------------------------------------------------------------------


def test_select_loads_the_registers_opcode():
    assert _two().select("mbist2") == [
        GotoState(TapState.SHIFT_IR), ShiftIR(4, tdi=0b0100), GotoState(TapState.RUN_TEST_IDLE),
    ]


def test_write_keeps_the_other_write_bits_of_the_register():
    access = plan_tdr_access([
        TdrSpec("r", (_write("p", "a"), _write("q", "b", 1), _read("s"))),
    ])
    (first,) = [op for op in access.write("r", {"p": 0b10}) if isinstance(op, ShiftDR)]
    assert first.bits == 5 and first.tdo is None
    assert first.tdi == access.dr_value("r", {"p": 0b10})
    (second,) = [op for op in access.write("r", {"q": 1}) if isinstance(op, ShiftDR)]
    assert second.tdi == access.dr_value("r", {"p": 0b10, "q": 1})
    assert access.committed("r") == {"p": 0b10, "q": 1}


def test_read_expects_the_named_instruments_and_shifts_the_held_writes_back():
    access = _two()
    access.write("mbist1", {"go1": 0b01})
    (op,) = [op for op in access.read("mbist1", {"done1": 0b10, "go1": 0b01}) if isinstance(op, ShiftDR)]
    assert op.tdi == access.dr_value("mbist1", {"go1": 0b01})
    assert op.tdo == access.dr_value("mbist1", {"done1": 0b10, "go1": 0b01})
    assert op.mask == 0b1111
    (only,) = [op for op in access.read("mbist1", {"done1": 0b10}) if isinstance(op, ShiftDR)]
    assert only.mask == bits_to_int([1, 1, 0, 0])


def test_unknown_names_and_values_that_dont_fit_are_refused():
    access = _two()
    for call, problem in (
        (lambda: access.select("nope"), "no register 'nope'"),
        (lambda: access.write("mbist1", {"done1": 1}), "READ"),
        (lambda: access.write("mbist1", {"go2": 1}), "not in register 'mbist1'"),
        (lambda: access.write("mbist1", {"go1": 4}), "2 bits"),
        (lambda: access.read("mbist1", {"done1": -1}), "2 bits"),
    ):
        with pytest.raises(TdrAccessError, match=problem):
            call()


# --- BSDL ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("has_idcode", [True, False])
def test_the_bsdl_declares_each_register_with_its_instruction(has_idcode):
    access = plan_tdr_access(
        [TdrSpec(s.name, s.instruments, s.opcode) for s in _two().specs], has_idcode=has_idcode
    )
    text = to_bsdl("chip", tck_max_freq_hz=1e7, has_idcode=has_idcode, tdr=access)
    bsdl = parse_bsdl(text)
    assert bsdl.opcodes["MBIST1"] == ["0011"] and bsdl.opcodes["MBIST2"] == ["0100"]
    assert "IJTAG_ACCESS" not in bsdl.opcodes
    assert bsdl.register_lengths == {"MBIST1": 4, "MBIST2": 4}
    assert bsdl.register_access["MBIST1"] == ["MBIST1"]
    assert bsdl.register_access["BYPASS"] == ["EXTEST", "SAMPLE", "PRELOAD"]
    assert ("IDCODE" in bsdl.opcodes) == has_idcode
    assert ("IDCODE_REGISTER" in bsdl.attribute_names) == has_idcode
    waived = ("BOUNDARY_LENGTH", "BOUNDARY_REGISTER") + (() if has_idcode else ("IDCODE_REGISTER",))
    assert strict_problems(text, waive=waived) == []


def test_without_idcode_the_bsdl_says_bypass_is_the_reset_instruction():
    text = to_bsdl("chip", tck_max_freq_hz=1e7, has_idcode=False)
    bsdl = parse_bsdl(text)
    assert "IDCODE" not in bsdl.opcodes and "IDCODE_REGISTER" not in bsdl.attribute_names
    assert "no IDCODE register" in bsdl.design_warning


def test_tdr_and_the_network_options_dont_mix():
    access = _two()
    for options in ({"network": object()}, {"boundary": object()}, {"ijtag_access_opcode": None}):
        with pytest.raises(BsdlEmitError):
            to_bsdl("chip", tck_max_freq_hz=1e7, tdr=access, **options)
    with pytest.raises(BsdlEmitError, match="has_idcode"):
        to_bsdl("chip", tck_max_freq_hz=1e7, tdr=access, has_idcode=False)


# --- the BSDL read by tools warptap didn't write -------------------------------------------------


@pytest.mark.skipif("WARPTAP_URJTAG_CMD" not in __import__("os").environ, reason="WARPTAP_URJTAG_CMD not set")
@pytest.mark.parametrize("has_idcode", [True, False])
def test_urjtag_lists_each_register_and_its_instruction(has_idcode, tmp_path):
    """UrJTAG's ``bsdl test`` passes both stages with no error, and ``bsdl dump`` shows each
    instruction on its register, with its length (see test_bsdl_network_register.py)."""
    import os
    import subprocess

    access = plan_tdr_access(_two().specs, has_idcode=has_idcode)
    path = tmp_path / "chip.bsd"
    path.write_text(to_bsdl("chip", tck_max_freq_hz=1e7, has_idcode=has_idcode, tdr=access))

    def urjtag(command):
        run = subprocess.run(
            [os.environ["WARPTAP_URJTAG_CMD"], "-q"], input=f"bsdl {command} {path}\n",
            capture_output=True, text=True, timeout=60,
        )
        return run.stdout + run.stderr

    checked = urjtag("test")
    assert "passed VHDL stage correctly" in checked and "passed BSDL stage correctly" in checked
    assert "-E-" not in checked, checked
    dump = urjtag("dump")
    for name, opcode in (("MBIST1", "0011"), ("MBIST2", "0100")):
        assert f"register {name} 4" in dump, dump
        assert f"instruction {name} {opcode} {name}" in dump, dump
    assert ("instruction IDCODE 0001 DIR" in dump) == has_idcode, dump


@pytest.mark.parametrize("has_idcode", [True, False])
def test_ebyst_parses_the_file(has_idcode, tmp_path):
    """ebyst's grammar must match the whole file. Needs Python 3.13."""
    ebyst_bsdl = pytest.importorskip("ebyst.bsdl")
    access = plan_tdr_access(_two().specs, has_idcode=has_idcode)
    path = tmp_path / "chip.bsd"
    path.write_text(to_bsdl("chip", tck_max_freq_hz=1e7, has_idcode=has_idcode, tdr=access))
    with open(path, encoding="utf-8") as fh:
        ebyst_bsdl.BSDLFile.parse(fh)
