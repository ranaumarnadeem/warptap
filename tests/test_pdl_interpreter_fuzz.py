"""A seeded fuzz test of PDLInterpreter against the Python model. Random valid networks mix leaf
and hierarchy SIBs, ScanMuxes (2 or 3 arms, each a leaf or a nested chain) and always-on READ
and WRITE registers at every level. Random programs of iTarget, iWrite and iRead (whole or by
field) and iApply play on TapModel + SibNetworkRegister as each iApply emits its ops.

The test tracks on its own, without the interpreter: each WRITE register's value (the last
write applied to it, else 0), each instrument's pending write and read, and each instrument's
path (the SIBs and mux arms that must be open for it to be on the scan path). Every scan
shifts the model's live length, and after every Update-DR each WRITE register in the model
holds its tracked value: the old one through an apply's opening rounds, the target's new one
from the payload scan on. A WRITE register that commits in an opening round commits again in
the payload scan, so a value lost in the first and put back by the second shows only here,
between the scans; on silicon it is a glitch on the signal the register drives. After every
iApply: the interpreter's open map is the model's select state, with the model's live length
(layout_bit_length), and the apply took one scan per level of the target's path that wasn't
open yet, then the payload's. Every iRead expects what the test tracked: a READ register's
capture value, a WRITE register's committed value at the read's Capture-DR (the old one when
the same apply also writes it); a few expect one bit wrong on purpose and must fail.
check_reads on the whole program gives exactly that.

An arm can claim value 0, the one a mux holds after a reset and after any scan that doesn't
name it: its content is then on the path with nothing opened.
"""

from __future__ import annotations

import random
from collections import Counter

import pytest

from warptap.icl_model import (
    Alias,
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    iter_instruments,
    validate_physical_graph,
)
from warptap.pdl_interpreter import PDLInterpreter
from warptap.pdl_verify import check_reads
from warptap.sib_layout import layout_bit_length
from warptap.sib_model import SibNetworkRegister
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR
from warptap.tap_ir_play import play
from warptap.tap_model import OPCODE_IJTAG_ACCESS, Instruction, TapModel

_READ = InstrumentDirection.READ
_WRITE = InstrumentDirection.WRITE

# Loads IJTAG_ACCESS, the instruction that selects the network of a TAP inserted with the
# defaults.
_SELECT = [
    GotoState(TapState.SHIFT_IR),
    ShiftIR(4, tdi=OPCODE_IJTAG_ACCESS),
    GotoState(TapState.RUN_TEST_IDLE),
]

_SEEDS = range(10)
_PROGRAMS_PER_SEED = 30
_STEPS = 80
_MAX_DEPTH = 3


class _Networks:
    """Random valid networks. Names are unique across the tree: SIBs, muxes and instruments
    share one counter."""

    def __init__(self, rng: random.Random):
        self.rng = rng
        self.count = 0
        self.budget = 0

    def network(self) -> PhysicalGraph:
        self.count = 0
        self.budget = self.rng.randint(4, 16)  # SIBs, muxes and always-on slots, roughly
        graph = PhysicalGraph(chain=self.chain(0))
        validate_physical_graph(graph)
        return graph

    def _name(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}{self.count}"

    def instrument(self) -> InstrumentNode:
        rng = self.rng
        width = rng.randint(1, 3)
        direction = rng.choice((_READ, _WRITE))
        aliases = ()
        if width > 1 and rng.random() < 0.4:
            split = rng.randint(1, width - 1)
            aliases = (Alias("lo", 0, split - 1), Alias("hi", split, width - 1))
        capture_value = rng.randrange(1 << width) if direction is _READ else 0
        return InstrumentNode(
            self._name("i"), width, capture_value, direction, aliases=aliases
        )

    def chain(self, depth: int) -> tuple:
        """1 to 4 slots at the top level, 1 to 3 below it; a nested chain is never a single
        always-on register (that is a leaf SIB or arm, instrument=)."""
        slots = [self.slot(depth) for _ in range(self.rng.randint(1, 3 if depth else 4))]
        if depth and len(slots) == 1 and isinstance(slots[0], InstrumentNode):
            slots.append(self.slot(depth))
        return tuple(slots)

    def slot(self, depth: int):
        rng = self.rng
        self.budget -= 1
        deeper = depth < _MAX_DEPTH and self.budget > 0
        kinds = ("always_on", "leaf_sib") + (("hierarchy_sib", "mux") if deeper else ())
        kind = rng.choice(kinds)
        if kind == "always_on":
            return self.instrument()
        if kind == "leaf_sib":
            return SibNode(self._name("sib"), self.instrument())
        if kind == "hierarchy_sib":
            return SibNode(self._name("sib"), None, nested=self.chain(depth + 1))
        select_width = rng.choice((2, 3))
        arms = []
        for value in rng.sample(range(1 << select_width), rng.choice((2, 3))):
            if deeper and rng.random() < 0.5:
                arms.append(ScanArm(values=(value,), nested=self.chain(depth + 1)))
            else:
                arms.append(ScanArm(values=(value,), instrument=self.instrument()))
        return ScanMuxNode(self._name("mux"), select_width, tuple(arms))


