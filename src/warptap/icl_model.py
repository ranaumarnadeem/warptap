"""Pure ICL (Instrument Connectivity Language) data model (implementation_plan.md §7 Stage 4,
§3.2). Two genuinely separate structures, confirmed independently by real ICL sources and by
Honza255/icl_parser's own design:

  1. :class:`PhysicalGraph`: the physical shift-topology graph. What actually sits on the scan
     path, in TDI-to-TDO order, and which SIB gates which nested segment.
  2. :class:`ModuleInstance`: the module-instantiation tree. Pure lexical containment, used
     only for dotted-address resolution (``top.wrapper.instrument``), never for shift-order
     math. A SIB's own instance name normally does NOT appear in the dotted address of the
     instrument it gates -- confirmed against real ICL examples that SIB and instrument are
     siblings under the same enclosing module, not parent/child.

No ``networkx`` dependency: real ICL's ``ScanMux ... SelectedBy <expr>`` grammar permits
arbitrary multi-arm, multi-bit combinational selects (a real fixture examined this session had
an 11-arm, 4-bit-select mux), which is why icl_parser reaches for a graph library -- but every
arm of a :class:`ScanMuxNode` (this project's own N-arm generalization of the binary
self-select :class:`SibNode`) still nests its own independent, non-shared sub-chain, so the
whole physical graph stays a pure tree (no cross-branch sharing, no cycles) regardless of how
many arms a mux has. A plain NamedTuple tree remains sufficient, matching this codebase's
existing no-dataclasses convention (bsr_plan.BsrCell/BsrPlan).
"""

from __future__ import annotations

import enum
from typing import Iterator, NamedTuple, Optional, Union

from warptap.errors import WarptapError


class InstrumentDirection(enum.Enum):
    """Which way an instrument's bits move real design data (implementation_plan.md §7
    Stage 9). One direction per instrument, not per-bit and not real ICL's bidirectional
    DataInPort+DataOutPort-on-one-TDR shape -- every real signal this project binds so far
    is cleanly either read-only status or write-only control, never both."""

    READ = "read"
    WRITE = "write"


class SignalBinding(NamedTuple):
    """One instrument bit's real host-net binding: bit ``bit`` of top-level port
    ``port_name`` on the module being inserted into. An ``InstrumentNode`` with no
    ``signal_bits`` has no real binding -- v1's original stub behavior, unchanged."""

    port_name: str
    bit: int = 0


class Alias(NamedTuple):
    """A named, contiguous sub-range within an instrument's own width -- real ICL's
    ``Alias <name>[hi:lo] = <reg>[hi:lo];`` construct (confirmed real, e.g. a real fixture's
    own ``Alias okay = DO[0];``/``Alias mode[3:0] = DI[6:5],DI[3:2];``). v1 scopes this to a
    single contiguous range referencing one instrument's own register -- real ICL's
    concat-of-multiple-sources ``Alias`` form (multiple comma-joined ranges in one alias) is
    not modeled here; no real caller needs it yet."""

    name: str
    low_bit: int
    high_bit: int  # inclusive; high_bit >= low_bit


