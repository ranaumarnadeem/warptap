"""Structural and golden-text tests for ``warptap.bsdl_emit.to_bsdl``.

Pure Python, no external tool. The structural tests read the *emitted text* back through
``tests/bsdl_reader.py`` and compare it with ``warptap.tap_model``'s constants (written out here
independently of ``bsdl_emit``), so a formatting slip or a wrong bit order in the emitter fails
here. The golden files only pin the exact format; they do not by themselves prove the values are
right -- the structural tests and ``test_bsdl_emit_cross_sim.py`` (real TAP RTL under Icarus) do.
``chip_tap_ijtag_access.bsd`` is the default output (IJTAG_ACCESS at ``1100``), ``chip_tap.bsd``
the output for a TAP whose network EXTEST selects (``ijtag_access_opcode=None``).

**Independent BSDL tools.** ebyst (MIT, Python 3.13) parses both kinds of file with a grammar
the whole file must match, and drives a boundary-scan design's RTL from its own reading of the
full BSDL: ``test_bsdl_ebyst.py``. The others tried fall short, stated plainly rather than worked
around (the same discipline as the PDL-emit tests):

- *UrJTAG* (``sudo apt install urjtag``, Ubuntu noble ``0.10+r2007-1.2build4``): both ``jtag``'s
  ``bsdl test``/``bsdl dump`` and ``bsdl2jtag`` are unusable here: every input fails with "BSDL
  file ... contains errors in VHDL stage" and then SIGSEGV -- a hand-written valid ``entity``
  and a deliberately invalid one (missing ``;``) behave identically, so the tool cannot tell
  good from bad. ``strace`` shows it opening the file and then reading stdin, and ``gdb`` puts
  the crash in ``bsdl2jtag``'s own ``main`` on the error path. Building upstream UrJTAG (last
  commit 2022) needs ``autopoint``, ``libtool`` and ``gettext``, which need root here; read from
  its source, its ``bsdl test`` checks syntax only. nixpkgs' build of 2021.03 does work:
  ``test_bsdl_network_register.py`` uses it when ``WARPTAP_URJTAG_CMD`` names it.
- *bsdl-parser* 0.1.1 (PyPI, cyrozap's grammar), installed in a throwaway Python 3.12 venv and run:
  its ``bsdl2json`` fails to import -- ``grako`` 3.99.9 does ``from collections import Mapping``,
  removed in Python 3.10. Its grammar also makes the boundary register mandatory.
- *cb_bsdl_parser* 0.12.0 (PyPI, ANTLR runtime 4.13): on a TAP-only file
  ``CBBsdl(path, run_checks=False)`` raises ``IndexError`` in ``build_bsr_content`` (it has no
  boundary register to index), as it does for plain garbage. On a full file it raises
  ``NotImplementedError`` for any ``bidir`` cell, rejects every boundary cell of a
  ``bit_vector`` port (it builds no ports for a ``downto`` range, and keys ``to`` ports' bits
  ``d.0`` but cells ``d(0)``), and never looks at syntax errors: a missing ``;`` merges two
  statements silently. It checks pin, port and cell-count consistency only.
- ``antlr/grammars-v4`` has no BSDL grammar.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from bsdl_reader import parse_bsdl, strict_problems

from warptap.bsdl_emit import (
    IJTAG_ACCESS_BSDL_INSTRUCTION,
    NETWORK_ACCESS_BSDL_INSTRUCTION,
    BsdlEmitError,
    to_bsdl,
)
from warptap.tap_model import (
    CAPTURE_IR_PATTERN,
    DEFAULT_IR_WIDTH,
    IDCODE_VALUE,
    OPCODE_EXTEST,
    OPCODE_IDCODE,
    OPCODE_IJTAG_ACCESS,
    OPCODE_SAMPLE_PRELOAD,
    bypass_opcode,
)
from warptap.tap_ports import TCK, TDI, TDO, TMS, TRST_N

_GOLDEN_DIR = Path(__file__).resolve().parent / "fixtures" / "golden_bsdl"
_GOLDEN = _GOLDEN_DIR / "chip_tap.bsd"
_GOLDEN_IJTAG_ACCESS = _GOLDEN_DIR / "chip_tap_ijtag_access.bsd"


def _bits(value: int, width: int) -> str:
    return format(value, f"0{width}b")


def _emit(name: str = "chip", freq: float = 10e6, **options):
    return to_bsdl(name, tck_max_freq_hz=freq, **options)


def _emit_extest(**options):
    """The BSDL of a TAP whose network instruction is EXTEST (``ijtag_access_opcode=None``)."""
    return _emit(ijtag_access_opcode=None, **options)


def _emit_ijtag_access(**options):
    return _emit(ijtag_access_opcode=OPCODE_IJTAG_ACCESS, **options)


def test_default_output_is_the_ijtag_access_golden():
    """By default the BSDL describes the TAP insert_sib_network inserts by default."""
    assert _emit() == _emit_ijtag_access() == _GOLDEN_IJTAG_ACCESS.read_bytes().decode("utf-8")


def test_extest_output_is_byte_identical_to_golden():
    assert _emit_extest() == _GOLDEN.read_bytes().decode("utf-8")


def test_ijtag_access_output_is_byte_identical_to_its_golden():
    assert _emit_ijtag_access() == _GOLDEN_IJTAG_ACCESS.read_bytes().decode("utf-8")


def test_entity_name_appears_in_entity_and_end_lines():
    bsdl = parse_bsdl(_emit("mem_subsystem_mbist"))
    assert bsdl.entity == "mem_subsystem_mbist"
    assert bsdl.end_name == "mem_subsystem_mbist"


def test_ports_are_the_five_tap_pins_with_tdo_the_only_output():
    bsdl = parse_bsdl(_emit())
    assert bsdl.ports == {TCK: "in", TMS: "in", TDI: "in", TRST_N: "in", TDO: "out"}


def test_tap_scan_attributes_bind_the_right_pins():
    bsdl = parse_bsdl(_emit())
    assert bsdl.tap_scan == {
        "TAP_SCAN_IN": TDI,
        "TAP_SCAN_OUT": TDO,
        "TAP_SCAN_MODE": TMS,
        "TAP_SCAN_RESET": TRST_N,
        "TAP_SCAN_CLOCK": TCK,
    }


@pytest.mark.parametrize(
    ("freq", "expected_text"), [(1e6, "1.000000e+06"), (10e6, "1.000000e+07"), (25e5, "2.500000e+06")]
)
def test_tck_frequency_is_a_vhdl_real_with_an_exponent(freq, expected_text):
    text = _emit(freq=freq)
    assert f"({expected_text}, BOTH)" in text
    assert parse_bsdl(text).tap_scan_clock == (pytest.approx(freq), "BOTH")


def test_instruction_length_matches_the_tap():
    assert parse_bsdl(_emit()).instruction_length == DEFAULT_IR_WIDTH == 4


def test_instruction_opcodes_match_the_tap_msb_left():
    opcodes = parse_bsdl(_emit_extest()).opcodes
    assert opcodes == {
        "EXTEST": [_bits(OPCODE_EXTEST, 4)],
        "SAMPLE": [_bits(OPCODE_SAMPLE_PRELOAD, 4)],
        "PRELOAD": [_bits(OPCODE_SAMPLE_PRELOAD, 4)],
        "IDCODE": [_bits(OPCODE_IDCODE, 4)],
        "BYPASS": [_bits(bypass_opcode(4), 4)],
    }
    assert opcodes["EXTEST"] == ["0000"]
    assert opcodes["BYPASS"] == ["1111"]  # IEEE 1149.1 mandates all ones


@pytest.mark.parametrize("emit", [_emit_extest, _emit_ijtag_access], ids=["extest", "ijtag_access"])
def test_no_two_distinct_instructions_share_an_opcode_except_sample_preload(emit):
    """BSDL 2001 lets SAMPLE and PRELOAD share one opcode (they are one physical instruction);
    nothing else may collide."""
    opcodes = parse_bsdl(emit()).opcodes
    by_code: dict[str, list[str]] = {}
    for name, codes in opcodes.items():
        by_code.setdefault(codes[0], []).append(name)
    assert sorted(map(sorted, (v for v in by_code.values() if len(v) > 1))) == [["PRELOAD", "SAMPLE"]]


def test_instruction_capture_ends_in_01_and_matches_the_tap():
    capture = parse_bsdl(_emit()).instruction_capture
    assert capture == _bits(CAPTURE_IR_PATTERN, 4)
    assert len(capture) == DEFAULT_IR_WIDTH
    assert capture.endswith("01")  # IEEE 1149.1: the two LSBs are 01


def test_idcode_register_is_32_bits_with_lsb_one_and_equals_the_tap_value():
    idcode = parse_bsdl(_emit()).idcode_register
    assert len(idcode) == 32
    assert idcode[-1] == "1"
    assert int(idcode, 2) == IDCODE_VALUE


def test_register_access_declares_idcode_but_not_a_network_or_boundary_register():
    access = parse_bsdl(_emit_extest()).register_access
    assert access == {"DEVICE_ID": ["IDCODE"]}


def test_no_boundary_register_attributes_are_declared():
    names = parse_bsdl(_emit()).attribute_names
    assert not [n for n in names if n.startswith("BOUNDARY")]


def test_extest_network_access_instruction_is_declared_and_is_opcode_0000():
    bsdl = parse_bsdl(_emit_extest())
    assert NETWORK_ACCESS_BSDL_INSTRUCTION == "EXTEST"
    assert bsdl.opcodes[NETWORK_ACCESS_BSDL_INSTRUCTION] == [_bits(OPCODE_EXTEST, 4)]


def test_extest_design_warning_states_the_scope_and_the_network_routing():
    warning = parse_bsdl(_emit_extest()).design_warning
    assert "NOT a chip-level BSDL" in warning
    assert "BOUNDARY_REGISTER" in warning
    assert f"{NETWORK_ACCESS_BSDL_INSTRUCTION} ({_bits(OPCODE_EXTEST, 4)})" in warning
    assert f"SAMPLE/PRELOAD ({_bits(OPCODE_SAMPLE_PRELOAD, 4)})" in warning
    assert "IJTAG network" in warning
    assert "placeholder" in warning


def test_design_warning_string_pieces_concatenate_without_stray_quotes():
    text = _emit()
    assert text.count('"') % 2 == 0
    assert "\r" not in text


def test_output_is_deterministic():
    assert _emit() == _emit()


@pytest.mark.parametrize(
    "name",
    ["", "1chip", "chip_", "_chip", "my__chip", "my-chip", "chip$1", "has space", "entity", "PORT", "In"],
)
def test_invalid_entity_name_raises_a_named_error(name):
    with pytest.raises(BsdlEmitError, match="entity name"):
        _emit(name)


@pytest.mark.parametrize("name", ["chip", "Chip2", "mem_subsystem_mbist", "a", "A1_b2_c3"])
def test_valid_entity_names_are_accepted(name):
    assert parse_bsdl(_emit(name)).entity == name


@pytest.mark.parametrize("freq", [0, -1.0, float("nan"), float("inf"), True, "10e6", None])
def test_invalid_tck_frequency_raises_a_named_error(freq):
    with pytest.raises(BsdlEmitError, match="tck_max_freq_hz"):
        _emit(freq=freq)


# --- read strictly ------------------------------------------------------------------------------

_BOUNDARY = ("BOUNDARY_LENGTH", "BOUNDARY_REGISTER")


@pytest.mark.parametrize("emit", [_emit_extest, _emit_ijtag_access], ids=["extest", "ijtag_access"])
def test_held_to_the_standard_only_the_boundary_register_is_missing(emit):
    """Every mandatory attribute and instruction is there; what a strict reader refuses is the
    boundary register this TAP-only file leaves out on purpose, and nothing else."""
    text = emit()
    assert strict_problems(text) == [f"missing attribute {name}" for name in _BOUNDARY]
    assert strict_problems(text, waive=_BOUNDARY) == []


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ('  attribute INSTRUCTION_CAPTURE of chip : entity is "0001";\n', "",
         "missing attribute INSTRUCTION_CAPTURE"),
        ("  attribute TAP_SCAN_RESET of trst_n : signal is true;\n", "",
         "port trst_n is not a TAP pin"),
        ('"PRELOAD (0010),"', '"PRIVATE (0010),"', "missing mandatory instruction PRELOAD"),
        ('"BYPASS  (1111)"', '"BYPASS  (1110)"', "the all-ones opcode belongs to []"),
        ('entity is "0001";', 'entity is "0010";', "INSTRUCTION_CAPTURE '0010'"),
        ('"trst_n : trst_n," &\n', "", "PIN_MAP_STRING does not map port trst_n"),
        ("  use STD_1149_1_2001.all;\n", "", "no use clause"),
        ('"DEVICE_ID (IDCODE)"', '"DEVICE_ID (USERCODE)"',
         "REGISTER_ACCESS gives undeclared instruction USERCODE"),
    ],
)
def test_the_strict_reader_catches_each_omission(old, new, problem):
    """Not vacuous: each edit of the emitted text is reported."""
    text = _emit_extest()
    assert old in text
    problems = strict_problems(text.replace(old, new), waive=_BOUNDARY)
    assert any(p.startswith(problem) for p in problems), problems


# --- IJTAG_ACCESS --------------------------------------------------------------------------------


def test_ijtag_access_is_declared_at_its_opcode_beside_the_standard_instructions():
    opcodes = parse_bsdl(_emit_ijtag_access()).opcodes
    assert IJTAG_ACCESS_BSDL_INSTRUCTION == "IJTAG_ACCESS"
    assert opcodes == {**parse_bsdl(_emit_extest()).opcodes, "IJTAG_ACCESS": ["1100"]}


def test_ijtag_access_gives_extest_sample_and_preload_the_bypass_register():
    access = parse_bsdl(_emit_ijtag_access()).register_access
    assert access == {"DEVICE_ID": ["IDCODE"], "BYPASS": ["EXTEST", "SAMPLE", "PRELOAD"]}


def test_ijtag_access_design_warning_names_the_network_instruction_and_bypass():
    warning = parse_bsdl(_emit_ijtag_access()).design_warning
    assert "NOT a chip-level BSDL" in warning
    assert "IJTAG_ACCESS (1100) selects the IEEE 1687 IJTAG network" in warning
    assert "EXTEST (0000) and SAMPLE/PRELOAD (0010) select the 1-bit BYPASS register" in warning
    assert "Load EXTEST" not in warning


@pytest.mark.parametrize("opcode", [0b0000, 0b0001, 0b0010, 0b1111, 0b10000, -1, True, "12"])
def test_an_opcode_no_tap_can_give_ijtag_access_is_refused(opcode):
    with pytest.raises(BsdlEmitError, match="IJTAG_ACCESS opcode"):
        _emit(ijtag_access_opcode=opcode)


# --- tdo_drive -----------------------------------------------------------------------------------

_TDO_DRIVEN_LOW = (
    "Not fully IEEE 1149.1 conformant: TDO is driven low, not tri-stated, outside the shift states."
)


def test_the_default_tristate_tap_gets_no_warning_about_tdo():
    warning = parse_bsdl(_emit()).design_warning
    assert "conformant" not in warning
    assert "tri-stat" not in warning
    assert "tdo_oe" not in warning


def test_low_says_the_tap_is_not_fully_conformant():
    assert _TDO_DRIVEN_LOW in parse_bsdl(_emit(tdo_drive="low")).design_warning


def test_enable_port_says_the_pad_does_the_tri_state_from_tdo_oe():
    warning = parse_bsdl(_emit(tdo_drive="enable_port")).design_warning
    assert "TDO is not tri-stated inside this design" in warning
    assert (
        "the pad that drives the TDO pin must do the tri-state, enabled by the design's tdo_oe "
        "output, which is high only in Shift-IR and Shift-DR." in warning
    )
    assert "conformant" not in warning


@pytest.mark.parametrize("tdo_drive", ["low", "enable_port"])
@pytest.mark.parametrize("emit", [_emit_extest, _emit_ijtag_access], ids=["extest", "ijtag_access"])
def test_tdo_drive_changes_nothing_but_the_design_warning(emit, tdo_drive):
    default, other = emit().splitlines(), emit(tdo_drive=tdo_drive).splitlines()
    header = next(i for i, line in enumerate(default) if "attribute DESIGN_WARNING" in line) + 1
    assert other[:header] == default[:header]
    assert other[-2:] == default[-2:] == ["", "end chip;"]
    assert other != default


@pytest.mark.parametrize("value", ["tri-state", "Tristate", None, 1])
def test_an_unknown_tdo_drive_is_refused(value):
    with pytest.raises(ValueError, match="'tristate', 'low', 'enable_port'"):
        _emit(tdo_drive=value)
