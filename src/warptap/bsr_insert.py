"""Boundary-scan register insertion: the impure surgery phase (implementation_plan.md §7
Stage 3). Given a :class:`~warptap.bsr_plan.BsrPlan` for a target module, imports
``tap_core.v`` and the BC cell templates as hierarchical submodules (plan §4.2's "hand-author
once, capture as JSON" mechanism realized as ordinary Yosys submodule instantiation; see
``netlist.Netlist.add_module``'s docstring for why this is simpler than flattened cloning),
instantiates one cell per :class:`~warptap.bsr_plan.BsrCell`, stitches them into a single
shift chain, and wires the chain into ``tap_core``'s ``external_dr_tdo`` input.

BIDIR/BC_7 cells reuse the target design's own existing tri-state driver for their port
(``func_in``/enable), found by pattern-matching a ``$mux`` cell with one operand tied to the
constant ``"z"``: confirmed empirically that Yosys's default ``proc`` lowering of the standard
``assign io = enable ? drive_val : 1'bz;`` idiom produces exactly this shape, *not* a dedicated
``$tribuf`` cell (which only appears from passes this project's ingest pipeline doesn't run).

**Two-state plans** (``build_bsr_plan(output_style="two_state")``) are inserted by
:func:`_insert_two_state`: no tri-state driver, one ``bc2_output2`` cell per output bit with a
``bsr_mode_mux`` of its own on the pin, and the instruction decode in one ``bsr_decode``
module instead of gates in the design. Only such a design can carry an IJTAG network on the
same TAP (``insert_bsr``'s ``graph``): the network gets IJTAG_ACCESS, in the ``tap_core_access``
TAP, and EXTEST, SAMPLE and PRELOAD keep the boundary register.
"""

from __future__ import annotations

from pathlib import Path

from warptap.bsr_plan import BsrCell, BsrFunction, BsrPlan
from warptap.errors import WarptapError
from warptap.icl_model import InstrumentDirection, PhysicalGraph, iter_instruments
from warptap.netlist import Bit, Module, Netlist, PortInfo
from warptap.sib_insert import (
    _BC1_SHIFT_ONLY_SYNC,
    _INSTRUMENT_WRITE,
    _INSTRUMENT_WRITE_CLR,
    _SIB_CELL,
    _TCK_RESET_SYNC,
    SibInsertError,
    _chain_cells,
    _check_cell_names,
    _import_tap_core,
    _insert_chain,
)
from warptap.tap_model import (
    DEFAULT_TDO_DRIVE,
    IDCODE_VALUE,
    OPCODE_IJTAG_ACCESS,
    OPCODE_SAMPLE_PRELOAD,
    check_tdo_drive,
    idcode_value_error,
    ijtag_access_opcode_error,
    tap_core_parameters_error,
)
from warptap.tap_ports import TCK, TDI, TMS, TRST_N, TOP_LEVEL_JTAG_PORTS, add_tdo_pin
from warptap.yosys_io import ingest, ingest_with_params

_RTL_DIR = Path(__file__).resolve().parent / "rtl"

_TAP_CORE = "tap_core"
_TAP_CORE_ACCESS = "tap_core_access"
_BC1_SHIFT_ONLY = "bc1_shift_only"
_BC1_FULL = "bc1_full"
_BC7_BIDIR = "bc7_bidir"
_BC2_OUTPUT2 = "bc2_output2"
_MODE_MUX = "bsr_mode_mux"
_DECODE = "bsr_decode"


class BsrInsertError(WarptapError):
    """Raised when the target design's structure doesn't match what a Stage 3
    insertion step needs, e.g. no existing tri-state driver found for a bidir
    port, rather than guessing and silently emitting something wrong."""


def _tristate_driver(top_mod: Module, bit: Bit) -> tuple[str, int, Bit, Bit]:
    """Find the cell driving port bit ``bit`` through the standard
    ``assign io = enable ? drive_val : 1'bz;`` idiom: a ``$mux`` whose ``Y`` includes the bit
    (a multi-bit ``io`` is one wide ``$mux`` sharing its ``S``). Returns ``(cell name, lane
    of the bit in Y, drive value bit, enable bit)``. Raises :class:`BsrInsertError`,
    naming the bit, if no such driver is found or its polarity isn't the expected
    ``S ? B : A``-with-``A=="z"`` shape (any other shape is a real, distinct case
    this v1 doesn't attempt to guess at)."""
    for name, cell in top_mod.data.get("cells", {}).items():
        if cell.get("type") != "$mux":
            continue
        connections = cell.get("connections", {})
        y_bits = connections.get("Y", [])
        if bit not in y_bits:
            continue
        lane = y_bits.index(bit)
        a_bits, b_bits, s_bits = (
            connections.get("A", []),
            connections.get("B", []),
            connections.get("S", []),
        )
        if a_bits[lane] == "z":
            return name, lane, b_bits[lane], s_bits[0]  # Y = S ? B : z -- driven by B when S=1
        raise BsrInsertError(
            f"found a $mux driving bit {bit} but its 'z' operand isn't in "
            "the expected position (A) -- polarity not handled by this v1"
        )
    raise BsrInsertError(
        f"no existing tri-state driver ($mux with a 'z' operand) found for bit "
        f"{bit} -- bidir port insertion needs the design's own drive-value/"
        "enable signals to preserve, and none could be found"
    )