class InstrumentNode(NamedTuple):
    """One instrument's scan register: ``width`` cells, bit 0 nearest TDI. It sits behind a
    SIB (:attr:`SibNode.instrument`) or a mux arm (:attr:`ScanArm.instrument`), or directly in
    a chain as an always-on slot. An always-on slot is in the scan path whenever its enclosing
    segment is: the top-level chain while the network's instruction is selected, a SIB's
    nested chain while that SIB is open, an arm's nested chain while that arm is selected. It
    has no select bit of its own."""

    name: str
    width: int
    capture_value: int  # fixed deterministic stub, mirrors tap_model.IDCODE_VALUE's role
    direction: InstrumentDirection = InstrumentDirection.READ
    signal_bits: tuple[SignalBinding, ...] = ()  # () or exactly `width` long
    aliases: tuple[Alias, ...] = ()  # named sub-fields PDL's iWrite/iRead can address by name
    # READ only: capture through a two-TCK-flop synchronizer (rtl/bc1_shift_only_sync.v), for
    # a signal from another clock domain. A capture then shows the signal as it was two TCK
    # edges earlier.
    capture_sync: bool = False
    # The register's cells are the host's, not warptap's: an IEEE 1500 wrapper's WIR or WBY,
    # reached through a ScanMuxNode with a ``link`` (:class:`Wsp1500Link`). Insertion adds no
    # cells for it.
    external: bool = False
    # WRITE only: False for a register whose shift stage keeps its value at Capture-DR (a
    # 1500 WIR) instead of loading its last commit.
    captures: bool = True
    # WRITE only: values the register must never commit (a 1500 WIR's serial instructions,
    # behind the TAP): PDL refuses to write one, and the integrity program to build one that
    # would commit one.
    forbidden: frozenset = frozenset()


class SibNode(NamedTuple):
    """One SIB plus everything it gates (§3.2 structure 1). Exactly one of ``instrument``/
    ``nested`` is ever populated: a leaf SIB gates one instrument directly; a hierarchy SIB
    (``instrument=None``) gates a nested sub-network instead, recursively -- real IEEE 1687
    (a SIB's ``fromSO`` binds to either an instrument's ``SO`` or another SIB's ``SO``, never
    both). :func:`validate_physical_graph` enforces this invariant, plus global ``sib_name``
    uniqueness across the whole tree, on every tree this codebase constructs.

    ``nested`` widened to ``tuple["ChainSlot", ...]`` for the multi-arm ScanMux feature --
    annotation-only, no runtime behavior change (no mypy in this repo, and ``NamedTuple``
    fields aren't runtime-type-checked): every tree built before ``ScanMuxNode`` existed still
    only ever puts ``SibNode``s here.

    A nested chain may hold always-on instruments (bare :class:`InstrumentNode` slots), beside
    SIBs and muxes or several in series. A nested chain of exactly one always-on instrument is
    rejected: ``instrument=`` describes the same network, and it is the form the ICL importer
    produces."""

    sib_name: str
    instrument: Optional[InstrumentNode]
    nested: tuple["ChainSlot", ...] = ()


class ScanArm(NamedTuple):
    """One arm of a :class:`ScanMuxNode` -- the value(s) of the mux's own select field that
    route to it, plus exactly one of ``instrument``/``nested``, the same leaf-xor-hierarchy
    invariant :class:`SibNode` enforces (and for the same reason: real IEEE 1687 has a
    ScanMux arm bind to either one instrument or one further SIB/mux, never both).

    ``values`` is a tuple, not a single ``int``, to stay forward-compatible with real ICL's
    multi-value catch-all-arm form (e.g. a real vendored fixture's own ``mux_3`` mapping 6
    distinct values to one destination arm) without a future breaking change to this field's
    shape -- but v1 requires ``len(values) == 1`` everywhere an arm is actually consumed (this
    module's own :func:`validate_physical_graph`, plus RTL parameter derivation, insertion,
    retargeting, and ICL emit/import), so the *behavior* stays single-value-only until a later
    feature deliberately relaxes that one check.

    ``nested`` takes always-on instruments under the same rules as :attr:`SibNode.nested`."""

    values: tuple[int, ...]
    instrument: Optional[InstrumentNode] = None
    nested: tuple["ChainSlot", ...] = ()


