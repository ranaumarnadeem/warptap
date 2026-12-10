"""Static PDL retargeting for SIB networks (implementation_plan.md §7 Stage 4, §3.3). Answers
exactly one question: which SIBs/muxes must be OPEN (and, for a mux, which arm) to reach a
named instrument. Every other slot in the network stays CLOSED/bypassing during the resulting
phase-1 Capture-Shift-Update sequence. An always-on instrument (a bare
:class:`~warptap.icl_model.InstrumentNode` in a chain) needs only its ancestors open, and it
can sit anywhere in the tree.

This is a plain static-reachability question, not dynamic reachability -- IEEE 1687's
``existPr``/conditional-instrument-presence mechanism is a provably bounded-horizon SAT-class
problem (implementation_plan.md §1's confirmed finding) and is out of scope here; v1's
canonical single-control-bit SIBs and N-arm ScanMuxes never produce that shape, so a plain DFS
is correct and sufficient."""

from __future__ import annotations

from typing import NamedTuple, Union

from warptap.errors import WarptapError
from warptap.icl_model import ChainSlot, InstrumentNode, PhysicalGraph, ScanMuxNode


class SibRetargetError(WarptapError):
    """Raised when no path to the named instrument (or named slot) exists in this network."""


class PathStep(NamedTuple):
    """One ancestor on the way to a target: ``name`` (a SIB's ``sib_name`` or a mux's
    ``mux_name``) plus the ``value`` that ancestor must carry -- ``1`` for a SIB (its own
    binary po, matching the pre-ScanMux convention exactly), the specific arm's value for a
    mux. Generalizes the plain ``tuple[str, ...]`` this codebase used before ScanMuxNode
    existed -- a real breaking change to :func:`open_path_to`/:func:`path_to_sib_name`'s
    return shape, accepted as in-scope (this exact function's contract already evolved once
    before, during the nested-SIB work)."""

    name: str
    value: int


def _normalize_open(open_set: Union[frozenset, dict]) -> dict:
    """Same widening as ``sib_layout._normalize_open`` (duplicated, not imported -- exactly
    two occurrences, this codebase's own "rule of three" threshold for sharing): a plain
    ``frozenset[str]`` of names (implicit value ``1``, matching a SIB's own binary po) or a
    richer ``dict[str, int]`` naming a specific value per entry -- needed here so a caller can
    target a :class:`~warptap.icl_model.ScanMuxNode` with a specific arm directly, not just a
    plain SIB name."""
    if isinstance(open_set, dict):
        return open_set
    return {name: 1 for name in open_set}


def _search(
    node: ChainSlot, instrument_name: str, path: tuple[PathStep, ...]
) -> tuple[PathStep, ...] | None:
    if isinstance(node, InstrumentNode):  # always on: no step of its own
        return path if node.name == instrument_name else None
    if isinstance(node, ScanMuxNode):
        for arm in node.arms:
            value = arm.values[0]  # v1: exactly one value per arm (validated upstream)
            here = path + (PathStep(node.mux_name, value),)
            if arm.instrument is not None and arm.instrument.name == instrument_name:
                return here
            for child in arm.nested:
                found = _search(child, instrument_name, here)
                if found is not None:
                    return found
        return None
    here = path + (PathStep(node.sib_name, 1),)
    if node.instrument is not None and node.instrument.name == instrument_name:
        return here
    for child in node.nested:
        found = _search(child, instrument_name, here)
        if found is not None:
            return found
    return None


def open_path_to(
    graph: PhysicalGraph,
    instrument_name: str,
    *,
    network_configuration: frozenset[str] = frozenset(),
) -> tuple[PathStep, ...]:
    """The ancestor chain that must be OPEN (and, for any mux ancestor, the specific arm) to
    reach ``instrument_name``, root-to-leaf (index 0 nearest TDI, the same top-level order
    ``graph.chain`` itself uses). For an instrument a SIB or a mux arm gates directly, the
    last element names that slot. For a directly-gated top-level instrument on a plain SibNode
    (the only shape possible before nested/ScanMux networks), this is exactly
    ``(PathStep(that_sib_name, 1),)``. An always-on instrument has no select step of its own:
    its path is its ancestors only (the SIB or arm whose nested chain holds it is the last
    element), and a top-level one has an empty path.

    ``network_configuration`` (implementation_plan.md §3.3) names whatever SIBs are
    *currently* open, ahead of a future SAT-based ``existPr`` extension whose answer would
    genuinely depend on it (dynamic reachability, §1's confirmed finding). The static
    ancestor-chain answer never depends on it -- accepted and ignored here -- so this is a
    pure signature seam, not yet load-bearing for this function's own return value. (It *is*
    load-bearing elsewhere: ``pdl_interpreter.PDLInterpreter`` tracks the same "currently
    open" state itself to size phase 1 of each ``iApply``, per implementation_plan.md §7
    Stage 5 §3.)

    Raises :class:`SibRetargetError`, naming ``instrument_name``, if ``graph`` holds no
    instrument by that name."""
    del network_configuration  # v1: accepted for the future existPr seam, unused today
    for node in graph.chain:
        found = _search(node, instrument_name, ())
        if found is not None:
            return found
    raise SibRetargetError(f"no path to instrument {instrument_name!r} in this network")