def _pad_port(cell: BsrCell) -> str:
    """The port a cell serves: a control cell is named for its pad's enable, ``<port>_oe``."""
    if cell.function is BsrFunction.CONTROL:
        return cell.port_name.removesuffix("_oe")
    return cell.port_name


def _find_existing_tristate_driver(top_mod: Module, bit: Bit) -> tuple[list[Bit], list[Bit]]:
    """:func:`_tristate_driver`'s drive value and enable, as ``([drive_value_bit],
    enable_bits)`` -- the enable bits are the driver's whole ``S``."""
    name, _lane, value, _enable = _tristate_driver(top_mod, bit)
    return [value], list(top_mod.data["cells"][name]["connections"]["S"])


def _bit_position(port: PortInfo, bit: int | None) -> int:
    """Where port bit ``bit`` (an HDL bit number, or None for a 1-bit port) sits in
    ``port.bits``."""
    if bit is None:
        if len(port.bits) != 1:
            raise BsrInsertError(
                f"a cell for port {port.name!r} names no bit, but the port is "
                f"{len(port.bits)} bits wide: build the plan with build_bsr_plan"
            )
        return 0
    index = bit - port.offset
    position = len(port.bits) - 1 - index if port.upto else index
    if not 0 <= position < len(port.bits):
        raise BsrInsertError(f"port {port.name!r} has no bit {bit}")
    return position

# Must match rtl/tap_core.v's own parameter defaults: v1 never overrides them on the
# hierarchical instance (plan §2: avoids an unverified per-instance-parameter-override
# JSON round-trip risk), so these are the actual values in effect, not just a convenient
# default to relax later.
DEFAULT_IR_WIDTH = 4
DEFAULT_OPCODE_EXTEST = 0b0000


def _import_template(netlist: Netlist, module_name: str, *, yosys_command: str | None) -> Module:
    rtl_path = _RTL_DIR / f"{module_name}.v"
    raw = ingest([rtl_path], module_name, yosys_command=yosys_command)
    mod = netlist.add_module(module_name, raw["modules"][module_name])
    # Each template is ingested standalone (its own `hierarchy -top <name>` run), so
    # Yosys marks it `(* top = 1 *)` in its own JSON. Only the actual target design's
    # top module should carry that marker once everything is merged into one netlist:
    # multiple "top" modules is misleading and a plausible source of confusion for
    # any later pass that doesn't pass an explicit `-top` override.
    mod.data.get("attributes", {}).pop("top", None)
    mod.set_module_attribute("keep_hierarchy", 1)
    mod.set_module_attribute("keep", 1)
    return mod