class ScanMuxNode(NamedTuple):
    """An N-arm generalization of :class:`SibNode`'s binary self-select splice -- real IEEE
    1687 ``ScanMux ... SelectedBy <expr> { <value> : <arm>; ... }``. Exactly one arm is ever
    physically live at a time, chosen by comparing the mux's own ``select_width``-bit self-
    select register against each arm's claimed value(s); a value matching no declared arm is
    implicit bypass, directly generalizing a closed :class:`SibNode`'s own never-modeled
    "closed" state. The register resets to 0, so an arm claiming value 0 is selected after a
    reset, and whenever nothing else is.

    ``select_width`` is always caller-specified, independent of ``len(arms)`` -- a real select
    register is often an existing architectural register reused as a selector, not necessarily
    sized to exactly fit the arm count (the vendored ``mux_3`` fixture itself demonstrates this
    pattern: an 11-arm mux selected by a 4-bit field, wider than ``len(arms)`` strictly needs).
    ``arms`` must have at least 2 entries (validated) -- a 1-arm mux isn't a real mux."""

    mux_name: str
    select_width: int
    arms: tuple[ScanArm, ...]
    # The host's IEEE 1500 wrapper chain this mux reaches (:class:`Wsp1500Link`): the mux is
    # the wrappers' own SelectWIR mux, its select register drives SelectWIR, and its arms are
    # the wrappers' WIRs (value 1) and WBYs (value 0), external registers. None: a plain mux.
    link: Optional["Wsp1500Link"] = None


class Wsp1500Link(NamedTuple):
    """The host's ports of a chain of IEEE 1500 wrappers (WSI to the first, each WSO to the
    next WSI, the last WSO out; the other WSP signals shared), which a :class:`ScanMuxNode`
    reaches: insertion drives ``wsi`` from the mux's ``nested_si``, reads ``wso`` back as both
    arms' scan-out, drives ``selectwir`` from the mux's select register, ShiftWR, CaptureWR and
    UpdateWR from the TAP's DR strobes while the mux is in the scan path (UpdateWR only while
    it stays on the WIRs across the edge), WRCK from TCK and WRSTN from the network's reset.
    Each name is a port of the host module: ``wso`` an input-side net the network reads, the
    rest outputs the network drives in place of their old drivers."""

    wsi: str = "wsi"
    wso: str = "wso"
    selectwir: str = "selectwir"
    shiftwr: str = "shiftwr"
    capturewr: str = "capturewr"
    updatewr: str = "updatewr"
    wrck: str = "wrck"
    wrstn: str = "wrstn"
    # The roles (``icl_emit_1500.ROLES`` names) whose host port reaches the wrappers through
    # an inverter: the network drives (or reads) that port at the opposite level.
    inverted: frozenset = frozenset()

    def port(self, role: str) -> str:
        return getattr(self, role)


# One slot of a chain: a SIB, a mux, or an always-on instrument (see InstrumentNode).
ChainSlot = Union[SibNode, ScanMuxNode, InstrumentNode]


def slot_name(slot: Union[SibNode, ScanMuxNode]) -> str:
    """The globally-unique name identifying one chain slot regardless of kind -- what every
    name-keyed consumer (this module's own :func:`validate_physical_graph`, ``sib_layout.py``,
    ``sib_retarget.py``, ``PDLInterpreter._currently_open``) uses as its lookup key, so a
    ``SibNode`` and a ``ScanMuxNode`` can share one flat namespace without every call site
    needing its own ``isinstance`` check.

    SIBs and muxes only. An always-on slot has no select state, so no open map ever names it;
    its :attr:`InstrumentNode.name` belongs to the separate instrument namespace. Raises
    ``TypeError`` for one."""
    if isinstance(slot, ScanMuxNode):
        return slot.mux_name
    if isinstance(slot, InstrumentNode):
        raise TypeError(
            f"always-on instrument {slot.name!r} is not a SIB or mux and has no slot name"
        )
    return slot.sib_name


def iter_instruments(chain: tuple["ChainSlot", ...]) -> Iterator[InstrumentNode]:
    """Every :class:`InstrumentNode` in ``chain``, TDI side first, depth first: per slot in
    chain order, a SIB's own instrument, or the instruments of its nested chain; per arm of
    a mux, in declaration order, the arm's own instrument, or the instruments of its nested
    chain; a bare :class:`InstrumentNode` in a chain (an always-on slot) where it sits. A slot
    holding both an instrument and a nested chain (which :func:`validate_physical_graph`
    rejects) yields the instrument first. Names are not de-duplicated."""
    for slot in chain:
        if isinstance(slot, InstrumentNode):
            yield slot
        elif isinstance(slot, ScanMuxNode):
            for arm in slot.arms:
                if arm.instrument is not None:
                    yield arm.instrument
                yield from iter_instruments(arm.nested)
        else:
            if slot.instrument is not None:
                yield slot.instrument
            yield from iter_instruments(slot.nested)


