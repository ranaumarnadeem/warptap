"""PDL (Procedural Description Language) interpreter and static SIB-network retargeting
(implementation_plan.md §7 Stage 5, §3.3). ``iWrite``/``iRead``/``iRunLoop`` are non-executing
setup commands mutating pending state; ``iApply`` is the sole action command, resolving the
SIB paths to every instrument a pending ``iWrite`` or ``iRead`` addresses and emitting a
two-phase Capture-Shift-Update sequence as :mod:`warptap.tap_ir` ops -- pure data, no
simulation side effect. A downstream
backend (``tap_ir_play.play()`` for cross-sim testing; a future Stage 7 SVF/STAPL emitter)
walks the same ops list, demonstrating the "stateless pretty-printers over one IR" property
§3.4 promises.

Never touches the netlist/insertion layer -- constructed directly from
``sib_plan.build_sib_plan``'s two return values, mirroring ``SibNetworkRegister(graph)``'s own
dependency shape, matching Stage 4's "keep it fully independent" precedent.

Stage 11 adds ``self.history`` (:mod:`warptap.pdl_history`) alongside ``self.program``: a
parallel, additive-only record of each successful command call in call order, needed because
which instruments/values a given ``iApply`` actually targeted is provably unrecoverable from the
low-level ``ShiftDR`` ops alone (see ``pdl_history``'s own module docstring). Nothing about
``self.program``'s own deferred/batched lowering changes.
"""

from __future__ import annotations

from typing import Iterable, Optional, Union

from warptap.errors import WarptapError
from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanMuxNode,
    iter_instruments,
    resolve_dotted_address,
)
from warptap.pdl_history import (
    PdlApplyStmt,
    PdlReadStmt,
    PdlRunLoopStmt,
    PdlStatement,
    PdlTargetStmt,
    PdlWriteStmt,
)
from warptap.sib_layout import compose_bits, layout_bit_length
from warptap.sib_retarget import open_path_to, stage_open_sequence
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, PulsePin, Runtest, ShiftDR, bits_to_int


class PDLError(WarptapError):
    """PDL-command-layer misuse not already covered by a lower-layer exception
    (``ICLAddressError`` for a bad ``iTarget`` path, ``SibRetargetError`` for an unreachable
    instrument) -- e.g. ``iWrite``/``iRead``/``iApply`` called before any ``iTarget``."""


def _target_layout(
    graph: PhysicalGraph, opened: dict[str, int], instrument_name: str
) -> tuple[int, int]:
    """(offset, width) of instrument ``instrument_name``'s content bits within
    ``compose_bits``'s position-ordered output for the ``opened`` configuration -- offset
    counts from index 0 (nearest TDI), the same convention ``compose_bits`` itself uses.
    ``opened`` maps each open SIB to ``1`` and each mux to its value, as ``iApply``'s own
    ``self._currently_open`` does.

    The instrument must be on the scan path for ``opened``: a leaf SIB's while that SIB is
    open, a leaf arm's while its mux is on that arm, or an always-on one wherever its chain is
    live. The walk recurses into a live nested chain and, when the instrument isn't in it,
    skips the chain's whole length (``layout_bit_length``). An always-on instrument adds its
    width and has no select bit. A SIB's or an arm's content comes before that slot's select
    bit or register (``rtl/scan_mux_cell.v``'s ``so`` is bit 0 of the register), so the offset
    means the same for every kind."""

    def _walk(chain: tuple, base_offset: int) -> Optional[tuple[int, int]]:
        offset = base_offset
        for node in chain:
            if isinstance(node, InstrumentNode):  # always on
                if node.name == instrument_name:
                    return offset, node.width
                offset += node.width
            elif isinstance(node, ScanMuxNode):
                value = opened.get(node.mux_name, 0)  # 0 after a reset, or when not named
                arm = next((a for a in node.arms if value in a.values), None)
                if arm is not None:
                    if arm.nested:
                        found = _walk(arm.nested, offset)
                        if found is not None:
                            return found
                        offset += layout_bit_length(PhysicalGraph(chain=arm.nested), opened)
                    elif arm.instrument.name == instrument_name:
                        return offset, arm.instrument.width
                    else:
                        offset += arm.instrument.width
                offset += node.select_width
            else:
                if node.sib_name in opened:
                    if node.nested:
                        found = _walk(node.nested, offset)
                        if found is not None:
                            return found
                        offset += layout_bit_length(PhysicalGraph(chain=node.nested), opened)
                    elif node.instrument.name == instrument_name:
                        return offset, node.instrument.width
                    else:
                        offset += node.instrument.width
                offset += 1
        return None

    found = _walk(graph.chain, 0)
    if found is None:
        raise AssertionError(
            f"instrument {instrument_name!r} is not on the scan path for {opened!r}"
        )
    return found