def insert_bsr(
    netlist: Netlist,
    top: str,
    plan: BsrPlan,
    *,
    ir_width: int = DEFAULT_IR_WIDTH,
    opcode_extest: int = DEFAULT_OPCODE_EXTEST,
    yosys_command: str | None = None,
    tdo_drive: str = DEFAULT_TDO_DRIVE,
    idcode_value: int = IDCODE_VALUE,
    graph: PhysicalGraph | None = None,
    ijtag_access_opcode: int = OPCODE_IJTAG_ACCESS,
    chip_reset: str | None = None,
    chip_reset_active_low: bool = True,
) -> None:
    """Insert a TAP + boundary-scan chain into ``netlist``'s ``top`` module,
    matching ``plan`` (from ``bsr_plan.build_bsr_plan``). Adds five new top-level
    JTAG ports (tck/tms/tdi/trst_n/tdo, plus tdo_oe with ``tdo_drive="enable_port"``).
    Every scanned port's *original* bits stay fully wired to whatever originally
    drove/read them: output3 pins get
    ``detach_port``-ed (the real pin becomes new bits driven through a tri-state
    buffer), but their old bits remain the cell's functional passthrough input, so
    normal-mode (``trst_n`` asserted) behavior is provably unchanged; see
    ``tests/test_bsr_insert_equivalence.py``. Each cell serves one port bit, so a
    multi-bit port is scanned bit by bit.

    The boundary register is the data register of EXTEST and SAMPLE/PRELOAD only: its cells
    capture, shift and update only under those two instructions, so a scan under IDCODE or
    BYPASS leaves the values a PRELOAD set, as IEEE 1149.1 requires of a register the
    instruction doesn't select.

    ``ir_width`` and ``opcode_extest`` must be ``rtl/tap_core.v``'s own, 4 and ``0b0000``
    (the module-level constants above): this function never changes them on the imported
    TAP, so any other value raises :class:`BsrInsertError` before the netlist is touched (the
    boundary register's decode would compare with a width or opcode the TAP never loads).

    ``tdo_drive`` says how the ``tdo`` pin is driven, exactly as for
    :func:`warptap.sib_insert.insert_sib_network`: ``"tristate"`` (the default, high
    impedance outside Shift-IR/Shift-DR), ``"low"`` (warptap 0.0.6's behavior) or
    ``"enable_port"`` (driven, plus a ``tdo_oe`` output for a pad cell). Anything else raises
    ValueError.

    ``idcode_value`` is the IDCODE the TAP reports, as for
    :func:`warptap.sib_insert.insert_sib_network`: a 32-bit value with bit 0 set, else
    :class:`BsrInsertError`. Give :func:`warptap.bsdl_emit.to_bsdl` the same value.

    A **two-state plan** is inserted without tri-state drivers: one cell per bit, each output's
    mode mux a cell of its own (``warptap_bsr_<n>_mode``), the instruction decode in
    ``warptap_bsr_decode``. Its ``graph`` (:func:`~warptap.sib_plan.build_sib_plan`) puts an
    IJTAG network on the same TAP, selected by IJTAG_ACCESS at ``ijtag_access_opcode`` alone,
    with the network's own instruction cells and ``chip_reset``/``chip_reset_active_low``, all
    as for :func:`~warptap.sib_insert.insert_sib_network`; describe the TAP to ``to_bsdl`` with
    ``ijtag_network=True`` and to ``TapConfig`` with ``has_boundary=True``. A three-state plan
    takes no ``graph``, and ``chip_reset`` needs one; a WRITE instrument can't drive a port the
    boundary register serves (exclude it from the plan). Each of these raises
    :class:`BsrInsertError` before the netlist is touched.
    """
    check_tdo_drive(tdo_drive)
    if problem := tap_core_parameters_error(ir_width, opcode_extest):
        raise BsrInsertError(problem)
    if problem := idcode_value_error(idcode_value):
        raise BsrInsertError(problem)
    if graph is not None and plan.output_style != "two_state":
        raise BsrInsertError(
            "an IJTAG network on the boundary register's TAP needs "
            "build_bsr_plan(output_style='two_state')"
        )
    if chip_reset is not None and graph is None:
        raise BsrInsertError(
            "chip_reset clears the IJTAG network's WRITE instruments: give a graph too"
        )
    if plan.output_style == "two_state":
        _insert_two_state(
            netlist, top, plan,
            tdo_drive=tdo_drive, idcode_value=idcode_value, graph=graph,
            ijtag_access_opcode=ijtag_access_opcode, chip_reset=chip_reset,
            chip_reset_active_low=chip_reset_active_low, yosys_command=yosys_command,
        )
        return
    top_mod = netlist.module(top)
    port_info_by_name = {p.name: p for p in top_mod.ports()}
    port_bits_by_name = {name: p.bits for name, p in port_info_by_name.items()}
    # ^ snapshot BEFORE any detach_port calls below, so output3 cells see each
    # port's ORIGINAL functional-drive bits, not a port added in this same pass.

    _import_tap_core(
        netlist, idcode_value=idcode_value, ijtag_access_opcode=None, yosys_command=yosys_command
    )
    _import_template(netlist, _BC1_SHIFT_ONLY, yosys_command=yosys_command)
    _import_template(netlist, _BC1_FULL, yosys_command=yosys_command)
    _import_template(netlist, _BC7_BIDIR, yosys_command=yosys_command)

    tck_bits = top_mod.add_port(TCK, "input")
    tms_bits = top_mod.add_port(TMS, "input")
    tdi_bits = top_mod.add_port(TDI, "input")
    trst_n_bits = top_mod.add_port(TRST_N, "input")
    tdo_connections = add_tdo_pin(top_mod, tdo_drive)

    # Allocated up front (bit IDs, not drivers) so the chain-building loop below can
    # reference them before tap_core itself is instantiated at the end, once the
    # chain's final `so`, tap_core's external_dr_tdo input, is actually known.
    tap_state_bits = top_mod.new_wire(4, name="warptap_tap_state")
    current_instruction_bits = top_mod.new_wire(ir_width, name="warptap_current_instruction")
    capture_dr_bits = top_mod.new_wire(1, name="warptap_capture_dr")
    shift_dr_bits = top_mod.new_wire(1, name="warptap_shift_dr")
    update_dr_bits = top_mod.new_wire(1, name="warptap_update_dr")

    extest_mode_bits = top_mod.new_wire(1, name="warptap_extest_mode")
    opcode_bits: list[Bit] = [str((opcode_extest >> i) & 1) for i in range(ir_width)]
    top_mod.add_cell(
        "warptap_extest_decode",
        "$eq",
        parameters={
            "A_SIGNED": 0, "B_SIGNED": 0,
            "A_WIDTH": ir_width, "B_WIDTH": ir_width, "Y_WIDTH": 1,
        },
        port_directions={"A": "input", "B": "input", "Y": "output"},
        connections={"A": current_instruction_bits, "B": opcode_bits, "Y": extest_mode_bits},
    )

    # tap_core raises capture_dr/shift_dr/update_dr in every DR scan, whatever the
    # instruction (its header says so): the cells get them only while EXTEST or SAMPLE/PRELOAD,
    # the instructions whose data register this chain is, is the current instruction.
    sample_preload_bits = top_mod.new_wire(1, name="warptap_sample_preload_mode")
    sample_preload_opcode: list[Bit] = [
        str((OPCODE_SAMPLE_PRELOAD >> i) & 1) for i in range(ir_width)
    ]
    top_mod.add_cell(
        "warptap_sample_preload_decode",
        "$eq",
        parameters={
            "A_SIGNED": 0, "B_SIGNED": 0,
            "A_WIDTH": ir_width, "B_WIDTH": ir_width, "Y_WIDTH": 1,
        },
        port_directions={"A": "input", "B": "input", "Y": "output"},
        connections={
            "A": current_instruction_bits, "B": sample_preload_opcode, "Y": sample_preload_bits,
        },
    )
    selected_bits = top_mod.new_wire(1, name="warptap_bsr_selected")
    top_mod.add_cell(
        "warptap_bsr_select",
        "$or",
        parameters={"A_SIGNED": 0, "B_SIGNED": 0, "A_WIDTH": 1, "B_WIDTH": 1, "Y_WIDTH": 1},
        port_directions={"A": "input", "B": "input", "Y": "output"},
        connections={"A": extest_mode_bits, "B": sample_preload_bits, "Y": selected_bits},
    )
    gated: dict[str, list[Bit]] = {}
    for strobe, raw_bits in (
        ("capture_dr", capture_dr_bits), ("shift_dr", shift_dr_bits), ("update_dr", update_dr_bits)
    ):
        gated[strobe] = top_mod.new_wire(1, name=f"warptap_bsr_{strobe}")
        top_mod.add_cell(
            f"warptap_bsr_{strobe}_gate",
            "$and",
            parameters={"A_SIGNED": 0, "B_SIGNED": 0, "A_WIDTH": 1, "B_WIDTH": 1, "Y_WIDTH": 1},
            port_directions={"A": "input", "B": "input", "Y": "output"},
            connections={"A": raw_bits, "B": selected_bits, "Y": gated[strobe]},
        )
    # The cells below take these; tap_core's own outputs drive the raw wires.
    cell_capture_bits, cell_shift_bits, cell_update_bits = (
        gated["capture_dr"], gated["shift_dr"], gated["update_dr"]
    )

    prev_so: list[Bit] = tdi_bits
    control_pin_out: dict[int, list[Bit]] = {}  # cell_number -> that control cell's pin_out
    control_instance_by_number: dict[int, str] = {}  # cell_number -> its own instance name

    # A control cell is stitched *before* the output3/bidir cell it pairs with (plan
    # ordering), but a bidir pairing's func_in is the port's own pre-existing enable
    # signal, only discoverable once the paired cell is reached and its tri-state
    # driver is searched for. Look ahead once so the control cell's own add_cell call
    # can wire a harmless placeholder now and know to expect a real reconnect later,
    # rather than guessing the pairing's shape mid-loop.
    paired_function_by_control_number = {
        c.disable_cell_index: c.function for c in plan.cells if c.disable_cell_index is not None
    }

    detached_pins: dict[str, list[Bit]] = {}

    def _real_pin(port_name: str) -> list[Bit]:
        """The port's bits as the pin itself, detached from the design's own driver the first
        time one of its output3/bidir cells asks: detaching again would strand the bits the
        earlier cells' tri-state buffers drive."""
        if port_name not in detached_pins:
            top_mod.detach_port(port_name)  # the old bits stay alive via port_bits_by_name
            detached_pins[port_name] = top_mod.port_bits(port_name)
        return detached_pins[port_name]

    for cell in plan.cells:
        instance_name = f"warptap_bsr_{cell.cell_number}"
        cell_attrs = {
            "warptap_bsr_cell_number": cell.cell_number,
            "warptap_bsr_port_name": cell.port_name,
        }
        if cell.function is not BsrFunction.CONTROL:
            position = _bit_position(port_info_by_name[cell.port_name], cell.bit)

        if cell.function is BsrFunction.INPUT:
            so_bits = top_mod.new_wire(1, name=f"{instance_name}_so")
            top_mod.add_cell(
                instance_name,
                _BC1_SHIFT_ONLY,
                port_directions={
                    "pi": "input", "si": "input", "so": "output",
                    "capture_dr": "input", "shift_dr": "input",
                    "tck": "input", "trst_n": "input",
                },
                connections={
                    "pi": [port_bits_by_name[cell.port_name][position]],
                    "si": prev_so, "so": so_bits,
                    "capture_dr": cell_capture_bits, "shift_dr": cell_shift_bits,
                    "tck": tck_bits, "trst_n": trst_n_bits,
                },
                attributes=cell_attrs,
            )
            top_mod.set_keep(cell_name=instance_name)
            prev_so = so_bits

        elif cell.function is BsrFunction.CONTROL:
            so_bits = top_mod.new_wire(1, name=f"{instance_name}_so")
            pin_out_bits = top_mod.new_wire(1, name=f"{instance_name}_pin_out")
            paired_function = paired_function_by_control_number.get(cell.cell_number)
            # v1: plain output3 pairing has no pre-existing output-enable signal to
            # preserve, so func_in is the fixed constant 1 (stated explicitly, not
            # assumed). A bidir pairing DOES have one (the port's own original
            # enable) but it isn't known yet: wire the same harmless placeholder
            # and let the BIDIR branch below reconnect it once found.
            func_in_connection: list[Bit] = ["1"]
            top_mod.add_cell(
                instance_name,
                _BC1_FULL,
                port_directions={
                    "func_in": "input", "si": "input", "so": "output", "pin_out": "output",
                    "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
                    "extest_mode": "input", "tck": "input", "trst_n": "input",
                },
                connections={
                    "func_in": func_in_connection,
                    "si": prev_so, "so": so_bits, "pin_out": pin_out_bits,
                    "capture_dr": cell_capture_bits, "shift_dr": cell_shift_bits,
                    "update_dr": cell_update_bits, "extest_mode": extest_mode_bits,
                    "tck": tck_bits, "trst_n": trst_n_bits,
                },
                attributes=cell_attrs,
            )
            top_mod.set_keep(cell_name=instance_name)
            prev_so = so_bits
            control_pin_out[cell.cell_number] = pin_out_bits
            if paired_function is BsrFunction.BIDIR:
                control_instance_by_number[cell.cell_number] = instance_name

        elif cell.function is BsrFunction.OUTPUT3:
            # The old bit, still fully driven by the design, and the real pin bit, now free.
            func_in_bits = [port_bits_by_name[cell.port_name][position]]
            new_pin_bits = [_real_pin(cell.port_name)[position]]
            so_bits = top_mod.new_wire(1, name=f"{instance_name}_so")
            cell_pin_out_bits = top_mod.new_wire(1, name=f"{instance_name}_pin_out")
            top_mod.add_cell(
                instance_name,
                _BC1_FULL,
                port_directions={
                    "func_in": "input", "si": "input", "so": "output", "pin_out": "output",
                    "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
                    "extest_mode": "input", "tck": "input", "trst_n": "input",
                },
                connections={
                    "func_in": func_in_bits,
                    "si": prev_so, "so": so_bits, "pin_out": cell_pin_out_bits,
                    "capture_dr": cell_capture_bits, "shift_dr": cell_shift_bits,
                    "update_dr": cell_update_bits, "extest_mode": extest_mode_bits,
                    "tck": tck_bits, "trst_n": trst_n_bits,
                },
                attributes=cell_attrs,
            )
            top_mod.set_keep(cell_name=instance_name)
            en_bits = control_pin_out[cell.disable_cell_index]
            top_mod.add_cell(
                f"{instance_name}_tribuf",
                "$tribuf",
                parameters={"WIDTH": 1},
                port_directions={"A": "input", "EN": "input", "Y": "output"},
                connections={"A": cell_pin_out_bits, "EN": en_bits, "Y": new_pin_bits},
            )
            prev_so = so_bits

        elif cell.function is BsrFunction.BIDIR:
            old_bit = port_bits_by_name[cell.port_name][position]
            func_in_bits, orig_enable_bits = _find_existing_tristate_driver(top_mod, old_bit)
            new_pin_bits = [_real_pin(cell.port_name)[position]]  # the real pin, now free
            so_bits = top_mod.new_wire(1, name=f"{instance_name}_so")
            cell_pin_out_bits = top_mod.new_wire(1, name=f"{instance_name}_pin_out")
            top_mod.add_cell(
                instance_name,
                _BC7_BIDIR,
                port_directions={
                    "pin_in": "input", "func_in": "input", "si": "input", "so": "output",
                    "pin_out": "output", "capture_dr": "input", "shift_dr": "input",
                    "update_dr": "input", "extest_mode": "input",
                    "tck": "input", "trst_n": "input",
                },
                connections={
                    "pin_in": new_pin_bits,  # always observes the real pin, drive-direction aside
                    "func_in": func_in_bits,
                    "si": prev_so, "so": so_bits, "pin_out": cell_pin_out_bits,
                    "capture_dr": cell_capture_bits, "shift_dr": cell_shift_bits,
                    "update_dr": cell_update_bits, "extest_mode": extest_mode_bits,
                    "tck": tck_bits, "trst_n": trst_n_bits,
                },
                attributes=cell_attrs,
            )
            top_mod.set_keep(cell_name=instance_name)

            # Fix up the paired control cell's func_in, now that the port's own
            # original enable signal is known -- normal-mode (non-EXTEST) drive
            # behavior must keep matching the design's own original enable, not a
            # constant, unlike a plain output3 pairing (plan §3 step 6).
            control_instance = control_instance_by_number[cell.disable_cell_index]
            top_mod.connect(control_instance, "func_in", orig_enable_bits)

            en_bits = control_pin_out[cell.disable_cell_index]
            top_mod.add_cell(
                f"{instance_name}_tribuf",
                "$tribuf",
                parameters={"WIDTH": 1},
                port_directions={"A": "input", "EN": "input", "Y": "output"},
                connections={"A": cell_pin_out_bits, "EN": en_bits, "Y": new_pin_bits},
            )
            prev_so = so_bits

        else:
            raise NotImplementedError(f"bsr_insert.py does not yet handle {cell.function}")

    top_mod.add_cell(
        "warptap_tap_core",
        _TAP_CORE,
        port_directions={
            "tck": "input", "tms": "input", "tdi": "input", "trst_n": "input",
            **dict.fromkeys(tdo_connections, "output"),
            "tap_state": "output", "current_instruction": "output",
            "capture_dr": "output", "shift_dr": "output", "update_dr": "output",
            "external_dr_tdo": "input",
        },
        connections={
            "tck": tck_bits, "tms": tms_bits, "tdi": tdi_bits, "trst_n": trst_n_bits,
            **tdo_connections, "tap_state": tap_state_bits,
            "current_instruction": current_instruction_bits,
            "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
            "update_dr": update_dr_bits,
            "external_dr_tdo": prev_so,  # the chain's final `so`: "wire into the TAP's DR mux"
        },
    )
    top_mod.set_keep(cell_name="warptap_tap_core")