class PhysicalGraph(NamedTuple):
    chain: tuple[ChainSlot, ...]  # TDI-side-first order -- fixes each slot's own bit position


class ICLModelError(WarptapError):
    """Raised by :func:`validate_physical_graph` for a structurally invalid
    :class:`PhysicalGraph` -- a :class:`SibNode`/:class:`ScanArm` with both ``instrument`` and
    ``nested`` populated, one with neither, one whose nested chain is a single always-on
    instrument (``instrument=`` says that), a ``sib_name``/``mux_name`` that repeats anywhere
    else in the tree, an instrument name that repeats anywhere in the tree (instrument names
    are their own namespace: an instrument may share a SIB's or a mux's name), or one of
    :class:`ScanMuxNode`'s own additional invariants (at least 2 arms, a valid
    ``select_width``, every arm's value(s) in range and unique within that mux, exactly one
    value per arm in v1). Every membership-based lookup used throughout
    retargeting/layout (``sib_retarget.py``, ``sib_layout.py``,
    ``PDLInterpreter._currently_open``) is a flat, unqualified name-keyed set with no
    path-qualification, so a duplicate name anywhere -- not just within one level -- would
    silently corrupt those lookups rather than raise."""


def validate_physical_graph(graph: PhysicalGraph) -> None:
    """Walk the whole tree once, recursively, checking every invariant :class:`ICLModelError`
    documents. Called once at each of the places a :class:`PhysicalGraph` is actually
    constructed (``sib_plan.build_sib_plan``, ``icl_import.import_icl``) rather than
    re-checked at every consumption site -- catches a malformed tree at the one place it
    could have entered the system."""
    seen: dict[str, bool] = {}

    def _require_leaf_xor_nested(owner: str, instrument: Optional[InstrumentNode], nested: tuple) -> None:
        if instrument is not None and nested:
            raise ICLModelError(
                f"{owner} has both an instrument and a nested network -- "
                "exactly one of the two is allowed, never both"
            )
        if instrument is None and not nested:
            raise ICLModelError(
                f"{owner} has neither an instrument nor a nested network -- "
                "it must gate exactly one of the two"
            )
        if instrument is None and len(nested) == 1 and isinstance(nested[0], InstrumentNode):
            raise ICLModelError(
                f"{owner} gates a nested chain of one always-on instrument "
                f"{nested[0].name!r}: give it as instrument= instead (the same network, in "
                "the form the ICL importer produces)"
            )

    def _walk_slot(slot: ChainSlot) -> None:
        if isinstance(slot, InstrumentNode):  # always on: no slot name, nothing nested
            return
        name = slot_name(slot)
        if name in seen:
            raise ICLModelError(
                f"name {name!r} is not unique -- appears more than once in this tree "
                "(every sib_name/mux_name must be globally unique, not just per level)"
            )
        seen[name] = True
        if isinstance(slot, ScanMuxNode):
            _walk_scan_mux(slot)
        else:
            _require_leaf_xor_nested(f"SIB {slot.sib_name!r}", slot.instrument, slot.nested)
            for child in slot.nested:
                _walk_slot(child)

    def _walk_scan_mux(mux: ScanMuxNode) -> None:
        if mux.select_width < 1:
            raise ICLModelError(
                f"ScanMux {mux.mux_name!r} has select_width={mux.select_width} -- "
                "must be at least 1"
            )
        if len(mux.arms) < 2:
            raise ICLModelError(
                f"ScanMux {mux.mux_name!r} has {len(mux.arms)} arm(s) -- "
                "a ScanMux must have at least 2 arms"
            )
        value_limit = 1 << mux.select_width
        claimed_by: dict[int, int] = {}  # value -> index of the arm that first claimed it
        for arm_index, arm in enumerate(mux.arms):
            if not arm.values:
                raise ICLModelError(
                    f"ScanMux {mux.mux_name!r} arm {arm_index} claims no values -- "
                    "every arm must claim at least one value"
                )
            if len(arm.values) != 1:
                raise ICLModelError(
                    f"ScanMux {mux.mux_name!r} arm {arm_index} claims {len(arm.values)} "
                    "values -- v1 requires exactly one value per arm (a real multi-value "
                    "catch-all arm is not yet supported end-to-end; see ScanArm's own "
                    "docstring)"
                )
            for value in arm.values:
                if not (0 <= value < value_limit):
                    raise ICLModelError(
                        f"ScanMux {mux.mux_name!r} arm {arm_index} claims value {value}, "
                        f"outside the range its {mux.select_width}-bit select field can "
                        f"represent (0..{value_limit - 1})"
                    )
                if value in claimed_by:
                    raise ICLModelError(
                        f"ScanMux {mux.mux_name!r} arms {claimed_by[value]} and {arm_index} "
                        f"both claim value {value} -- every arm's value(s) must be unique "
                        "within one mux"
                    )
                claimed_by[value] = arm_index
            _require_leaf_xor_nested(
                f"ScanMux {mux.mux_name!r} arm {arm_index}", arm.instrument, arm.nested
            )
            if mux.link is not None:
                _check_linked_arm(mux, arm, arm_index)
                continue
            for child in arm.nested:
                _walk_slot(child)
        if mux.link is not None:
            values = sorted(arm.values[0] for arm in mux.arms)
            if mux.select_width != 1 or values != [0, 1]:
                raise ICLModelError(
                    f"ScanMux {mux.mux_name!r} reaches a 1500 wrapper chain: it has a 1-bit "
                    "select and two arms, 1 for the WIRs and 0 for the WBYs"
                )
            counts = {len(_arm_registers(arm)) for arm in mux.arms}
            if len(counts) != 1:
                raise ICLModelError(
                    f"ScanMux {mux.mux_name!r}: one WIR and one WBY per wrapper"
                )

    def _check_linked_arm(mux: ScanMuxNode, arm: ScanArm, arm_index: int) -> None:
        wir = arm.values[0] == 1
        for register in _arm_registers(arm):
            if not isinstance(register, InstrumentNode) or not register.external:
                raise ICLModelError(
                    f"ScanMux {mux.mux_name!r} arm {arm_index} reaches a 1500 wrapper "
                    "chain: it holds the wrappers' own registers (external instruments) only"
                )
            wanted = InstrumentDirection.WRITE if wir else InstrumentDirection.READ
            if register.direction is not wanted or (not wir and register.width != 1):
                raise ICLModelError(
                    f"ScanMux {mux.mux_name!r}: {register.name!r} on arm {arm.values[0]} "
                    "is not a " + ("WIR (WRITE)" if wir else "WBY (1-bit READ)")
                )

    for top in graph.chain:
        _walk_slot(top)

    linked = {
        ins.name
        for slot in _linked_muxes(graph.chain)
        for arm in slot.arms
        for ins in _arm_registers(arm)
    }
    for instrument in iter_instruments(graph.chain):
        if instrument.external and instrument.name not in linked:
            raise ICLModelError(
                f"instrument {instrument.name!r} is external: only a ScanMux with a link "
                "(a 1500 wrapper chain) reaches one"
            )
        if not instrument.captures and instrument.direction is not InstrumentDirection.WRITE:
            raise ICLModelError(
                f"instrument {instrument.name!r}: only a WRITE register can keep its shift "
                "stage at Capture-DR (captures=False)"
            )

    # PDL targets, the dotted-address tree and held values all key an instrument by its name.
    seen_instruments: set[str] = set()
    for instrument in iter_instruments(graph.chain):
        if instrument.name in seen_instruments:
            raise ICLModelError(
                f"instrument name {instrument.name!r} appears more than once in this tree "
                "(every instrument name must be globally unique, not just per SIB)"
            )
        seen_instruments.add(instrument.name)


