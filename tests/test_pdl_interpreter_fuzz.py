"""A seeded fuzz test of PDLInterpreter against the Python model. Random valid networks mix leaf
and hierarchy SIBs, ScanMuxes (2 or 3 arms, each a leaf or a nested chain) and always-on READ
and WRITE registers at every level. Random programs of iTarget, iWrite and iRead (whole or by
field) and iApply play on TapModel + SibNetworkRegister as each iApply emits its ops. Any
number of instruments are queued between two applies, so most applies have several targets.

The test tracks on its own, without the interpreter: each WRITE register's value (the last
write applied to it, else 0), each instrument's pending write and the bits it is read in, and
each instrument's path (the SIBs and mux arms that must be open for it to be on the scan path).
An apply's targets are everything queued, or the current scope when nothing is; they share one
payload scan, but for targets on different arms of a mux, which take the first scan they fit
in. Every scan shifts the model's live length, and after every Update-DR each WRITE register in
the model holds its tracked value: the old one through the opening rounds, the new one from the
payload scan that reaches it on. A WRITE register that commits in an opening round commits
again in the payload scan, so a value lost in the first and put back by the second shows only
here, between the scans; on silicon it is a glitch on the signal the register drives. After
every iApply: nothing is queued, the interpreter's open map is the model's select state, with
the model's live length (layout_bit_length), and each payload scan came after one round per
level of its targets' paths that wasn't open yet. Every iRead expects what the test tracked: a
READ register's capture value, a WRITE register's committed value before the apply, also when
the same apply writes it; a few expect one bit wrong on purpose, and the scan that checks them
must fail. A scan's mask has exactly the bits that were read. check_reads on the whole program
gives exactly that.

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
from warptap.tap_ir import GotoState, ShiftIR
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
_STEPS = 100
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


def _shared_scans(targets: list, paths: dict) -> list[tuple[list, dict]]:
    """The payload scans an apply with ``targets`` (in queue order) takes: each one's targets,
    and what must be open for them, slot name -> (depth, value). Two targets can't share a scan
    when their paths have one mux on different arms."""
    scans: list[tuple[list, dict]] = []
    for name in targets:
        needs = {slot: (depth, value) for depth, (slot, value) in enumerate(paths[name])}
        fits = [s for s in scans if not any(s[1].get(k, v) != v for k, v in needs.items())]
        if not fits:
            fits = [([], {})]
            scans.append(fits[0])
        fits[0][0].append(name)
        fits[0][1].update(needs)
    return scans


def _opening_rounds(needs: dict, before: dict) -> int:
    """How many rounds open ``needs`` from the select state ``before``: one per level, from the
    first that has to change to the last. A mux wanted at 0 past that is there once the levels
    above it are open."""
    change = [depth for slot, (depth, value) in needs.items() if before[slot] != value]
    if not change:
        return 0
    return max(change + [depth for depth, value in needs.values() if value]) - min(change) + 1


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
    pending_read: dict = {}  # name -> {bit: whether the value expected of it is right}
    queued: list = []  # every instrument with a pending write or read, in queue order
    reads: list = []  # whether each scan that checks a read, in program order, should pass
    log: list = []
    scope = None

    def where() -> str:
        return f"{context}\n{graph}\n" + "\n".join(log)

    for _ in range(_STEPS):
        roll = rng.random()
        if scope is None or roll < 0.35:
            scope = rng.choice(names)
            pdl.iTarget(scope)
            log.append(f"iTarget {scope}")
            continue
        ins = instruments[scope]
        field = _field(rng, ins)
        low, high = (0, ins.width - 1) if field is None else (field.low_bit, field.high_bit)
        mask = (1 << (high - low + 1)) - 1
        field_name = None if field is None else field.name
        if roll < 0.6:
            value = rng.randrange(mask + 1)
            pdl.iWrite(value, field=field_name)
            base = pending_write.get(scope, committed.get(scope, 0))
            pending_write[scope] = (base & ~(mask << low)) | (value << low)
            queued += [scope] if scope not in queued else []
            log.append(f"iWrite {value:#b} field={field_name}")
        elif roll < 0.85:
            current = committed[scope] if ins.direction is _WRITE else ins.capture_value
            expected = (current >> low) & mask
            wrong = 1 << rng.randrange(high - low + 1) if rng.random() < 0.05 else 0
            expected ^= wrong
            pdl.iRead(expected, field=field_name)
            counts["read_again"] += scope in pending_read
            for k in range(high - low + 1):  # a later read of the same bit replaces this one
                pending_read.setdefault(scope, {})[low + k] = not (wrong >> k) & 1
            queued += [scope] if scope not in queued else []
            note = " (wrong on purpose)" if wrong else ""
            log.append(f"iRead {expected:#b} field={field_name}{note}")
        else:
            targets = queued or [scope]
            shared = _shared_scans(targets, paths)
            queued = []
            ops = pdl.iApply()
            log.append("iApply")
            assert (pdl._pending_writes, pdl._pending_reads) == ({}, {}), where()
            counts["applies"] += 1
            counts["several_targets"] += len(targets) > 1
            counts["several_scans"] += len(shared) > 1
            for name in targets:
                counts[kinds[name]] += 1
                counts["through_value_0"] += any(v == 0 for _, v in paths[name])

            # Scan by scan: each shifts the model's live length, and each Update-DR leaves every
            # WRITE register as it was, the targets included, but a payload scan's, which
            # commits its targets' new values.
            left = iter(ops)
            for reached, needs in shared:
                rounds = _opening_rounds(needs, _select_state(graph.chain, reg._slots))
                for k in range(rounds + 1):
                    to_shift, scan, to_idle = next(left), next(left), next(left)
                    assert (to_shift.state, to_idle.state) == (
                        TapState.SHIFT_DR, TapState.RUN_TEST_IDLE
                    ), where()
                    assert scan.bits == len(reg._live_layout()), where()
                    checked: dict = {}
                    if k == rounds:
                        for name in reached:
                            width = instruments[name].width
                            write = pending_write.pop(name, None)
                            if name in committed and write is not None:
                                committed[name] = write & ((1 << width) - 1)
                            for bit, right in pending_read.pop(name, {}).items():
                                checked[name, bit] = right
                    assert bin(scan.mask or 0).count("1") == len(checked), where()
                    if checked:
                        reads.append(all(checked.values()))
                    observed += play(tap, [to_shift, scan, to_idle])
                    assert _committed(graph.chain, reg._slots) == committed, where()
                after = _select_state(graph.chain, reg._slots)
                assert all(after[slot] == value for slot, (_, value) in needs.items()), where()
            assert next(left, None) is None, where()

            named = {slot: v for slot, v in pdl._currently_open.items() if v}
            assert named == {slot: v for slot, v in after.items() if v}, where()
            live = reg._live_layout()
            assert layout_bit_length(graph, pdl._currently_open) == len(live), where()
            # A WRITE register on the path now was on it for the last payload scan, whose
            # Update-DR committed it: held was what kept its value, when it had one to keep.
            on_path = {write_cells.get(id(ref.slot)) for ref in live if ref.bit is not None}
            if any(committed[n] for n in on_path - {None, *shared[-1][0]}):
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
    assert counts["several_targets"] >= 100, counts
    assert counts["several_scans"] >= 20, counts
    assert counts["read_again"] >= 20, counts