def _import_specialized(
    netlist: Netlist,
    module_name: str,
    chparams: dict[str, int],
    *,
    yosys_command: str | None,
) -> None:
    """``rtl/<module_name>.v`` with ``chparams`` baked in (none: the plain
    :func:`_import_template`), keeping its name."""
    if not chparams:
        _import_template(netlist, module_name, yosys_command=yosys_command)
        return
    raw = ingest_with_params(
        [_RTL_DIR / f"{module_name}.v"], module_name, chparams, yosys_command=yosys_command
    )
    mod = netlist.add_module(module_name, raw["modules"][module_name])
    mod.data.get("attributes", {}).pop("top", None)
    mod.set_module_attribute("keep_hierarchy", 1)
    mod.set_module_attribute("keep", 1)


def _check_two_state(
    netlist: Netlist,
    top: str,
    plan: BsrPlan,
    *,
    graph: PhysicalGraph | None,
    ijtag_access_opcode: int,
    chip_reset: str | None,
) -> None:
    """Everything a two-state insertion refuses, before the netlist is touched."""
    top_mod = netlist.module(top)
    ports = {p.name: p for p in top_mod.ports()}
    taken = [name for name in TOP_LEVEL_JTAG_PORTS if name in ports]
    if taken:
        raise BsrInsertError(f"{top!r} already has port(s) {taken}: it has a TAP")
    if not plan.cells:
        raise BsrInsertError(f"the plan has no cells: {top!r} has no pin to scan")
    direction_of = {
        BsrFunction.INPUT: "input",
        BsrFunction.CLOCK: "input",
        BsrFunction.OUTPUT2: "output",
        BsrFunction.CONTROL: "inout",
        BsrFunction.BIDIR: "inout",
    }
    for cell in plan.cells:
        if cell.function not in direction_of:
            raise BsrInsertError(
                f"a two-state plan has no {cell.function.value} cell "
                f"(cell {cell.cell_number})"
            )
        # A control cell is named for the pad's enable ("<port>_oe"), not the port.
        port_name = _pad_port(cell)
        if port_name not in ports:
            raise BsrInsertError(f"{top!r} has no port {port_name!r} for a cell")
        port = ports[port_name]
        if port.direction != direction_of[cell.function]:
            raise BsrInsertError(
                f"cell {cell.cell_number} is an {cell.function.value} cell for the "
                f"{port.direction} port {port.name!r}"
            )
        position = _bit_position(port, cell.bit)
        if cell.function is BsrFunction.BIDIR:
            # The design's own tri-state driver is kept, fed through the register: it has
            # to be one this insertion can find (raises, naming the bit).
            _tristate_driver(top_mod, port.bits[position])
    if chip_reset is not None:
        reset = ports.get(chip_reset)
        if reset is None or reset.direction != "input" or len(reset.bits) != 1:
            raise BsrInsertError(f"chip_reset {chip_reset!r} is not a single-bit input of {top!r}")
    if graph is None:
        return
    if problem := ijtag_access_opcode_error(ijtag_access_opcode):
        raise BsrInsertError(problem)
    boundary_cells = [
        (f"warptap_bsr_{cell.cell_number}{suffix}", f"boundary cell {cell.cell_number}")
        for cell in plan.cells
        for suffix in ("", "_mode", "_drive")
    ]
    try:
        _check_cell_names(
            [
                ("warptap_bsr_decode", "the instruction decode"),
                ("warptap_tap_core", "the TAP controller"),
                ("warptap_chip_reset_invert", "the chip reset inverter"),
                ("warptap_chip_reset_sync", "the chip reset synchronizer"),
                *boundary_cells,
                *_chain_cells(graph.chain),
            ]
        )
    except SibInsertError as exc:
        raise BsrInsertError(str(exc)) from exc
    served = {cell.port_name for cell in plan.cells}
    for instrument in iter_instruments(graph.chain):
        if instrument.direction is not InstrumentDirection.WRITE:
            continue
        for binding in instrument.signal_bits:
            if binding.port_name in served:
                raise BsrInsertError(
                    f"WRITE instrument {instrument.name!r} drives port {binding.port_name!r}, "
                    "which the boundary register serves: exclude that port from the plan"
                )