def _arm_registers(arm: ScanArm) -> tuple:
    """An arm's content as a tuple of slots: its instrument, or its nested chain."""
    return (arm.instrument,) if arm.instrument is not None else arm.nested


def _linked_muxes(chain: tuple) -> Iterator[ScanMuxNode]:
    """Every ScanMuxNode with a ``link`` in ``chain``, nested chains included."""
    for slot in chain:
        if isinstance(slot, ScanMuxNode):
            if slot.link is not None:
                yield slot
            else:
                for arm in slot.arms:
                    yield from _linked_muxes(arm.nested)
        elif isinstance(slot, SibNode):
            yield from _linked_muxes(slot.nested)


class ModuleInstance(NamedTuple):
    """One node in the module-instantiation tree (§3.2 structure 2) -- pure lexical
    containment for dotted addressing only. v1's tree is flat by construction (every
    instrument a direct sibling child of the root), matching the confirmed sibling-addressing
    convention, not a simplification of some deeper structure."""

    name: str
    children: tuple["ModuleInstance", ...] = ()
    # The instrument this node addresses, when it isn't ``name``: an IEEE 1500 wrapper's
    # ``u_a.WIR`` is the instrument ``u_a.WIR`` (instrument names are global, ``WIR`` alone
    # would repeat in every wrapper).
    instrument: Optional[str] = None

    @property
    def instrument_name(self) -> str:
        return self.instrument if self.instrument is not None else self.name