def _paths(chain: tuple, prefix: tuple = ()) -> dict:
    """Instrument name -> (slot name, value) for each SIB (1) and mux arm (its value) that must
    be open for the instrument to be on the scan path, outermost first, ending with the SIB or
    arm that gates it when one does."""
    paths = {}
    for slot in chain:
        if isinstance(slot, InstrumentNode):
            paths[slot.name] = prefix
        elif isinstance(slot, ScanMuxNode):
            for arm in slot.arms:
                here = prefix + ((slot.mux_name, arm.values[0]),)
                if arm.instrument is not None:
                    paths[arm.instrument.name] = here
                paths.update(_paths(arm.nested, here))
        else:
            here = prefix + ((slot.sib_name, 1),)
            if slot.instrument is not None:
                paths[slot.instrument.name] = here
            paths.update(_paths(slot.nested, here))
    return paths


def _kinds(chain: tuple, where: str = "top") -> dict:
    """Instrument name -> how it sits: always-on at the top level, in a SIB's segment or in an
    arm's nested chain, or gated by a leaf SIB or a leaf arm."""
    kinds = {}
    for slot in chain:
        if isinstance(slot, InstrumentNode):
            kinds[slot.name] = f"always_on_{where}"
        elif isinstance(slot, ScanMuxNode):
            for arm in slot.arms:
                if arm.instrument is not None:
                    kinds[arm.instrument.name] = "leaf_arm"
                kinds.update(_kinds(arm.nested, "arm"))
        else:
            if slot.instrument is not None:
                kinds[slot.instrument.name] = "leaf_sib"
            kinds.update(_kinds(slot.nested, "segment"))
    return kinds


def _value(bits: list) -> int:
    return sum(b << k for k, b in enumerate(bits))


def _committed(chain: tuple, states: list) -> dict:
    """Each WRITE register's committed value in the model, by instrument name."""
    values = {}
    for node, state in zip(chain, states):
        if isinstance(node, InstrumentNode):
            if node.direction is _WRITE:
                values[node.name] = _value(state.inst_po)
            continue
        owners = zip(node.arms, state.arms) if isinstance(node, ScanMuxNode) else [(node, state)]
        for owner, owner_state in owners:
            if owner.nested:
                values.update(_committed(owner.nested, owner_state.children))
            elif owner.instrument.direction is _WRITE:
                values[owner.instrument.name] = _value(owner_state.inst_po)
    return values


def _write_cells(chain: tuple, states: list) -> dict:
    """Each WRITE register's model object (the one its cells' _CellRefs point at) -> its
    instrument name."""
    owners = {}
    for node, state in zip(chain, states):
        if isinstance(node, InstrumentNode):
            if node.direction is _WRITE:
                owners[id(state)] = node.name
            continue
        pairs = zip(node.arms, state.arms) if isinstance(node, ScanMuxNode) else [(node, state)]
        for owner, owner_state in pairs:
            if owner.nested:
                owners.update(_write_cells(owner.nested, owner_state.children))
            elif owner.instrument.direction is _WRITE:
                owners[id(owner_state)] = owner.instrument.name
    return owners


def _select_state(chain: tuple, states: list) -> dict:
    """Every SIB's po and every mux's value in the model, by name."""
    found = {}
    for node, state in zip(chain, states):
        if isinstance(node, ScanMuxNode):
            found[node.mux_name] = _value(state.po)
            for arm, arm_state in zip(node.arms, state.arms):
                if arm.nested:
                    found.update(_select_state(arm.nested, arm_state.children))
        elif isinstance(node, SibNode):
            found[node.sib_name] = state.sib_po
            if node.nested:
                found.update(_select_state(node.nested, state.children))
    return found


def _field(rng: random.Random, instrument: InstrumentNode):
    """None (the whole register) or one of its aliases."""
    if instrument.aliases and rng.random() < 0.5:
        return rng.choice(instrument.aliases)
    return None