def _insert_two_state(
    netlist: Netlist,
    top: str,
    plan: BsrPlan,
    *,
    tdo_drive: str,
    idcode_value: int,
    graph: PhysicalGraph | None,
    ijtag_access_opcode: int,
    chip_reset: str | None,
    chip_reset_active_low: bool,
    yosys_command: str | None,
) -> None:
    """:func:`insert_bsr` for a two-state plan (see the module docstring)."""
    _check_two_state(
        netlist, top, plan, graph=graph, ijtag_access_opcode=ijtag_access_opcode,
        chip_reset=chip_reset,
    )
    top_mod = netlist.module(top)
    port_info_by_name = {p.name: p for p in top_mod.ports()}
    # Before any detach_port: an output cell's mux and a READ instrument see the design's
    # own drive.
    port_bits_by_name = {name: p.bits for name, p in port_info_by_name.items()}

    tap_core = _TAP_CORE if graph is None else _TAP_CORE_ACCESS
    if graph is None:
        _import_tap_core(
            netlist, idcode_value=idcode_value, ijtag_access_opcode=None,
            yosys_command=yosys_command,
        )
    else:
        chparams: dict[str, int] = {}
        if idcode_value != IDCODE_VALUE:
            chparams["IDCODE_VALUE"] = idcode_value
        if ijtag_access_opcode != OPCODE_IJTAG_ACCESS:
            chparams["OPCODE_IJTAG_ACCESS"] = ijtag_access_opcode
        _import_specialized(netlist, tap_core, chparams, yosys_command=yosys_command)
    _import_template(netlist, _BC1_SHIFT_ONLY, yosys_command=yosys_command)
    _import_template(netlist, _BC2_OUTPUT2, yosys_command=yosys_command)
    _import_template(netlist, _MODE_MUX, yosys_command=yosys_command)
    decode_params = (
        {"OPCODE_IJTAG_ACCESS": ijtag_access_opcode}
        if graph is not None and ijtag_access_opcode != OPCODE_IJTAG_ACCESS
        else {}
    )
    _import_specialized(netlist, _DECODE, decode_params, yosys_command=yosys_command)
    if graph is not None:
        _import_template(netlist, _SIB_CELL, yosys_command=yosys_command)
        _import_template(netlist, _INSTRUMENT_WRITE, yosys_command=yosys_command)
        if any(i.capture_sync for i in iter_instruments(graph.chain)):
            _import_template(netlist, _BC1_SHIFT_ONLY_SYNC, yosys_command=yosys_command)
        if chip_reset is not None:
            _import_template(netlist, _INSTRUMENT_WRITE_CLR, yosys_command=yosys_command)
            _import_template(netlist, _TCK_RESET_SYNC, yosys_command=yosys_command)

    tck_bits = top_mod.add_port(TCK, "input")
    tms_bits = top_mod.add_port(TMS, "input")
    tdi_bits = top_mod.add_port(TDI, "input")
    trst_n_bits = top_mod.add_port(TRST_N, "input")
    tdo_connections = add_tdo_pin(top_mod, tdo_drive)

    def wire(name: str, width: int = 1) -> list[Bit]:
        return top_mod.new_wire(width, name=f"warptap_{name}")

    tap_state_bits = wire("tap_state", 4)
    current_instruction_bits = wire("current_instruction", 4)
    capture_dr_bits = wire("capture_dr")
    shift_dr_bits = wire("shift_dr")
    update_dr_bits = wire("update_dr")
    extest_mode_bits = wire("extest_mode")
    bsr_capture_bits = wire("bsr_capture_dr")
    bsr_shift_bits = wire("bsr_shift_dr")
    bsr_update_bits = wire("bsr_update_dr")
    ijtag_select_bits = wire("ijtag_select")
    external_tdo_bits = wire("external_dr_tdo")

    prev_so: list[Bit] = tdi_bits
    detached_pins: dict[str, list[Bit]] = {}
    # An inout bit's design drive data and the net its control cell's mode mux drives (the
    # tri-state driver's enable), from its control cell to the bidir cell after it.
    pad_drive: dict[tuple[str, int], tuple[list[Bit], list[Bit]]] = {}
    for cell in plan.cells:
        name = f"warptap_bsr_{cell.cell_number}"
        attributes = {
            "warptap_bsr_cell_number": cell.cell_number,
            "warptap_bsr_port_name": cell.port_name,
        }
        port_name = _pad_port(cell)
        position = _bit_position(port_info_by_name[port_name], cell.bit)
        so_bits = top_mod.new_wire(1, name=f"{name}_so")
        # A clock's cell is an input's: capture and shift, nothing driven (BC_4).
        if cell.function in (BsrFunction.INPUT, BsrFunction.CLOCK):
            top_mod.add_cell(
                name,
                _BC1_SHIFT_ONLY,
                port_directions={
                    "pi": "input", "si": "input", "so": "output",
                    "capture_dr": "input", "shift_dr": "input",
                    "tck": "input", "trst_n": "input",
                },
                connections={
                    "pi": [port_bits_by_name[cell.port_name][position]],
                    "si": prev_so, "so": so_bits,
                    "capture_dr": bsr_capture_bits, "shift_dr": bsr_shift_bits,
                    "tck": tck_bits, "trst_n": trst_n_bits,
                },
                attributes=attributes,
            )
        else:
            pad = port_bits_by_name[port_name][position]
            if cell.function is BsrFunction.OUTPUT2:
                if cell.port_name not in detached_pins:
                    top_mod.detach_port(cell.port_name)
                    detached_pins[cell.port_name] = top_mod.port_bits(cell.port_name)
                # The cell captures the pin, which its mode mux drives: the design's drive,
                # or the cell's update stage under EXTEST.
                captured = muxed = [detached_pins[cell.port_name][position]]
                func_bits = [pad]
            elif cell.function is BsrFunction.CONTROL:
                # An inout pad: the design's own tri-state driver stays, but its enable and
                # data now come through the register, and it no longer reaches the pad.
                # The control cell holds the enable (and captures it where the driver reads
                # it); the bidir cell that follows holds the data and captures the pad.
                driver, lane, data_bit, enable_bit = _tristate_driver(top_mod, pad)
                top_mod.data["cells"][driver]["connections"]["Y"][lane] = top_mod.alloc_bit()
                captured = muxed = top_mod.new_wire(1, name=f"{name}_pin")
                func_bits = [enable_bit]
                pad_drive[(port_name, position)] = ([data_bit], muxed)
            else:  # BIDIR
                data_bits, enable_bits = pad_drive.pop((port_name, position))
                muxed = top_mod.new_wire(1, name=f"{name}_pin")
                captured, func_bits = [pad], data_bits
                top_mod.add_cell(
                    f"{name}_drive",
                    "$mux",
                    parameters={"WIDTH": 1},
                    port_directions={"A": "input", "B": "input", "S": "input", "Y": "output"},
                    connections={"A": ["z"], "B": muxed, "S": enable_bits, "Y": [pad]},
                )
            po_bits = top_mod.new_wire(1, name=f"{name}_po")
            top_mod.add_cell(
                name,
                _BC2_OUTPUT2,
                port_directions={
                    "pin": "input", "si": "input", "so": "output", "po": "output",
                    "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
                    "tck": "input", "trst_n": "input",
                },
                connections={
                    "pin": captured, "si": prev_so, "so": so_bits, "po": po_bits,
                    "capture_dr": bsr_capture_bits, "shift_dr": bsr_shift_bits,
                    "update_dr": bsr_update_bits, "tck": tck_bits, "trst_n": trst_n_bits,
                },
                attributes=attributes,
            )
            mux = f"{name}_mode"
            top_mod.add_cell(
                mux,
                _MODE_MUX,
                port_directions={
                    "func": "input", "test": "input", "mode": "input", "pin": "output",
                },
                connections={
                    "func": func_bits,
                    "test": po_bits, "mode": extest_mode_bits, "pin": muxed,
                },
                attributes={"warptap_bsr_mode_mux_of": cell.cell_number},
            )
            top_mod.set_keep(cell_name=mux)
        top_mod.set_keep(cell_name=name)
        prev_so = so_bits

    network_tail: list[Bit] = ["0"]
    if graph is not None:
        clr_n_bits: list[Bit] | None = None
        if chip_reset is not None:
            chip_rst_n_bits: list[Bit] = list(port_bits_by_name[chip_reset])
            if not chip_reset_active_low:
                inverted = top_mod.new_wire(1, name="warptap_chip_reset_n")
                top_mod.add_cell(
                    "warptap_chip_reset_invert",
                    "$not",
                    parameters={"A_SIGNED": 0, "A_WIDTH": 1, "Y_WIDTH": 1},
                    port_directions={"A": "input", "Y": "output"},
                    connections={"A": chip_rst_n_bits, "Y": inverted},
                )
                chip_rst_n_bits = inverted
            clr_n_bits = top_mod.new_wire(1, name="warptap_chip_reset_clr_n")
            top_mod.add_cell(
                "warptap_chip_reset_sync",
                _TCK_RESET_SYNC,
                port_directions={
                    "tck": "input", "trst_n": "input", "chip_rst_n": "input", "clr_n": "output",
                },
                connections={
                    "tck": tck_bits, "trst_n": trst_n_bits,
                    "chip_rst_n": chip_rst_n_bits, "clr_n": clr_n_bits,
                },
            )
            top_mod.set_keep(cell_name="warptap_chip_reset_sync")
        network_tail = _insert_chain(
            netlist, top_mod, graph.chain,
            entry_bits=tdi_bits, select_bits=ijtag_select_bits, commit_bits=ijtag_select_bits,
            tck_bits=tck_bits, trst_n_bits=trst_n_bits,
            capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits,
            update_dr_bits=update_dr_bits,
            port_bits_by_name=port_bits_by_name, detached_bits_by_port={},
            yosys_command=yosys_command,
            clr_n_bits=clr_n_bits,
        )

    top_mod.add_cell(
        "warptap_bsr_decode",
        _DECODE,
        port_directions={
            "current_instruction": "input", "capture_dr": "input", "shift_dr": "input",
            "update_dr": "input", "bsr_tdo": "input", "ijtag_tdo": "input",
            "extest_mode": "output", "bsr_capture_dr": "output", "bsr_shift_dr": "output",
            "bsr_update_dr": "output", "ijtag_select": "output", "external_dr_tdo": "output",
        },
        connections={
            "current_instruction": current_instruction_bits,
            "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
            "update_dr": update_dr_bits, "bsr_tdo": prev_so, "ijtag_tdo": network_tail,
            "extest_mode": extest_mode_bits, "bsr_capture_dr": bsr_capture_bits,
            "bsr_shift_dr": bsr_shift_bits, "bsr_update_dr": bsr_update_bits,
            "ijtag_select": ijtag_select_bits, "external_dr_tdo": external_tdo_bits,
        },
    )
    top_mod.set_keep(cell_name="warptap_bsr_decode")
    top_mod.add_cell(
        "warptap_tap_core",
        tap_core,
        port_directions={
            "tck": "input", "tms": "input", "tdi": "input", "trst_n": "input",
            **dict.fromkeys(tdo_connections, "output"),
            "tap_state": "output", "current_instruction": "output",
            "capture_dr": "output", "shift_dr": "output", "update_dr": "output",
            "external_dr_tdo": "input",
        },
        connections={
            "tck": tck_bits, "tms": tms_bits, "tdi": tdi_bits, "trst_n": trst_n_bits,
            **tdo_connections, "tap_state": tap_state_bits,
            "current_instruction": current_instruction_bits,
            "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
            "update_dr": update_dr_bits, "external_dr_tdo": external_tdo_bits,
        },
    )
    top_mod.set_keep(cell_name="warptap_tap_core")
