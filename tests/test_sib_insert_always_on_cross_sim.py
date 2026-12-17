"""RTL/Python cross-simulation of always-on scan registers: a bare InstrumentNode in a chain, in
the scan path whenever its segment is, with no select bit. ``sib_insert`` builds one as plain
instrument cells, ``warptap_aon_<name>_inst_<k>``; a WRITE one's update latch is gated by its
segment's commit gate (``warptap_ijtag_select`` at the top level, the enclosing SIB's
``nested_select``, the enclosing arm's ``arm_select[k]``), a READ one captures ungated.

The design is ``tests/fixtures/control_bus.v``. Every WRITE instrument drives bits of its 16-bit
``ctrl_in``, and ``tb_control_bus.v`` prints, on every TCK cycle, what they drive
(``ctrl_seen``) beside the TAP state, the instruction, the DR strobes and TDO. The
cross-simulations play a PDLInterpreter program, after the IJTAG_ACCESS preamble, on the
inserted RTL and, cycle by cycle, on TapModel + SibNetworkRegister (:func:`_cross_simulate`).
On every cycle the two must agree on all of those and on each WRITE register's committed value,
the RTL's read off ``ctrl_seen``, so after every Update-DR too. Checking only at the end would
miss a lost held value: a register that commits 0 in an opening round and gets its value back
in the next scan ends with the right value, but drives a glitch onto its signal between the two
scans. Reads go through ``pdl_verify.check_reads`` on the RTL's TDO. The same network is also
written and read back with every register in one iApply. READ registers are fixed
stubs, except in the test that reads a real signal. The over-shift probe is checked on raw TDO,
with no model.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import NamedTuple, Optional

import pytest
from tdo_trace import model_tdo, tdo_bit

from warptap import pdl_interpreter
from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    SignalBinding,
    iter_instruments,
    validate_physical_graph,
)
from warptap.netlist import Netlist
from warptap.pdl_interpreter import PDLInterpreter
from warptap.pdl_verify import check_reads
from warptap.sib_insert import insert_sib_network
from warptap.sib_layout import layout_bit_length
from warptap.sib_model import SibNetworkRegister
from warptap.sib_overshift import build_overshift_ops, default_sentinel_pattern
from warptap.sim_io import run_verilog_testbench
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR, bits_from_int, bits_to_int
from warptap.tap_ir_play import shift_op_ranges, to_cycles
from warptap.tap_model import (
    OPCODE_EXTEST,
    OPCODE_IJTAG_ACCESS,
    OPCODE_SAMPLE_PRELOAD,
    Instruction,
    TapModel,
)
from warptap.yosys_io import ingest, write_verilog_from_json

IR_WIDTH = 4
_TOP = "control_bus"
_BUS = "ctrl_in"  # what the WRITE instruments drive; tb_control_bus.v prints it as ctrl_seen
_RESET_LEAD_IN = [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 1, 1)]  # tms, tdi, trst_n, rst_n
_IDLE = (0, 0, 1, 1)


def _select(opcode: int = OPCODE_IJTAG_ACCESS) -> list:
    """Load ``opcode``, by default IJTAG_ACCESS, the instruction that selects the network of a
    TAP inserted with the defaults."""
    return [
        GotoState(TapState.SHIFT_IR),
        ShiftIR(IR_WIDTH, tdi=opcode),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


def _write(name: str, *bits: int) -> InstrumentNode:
    """A WRITE instrument whose bit k drives ``ctrl_in[bits[k]]``."""
    return InstrumentNode(
        name=name, width=len(bits), capture_value=0, direction=InstrumentDirection.WRITE,
        signal_bits=tuple(SignalBinding(_BUS, bit) for bit in bits),
    )


def _read(name: str, width: int, capture_value: int, **fields) -> InstrumentNode:
    """A READ instrument: a stub that captures ``capture_value``, unless ``fields`` binds it to
    a signal, whose value at each capture ``capture_value`` then has to predict."""
    return InstrumentNode(name=name, width=width, capture_value=capture_value, **fields)


class _Design(NamedTuple):
    graph: PhysicalGraph
    root: ModuleInstance
    netlist: Netlist
    verilog: str


def _insert(fixtures_dir, yosys_command, chain, **options) -> _Design:
    """control_bus.v with a network of ``chain`` inserted (``options`` go to
    insert_sib_network), and the instance tree a PDLInterpreter addresses it with."""
    graph = PhysicalGraph(chain=tuple(chain))
    validate_physical_graph(graph)
    root = ModuleInstance(
        _TOP, children=tuple(ModuleInstance(i.name) for i in iter_instruments(graph.chain))
    )
    raw = ingest([fixtures_dir / f"{_TOP}.v"], _TOP, yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    insert_sib_network(netlist, _TOP, graph, yosys_command=yosys_command, **options)
    verilog = write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)
    return _Design(graph, root, netlist, verilog)


# --- the RTL's side ------------------------------------------------------------------------------


class _Sample(NamedTuple):
    """One row of tb_control_bus.v's trace, sampled before the row's rising TCK edge."""

    tap: tuple  # state, instruction, capture_dr, shift_dr, update_dr, TDO (None while released)
    status: str  # status_out, MSB first
    bus: str  # ctrl_seen, MSB first: what the WRITE cells drive


def _render(rows) -> str:
    return "\n".join(" ".join(str(v) for v in row) for row in rows) + "\n"


def _simulate(design, rows, fixtures_dir, iverilog_command, vvp_command) -> list[_Sample]:
    """tb_control_bus.v's trace of ``rows``, (tms, tdi, trst_n, rst_n) each, one sample per
    row."""
    with tempfile.TemporaryDirectory(prefix="warptap-always-on-cross-sim-") as tmpdir:
        path = Path(tmpdir) / f"{_TOP}_inserted.v"
        path.write_text(design.verilog, encoding="utf-8")
        stdout = run_verilog_testbench(
            [path, fixtures_dir / "tb_control_bus.v"],
            extra_inputs={"stimulus.txt": _render(rows)},
            iverilog_command=iverilog_command,
            vvp_command=vvp_command,
        )
    samples = []
    for line in stdout.splitlines():
        if not line.startswith("TRACE,"):
            continue
        _, state, instruction, capture, shift, update, tdo, status, bus = line.split(",")
        tap = (int(state), int(instruction), int(capture), int(shift), int(update))
        samples.append(_Sample((*tap, tdo_bit(state, tdo)), status, bus))
    assert len(samples) == len(rows)
    return samples


def _rows(segments) -> tuple[list[tuple], list[tuple[int, int]]]:
    """``segments``: ("ops", tap_ir ops), lowered with to_cycles, or ("raw", rows) of
    (tms, tdi, trst_n, rst_n). Returns the rows (the reset lead-in not included) and each shift
    op's (first row, bits), the "ops" segments' only."""
    rows: list[tuple] = []
    ranges: list[tuple[int, int]] = []
    for kind, body in segments:
        if kind == "ops":
            ranges += [(len(rows) + start, bits) for start, bits in shift_op_ranges(body)]
            rows += [(tms, tdi, 1, 1) for tms, tdi in to_cycles(body)]
        else:
            rows += list(body)
    return rows, ranges


def _writes(graph: PhysicalGraph) -> list[InstrumentNode]:
    """Every WRITE instrument in the network: SIB-gated, arm-gated and always-on."""
    return [i for i in iter_instruments(graph.chain) if i.direction is InstrumentDirection.WRITE]


def _driven(bus: str, instrument: InstrumentNode) -> int:
    """What ``instrument``'s cells drive onto ``ctrl_seen``: bit k is its k-th bound bit, which
    must carry a level, never x or z."""
    value = 0
    for k, binding in enumerate(instrument.signal_bits):
        level = bus[len(bus) - 1 - binding.bit]
        assert level in "01", f"{instrument.name} bit {k} drives {level!r}: ctrl_seen {bus}"
        value |= int(level) << k
    return value


# --- the model's side ----------------------------------------------------------------------------


def _network_model(
    graph: PhysicalGraph, *, ijtag_access_opcode: Optional[int] = OPCODE_IJTAG_ACCESS
) -> tuple[TapModel, SibNetworkRegister]:
    """TapModel + SibNetworkRegister for a TAP inserted with ``ijtag_access_opcode``, the network
    registered under the instruction that selects it, reset and in Run-Test/Idle, where the
    reset lead-in leaves the RTL."""
    tap = TapModel(has_idcode=True, ijtag_access_opcode=ijtag_access_opcode)
    reg = SibNetworkRegister(graph)
    tap.register_data_register(tap.network_instruction, reg)
    tap.reset()
    reg.reset()
    tap.tick(0, 0)  # TEST_LOGIC_RESET -> RUN_TEST_IDLE, as the lead-in's last row
    return tap, reg


def _model_cells(chain: tuple, states: list) -> dict:
    """Instrument name -> the model state that holds the instrument's cells (``inst_shift_ff``,
    ``inst_po``): a leaf SIB's, a leaf arm's or an always-on slot's."""
    found = {}
    for node, state in zip(chain, states):
        if isinstance(node, InstrumentNode):
            found[node.name] = state
            continue
        owners = zip(node.arms, state.arms) if isinstance(node, ScanMuxNode) else [(node, state)]
        for owner, owner_state in owners:
            if owner.nested:
                found.update(_model_cells(owner.nested, owner_state.children))
            else:
                found[owner.instrument.name] = owner_state
    return found