def _search_by_sib_name(
    node: ChainSlot, sib_name: str, path: tuple[PathStep, ...], target_value: int
) -> tuple[PathStep, ...] | None:
    if isinstance(node, InstrumentNode):  # always on: no slot name, nothing below it
        return None
    if isinstance(node, ScanMuxNode):
        if node.mux_name == sib_name:
            return path + (PathStep(node.mux_name, target_value),)
        for arm in node.arms:
            value = arm.values[0]
            here = path + (PathStep(node.mux_name, value),)
            for child in arm.nested:
                found = _search_by_sib_name(child, sib_name, here, target_value)
                if found is not None:
                    return found
        return None
    here = path + (PathStep(node.sib_name, 1),)
    if node.sib_name == sib_name:
        return here
    for child in node.nested:
        found = _search_by_sib_name(child, sib_name, here, target_value)
        if found is not None:
            return found
    return None


def path_to_sib_name(
    graph: PhysicalGraph, sib_name: str, *, target_value: int = 1
) -> tuple[PathStep, ...]:
    """Like :func:`open_path_to`, but resolves a slot's own name directly (SIB, leaf or
    hierarchy, or a :class:`~warptap.icl_model.ScanMuxNode`) rather than an instrument it
    gates -- ``sib_overshift.py``'s connectivity checks target slots by name, which may name a
    hierarchy node directly (checking a whole nested subtree's reachability) rather than
    always naming a leaf instrument's own gating SIB.

    ``target_value`` is the value the *resolved target itself* should carry -- meaningless for
    a SIB (whose own step is always value ``1``, the only real "open" state) but the only way
    to say *which arm* when ``sib_name`` names a mux directly: a mux has no single canonical
    "open" value the way a SIB's po does, since the whole point is choosing among >= 2 arms,
    so this can't be inferred the way an *ancestor* mux's own value is (found by trying each
    arm in turn while searching for ``sib_name`` deeper inside it). Ignored when ``sib_name``
    resolves to a SIB.

    Raises :class:`SibRetargetError`, naming ``sib_name``, if no slot in ``graph`` has that
    name. An always-on instrument is never a match: it has no slot name, and instrument names
    are a separate namespace."""
    for node in graph.chain:
        found = _search_by_sib_name(node, sib_name, (), target_value)
        if found is not None:
            return found
    raise SibRetargetError(f"no SIB named {sib_name!r} in this network")