def _read_mask_bits(total_bits: int, ranges: Iterable[tuple[int, int]]) -> list[int]:
    """Position-ordered mask: 1 at exactly ``[first, last]`` for each of ``ranges``, 0 everywhere
    else. One range per pending ``iRead``: a whole instrument's content bits, or a named
    sub-field's (Stage 15), never any slot's structural select bits."""
    bits = [0] * total_bits
    for first, last in ranges:
        for k in range(first, last + 1):
            bits[k] = 1
    return bits


def _find_instrument(chain: tuple, instrument_name: str) -> Optional[InstrumentNode]:
    """The :class:`~warptap.icl_model.InstrumentNode` named ``instrument_name`` anywhere in
    ``chain``, an always-on one included, recursing into a nested ``SibNode.nested`` sub-chain
    or a :class:`~warptap.icl_model.ScanMuxNode`'s own arms (nested or leaf): the first match
    of :func:`~warptap.icl_model.iter_instruments`, the instrument walk every consumer shares.
    Two real callers need this: ``iApply``'s own write-instrument-payload-defaulting fix
    needs a target's real ``direction`` regardless of nesting depth or mux-gating, and
    ``_resolve_field`` needs a target's declared ``aliases`` for ``iWrite``/``iRead``'s own
    named-sub-field resolution (Stage 15) -- the latter used to go through a since-deleted,
    top-level-only ``_instrument_for``, which silently returned ``None`` for a nested instrument
    (a hierarchy SIB's own ``.instrument`` is legitimately ``None``) and raised a bare
    ``AttributeError`` for any graph containing a ``ScanMuxNode`` at all (it unconditionally
    accessed ``node.instrument``, which ``ScanMuxNode`` has no such attribute for) -- fixed by
    routing both callers through this one, already-correct traversal instead."""
    return next((ins for ins in iter_instruments(chain) if ins.name == instrument_name), None)


def _resolve_field(graph: PhysicalGraph, instrument_name: str, field: str) -> tuple[int, int]:
    """``(low_bit, high_bit)`` for ``field`` -- a declared :class:`~warptap.icl_model.Alias`
    name -- on ``instrument_name``'s own instrument. ``instrument_name`` is resolved via
    :func:`_find_instrument`, so a nested (``SibNode.nested``) or
    :class:`~warptap.icl_model.ScanMuxNode`-arm-gated instrument resolves correctly too, not
    just a top-level one. Raises :class:`PDLError` naming the bad instrument/field rather than
    a bare ``KeyError``, matching this project's own "name the exact bad input" convention
    (``ICLAddressError``, ``SibRetargetError``)."""
    instrument = _find_instrument(graph.chain, instrument_name)
    if instrument is None:
        raise PDLError(f"no instrument named {instrument_name!r} in this network")
    for alias in instrument.aliases:
        if alias.name == field:
            return alias.low_bit, alias.high_bit
    raise PDLError(
        f"{field!r} is not a declared Alias on instrument {instrument_name!r} "
        f"(known aliases: {[a.name for a in instrument.aliases]})"
    )


