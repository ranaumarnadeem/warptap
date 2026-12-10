"""Pure planning phase for boundary-scan register insertion (implementation_plan.md §7
Stage 3, §3.1). Walks a target module's top-level ports and produces an ordered list of
:class:`BsrCell` records: the ``(cell_number, cell_type, port_name, function, safe_value,
disable_cell_index)`` tuple §3.1 specifies, directly modeled on BSDL's own
``BOUNDARY_REGISTER`` attribute, plus the ``bit`` of a multi-bit port the cell serves. No Yosys
involved here; the impure surgery that actually inserts cells into a netlist lives in
``bsr_insert.py``.

**Cell numbers count from TDI.** Cell 0 is the first cell after TDI, the order the chain is
built in. BSDL numbers the other way, cell 0 nearest TDO;
:func:`warptap.bsdl_emit.to_bsdl` renumbers.

**Two output styles** (:data:`OUTPUT_STYLES`). ``"three_state"``, the default, gives each
output or inout bit a control cell and a driven cell, and the pin a tri-state driver.
``"two_state"`` gives each output bit one cell and no tri-state driver at all: the pin is
driven through a mode mux of its own, always. It suits a flow that can't hold tri-state
logic (a two-valued simulator, say), and it is the style a design with an IJTAG network on
the same TAP uses. An inout gets the same pair of cells (a control cell and a bidirectional
one) in either style, and the design's own tri-state driver is kept: in the two-state style it
is fed through the register's mode muxes, where the three-state style replaces it with a
``$tribuf`` of its own.
"""

from __future__ import annotations

import enum
from typing import NamedTuple

from warptap.netlist import Module


OUTPUT_STYLES = ("three_state", "two_state")


class BsrFunction(enum.Enum):
    INPUT = "input"
    OUTPUT2 = "output2"  # a two-state output: output_style="two_state"
    OUTPUT3 = "output3"
    CONTROL = "control"
    INTERNAL = "internal"  # reserved for BSDL-schema completeness; v1 never emits this
    CLOCK = "clock"  # a clock input's observe-only cell: observe_clocks=True
    BIDIR = "bidir"


class BsrCell(NamedTuple):
    cell_number: int
    cell_type: str  # "BC_1" | "BC_2" | "BC_4" (a clock) | "BC_7"; open: BC_8/9/10 deferred
    port_name: str  # a real top-level port name, or f"{port}_oe" for a control cell
    function: BsrFunction
    safe_value: int  # 0 or 1
    disable_cell_index: int | None  # the paired control cell's cell_number, else None
    # The HDL bit number of the port bit this cell serves (its paired output's, for a control
    # cell), as the port is declared: d[3] of ``input [3:0] d`` is 3. None for a 1-bit port.
    bit: int | None = None


class BsrPort(NamedTuple):
    """A top-level port as it was before insertion: its direction and declared range."""

    name: str
    direction: str  # "input" | "output" | "inout"
    width: int
    offset: int = 0  # the lowest HDL bit number
    upto: bool = False  # declared [lo:hi] rather than [hi:lo]

    @property
    def is_vector(self) -> bool:
        """Declared with a range: anything but a plain 1-bit ``input x``."""
        return self.width > 1 or self.offset != 0 or self.upto

    def hdl_bit(self, position: int) -> int:
        """The HDL bit number of the port's ``position``-th bit in Yosys order, which is the
        order of the value's integer bits: position 0 is the least significant."""
        return self.offset + (self.width - 1 - position if self.upto else position)

    def position(self, hdl_bit: int) -> int:
        """Inverse of :meth:`hdl_bit`."""
        index = hdl_bit - self.offset
        return self.width - 1 - index if self.upto else index


class BsrPlan(NamedTuple):
    cells: list[BsrCell]
    skipped_ports: list[str]  # excluded ports, never silently dropped: always echoed back
    # Every top-level port of the module the plan was built from, skipped ones included, in
    # declaration order: what a BSDL port list declares (:func:`warptap.bsdl_emit.to_bsdl`).
    ports: tuple[BsrPort, ...] = ()
    output_style: str = "three_state"  # one of OUTPUT_STYLES


