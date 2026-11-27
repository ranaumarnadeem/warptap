"""Always-on scan registers through ``to_icl`` and back through ``import_icl``.

An always-on instrument is a bare :class:`~warptap.icl_model.InstrumentNode` in a chain
(``test_icl_emit_always_on.py`` covers the ICL ``to_icl`` writes for one). Each of that file's
shapes (at the top level first, between two SIBs, last, and a chain of nothing else; several in
series behind a SIB; beside a SIB in a SIB's segment; in a mux arm's nested chain beside a SIB)
is emitted with ``include_access_link=False`` and imported again. The graph comes back the same
(names, structure, widths, directions) except for what ICL doesn't carry, ``signal_bits`` and
``capture_value`` (see :mod:`warptap.icl_import`). Each shape also runs with every always-on
instrument's direction swapped, so each place is checked READ and WRITE.
"""

from __future__ import annotations

import pytest
from test_icl_emit_always_on import CASES

from warptap.icl_emit import to_icl
from warptap.icl_import import import_icl
from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    PhysicalGraph,
    ScanMuxNode,
    SibNode,
    SignalBinding,
    validate_physical_graph,
)
from warptap.sib_plan import HierarchySpec, InstrumentSpec, build_sib_plan


def _rebuild(chain, always_on, gated) -> tuple:
    """``chain`` with each always-on instrument replaced by ``always_on(it)`` and each SIB's or
    arm's own instrument by ``gated(it)``."""

    def own(instrument):
        return None if instrument is None else gated(instrument)

    slots = []
    for slot in chain:
        if isinstance(slot, InstrumentNode):
            slots.append(always_on(slot))
        elif isinstance(slot, ScanMuxNode):
            arms = tuple(
                arm._replace(
                    instrument=own(arm.instrument), nested=_rebuild(arm.nested, always_on, gated)
                )
                for arm in slot.arms
            )
            slots.append(slot._replace(arms=arms))
        else:
            slots.append(
                slot._replace(
                    instrument=own(slot.instrument), nested=_rebuild(slot.nested, always_on, gated)
                )
            )
    return tuple(slots)


def _imported(instrument: InstrumentNode) -> InstrumentNode:
    """``instrument`` as import gives it back: ICL records its host bindings and a READ
    instrument's capture stub only in comments."""
    return instrument._replace(signal_bits=(), capture_value=0)


def _as_imported(graph: PhysicalGraph) -> PhysicalGraph:
    return PhysicalGraph(chain=_rebuild(graph.chain, _imported, _imported))


def _swapped(instrument: InstrumentNode) -> InstrumentNode:
    """The other direction; a WRITE instrument bound to stand-in ports, which ``to_icl`` needs."""
    if instrument.direction is InstrumentDirection.WRITE:
        return instrument._replace(direction=InstrumentDirection.READ, signal_bits=())
    return instrument._replace(
        direction=InstrumentDirection.WRITE,
        signal_bits=tuple(SignalBinding(f"{instrument.name}_out", k) for k in range(instrument.width)),
    )


def _round_trip(graph, root, tmp_path, icl_parser_module):
    path = tmp_path / "warptap.icl"
    path.write_text(to_icl(graph, root, include_access_link=False), encoding="utf-8")
    return import_icl([path], root.name, icl_parser_module=icl_parser_module)


@pytest.mark.parametrize("swap", [False, True], ids=["as_written", "directions_swapped"])
@pytest.mark.parametrize("case", sorted(CASES))
def test_each_always_on_shape_imports_back_as_it_was_emitted(case, swap, tmp_path, icl_parser_module):
    graph, root = CASES[case]()
    if swap:
        swapped = PhysicalGraph(chain=_rebuild(graph.chain, _swapped, lambda instrument: instrument))
        validate_physical_graph(swapped)
        assert swapped != graph
        graph = swapped
    imported, imported_root = _round_trip(graph, root, tmp_path, icl_parser_module)
    assert imported == _as_imported(graph)
    assert imported_root == root


def test_always_on_specs_from_build_sib_plan_import_back_where_they_were_listed(tmp_path, icl_parser_module):
    """``InstrumentSpec(always_on=True)`` at the top level (first and last), beside a SIB in a
    hierarchy, and as a hierarchy's only child, which ``build_sib_plan`` makes the SIB's own
    instrument: import gives each back in the same place and form."""

    def write(name, port, width=1):
        return InstrumentSpec(
            name, width=width, capture_value=0, direction=InstrumentDirection.WRITE,
            signal_bits=tuple(SignalBinding(port, k) for k in range(width)), always_on=True,
        )

    specs = [
        InstrumentSpec("status", width=2, capture_value=0b10, always_on=True),
        HierarchySpec(
            "bank", children=(write("cfg", "cfg_en", 2), InstrumentSpec("deep", width=1, capture_value=1))
        ),
        HierarchySpec("wrap", children=(InstrumentSpec("only", width=3, capture_value=0, always_on=True),)),
        write("mode", "mode_sel"),
    ]
    graph, root = build_sib_plan(specs, top_name="chip")
    imported, imported_root = _round_trip(graph, root, tmp_path, icl_parser_module)
    assert imported == _as_imported(graph)
    assert imported_root == root
    status, bank, wrap, mode = imported.chain
    assert status == InstrumentNode("status", 2, 0)
    assert [type(slot) for slot in bank.nested] == [InstrumentNode, SibNode]
    assert wrap == SibNode("sib_wrap", instrument=InstrumentNode("only", 3, 0))
    assert mode.direction is InstrumentDirection.WRITE