class ICLAddressError(WarptapError):
    """Raised by :func:`resolve_dotted_address` when a path segment doesn't resolve --
    matches BsrInsertError's convention of naming the exact bad input rather than
    returning ``None``."""


def resolve_dotted_address(root: ModuleInstance, dotted: str) -> ModuleInstance:
    """Walk ``root``'s children by each dot-separated segment of ``dotted`` in turn.
    ``dotted`` does not include ``root.name`` itself -- it names the path *below* root,
    matching how a real ICL dotted address is relative to the enclosing top module."""
    node = root
    walked = [root.name]
    for segment in dotted.split("."):
        match = next((c for c in node.children if c.name == segment), None)
        if match is None:
            raise ICLAddressError(
                f"no child named {segment!r} under {'.'.join(walked)!r} "
                f"(resolving {dotted!r} from root {root.name!r})"
            )
        node = match
        walked.append(segment)
    return node


class OneHotDataGroupError(WarptapError):
    """Raised by :func:`validate_one_hot_data_group` for a structurally invalid
    :class:`OneHotDataGroup` -- its own class (not a reuse of :class:`ICLModelError`), since
    the two describe entirely unrelated structures: a :class:`PhysicalGraph` is the bit-serial
    scan-chain topology a SIB/ScanMux network shifts through; a :class:`OneHotDataGroup` is a
    parallel, non-scan, address-decoded register-file bus (real ICL's own ``AddressPort``/
    ``WriteEnPort``/``ReadEnPort``/``DataInPort``/``DataOutPort``/``OneHotDataGroup``
    construct) that never touches the scan chain at all -- matches this project's own "each
    error class named for exactly the failure mode it represents" convention
    (:mod:`warptap.errors`'s own docstring)."""