def build_bsr_plan(
    module: Module,
    *,
    clock_ports: frozenset[str] = frozenset(),
    excluded_ports: frozenset[str] = frozenset(),
    output_style: str = "three_state",
    observe_clocks: bool = False,
) -> BsrPlan:
    """Walk ``module``'s top-level ports (declaration order; see ``Module.ports()``)
    and build the BSR cell list: one cell per input bit, and a control cell then a driven
    cell per output or inout bit. A multi-bit port gets cells for every bit, its least
    significant first, each with its HDL ``bit`` number.

    ``clock_ports``/``excluded_ports`` are explicit and mandatory to opt a port out
    of scanning: Yosys JSON gives no reliable "this is a clock" signal on a plain
    port, so nothing is inferred by name or heuristic (matches the project's
    "document limitations loudly" discipline). An excluded port gets no cell and no
    ``cell_number`` at all: a clock pin never has a shift-register position.

    Every port is handled by exactly one of: skip, or one of the three direction
    branches below. An unrecognized ``direction`` raises immediately rather than
    silently dropping the port, which is what actually guarantees no port goes
    unaccounted for (an *inline* completeness guarantee, not a separate post-hoc
    check; the latter would be dead code here, since this walk's own control flow
    already can't fall through without either skipping or emitting a cell for every
    port).

    ``safe_value`` is uniformly 0 in v1: under the mux polarity ``bsr_insert.py``
    wires (``pin_out = extest_mode ? po : func_in``, a control cell's ``pin_out``
    tied directly to its paired tri-state buffer's ``EN``, no inversion), ``po=0``
    on a control cell *is* the value that disables (Z-states) its paired driver,
    so the uniform-0 default is the safe one by construction, not by coincidence
    (see ``tests/test_bsr_plan.py``'s dedicated proof of this equivalence).

    Control cells are always emitted immediately before the output3/bidir cell they
    gate (``disable_cell_index == cell_number - 1``), matching the convention real
    BSDL files use (confirmed against a live-fetched Lattice ECP5 BSDL file): not
    an IEEE mandate, a de facto convention worth matching so warptap's own output
    looks normal to any real boundary-scan tool. Each bit of a multi-bit output gets its
    own control cell: an inout bus's bits can each have their own enable.

    With ``output_style="two_state"`` an output bit gets a single ``BC_2`` cell
    (:attr:`BsrFunction.OUTPUT2`) and no control cell; an inout bit still gets a control cell and
    a bidirectional ``BC_7`` cell. Anything not in :data:`OUTPUT_STYLES` raises ValueError.

    With ``observe_clocks`` a port in ``clock_ports`` (an input; two_state only) gets an
    observe-only ``BC_4`` cell per bit (:attr:`BsrFunction.CLOCK`) instead of being skipped:
    it captures the pin and drives nothing. IEEE 1149.1 asks every system pin to be at least
    observed. ``excluded_ports`` still leaves a port without a cell.
    """
    if output_style not in OUTPUT_STYLES:
        raise ValueError(
            f"output_style must be one of {', '.join(repr(s) for s in OUTPUT_STYLES)}, "
            f"got {output_style!r}"
        )
    two_state = output_style == "two_state"
    if observe_clocks and not two_state:
        raise ValueError("observe_clocks needs output_style='two_state'")
    observed = clock_ports - excluded_ports if observe_clocks else frozenset()
    skip = (clock_ports | excluded_ports) - observed
    cells: list[BsrCell] = []
    skipped: list[str] = []
    ports: list[BsrPort] = []
    cell_number = 0

    for port in module.ports():
        bsr_port = BsrPort(port.name, port.direction, len(port.bits), port.offset, port.upto)
        ports.append(bsr_port)
        if port.name in skip:
            skipped.append(port.name)
            continue
        if port.direction not in ("input", "output", "inout"):
            raise ValueError(
                f"port {port.name!r} has unrecognized direction {port.direction!r} "
                "(expected 'input', 'output', or 'inout')"
            )

        bits = (
            [bsr_port.hdl_bit(p) for p in range(bsr_port.width)] if bsr_port.is_vector else [None]
        )
        if port.name in observed and port.direction != "input":
            raise ValueError(f"clock port {port.name!r} is not an input: it can't be observed")
        for bit in bits:
            if port.name in observed:
                cells.append(
                    BsrCell(cell_number, "BC_4", port.name, BsrFunction.CLOCK, 0, None, bit)
                )
                cell_number += 1
                continue
            if port.direction == "input":
                cells.append(
                    BsrCell(cell_number, "BC_1", port.name, BsrFunction.INPUT, 0, None, bit)
                )
                cell_number += 1
                continue
            if two_state and port.direction == "output":
                cells.append(
                    BsrCell(cell_number, "BC_2", port.name, BsrFunction.OUTPUT2, 0, None, bit)
                )
                cell_number += 1
                continue
            control_number = cell_number
            cells.append(
                BsrCell(
                    control_number, "BC_1", f"{port.name}_oe", BsrFunction.CONTROL, 0, None, bit
                )
            )
            cell_number += 1
            driven_type = "BC_1" if port.direction == "output" else "BC_7"
            driven_function = BsrFunction.OUTPUT3 if port.direction == "output" else BsrFunction.BIDIR
            cells.append(
                BsrCell(
                    cell_number, driven_type, port.name, driven_function, 0, control_number, bit
                )
            )
            cell_number += 1

    return BsrPlan(
        cells=cells, skipped_ports=skipped, ports=tuple(ports), output_style=output_style
    )