def _run_program(rng: random.Random, graph: PhysicalGraph, counts: Counter, context: str) -> None:
    instruments = {ins.name: ins for ins in iter_instruments(graph.chain)}
    names = sorted(instruments)
    paths = _paths(graph.chain)
    kinds = _kinds(graph.chain)
    root = ModuleInstance("top", children=tuple(ModuleInstance(name) for name in names))
    pdl = PDLInterpreter(graph, root)
    tap = TapModel(has_idcode=True, ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    reg = SibNetworkRegister(graph)
    tap.register_data_register(Instruction.IJTAG_ACCESS, reg)
    tap.reset()
    reg.reset()
    tap.tick(0, 0)  # TEST_LOGIC_RESET -> RUN_TEST_IDLE settle
    observed = play(tap, _SELECT)
    write_cells = _write_cells(graph.chain, reg._slots)

    committed = {name: 0 for name, ins in instruments.items() if ins.direction is _WRITE}
    pending_write: dict = {}
    pending_read: dict = {}  # name -> whether the read should pass
    reads: list = []  # whether each read, in program order, should pass
    log: list = []
    scope = None

    def where() -> str:
        return f"{context}\n{graph}\n" + "\n".join(log)

    for _ in range(_STEPS):
        roll = rng.random()
        if scope is None or roll < 0.25:
            scope = rng.choice(names)
            pdl.iTarget(scope)
            log.append(f"iTarget {scope}")
            continue
        ins = instruments[scope]
        field = _field(rng, ins)
        low, high = (0, ins.width - 1) if field is None else (field.low_bit, field.high_bit)
        mask = (1 << (high - low + 1)) - 1
        field_name = None if field is None else field.name
        if roll < 0.45:
            value = rng.randrange(mask + 1)
            pdl.iWrite(value, field=field_name)
            base = pending_write.get(scope, committed.get(scope, 0))
            pending_write[scope] = (base & ~(mask << low)) | (value << low)
            log.append(f"iWrite {value:#b} field={field_name}")
        elif roll < 0.65:
            current = committed[scope] if ins.direction is _WRITE else ins.capture_value
            expected = (current >> low) & mask
            right = rng.random() >= 0.05
            if not right:
                expected ^= 1 << rng.randrange(high - low + 1)
            pdl.iRead(expected, field=field_name)
            pending_read[scope] = right
            note = "" if right else " (wrong on purpose)"
            log.append(f"iRead {expected:#b} field={field_name}{note}")
        else:
            path = paths[scope]
            before = _select_state(graph.chain, reg._slots)
            leading_open = 0
            while leading_open < len(path) and before[path[leading_open][0]] == path[leading_open][1]:
                leading_open += 1
            old = dict(committed)
            write = pending_write.pop(scope, None)
            if ins.direction is _WRITE and write is not None:
                committed[scope] = write & ((1 << ins.width) - 1)
            if scope in pending_read:
                reads.append(pending_read.pop(scope))
            ops = pdl.iApply()
            log.append("iApply")
            counts["applies"] += 1
            counts[kinds[scope]] += 1
            counts["through_value_0"] += any(v == 0 for _, v in path)

            # A mux wanted at 0 at the end of the path is there once the levels above are open.
            levels = len(path)
            while levels > leading_open and path[levels - 1][1] == before[path[levels - 1][0]] == 0:
                levels -= 1
            scans = [op for op in ops if isinstance(op, ShiftDR)]
            assert len(scans) == levels - leading_open + 1, where()
            # Scan by scan: each shifts the model's live length, and each Update-DR leaves every
            # WRITE register as it was, the target's included, but the last one, the payload
            # scan's, which commits the target's new value.
            done = 0
            for op in ops:
                if isinstance(op, ShiftDR):
                    assert op.bits == len(reg._live_layout()), where()
                    done += 1
                observed += play(tap, [op])
                if isinstance(op, GotoState) and op.state is TapState.RUN_TEST_IDLE:
                    want = committed if done == len(scans) else old
                    assert _committed(graph.chain, reg._slots) == want, f"scan {done}: {where()}"
            after = _select_state(graph.chain, reg._slots)
            named = {slot: v for slot, v in pdl._currently_open.items() if v}
            assert named == {slot: v for slot, v in after.items() if v}, where()
            live = reg._live_layout()
            assert layout_bit_length(graph, pdl._currently_open) == len(live), where()
            # A WRITE register on the path now was on it for the payload scan, whose Update-DR
            # committed it: held was what kept its value, when it had one to keep.
            on_path = {write_cells.get(id(ref.slot)) for ref in live if ref.bit is not None}
            if any(committed[n] for n in on_path - {None, scope}):
                counts["held_kept_a_value"] += 1

    results = check_reads(_SELECT + pdl.program, observed)
    assert [r.passed for r in results] == reads, where()
    counts["reads"] += len(reads)


@pytest.mark.parametrize("seed", _SEEDS)
def test_random_programs_on_random_networks_match_the_model(seed):
    rng = random.Random(seed)
    networks = _Networks(rng)
    counts: Counter = Counter()
    for program in range(_PROGRAMS_PER_SEED):
        graph = networks.network()
        _run_program(rng, graph, counts, f"seed {seed}, program {program}")
    # Every kind of target comes up, reads are many, and many applies scan through another
    # WRITE register with a value to keep.
    for kind in ("always_on_top", "always_on_segment", "always_on_arm", "leaf_sib", "leaf_arm"):
        assert counts[kind] >= 20, counts
    assert counts["through_value_0"] >= 20, counts
    assert counts["reads"] >= 150, counts
    assert counts["held_kept_a_value"] >= 50, counts