def stage_open_sequence(
    graph: PhysicalGraph,
    target_open: Union[frozenset, dict],
    *,
    currently_open: Union[frozenset, dict] = frozenset(),
) -> list[dict[str, int]]:
    """Splits an arbitrary (possibly multi-branch, arbitrary-depth) target open-map into the
    ordered sequence of ``open_after`` states needed to physically reach it -- one entry per
    required Shift-DR/Update-DR round. Accepts either shape -- see :func:`_normalize_open` --
    a plain ``frozenset[str]`` of names (implicit value ``1`` each) or a ``dict[str, int]``
    naming a specific arm value for any mux entries. Same for ``currently_open``.

    A closed SIB's nested content isn't physically part of the live scan chain yet (confirmed
    against real RTL, ``tests/test_sib_cell_nested_cross_sim.py``), so a node at tree-depth
    ``d`` can be newly opened no earlier than round ``d`` *from a closed baseline* -- its own
    ancestors must already be physically open/matched. Round ``r``'s ``open_after`` is exactly
    every required node (every name in ``target_open`` plus every one of its own ancestors,
    each with its own resolved value) at depth ``<= r``.

    ``currently_open`` (default: nothing open, reproducing every pre-existing caller's exact
    behavior byte-for-byte) lets a caller skip staged-opening rounds for whatever prefix of
    the target's own ancestor path is *already* open and unchanged -- a real, measurable
    shift-length optimization for consecutive retargeting calls that share an already-open
    ancestor (confirmed empirically: two sibling instruments 2 levels deep under a shared
    hierarchy, targeted back to back, cost 4+4 ShiftDR rounds without this, 4+2 with it).
    Computed as ``first_new_depth`` -- the smallest depth at which *any* required entry
    (checked across every branch, not just one path -- the correct generalization for a
    genuinely multi-branch ``target_open``) doesn't match ``currently_open`` by name AND
    value; rounds are cumulative by construction (round ``r``'s dict is always every entry at
    depth ``<= r``), so once any entry at depth ``d`` mismatches, every round ``r >= d`` is
    non-redundant regardless of what else matches at that same depth. Only rounds ``r >=
    first_new_depth`` are returned; if every required entry already matches, ``[]`` is
    returned -- zero rounds needed.

    **A real, deliberate consequence, not a silent gap**: a cold-start call's own *last* round
    always equals ``target_open``'s fully-resolved map exactly, which implicitly closes
    everything else -- e.g. ``stage_open_sequence(graph, {"sib_outer"})`` from a state where
    ``sib_inner`` (nested inside ``sib_outer``) also happens to be open still returns a final
    round of just ``{"sib_outer": 1}``, explicitly closing ``sib_inner``. When ``currently_
    open`` already satisfies the whole target (``[]`` returned), nothing is ever explicitly
    addressed either way, so anything else that happened to be open (like ``sib_inner`` here)
    silently stays open rather than being reset. ``PDLInterpreter.iApply`` passes such a
    target for an always-on target in a SIB's segment (its path ends at that SIB) and keeps
    what stays open: its held values give a WRITE register left open this way its committed
    value back on every scan through it. No caller needs the rest reset.

    A mux ``currently_open`` doesn't name is at value 0, as after a reset, so an arm claiming
    value 0 takes no round to reach: ``{mux: 0}`` from an all-closed network gives ``[]``.

    Also correct for closing: a currently-open slot that isn't in the final required set is
    simply never included at any round (closing has no physical-existence constraint, unlike
    opening), so it's closed/bypassed as early as whatever round is actually returned first.

    If two different ``target_open`` entries share a common mux ancestor and (inconsistently)
    imply different values for it, the last one processed silently wins -- not detected or
    rejected. This mirrors the pre-ScanMux code's own lack of any such check (impossible to
    trigger there, since every ancestor was always value ``1``); a real conflict-detection
    pass is not yet needed by any caller.

    Returns ``[{}]`` (a single all-closed round), unconditionally, for an empty
    ``target_open`` -- never subject to trimming regardless of ``currently_open`` (no existing
    caller passes both together; kept as the simple, already-correct case it is today). A
    top-level always-on instrument's empty path gives exactly this; ``tap_integrity``'s
    ``network_closed`` probe relies on the round being there. The
    caller pairs round ``i``'s ``open_now`` with round ``i - 1``'s result (or the real
    currently-open state for round 0) when calling ``layout_bit_length``/``compose_bits``."""
    open_map = _normalize_open(target_open)
    if not open_map:
        return [{}]
    paths = {
        name: path_to_sib_name(graph, name, target_value=value)
        for name, value in open_map.items()
    }
    depth_and_value_of: dict[str, tuple[int, int]] = {}
    for path in paths.values():
        for depth, step in enumerate(path, start=1):
            depth_and_value_of[step.name] = (depth, step.value)

    current_map = _normalize_open(currently_open)
    # A slot no map names is at 0: a closed SIB, or a mux at value 0.
    mismatched_depths = [
        depth for name, (depth, value) in depth_and_value_of.items()
        if current_map.get(name, 0) != value
    ]
    if not mismatched_depths:
        return []
    first_new_depth = min(mismatched_depths)
    # A mux wanted at 0 below the last slot that has to change is there already: the rounds that
    # reach it leave it at 0, so it needs no round of its own.
    last_depth = max(
        mismatched_depths + [depth for depth, value in depth_and_value_of.values() if value]
    )
    return [
        {name: value for name, (depth, value) in depth_and_value_of.items() if depth <= r}
        for r in range(first_new_depth, last_depth + 1)
    ]