class OneHotDataRegister(NamedTuple):
    """One addressable ``DataRegister`` inside a :class:`OneHotDataGroup` -- real ICL's own
    ``DataRegister { AddressValue <n>; ... }`` shape (confirmed directly against the vendored
    ``icl_parser``'s own grammar/checker/processor, not assumed from the grammar file alone --
    see the multi-arm ScanMux plan's own OneHotDataGroup phase for the full research trail).

    Deliberately has **no** ``writable``/``readable`` fields of its own -- a real, confirmed
    correction to this project's own first-draft design, caught only once a rendered example
    was actually fed through the real checker (not derivable from reading the grammar/checker
    code alone): ``IclDataRegister.check()`` sets ``is_writable()``/``is_readable()`` purely
    from whether the *enclosing module* happens to declare a ``WriteEnPort``+``DataInPort`` /
    ``ReadEnPort``+``DataOutPort`` pair at all (the same module-wide, type-keyed port
    resolution behind the "one group per module" constraint) -- with zero reference to
    anything register-specific. Confirmed directly: a register given no write intent still
    came back ``is_writable() is True`` once ANY other register in the same group made the
    module writable. Read/write capability is therefore a :class:`OneHotDataGroup`-level
    property (see its own ``writable``/``readable`` fields below), never a per-register one --
    real ICL has no way to make one register in an otherwise-writable group read-only.

    ``reset_value`` is real, legal ICL (``ResetValue`` on a ``DataRegister``) but a confirmed,
    permanent round-trip casualty of the vendored tool itself, not a warptap choice: its own
    ANTLR listener (``icl_process.py``) parses ``ResetValue`` but never passes it into
    ``IclDataRegister``'s own constructor, and that class stores no such field at all -- safe
    to emit, never recoverable on import through this tool, confirmed by direct inspection
    (not a name-based guess -- an early check for a "reset"-named accessor found one,
    ``IclDataRegister.reset()``, that turned out to be an unrelated runtime-state-zeroing
    method, not a ``ResetValue`` accessor at all)."""

    name: str
    address: int
    width: int
    reset_value: Optional[int] = None
    write_signal_bits: tuple[SignalBinding, ...] = ()  # () or exactly `width` long
    read_signal_bits: tuple[SignalBinding, ...] = ()  # () or exactly `width` long


class OneHotDataGroup(NamedTuple):
    """A parallel, non-scan, address-decoded register-file bus -- real IEEE 1687 ICL's own
    ``OneHotDataGroup { DataRegister { AddressValue <n>; ... } ... }`` construct, sharing one
    ``AddressPort``/``WriteEnPort``/``ReadEnPort``/``DataInPort``/``DataOutPort`` quintet
    across every :class:`OneHotDataRegister` it contains -- like a simple memory-mapped
    peripheral register file. Genuinely unrelated to :class:`PhysicalGraph`/:class:`ChainSlot`
    (never part of the scan chain, never touched by ``sib_insert.py``/``pdl_interpreter.py``/
    ``sib_model.py``) -- warptap's own scope for this construct is ICL emit/import only.

    ``writable``/``readable`` gate the *whole group*, not any one register -- see
    :class:`OneHotDataRegister`'s own docstring for the real, confirmed reason: the vendored
    checker resolves ``WriteEnPort``/``DataInPort``/``ReadEnPort``/``DataOutPort`` once per
    module, so every register in a writable-capable group is automatically writable (same for
    readable), with no real ICL mechanism to carve out an exception per register. A group with
    both ``False`` is meaningless (a bus nothing can use) and rejected by
    :func:`validate_one_hot_data_group`.

    ``data_width`` deliberately collapses two quantities the real vendored checker enforces
    *independently* (confirmed directly: the read path additionally requires the group's own
    declared width to be ``>=`` each register's width; the write path has no equivalent
    group-width check at all) into one field -- an accepted v1 narrowing, not an oversight.

    Exactly one :class:`OneHotDataGroup` per rendered ``Module`` is a confirmed hard
    constraint, not just a convention: the real checker resolves ``AddressPort``/etc. by
    *type* across the whole enclosing module (not by explicit per-group association), so two
    groups' own same-typed ports would silently concatenate into one combined signal --
    confirmed directly, and it doesn't fail silently either: two 1-bit ``WriteEnPort``s from
    two groups in one module produce a real, named error ("Write EN has more than one bit")
    the instant a register tries to use either. No extra enforcement code is needed for this
    here -- :func:`~warptap.icl_emit.render_one_hot_data_group_module` already renders exactly
    one standalone ``Module`` per :class:`OneHotDataGroup`, the same "one module per mux" shape
    already established for :class:`ScanMuxNode`."""

    name: str
    address_width: int
    data_width: int
    registers: tuple[OneHotDataRegister, ...]
    writable: bool = False
    readable: bool = False


