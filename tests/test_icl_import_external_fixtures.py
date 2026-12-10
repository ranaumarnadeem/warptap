"""Secondary validation for ICL import (implementation_plan.md §7 Stage 12): run
``import_icl()`` against the vendored ``icl_parser``'s own real fixture corpus
(``third_party/icl_parser/tests/test_icls/*.icl``) -- files this project didn't author, using
genuinely different ICL shapes than anything ``icl_emit.py`` produces.

The importer recognizes SIBs and ScanMuxes by their structure, not by warptap's module names,
but no fixture in this corpus holds a SIB or ScanMux network it can import. The ones that hold
only scan registers import as chains of always-on registers, each checked against the graph it
gives and re-imported through ``to_icl``. The others are rejected, for the specific construct
that rules each out: a ScanMux selected by part of another register or by an IR decode, or ICL
the parser itself rejects. Each rejection pins its reason (see
``icl_import.REJECTION_REASONS``), so a regression shows as a different reason, not as a loose
pass/fail. The ITC'16 benchmark networks are checked the same way in
``test_icl_import_itc16.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from icl_reimport import reimport

from warptap.icl_import import (
    FOREIGN_SELECT,
    INVALID_ICL,
    NON_REGISTER_SELECT,
    IclImportError,
    import_icl,
)
from warptap.icl_model import InstrumentDirection, InstrumentNode, ModuleInstance, PhysicalGraph


def _fixture(icl_parser_dir: Path, *parts: str) -> Path:
    return icl_parser_dir / "tests" / "test_icls" / Path(*parts)


def _read(name: str, width: int) -> InstrumentNode:
    return InstrumentNode(name=name, width=width, capture_value=0, direction=InstrumentDirection.READ)


@pytest.mark.parametrize(
    "top, name, width",
    [("SReg", "SR", 7), ("WrappedInstr", "reg8", 8), ("WrappedScan", "reg", 1)],
)
def test_a_bare_instrument_is_one_always_on_register(
    icl_parser_dir, icl_parser_module, tmp_path, top, name, width
):
    """SReg is a leaf register module; WrappedInstr and WrappedScan wrap one (IEEE 1687-2014
    Appendix E's Instrument+SReg pair). With no SIB or ScanMux around it, the register is the
    network's one slot, always on, named by the instance around it (SReg's register sits in the
    top module, so by its own name). Each is READ: the top module is never taken for a wrapper,
    and the SReg instance around the register holds no DataRegister (WrappedInstr's is in the
    Instrument instance beside it)."""
    path = _fixture(icl_parser_dir, "Instruments.icl")
    graph, root = import_icl([path], top, icl_parser_module=icl_parser_module)
    assert graph == PhysicalGraph(chain=(_read(name, width),))
    assert root == ModuleInstance(name=top, children=(ModuleInstance(name=name),))
    assert reimport(graph, root, tmp_path, icl_parser_module) == (graph, root)


def test_sreg_to_dreg_has_a_real_bug_in_the_fixture_itself(icl_parser_dir, icl_parser_module):
    """SRegToDReg's DataRegister clause references the lowercase parameter ``$size`` while the
    module only declares ``Parameter Size`` (capital S), and icl_parser's parameter lookup is
    case-sensitive. The parser's own error is passed on as invalid ICL."""
    path = _fixture(icl_parser_dir, "Instruments.icl")
    with pytest.raises(IclImportError, match=f"^{INVALID_ICL}: Reference to parameter size not found"):
        import_icl([path], "SRegToDReg", icl_parser_module=icl_parser_module)


def test_scan_mux_001_fails_the_parsers_own_check(icl_parser_dir, icl_parser_module):
    """Bare ScanMux edge cases with ports the parser's own top-module check doesn't account
    for: its assert fails before warptap sees the network, and the error says where."""
    path = _fixture(icl_parser_dir, "scan_mux_001.icl")
    with pytest.raises(IclImportError, match=f"^{INVALID_ICL}: the vendored parser's own consistency check \\(an assert at icl_items.py:"):
        import_icl([path], "scan_mux_001", icl_parser_module=icl_parser_module)


def test_scan_mux_002_selects_by_part_of_another_register(icl_parser_dir, icl_parser_module):
    """scan_mux_002 instantiates SReg from Instruments.icl (a cross-file reference, so both
    files go in together); its mux_3 is selected by part of that register, not by a select
    register of its own."""
    paths = [
        _fixture(icl_parser_dir, "scan_mux_002.icl"),
        _fixture(icl_parser_dir, "Instruments.icl"),
    ]
    with pytest.raises(
        IclImportError, match=f"^{FOREIGN_SELECT}: 'mux_3' is selected by part of scan register 'reg8.SR'"
    ):
        import_icl(paths, "scan_mux_002", icl_parser_module=icl_parser_module)


def test_icl_syntax_6_reset_value_fixture_is_two_always_on_registers(icl_parser_dir, icl_parser_module, tmp_path):
    """Two scan registers in series in the top module, ``SR_0[7:0]`` then ``SR_1[0:7]``, with
    ``x`` bits in their reset values: two always-on slots, each read from its scan-in end."""
    path = _fixture(icl_parser_dir, "benchmarks_conv", "ICL", "test_icl_syntax_6.icl")
    graph, root = import_icl([path], "test_icl_syntax_6", icl_parser_module=icl_parser_module)
    assert graph == PhysicalGraph(chain=(_read("SR_0", 8), _read("SR_1", 8)))
    assert [c.name for c in root.children] == ["SR_0", "SR_1"]
    assert reimport(graph, root, tmp_path, icl_parser_module) == (graph, root)


def test_icl_syntax_7_ir_decoded_dr_mux_tap_selects_through_the_ir(icl_parser_dir, icl_parser_module):
    """A classic IR-decoded DR-mux JTAG TAP (``ScanMux DRmux SelectedBy IR{...}``): its IR mux
    is selected by the TAP's IR-select, which warptap's model, a network behind a TAP rather
    than the TAP itself, has no place for."""
    path = _fixture(icl_parser_dir, "benchmarks_conv", "ICL", "test_icl_syntax_7.icl")
    with pytest.raises(
        IclImportError, match=f"^{NON_REGISTER_SELECT}: 'IRMux' is selected by IclToIrSelectPort"
    ):
        import_icl([path], "test_icl_syntax_7", icl_parser_module=icl_parser_module)