def _value(bits: list) -> int:
    return sum(bit << k for k, bit in enumerate(bits))


# --- both, cycle by cycle ------------------------------------------------------------------------


class _Run(NamedTuple):
    observed: list[int]  # the RTL's TDO per shift op, LSB first, as tap_ir_play.play() gives it
    committed: list[dict]  # per row: each WRITE register's value on the RTL, before the row's edge
    samples: list[_Sample]  # per row, the reset lead-in not included


def _rtl_tdo(samples: list[_Sample], ranges: list[tuple[int, int]]) -> list[int]:
    tdo = [sample.tap[5] for sample in samples]
    return [bits_to_int(tdo[start : start + bits]) for start, bits in ranges]


def _cross_simulate(
    design: _Design,
    segments: list,
    fixtures_dir,
    iverilog_command,
    vvp_command,
    *,
    model: Optional[tuple[TapModel, SibNetworkRegister]] = None,
    chip_reset: bool = False,
) -> _Run:
    """Play ``segments`` (see :func:`_rows`) after the reset lead-in on the RTL and, row by row,
    on ``model`` (by default :func:`_network_model`'s), and assert they agree on every row: the
    TAP state, instruction, strobes and TDO, and each WRITE register's committed value, the
    RTL's read off ctrl_seen, as the edges before the row left it. One more idle row shows the
    last edge's commits.

    With ``chip_reset`` (the design inserted with ``chip_reset="rst_n"``), a row holding rst_n
    low clears every WRITE register's cells in the model, as the asynchronous clear of
    ``instrument_write_clr`` does in the RTL. ``tck_reset_sync`` releases it two TCK edges
    after rst_n rises; those two rows must be in Run-Test/Idle, where there is nothing to
    lose."""
    rows, ranges = _rows(segments)
    rows.append(_IDLE)
    samples = _simulate(
        design, _RESET_LEAD_IN + rows, fixtures_dir, iverilog_command, vvp_command
    )[len(_RESET_LEAD_IN):]
    tap, reg = model if model is not None else _network_model(design.graph)
    cells = _model_cells(design.graph.chain, reg._slots)
    writes = _writes(design.graph)
    committed: list[dict] = []
    releasing = 0
    for i, ((tms, tdi, trst_n, rst_n), sample) in enumerate(zip(rows, samples)):
        assert trst_n == 1
        if chip_reset and not rst_n:
            for instrument in writes:
                cells[instrument.name].inst_shift_ff = [0] * instrument.width
                cells[instrument.name].inst_po = [0] * instrument.width
            releasing = 2
        elif releasing:
            assert tap.state is TapState.RUN_TEST_IDLE, f"row {i}: the chip reset is releasing"
            releasing -= 1
        on_rtl = {w.name: _driven(sample.bus, w) for w in writes}
        in_model = {w.name: _value(cells[w.name].inst_po) for w in writes}
        assert on_rtl == in_model, f"row {i} ({tap.state.name}): RTL {on_rtl}, model {in_model}"
        committed.append(on_rtl)
        state = tap.state
        expected = (
            state.value,
            tap.instruction_opcode(),
            int(state is TapState.CAPTURE_DR),
            int(state is TapState.SHIFT_DR),
            int(state is TapState.UPDATE_DR),
            model_tdo(state, tap.tick(tms, tdi)),
        )
        assert sample.tap == expected, f"row {i} ({state.name}): RTL {sample.tap}, model {expected}"
    return _Run(_rtl_tdo(samples, ranges), committed, samples)