def validate_one_hot_data_group(group: OneHotDataGroup) -> None:
    """Structural invariants only -- mirrors :func:`validate_physical_graph`'s own layering:
    "does this register have a real host binding" is an :mod:`warptap.icl_emit`-time
    ``IclEmitError``, not checked here, exactly matching how :class:`InstrumentNode`'s own
    WRITE-needs-``signal_bits`` rule lives in ``icl_emit.py``, not this module.

    Raises :class:`OneHotDataGroupError` for: zero registers; a duplicate register name; two
    registers sharing one ``address`` (confirmed real: the vendored checker has no
    cross-register address-uniqueness check anywhere, so two registers silently claiming the
    same address would both "work" as far as it's concerned -- a real, necessary warptap-side
    safety net, not redundant belt-and-suspenders, with the exact same precedent as
    :class:`ScanMuxNode`'s own arm-value-uniqueness check); an ``address`` outside
    ``[0, 2**address_width)``; a register wider than ``data_width``; the group itself being
    neither ``writable`` nor ``readable`` (a bus nothing can use); a register carrying
    ``write_signal_bits``/``read_signal_bits`` the group's own ``writable``/``readable``
    doesn't support (real ICL has no way to honor a per-register binding the whole bus
    doesn't offer -- see :class:`OneHotDataRegister`'s own docstring). Mixed register widths
    within one group are deliberately *not* rejected -- confirmed real (the vendored checker
    accepts a register narrower than the shared bus)."""
    if not group.registers:
        raise OneHotDataGroupError(
            f"OneHotDataGroup {group.name!r} has no registers -- a bus with nothing on it"
        )
    if not (group.writable or group.readable):
        raise OneHotDataGroupError(
            f"OneHotDataGroup {group.name!r} is neither writable nor readable -- a bus "
            "nothing can use"
        )

    seen_names: dict[str, int] = {}
    seen_addresses: dict[int, str] = {}
    address_limit = 1 << group.address_width
    for reg in group.registers:
        if reg.name in seen_names:
            raise OneHotDataGroupError(
                f"OneHotDataGroup {group.name!r} has two registers named {reg.name!r}"
            )
        seen_names[reg.name] = 1

        if not (0 <= reg.address < address_limit):
            raise OneHotDataGroupError(
                f"OneHotDataGroup {group.name!r} register {reg.name!r} has address "
                f"{reg.address}, outside the range its {group.address_width}-bit address "
                f"port can represent (0..{address_limit - 1})"
            )
        if reg.address in seen_addresses:
            raise OneHotDataGroupError(
                f"OneHotDataGroup {group.name!r} registers {seen_addresses[reg.address]!r} "
                f"and {reg.name!r} both claim address {reg.address} -- every register's "
                "address must be unique within one group"
            )
        seen_addresses[reg.address] = reg.name

        if reg.width > group.data_width:
            raise OneHotDataGroupError(
                f"OneHotDataGroup {group.name!r} register {reg.name!r} has width {reg.width}, "
                f"wider than the group's own shared bus width {group.data_width}"
            )
        if reg.write_signal_bits and not group.writable:
            raise OneHotDataGroupError(
                f"OneHotDataGroup {group.name!r} register {reg.name!r} has write_signal_bits "
                "but the group itself isn't writable -- no real WriteEnPort/DataInPort would "
                "exist for it to bind to"
            )
        if reg.read_signal_bits and not group.readable:
            raise OneHotDataGroupError(
                f"OneHotDataGroup {group.name!r} register {reg.name!r} has read_signal_bits "
                "but the group itself isn't readable -- no real ReadEnPort/DataOutPort would "
                "exist for it to bind to"
            )