def _set_bit_range(current: int, low: int, high: int, value: int) -> int:
    """Merge ``value`` into ``current`` at bit positions ``[low, high]`` (inclusive),
    preserving every other bit of ``current`` untouched -- so a named-sub-field ``iWrite``
    (Stage 15) doesn't clobber a previously-queued write to a *different* field of the same
    instrument."""
    width = high - low + 1
    mask = ((1 << width) - 1) << low
    return (current & ~mask) | ((value << low) & mask)


class PDLInterpreter:
    """Drives ``iTarget``/``iWrite``/``iRead``/``iRunLoop``/``iApply`` against a single SIB
    network (implementation_plan.md §7 Stage 4), flat or nested, with ScanMuxes and always-on
    instruments.

    A target can be any instrument in the network: one a SIB or a mux arm gates, or an
    always-on one, a bare :class:`~warptap.icl_model.InstrumentNode` in a chain (the top-level
    chain, a SIB's segment, a mux arm's nested chain), which is on the scan path whenever its
    segment is and has no select bit of its own.

    The interpreter keeps what it last left the network in, starting from the state after a
    reset: which SIBs are open and which arm each mux is on (``_currently_open``, all closed)
    and each WRITE register's committed value (``_committed_writes``, all 0). Every scan gives
    each non-target WRITE register that commits on it that value back (``iApply``'s held
    values), so a register keeps its value however other targets are reached. That holds
    while the interpreter sees every change. A chip reset
    (``insert_sib_network(chip_reset=...)``) clears the WRITE registers without it, and after
    one the next scan through a register's live segment puts its old value back, until the
    next write to it.

    ``program`` holds DR scans only; it never loads an instruction. Before playing it, the TAP
    must hold the one instruction that selects the network. For a TAP inserted with the
    defaults that is IJTAG_ACCESS: prepend ``select_instruction(OPCODE_IJTAG_ACCESS)``
    (:func:`warptap.tap_integrity.select_instruction`,
    :data:`warptap.tap_model.OPCODE_IJTAG_ACCESS`), or of the ``ijtag_access_opcode`` the TAP
    was inserted with. For one inserted with ``ijtag_access_opcode=None`` it is EXTEST:
    ``select_instruction(OPCODE_EXTEST)``. Every reset loads IDCODE, under which the network
    holds still, so a program played without that step reads nothing back and commits
    nothing."""

    def __init__(self, graph: PhysicalGraph, root: ModuleInstance) -> None:
        self._graph = graph
        self._root = root
        self._scope: Optional[ModuleInstance] = None
        self._pending_writes: dict[str, int] = {}
        # Last committed value of each WRITE register, by instrument name, across iApply
        # calls; a missing name is 0, a register's value after a reset (instrument_write.v's
        # `po <= 1'b0` on trst_n). iApply's phase-2 payload and iWrite's field merge fall back
        # to it instead of a bare 0, and every scan iApply emits gives each non-target WRITE
        # register that commits on it its value from here (held values).
        self._committed_writes: dict[str, int] = {}
        # Each instrument's pending reads, in call order: (expected, low_bit, high_bit) --
        # (low_bit, high_bit) = (None, None) means "whole instrument," resolved against the
        # target's real width in iApply itself.
        self._pending_reads: dict[str, list[tuple[int, Optional[int], Optional[int]]]] = {}
        # The instruments with a pending write or read, in the order they were first queued (a
        # dict for its order; the values mean nothing).
        self._queued: dict[str, None] = {}
        # What the network's SIBs and muxes hold as this interpreter last left them: each open
        # SIB -> 1, each mux -> its value (the form stage_open_sequence's rounds take). Empty
        # is all closed, the state after a reset. A dict from the start: an apply with no
        # phase-1 round hands it to _target_layout as it is.
        self._currently_open: dict[str, int] = {}
        self.program: list[Union[ShiftDR, GotoState, Runtest, PulsePin]] = []
        self.history: list[PdlStatement] = []

    def iTarget(self, dotted: str) -> None:
        """Resolve ``dotted`` against the module-instantiation tree, becoming the scope
        ``iWrite``/``iRead`` address. Lets ``ICLAddressError`` propagate unwrapped for a bad
        path -- it already names the problem precisely. Recorded to ``self.history`` only once
        resolution succeeds, matching every other command's own error-tolerant semantics
        (nothing else here mutates state on a failed call either)."""
        self._scope = resolve_dotted_address(self._root, dotted)
        self.history.append(PdlTargetStmt(dotted))

    def _require_scope(self, command: str) -> ModuleInstance:
        if self._scope is None:
            raise PDLError(f"{command} called with no iTarget scope set")
        return self._scope

    def iWrite(self, value: int, field: Optional[str] = None) -> None:
        """Queue ``value`` to be written to the current scope on the next ``iApply``. With no
        ``field`` (the default -- byte-identical to pre-Stage-15 behavior), addresses the
        whole instrument, as before. With ``field`` naming a declared
        :class:`~warptap.icl_model.Alias` on the current scope's instrument, merges ``value``
        into just that sub-range of the pending value via :func:`_set_bit_range`, preserving
        whatever else is already queued for this instrument -- real PDL's named sub-field
        addressing (``TDR_bit``/``UCreg``/ICL ``Alias``, confirmed real by independent
        research sources), closing what was previously a documented, stated gap rather than a
        silent one.

        ``current`` (the sub-field merge's own starting point) prefers whatever's *already
        pending* for this instrument in the current, not-yet-applied batch (an earlier
        ``iWrite`` call since the last ``iApply``, matching the field-merge precedent this
        docstring already describes) -- falling back to ``self._committed_writes``, the
        instrument's own last-known-committed value from a *previous* ``iApply``, only when
        nothing is pending yet this batch. A real, confirmed bug fix: without this fallback, a
        sub-field write in a fresh apply cycle (no other field of the same instrument also
        queued this batch) silently clobbered every *other* field to ``0`` instead of
        preserving its own real last-committed value -- see :func:`PDLInterpreter.iApply`'s
        own docstring for the full mechanism, shared with a closely related phase-2 payload
        bug this same ``self._committed_writes`` fixes. Raises :class:`PDLError` for an
        unknown ``field``."""
        scope = self._require_scope("iWrite")
        name = scope.instrument_name
        if field is None:
            pending = value
        else:
            low, high = _resolve_field(self._graph, name, field)
            current = self._pending_writes.get(name, self._committed_writes.get(name, 0))
            pending = _set_bit_range(current, low, high, value)
        instrument = next((i for i in iter_instruments(self._graph.chain) if i.name == name), None)
        if instrument is not None and pending in instrument.forbidden:
            raise PDLError(
                f"{name} must never take {pending:#b} (a 1500 WIR's serial instruction, "
                "behind the TAP)"
            )
        self._pending_writes[name] = pending
        self._queued[name] = None
        self.history.append(PdlWriteStmt(field if field is not None else name, value))

    def iRead(self, expected: int, field: Optional[str] = None) -> None:
        """Queue an expected value for the next ``iApply`` -- populates the emitted ``ShiftDR``'s
        ``tdo``/``mask`` fields (§ note in ``iApply``), not evaluated here. Every read queued for
        an instrument is checked, so several of its fields can be; where two name the same bit,
        the later one's value is the one expected, as a later ``iWrite``'s is the one written.

        With no ``field`` (the default), the whole instrument's content is compared, exactly as
        before -- resolution of *which* bits that means is deferred to ``iApply`` (which already
        looks up the target's width via ``_target_layout`` anyway), not resolved eagerly here, so
        this path adds no new lookup/failure mode for existing callers. With ``field`` naming a
        declared :class:`~warptap.icl_model.Alias`, only that sub-range is masked in; the rest of
        the instrument's content is don't-care for this read -- real PDL's named sub-field
        addressing, resolved eagerly here since it needs the instrument's declared aliases, unlike
        the whole-instrument case."""
        scope = self._require_scope("iRead")
        low = high = None
        if field is not None:
            low, high = _resolve_field(self._graph, scope.instrument_name, field)
        name = scope.instrument_name
        self._pending_reads.setdefault(name, []).append((expected, low, high))
        self._queued[name] = None
        self.history.append(PdlReadStmt(field if field is not None else name, expected))

    def iRunLoop(self, count: int, *, sck_port: Optional[str] = None) -> None:
        """Not deferred like ``iWrite``/``iRead``: a "wait N cycles" has no pending value
        to overwrite before some later flush, so this appends directly to ``self.program``
        at the position encountered. With no ``sck_port`` (the default -- byte-identical to
        pre-Stage-15 behavior), cycles TCK in Run-Test-Idle exactly as before -- real PDL's
        ``-tck`` selector. With ``sck_port`` naming a real functional-clock port, appends a
        :class:`~warptap.tap_ir.PulsePin` instead of a :class:`~warptap.tap_ir.Runtest`  --
        real PDL's ``-sck`` (system clock) selector, reusing the exact primitive Stage 13/14
        already built and real-cross-sim-validated for "pulse a named signal independent of
        TCK's own timing domain," rather than inventing a second, parallel concept. ICL has no
        confirmed mechanism for declaring a port as "the system clock" (unlike TCK, which is a
        real, named port kind), so ``sck_port`` is a Python-side-only parameter, never bound to
        an ICL declaration -- the same "caller must separately supply the real clock's name"
        pattern ``faultflow_retarget.retarget_faultflow_patterns``'s own ``clock_port``
        parameter already established. PDL text itself, unlike ICL, does have a real place for
        this name -- ``pdl_emit.to_pdl`` renders it as ``-sck``'s own operand (confirmed
        against a real, independently-authored PDL grammar; see that module's own docstring)."""
        if sck_port is None:
            self.program.append(
                Runtest(count, run_state=TapState.RUN_TEST_IDLE, end_state=TapState.RUN_TEST_IDLE)
            )
        else:
            self.program.append(PulsePin(sck_port, count))
        self.history.append(PdlRunLoopStmt(count, sck_port))

    def iApply(self) -> list[Union[ShiftDR, GotoState]]:
        """The sole action command: applies every ``iWrite`` and ``iRead`` queued since the last
        one, whatever instruments they address, and returns the ops (also appended to
        ``self.program``). Nothing stays queued. With nothing queued it reaches the current
        scope's instrument: ``iTarget`` then ``iApply`` opens its path and scans it.

        All the targets share one payload scan where one can reach them all, which is always but
        for one case: two targets on different arms of a ScanMux can't be on the scan path
        together. The apply then takes more than one payload scan, each with its own phase 1
        (:meth:`_plan_scans`). Taken in the order they were queued, each instrument goes into the
        first scan that can reach it beside what that one already reaches, so the instrument
        queued first is always in the first scan, and a WRITE register's new value is on its
        signal before a later scan captures. What an ``iRead`` of a WRITE register sees doesn't
        depend on any of this: the scan that writes the register captures it first, so a read
        queued with a write sees the value from before the apply. To check an effect a write has
        on another instrument, read it in an ``iApply`` of its own. Up to 0.0.9 an apply covered
        the current scope's instrument only and left the rest queued, with no error.

        Raises :class:`~warptap.sib_retarget.SibRetargetError`, naming it, if something is queued
        for an instance that holds no instrument in the network. Nothing is emitted then.

        Phase 1 opens the targets' paths, the SIBs and mux arms that enclose them
        (:func:`~warptap.sib_retarget.open_path_to`), one round per
        :func:`~warptap.sib_retarget.stage_open_sequence` entry. A closed SIB's nested content
        isn't on the scan path (``tests/test_sib_cell_nested_cross_sim.py``), so from a closed
        network a target ``d`` levels deep takes ``d`` rounds, each opening one more level, of
        every target's path at once; a mux arm opens the same way, its round committing the arm.
        Each round closes whatever else is open, and its length is that of what is open as it
        starts (``self._currently_open`` for the first round, the previous round's map after
        that): content another target left open is still on the path. When
        ``self._currently_open`` already has every path open there is no round, and nothing else
        is closed either. A top-level always-on target's path is empty, so it needs no round;
        ``stage_open_sequence`` answers an empty target with one all-closed round, which
        ``tap_integrity``'s ``network_closed`` probe relies on, so that case is decided here.

        Phase 2 is one scan through what phase 1 left open, every select bit kept as it is,
        with the targets' content on the path: a leaf SIB's or a leaf arm's instrument, or an
        always-on register in a live chain. A target's cells get its payload: the pending
        ``iWrite``, else for a WRITE target its last committed value
        (``self._committed_writes``), never a bare 0, since this scan always commits a WRITE
        target (its gate stays live across it; real-RTL regression tests in
        ``tests/test_sib_insert_write_instrument_cross_sim.py`` and
        ``tests/test_sib_insert_scan_mux_cross_sim.py``). A pending ``iRead`` expects its value
        in the same cells; the scan's mask covers what the reads named, instruments or fields,
        and nothing else.

        Held values: a WRITE register commits on every Update-DR where its gate stays live
        across the round (``sib_layout.compose_bits``'s ``held`` rule), so not only when it is
        the target. A top-level always-on one commits on every scan; SIB S's instrument, or one
        in S's segment, on every scan that keeps S open; a mux arm's instrument, or one in the
        arm's nested chain, on every scan that keeps the arm selected. Every round, phase 1's
        and phase 2's, passes ``held=self._committed_writes``, which a payload scan's new values
        enter with that scan, so such a register gets its committed value back instead of the 0
        fill (in phase 2 the target's payload comes first), and it keeps the value last written
        to it however other targets are reached. For example, after ``t`` (a WRITE register behind SIB ``sib_t`` in
        hierarchy SIB ``sib_s``) is written, an always-on target directly in ``sib_s``'s
        segment has its whole path open: no round runs, ``sib_t`` stays open, and the payload
        scan passes through ``t`` and commits it, with its own value. READ registers have no
        update latch, so what a scan leaves in them doesn't matter.

        Limit: ``self._committed_writes`` holds the writes this interpreter made since a
        reset. A chip reset (``insert_sib_network(chip_reset=...)``) clears every WRITE
        register without the interpreter seeing it (SIBs and muxes keep their state), so after
        one ``self._committed_writes`` is stale, and held values put a register's old value
        back on the next scan through its live segment, until the next write to it.
        """
        scope = self._require_scope("iApply")
        scans = self._plan_scans(self._queued or [scope.instrument_name])
        self.history.append(PdlApplyStmt())
        self._queued.clear()
        ops: list[Union[ShiftDR, GotoState]] = []
        for names, target_open in scans:
            ops += self._open_paths(target_open)
            ops += self._scan_payloads(names)
        self.program.extend(ops)
        return ops

    def _plan_scans(self, names: Iterable[str]) -> list[tuple[list[str], dict[str, int]]]:
        """The payload scans that reach every instrument in ``names``: each one's instruments
        and the SIBs (1) and mux arms (the arm's value) that must be open for them. An
        instrument goes into the first scan none of whose muxes it needs on another arm."""
        scans: list[tuple[list[str], dict[str, int]]] = []
        for name in names:
            path = {
                step.name: step.value
                for step in open_path_to(
                    self._graph, name, network_configuration=self._currently_open
                )
            }
            for members, target_open in scans:
                if all(target_open.get(slot, value) == value for slot, value in path.items()):
                    members.append(name)
                    target_open.update(path)
                    break
            else:
                scans.append(([name], path))
        return scans

    def _open_paths(self, target_open: dict[str, int]) -> list[Union[ShiftDR, GotoState]]:
        """Phase 1 of :meth:`iApply`: one round per ``stage_open_sequence`` entry. Each round
        asserts exactly that round's open_after select bits; every other SIB (including whatever
        a prior apply left open, on round 1) is driven closed. Sized against ``prior_open`` --
        the network's actual physical state entering that round. A WRITE register whose cells
        commit in a round gets its committed value back (held), as it stood before the payload
        scan that follows; a target's included."""
        ops: list[Union[ShiftDR, GotoState]] = []
        prior_open = self._currently_open
        # Only top-level always-on targets: nothing to open, so no round, and whatever is open
        # stays open. (stage_open_sequence answers an empty target with one all-closed round.)
        rounds = (
            stage_open_sequence(self._graph, target_open, currently_open=self._currently_open)
            if target_open
            else []
        )
        for open_after in rounds:
            len1 = layout_bit_length(self._graph, prior_open)
            bits1 = compose_bits(self._graph, prior_open, open_after, held=self._committed_writes)
            ops.append(GotoState(TapState.SHIFT_DR))
            ops.append(ShiftDR(len1, tdi=bits_to_int(list(reversed(bits1)))))
            ops.append(GotoState(TapState.RUN_TEST_IDLE))
            prior_open = open_after
        # Every path, each step with its value; more if no round ran.
        self._currently_open = prior_open
        return ops

    def _scan_payloads(self, names: list[str]) -> list[Union[ShiftDR, GotoState]]:
        """Phase 2 of :meth:`iApply`: shift the real payloads, re-asserting the same
        (now-physical) select state, with each target's own instrument segment now spliced into
        the chain, and expect what the targets' pending reads name. Every other WRITE register on
        the path commits too, and gets its held value."""
        opened = self._currently_open
        payloads: dict[str, int] = {}
        for name in names:
            target = _find_instrument(self._graph.chain, name)
            is_write_target = target is not None and target.direction is InstrumentDirection.WRITE
            payload = self._pending_writes.pop(name, None)
            if payload is None:
                payload = self._committed_writes.get(name, 0) if is_write_target else 0
            if is_write_target:
                # This scan always commits (see iApply's docstring) -- record it now, whether
                # payload came from a fresh iWrite or the fallback above (re-storing the same
                # value is a harmless no-op), so a LATER apply has a real value to fall back to
                # instead of a bare 0.
                self._committed_writes[name] = payload
            payloads[name] = payload
        bits2 = compose_bits(
            self._graph, opened, opened, payloads=payloads, held=self._committed_writes
        )

        expected_values: dict[str, int] = {}
        read_ranges: list[tuple[int, int]] = []
        for name in names:
            for expected, low, high in self._pending_reads.pop(name, ()):
                offset, width = _target_layout(self._graph, opened, name)
                if low is None:  # whole-instrument iRead (no field given)
                    low, high = 0, width - 1
                expected_values[name] = _set_bit_range(
                    expected_values.get(name, 0), low, high, expected
                )
                read_ranges.append((offset + low, offset + high))
        tdo = mask = None
        if expected_values:
            expected_bits = compose_bits(self._graph, opened, opened, payloads=expected_values)
            tdo = bits_to_int(list(reversed(expected_bits)))
            mask = bits_to_int(list(reversed(_read_mask_bits(len(bits2), read_ranges))))
        return [
            GotoState(TapState.SHIFT_DR),
            ShiftDR(len(bits2), tdi=bits_to_int(list(reversed(bits2))), tdo=tdo, mask=mask),
            GotoState(TapState.RUN_TEST_IDLE),
        ]