class _Program:
    """A PDLInterpreter's ops after ``preamble`` (by default the IJTAG_ACCESS load), with every
    apply's target, the value it wrote, and its last row: the payload scan's Update-DR, whose
    commits show in the next row."""

    def __init__(self, design: _Design, preamble: Optional[list] = None) -> None:
        self.pdl = PDLInterpreter(design.graph, design.root)
        self.ops: list = list(_select() if preamble is None else preamble)
        self.applies: list[tuple[str, Optional[int], int]] = []
        self.reads = 0

    def apply(self, name: str, *, write: Optional[int] = None, read: Optional[int] = None) -> None:
        self.pdl.iTarget(name)
        if write is not None:
            self.pdl.iWrite(write)
        if read is not None:
            self.pdl.iRead(read)
            self.reads += 1
        self.ops += self.pdl.iApply()
        self.applies.append((name, write, len(to_cycles(self.ops)) - 1))

    def apply_together(
        self, *, writes: Optional[dict] = None, reads: Optional[dict] = None
    ) -> list:
        """Queue every write, then every read, instrument name -> value, and apply them all with
        one iApply; its ops."""
        for values, command in ((writes, self.pdl.iWrite), (reads, self.pdl.iRead)):
            for name, value in (values or {}).items():
                self.pdl.iTarget(name)
                command(value)
        ops = self.pdl.iApply()
        self.ops += ops
        return ops

    def wait(self, count: int) -> None:
        self.pdl.iRunLoop(count)
        self.ops.append(self.pdl.program[-1])


def _assert_written_values_only(program: _Program, run: _Run) -> None:
    """On the RTL, a WRITE register's value changes only right after the payload scan of an
    apply that wrote it, to the value written. Every other Update-DR, an opening round's or
    another target's payload scan, either doesn't commit it or gives it its held value back."""
    written_at: dict[int, dict[str, int]] = {}
    for name, value, last_row in program.applies:
        if value is not None:
            written_at.setdefault(last_row + 1, {})[name] = value
    for row in range(1, len(run.committed)):
        for name, now in run.committed[row].items():
            before = run.committed[row - 1][name]
            if now != before:
                assert written_at.get(row, {}).get(name) == now, (
                    f"{name} changed from {before:#b} to {now:#b} in row {row}, where nothing "
                    "wrote it"
                )


# --- every shape: a PDL program on the RTL and on the model --------------------------------------

# Each WRITE register has ctrl_in bits of its own; READ registers are stubs with asymmetric
# capture values, so a reversed bit order shows.
_SHAPES = {
    "top_level_head": (
        _read("head_r", 3, 0b011),
        _write("head_w", 0, 1),
        SibNode("sib_a", _read("a", 2, 0b10)),
        SibNode("sib_b", _write("b", 2, 3)),
    ),
    "top_level_middle": (
        SibNode("sib_a", _read("a", 2, 0b01)),
        _write("mid_w", 0, 1, 2),
        _read("mid_r", 2, 0b10),
        SibNode("sib_b", _write("b", 3)),
    ),
    "top_level_tail": (
        SibNode("sib_a", _write("a", 0)),
        SibNode("sib_b", _read("b", 2, 0b01)),
        _read("tail_r", 2, 0b10),
        _write("tail_w", 1, 2, 3),
    ),
    "all_always_on": (
        _write("p", 0, 1),
        _read("q", 3, 0b110),
        _write("r", 2, 3, 4),
    ),
    "in_series_behind_a_sib": (
        SibNode("sib_h", None, nested=(
            _write("s1", 0, 1), _read("s2", 3, 0b011), _write("s3", 2, 3, 4),
        )),
        SibNode("sib_x", _read("x", 1, 1)),
    ),
    "beside_sibs_in_a_segment": (
        SibNode("sib_s", None, nested=(
            SibNode("sib_x", _read("x", 2, 0b01)),
            _write("seg_w", 0, 1, 2),
            SibNode("sib_y", _write("y", 3, 4)),
            _read("seg_r", 2, 0b10),
        )),
        SibNode("sib_z", _read("z", 1, 1)),
    ),
    "in_a_mux_arms_nested_chain": (
        ScanMuxNode("mux_a", 2, arms=(
            ScanArm((1,), nested=(
                _write("arm_w", 0, 1), SibNode("sib_q", _read("q", 2, 0b10)), _read("arm_r", 1, 1),
            )),
            ScanArm((2,), instrument=_write("m2", 2, 3)),
            ScanArm((3,), nested=(_read("only_r", 2, 0b01), _write("only_w", 4, 5, 6))),
        )),
        SibNode("sib_after", _read("after", 2, 0b01)),
    ),
    "after_a_selected_mux": (
        ScanMuxNode("mux_a", 2, arms=(
            ScanArm((1,), instrument=_read("m1", 3, 0b011)),
            ScanArm((2,), instrument=_write("m2", 0, 1)),
        )),
        _write("aon_w", 2, 3, 4),
        _read("aon_r", 2, 0b01),
        SibNode("sib_after", _read("after", 2, 0b10)),
    ),
    # Arms that claim value 0, selected after a reset: a leaf, and a nested chain inside a SIB.
    "mux_arms_on_value_0": (
        ScanMuxNode("mux_a", 1, arms=(
            ScanArm((0,), instrument=_write("z0", 0, 1, 2)),
            ScanArm((1,), instrument=_read("z1", 2, 0b01)),
        )),
        SibNode("sib_s", None, nested=(
            ScanMuxNode("mux_b", 2, arms=(
                ScanArm((2,), instrument=_write("b2", 3, 4)),
                ScanArm((0,), nested=(_write("b0", 5, 6), SibNode("sib_q", _read("q", 2, 0b10)))),
            )),
            SibNode("sib_x", _read("x", 1, 1)),
        )),
    ),
}

_VALUES = {1: (1, 1), 2: (0b01, 0b10), 3: (0b011, 0b110)}  # per width: first and second write


def _visit_every_instrument(program: _Program, graph: PhysicalGraph) -> dict[str, int]:
    """Every instrument in turn, in chain order and then in reverse: a WRITE register written
    (its second value the second time), a READ register read. Then every WRITE register is read
    back. That reaches every SIB, arm and always-on register of the network from several
    others, each kind of retarget with always-on registers on the path. Returns each WRITE
    register's last value."""
    instruments = list(iter_instruments(graph.chain))
    written: dict[str, int] = {}
    for turn, order in enumerate((instruments, instruments[::-1])):
        for instrument in order:
            if instrument.direction is InstrumentDirection.WRITE:
                written[instrument.name] = _VALUES[instrument.width][turn]
                program.apply(instrument.name, write=written[instrument.name])
            else:
                program.apply(instrument.name, read=instrument.capture_value)
    for name, value in written.items():
        program.apply(name, read=value)
    return written


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_a_pdl_program_matches_the_model_on_every_cycle(
    shape, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """Always-on registers at the head, in the middle and at the tail of the top-level chain,
    in a chain of nothing else, in series behind one SIB, beside SIBs in a SIB's segment, in
    the nested chains of a mux's arms and after a selected mux, READ and WRITE; and mux arms
    selected after a reset. On every cycle
    the RTL matches the model, every read passes on the RTL, and no WRITE register's signal
    changes except when it is written."""
    design = _insert(fixtures_dir, yosys_command, _SHAPES[shape])
    program = _Program(design)
    written = _visit_every_instrument(program, design.graph)

    run = _cross_simulate(
        design, [("ops", program.ops)], fixtures_dir, iverilog_command, vvp_command
    )

    assert [r.passed for r in check_reads(program.ops, run.observed)] == [True] * program.reads
    assert run.committed[-1] == written
    _assert_written_values_only(program, run)


# --- held values on the RTL ----------------------------------------------------------------------


def _held_chain() -> tuple:
    """WRITE registers of every kind: SIB-gated (w), always-on at the top level (ctl), a mux's
    leaf arm (arm_w), always-on in the mux's other arm (arm_aon), and in sib_s's segment a
    SIB-gated one (t) beside an always-on one (seg). READ registers beside them, aon_r always
    on at the top level."""
    return (
        SibNode("sib_w", _write("w", 0, 1)),
        _write("ctl", 2, 3, 4),
        ScanMuxNode("mux_m", 2, arms=(
            ScanArm((1,), instrument=_write("arm_w", 5, 6)),
            ScanArm((2,), nested=(_write("arm_aon", 7, 8), SibNode("sib_q", _read("q", 1, 1)))),
        )),
        SibNode("sib_s", None, nested=(
            SibNode("sib_t", _write("t", 9, 10)),
            _write("seg", 11, 12, 13),
            SibNode("sib_u", _read("u", 2, 0b10)),
        )),
        _read("aon_r", 2, 0b01),
    )


# The targets after the held register's write, in this order, three times over. t, u and seg
# are under sib_s and the others aren't, so sib_s closes and opens again in between.
_RETARGETS = ["w", "t", "arm_w", "u", "arm_aon", "seg", "q", "ctl", "aon_r"]


@pytest.fixture(scope="module")
def held_design(fixtures_dir, yosys_command) -> _Design:
    return _insert(fixtures_dir, yosys_command, _held_chain())


def _write_then_retarget(design: _Design, held: str, value: int) -> _Program:
    """Write ``value`` into ``held``, then each of _RETARGETS but ``held``, three times over: a
    WRITE register written a value that changes every time, a READ register read. Then read
    ``held`` back."""
    widths = {instrument.name: instrument.width for instrument in _writes(design.graph)}
    captures = {
        instrument.name: instrument.capture_value
        for instrument in iter_instruments(design.graph.chain)
    }
    program = _Program(design)
    program.apply(held, write=value)
    for turn in range(3):
        for k, name in enumerate(_RETARGETS):
            if name == held:
                continue
            if name in widths:
                program.apply(name, write=1 + (turn + k) % ((1 << widths[name]) - 1))
            else:
                program.apply(name, read=captures[name])
    program.apply(held, read=value)
    return program


@pytest.mark.parametrize(
    ("held", "value"), [("ctl", 0b101), ("seg", 0b011)], ids=["top_level", "in_a_sibs_segment"]
)
def test_a_written_always_on_register_keeps_its_signal_through_other_targets(
    held, value, held_design, fixtures_dir, iverilog_command, vvp_command
):
    """ctl commits on every Update-DR of a network scan, seg on every one that keeps sib_s
    open: other targets' opening rounds and payload scans, SIB-gated, in a mux arm and always
    on. Each of them shifts the register's held value back in, so once written its signal never
    changes again, on any cycle, while every other WRITE register is written three times."""
    program = _write_then_retarget(held_design, held, value)

    run = _cross_simulate(
        held_design, [("ops", program.ops)], fixtures_dir, iverilog_command, vvp_command
    )

    shows = program.applies[0][2] + 1  # the first row after the write's Update-DR
    assert {row[held] for row in run.committed[:shows]} == {0}
    assert {row[held] for row in run.committed[shows:]} == {value}
    for name in run.committed[-1]:
        if name != held:
            assert len({row[name] for row in run.committed}) == 4, name  # 0, then three writes
    assert [r.passed for r in check_reads(program.ops, run.observed)] == [True] * program.reads
    _assert_written_values_only(program, run)
    updates = sum(sample.tap[4] for sample in run.samples[shows:])
    assert updates > 3 * len(_RETARGETS)


# --- several instruments in one iApply -----------------------------------------------------------

# One value per WRITE register of _held_chain, in the order they are queued: arm_w and arm_aon are
# on different arms of mux_m, so the apply takes two payload scans, the first for arm_w and the
# rest, the second for arm_aon.
_TOGETHER = {"t": 0b01, "arm_w": 0b10, "ctl": 0b101, "arm_aon": 0b11, "seg": 0b011, "w": 0b10}
_CAPTURED = {"u": 0b10, "q": 1, "aon_r": 0b01}  # what its READ registers capture


def _compared_bits(ops: list) -> int:
    return sum(bin(op.mask).count("1") for op in ops if isinstance(op, ShiftDR) and op.mask)


def test_one_apply_writes_every_register_and_one_reads_them_all_back(
    held_design, fixtures_dir, iverilog_command, vvp_command
):
    """Six WRITE registers, SIB-gated, always on and in both arms of a mux, written by one
    iApply, then read back by another together with the three READ registers. On the RTL every
    register's signal changes once, from 0 to the value written, and both scans that check the
    reads pass, with every register's bits compared."""
    program = _Program(held_design)
    program.apply_together(writes=_TOGETHER)
    read_ops = program.apply_together(reads={**_TOGETHER, **_CAPTURED})
    widths = {i.name: i.width for i in iter_instruments(held_design.graph.chain)}
    assert _compared_bits(read_ops) == sum(widths.values())

    run = _cross_simulate(
        held_design, [("ops", program.ops)], fixtures_dir, iverilog_command, vvp_command
    )

    assert [r.passed for r in check_reads(program.ops, run.observed)] == [True, True]
    assert run.committed[-1] == _TOGETHER
    for name, value in _TOGETHER.items():
        seen = [row[name] for row in run.committed]
        changes = [now for before, now in zip(seen, seen[1:]) if now != before]
        assert (seen[0], changes) == (0, [value]), name


@pytest.mark.parametrize("wrong", [*_TOGETHER, *_CAPTURED])
def test_one_wrong_value_among_the_reads_of_an_apply_fails_on_the_rtl(
    wrong, held_design, fixtures_dir, iverilog_command, vvp_command
):
    """The check above can fail, and for any of the instruments: up to 0.0.9 only the last one
    queued was compared."""
    expected = {**_TOGETHER, **_CAPTURED}
    expected[wrong] ^= 1
    program = _Program(held_design)
    program.apply_together(writes=_TOGETHER)
    program.apply_together(reads=expected)

    run = _cross_simulate(
        held_design, [("ops", program.ops)], fixtures_dir, iverilog_command, vvp_command
    )

    assert sorted(r.passed for r in check_reads(program.ops, run.observed)) == [False, True]


def test_without_held_values_the_rtl_shows_the_lost_value(
    monkeypatch, held_design, fixtures_dir, iverilog_command, vvp_command
):
    """The check above can fail: with the held values taken away (every compose_bits call
    without held, as the interpreter was before them) the RTL still matches the model, cycle by
    cycle, but the first Update-DR after ctl's write, the opening round for w, commits 0 into
    ctl, and its signal stays 0 until the read at the end, which fails: that scan captures the
    0 before its own Update-DR commits the interpreter's 0b101."""
    compose_bits = pdl_interpreter.compose_bits

    def compose_bits_without_held(*args, held=None, **kwargs):
        return compose_bits(*args, **kwargs)

    monkeypatch.setattr(pdl_interpreter, "compose_bits", compose_bits_without_held)
    program = _write_then_retarget(held_design, "ctl", 0b101)

    run = _cross_simulate(
        held_design, [("ops", program.ops)], fixtures_dir, iverilog_command, vvp_command
    )

    shows = program.applies[0][2] + 1
    update = next(row for row in range(shows, len(run.samples)) if run.samples[row].tap[4])
    last = program.applies[-1][2]
    assert {row["ctl"] for row in run.committed[shows : update + 1]} == {0b101}
    assert {row["ctl"] for row in run.committed[update + 1 : last + 1]} == {0}
    assert run.committed[last + 1]["ctl"] == 0b101
    assert check_reads(program.ops, run.observed)[-1].passed is False
    with pytest.raises(AssertionError, match="ctl changed from 0b101 to 0b0 "):
        _assert_written_values_only(program, run)


# --- the over-shift probe on raw TDO, no model ---------------------------------------------------

MARGIN = 8


def _probe_chain() -> tuple:
    """Always-on registers at both ends of the top-level chain, and in sib_h's segment one
    before a mux, one in the nested chain of the mux's arm 2 beside sib_q, and one after the
    mux."""
    return (
        _read("head_r", 2, 0b10),
        SibNode("sib_h", None, nested=(
            _write("seg_w", 0, 1, 2),
            ScanMuxNode("mux_a", 2, arms=(
                ScanArm((1,), instrument=_read("m1", 1, 1)),
                ScanArm((2,), nested=(
                    _read("arm_r", 3, 0b011), SibNode("sib_q", _read("q", 2, 0b01)),
                )),
            )),
            _read("after_mux_r", 1, 1),
        )),
        _write("tail_w", 3, 4),
    )


def test_the_overshift_sentinel_returns_after_the_layout_length(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """Model-free. The program opens sib_h and puts mux_a on arm 2 (reading arm_r), then
    writes seg_w and tail_w, each in one scan: their paths are open already. The probe of that
    configuration needs no opening round. Its path is head_r (2), seg_w (3), arm_r (3), sib_q's
    bit (1), mux_a's select register (2), after_mux_r (1), sib_h's bit (1) and tail_w (2): the
    sentinel fed first comes back at TDO after exactly those 15 bits, behind what the probe's
    Capture-DR loaded."""
    design = _insert(fixtures_dir, yosys_command, _probe_chain())
    program = _Program(design)
    program.apply("arm_r", read=0b011)
    program.apply("seg_w", write=0b101)
    program.apply("tail_w", write=0b10)
    opened = program.pdl._currently_open
    assert opened == {"sib_h": 1, "mux_a": 2}
    probe = build_overshift_ops(design.graph, opened, currently_open=opened, margin=MARGIN)
    assert len([op for op in probe if isinstance(op, ShiftDR)]) == 1
    ops = program.ops + probe

    rows, ranges = _rows([("ops", ops)])
    samples = _simulate(
        design, _RESET_LEAD_IN + rows, fixtures_dir, iverilog_command, vvp_command
    )[len(_RESET_LEAD_IN):]
    assert [r.passed for r in check_reads(ops, _rtl_tdo(samples, ranges))] == [True]

    start, bits = ranges[-1]
    length = layout_bit_length(design.graph, opened)
    assert length == 2 + 3 + 3 + 1 + 2 + 1 + 1 + 2
    assert bits == length + MARGIN
    raw = [sample.tap[5] for sample in samples[start : start + bits]]
    assert raw[length:] == bits_from_int(default_sentinel_pattern(MARGIN), MARGIN), raw
    # What the Capture-DR loaded, TDO end first: tail_w's 0b10 and sib_h's bit (open), then in
    # sib_h's segment after_mux_r's 1, mux_a's select register (2, bit 0 first), sib_q's bit
    # (closed), arm_r's 0b011 and seg_w's 0b101, then head_r's 0b10. Every register's last bit
    # comes first.
    assert raw[:length] == (
        [1, 0] + [1] + [1] + [0, 1] + [0] + [0, 1, 1] + [1, 0, 1] + [1, 0]
    ), raw


# --- a real signal, through capture_sync's synchronizer or not -----------------------------------


@pytest.mark.parametrize("sync", [True, False], ids=["capture_sync", "plain"])
def test_an_always_on_read_register_reads_a_real_signal(
    sync, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """status_r, always on in sib_h's segment, observes status_out[2:0], which is ctrl_in[2:0]
    one clock later, and ctl, always on at the top level, drives ctrl_in[2:0]. ctl is written
    while sib_h is closed, so by the time status_r is on the scan path the signal has been
    stable for longer than the synchronizer's two TCK edges, and every capture shows 0b011, the
    model's capture_value. Held values keep ctl, and so the signal, stable after that."""
    signal = tuple(SignalBinding("status_out", k) for k in range(3))
    chain = (
        _write("ctl", 0, 1, 2),
        SibNode("sib_h", None, nested=(
            _read("status_r", 3, 0b011, signal_bits=signal, capture_sync=sync),
            _write("seg_w", 4, 5),
        )),
    )
    design = _insert(fixtures_dir, yosys_command, chain)
    cells = design.netlist.to_json()["modules"][_TOP]["cells"]
    expected_type = "bc1_shift_only_sync" if sync else "bc1_shift_only"
    assert {cells[f"warptap_aon_status_r_inst_{k}"]["type"] for k in range(3)} == {expected_type}
    program = _Program(design)
    program.apply("ctl", write=0b011)
    program.wait(3)
    program.apply("status_r", read=0b011)
    program.apply("seg_w", write=0b10)
    program.apply("status_r", read=0b011)
    program.apply("ctl", read=0b011)
    program.apply("seg_w", read=0b10)

    run = _cross_simulate(
        design, [("ops", program.ops)], fixtures_dir, iverilog_command, vvp_command
    )

    assert [r.passed for r in check_reads(program.ops, run.observed)] == [True] * 4
    assert run.committed[-1] == {"ctl": 0b011, "seg_w": 0b10}
    assert {sample.status[-3:] for sample in run.samples[-20:]} == {"011"}


# --- chip_reset ----------------------------------------------------------------------------------


def test_a_chip_reset_clears_always_on_write_registers_until_a_scan_restores_them(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """With chip_reset, always-on WRITE registers are instrument_write_clr cells, cleared by a
    chip reset like every WRITE register, while the SIBs keep their state. The interpreter
    doesn't see it, the limit its docstring documents: its held values still say ctl = 0b101 and
    seg = 0b10, so the next scan through each register's live segment commits that value back.
    For ctl, at the top level, that is the first scan after the reset, x's opening round. For
    seg, in sib_h's segment, it is the first that keeps sib_h open, seg_r's payload scan: x's
    round closes sib_h and seg_r's opens it again, edges seg's cells don't commit on. Until
    then the RTL drives 0. The model, its WRITE cells cleared on the reset rows, matches the RTL
    on every cycle."""
    chain = (
        _write("ctl", 0, 1, 2),
        SibNode("sib_h", None, nested=(_write("seg", 3, 4), _read("seg_r", 2, 0b01))),
        SibNode("sib_x", _read("x", 2, 0b10)),
    )
    design = _insert(fixtures_dir, yosys_command, chain, chip_reset="rst_n")
    program = _Program(design)
    program.apply("ctl", write=0b101)
    program.apply("seg", write=0b10)
    split = len(program.ops)
    program.apply("x", read=0b10)
    program.apply("seg_r", read=0b01)
    program.apply("ctl", read=0b101)
    program.apply("seg", read=0b10)
    reset = [_IDLE] * 2 + [(0, 0, 1, 0)] * 2 + [_IDLE] * 4  # TAP idle in Run-Test/Idle
    segments = [("ops", program.ops[:split]), ("raw", reset), ("ops", program.ops[split:])]

    run = _cross_simulate(
        design, segments, fixtures_dir, iverilog_command, vvp_command, chip_reset=True
    )

    cleared = len(to_cycles(program.ops[:split])) + 2  # the first row rst_n is low
    assert run.committed[cleared - 1] == {"ctl": 0b101, "seg": 0b10}
    assert run.committed[cleared] == {"ctl": 0, "seg": 0}
    first_update = next(
        row for row in range(cleared, len(run.samples)) if run.samples[row].tap[4]
    )
    seg_r_payload = program.applies[3][2] + len(reset)
    assert program.applies[3][0] == "seg_r"
    assert {row["ctl"] for row in run.committed[cleared : first_update + 1]} == {0}
    assert {row["ctl"] for row in run.committed[first_update + 1 :]} == {0b101}
    assert {row["seg"] for row in run.committed[cleared : seg_r_payload + 1]} == {0}
    assert {row["seg"] for row in run.committed[seg_r_payload + 1 :]} == {0b10}
    assert [r.passed for r in check_reads(program.ops, run.observed)] == [True] * 4


# --- SAMPLE/PRELOAD in the EXTEST mode -----------------------------------------------------------


class _SamplePreloadTail:
    """SAMPLE/PRELOAD's data register in a TAP inserted with ``ijtag_access_opcode=None``, where
    tap_core puts the network's tail on TDO without the network being selected: every
    instrument cell captures (``capture_unselected``), the trailing run of top-level always-on
    registers shifts (``shift_unselected``), and nothing commits."""

    def __init__(self, network: SibNetworkRegister) -> None:
        self._network = network

    def capture(self) -> None:
        self._network.capture_unselected()

    def shift(self, tdi: int) -> int:
        return self._network.shift_unselected(tdi)

    def update(self) -> None:
        pass


_SAMPLE_BITS = 16
_SAMPLE_PATTERNS = (0b1011_0010_1110_0101, 0b0110_1101_0001_1011)

# Networks whose trailing run of top-level always-on registers follows a SIB, follows a mux, is
# the whole chain, or is empty; each with what the first SAMPLE/PRELOAD scan below shows at TDO,
# in order, worked out from the state _visit_every_instrument's program leaves.
_TAILS = {
    "after_a_sib": (
        (
            _write("w", 0, 1),
            SibNode("sib_a", _read("a", 2, 0b10)),
            _read("t1", 2, 0b01),
            _write("t2", 2, 3, 4),
        ),
        # t2's last commit (0b110) and t1's 0b01, last bit first, then the frozen bit of
        # sib_a, open since a was read, whatever TDI is.
        [1, 1, 0] + [0, 1] + [1] * 11,
    ),
    "after_a_selected_mux": (
        (
            ScanMuxNode("mux_a", 2, arms=(
                ScanArm((1,), instrument=_read("m1", 2, 0b01)),
                ScanArm((2,), instrument=_write("m2", 0, 1)),
            )),
            _read("t", 3, 0b011),
            _write("tw", 2, 3),
        ),
        # tw's 0b10 and t's 0b011, then bit 0 of mux_a's frozen select register: the read of
        # m2 left it on value 2.
        [1, 0] + [0, 1, 1] + [0] * 11,
    ),
    "all_always_on": (
        (_read("p", 2, 0b01), _write("q", 0, 1, 2), _read("r", 1, 1)),
        # The whole chain moves, fed by TDI: r's 1, q's 0b110 and p's 0b01, then the pattern
        # six bits late.
        [1] + [1, 1, 0] + [0, 1] + bits_from_int(_SAMPLE_PATTERNS[0], _SAMPLE_BITS)[:10],
    ),
    "none_after_the_last_sib": (
        (_write("w", 0, 1), _read("r", 2, 0b10), SibNode("sib_a", _read("a", 2, 0b01))),
        # Nothing after sib_a: its frozen bit, open, on every cycle.
        [1] * 16,
    ),
}


@pytest.mark.parametrize("shape", list(_TAILS))
def test_sample_preload_in_the_extest_mode_shifts_only_the_trailing_always_on_registers(
    shape, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """With ijtag_access_opcode=None, EXTEST selects the network and SAMPLE/PRELOAD puts its
    tail on TDO without selecting it: the SIBs and muxes hold still, and only the top-level
    always-on registers after the last of them move bits to TDO, fed by the frozen slot before
    them, or by TDI when the chain has nothing else. The RTL matches the model, with
    shift_unselected under SAMPLE/PRELOAD, on every cycle, and nothing commits: under EXTEST
    again every WRITE register reads back what was written before."""
    chain, sampled = _TAILS[shape]
    design = _insert(fixtures_dir, yosys_command, chain, ijtag_access_opcode=None)
    tap, reg = _network_model(design.graph, ijtag_access_opcode=None)
    tap.register_data_register(Instruction.SAMPLE_PRELOAD, _SamplePreloadTail(reg))
    program = _Program(design, preamble=_select(OPCODE_EXTEST))
    written = _visit_every_instrument(program, design.graph)
    sample_scan = len([op for op in program.ops if isinstance(op, (ShiftIR, ShiftDR))]) + 1
    program.ops += _select(OPCODE_SAMPLE_PRELOAD)
    for pattern in _SAMPLE_PATTERNS:
        program.ops += [
            GotoState(TapState.SHIFT_DR),
            ShiftDR(_SAMPLE_BITS, tdi=pattern),
            GotoState(TapState.RUN_TEST_IDLE),
        ]
    program.ops += _select(OPCODE_EXTEST)
    for instrument in iter_instruments(design.graph.chain):
        program.apply(instrument.name, read=written.get(instrument.name, instrument.capture_value))

    run = _cross_simulate(
        design, [("ops", program.ops)], fixtures_dir, iverilog_command, vvp_command,
        model=(tap, reg),
    )

    assert [r.passed for r in check_reads(program.ops, run.observed)] == [True] * program.reads
    assert run.committed[-1] == written
    _assert_written_values_only(program, run)
    assert bits_from_int(run.observed[sample_scan], _SAMPLE_BITS) == sampled
