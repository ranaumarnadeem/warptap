"""Inout pads in a two-state boundary register (``build_bsr_plan(..., output_style="two_state")``):
a control cell and a bidirectional cell per bit, the design's own tri-state driver kept but fed
through the boundary register's mode muxes, and the pad -- the one net the design reads --
captured by the bidirectional cell whoever drives it. The integrity program drives the pad (a
``warptap-tck-program`` version 2 ``inout`` pin: ``value``, ``drive``, ``care``) wherever the
register has released it, and checks it wherever the register drives it."""

from __future__ import annotations

import copy
import json

import pytest
from bsdl_grammar import parse
from boundary_replay import replay
from inout_design import TOP, build, load, plan_for, top_cells

from warptap.bsdl_emit import to_bsdl
from warptap.bsr_model import TwoStateBoundaryRegister
from warptap.bsr_plan import BsrFunction
from warptap.icl_model import ModuleInstance, PhysicalGraph
from warptap.netlist import Netlist
from warptap.tap_integrity import (
    IntegrityProgram,
    TapConfig,
    build_integrity_program,
    check_integrity,
)


@pytest.fixture(scope="module")
def design(fixtures_dir, yosys_command):
    return build(fixtures_dir, yosys_command)


def program_for(design) -> IntegrityProgram:
    tap = TapConfig(has_boundary=True, ijtag_access_opcode=None)
    return build_integrity_program(
        PhysicalGraph(chain=()), ModuleInstance(name=TOP), tap=tap, boundary=design.plan
    )


def test_an_inout_gets_a_control_cell_and_a_bidir_cell(fixtures_dir, yosys_command):
    plan = plan_for(load(fixtures_dir, yosys_command))
    assert plan.output_style == "two_state"
    assert [(c.port_name, c.bit, c.function, c.cell_type) for c in plan.cells] == [
        ("a", 0, BsrFunction.INPUT, "BC_1"),
        ("a", 1, BsrFunction.INPUT, "BC_1"),
        ("oe", None, BsrFunction.INPUT, "BC_1"),
        ("pad_oe", None, BsrFunction.CONTROL, "BC_1"),
        ("pad", None, BsrFunction.BIDIR, "BC_7"),
        ("dq_oe", 0, BsrFunction.CONTROL, "BC_1"),
        ("dq", 0, BsrFunction.BIDIR, "BC_7"),
        ("dq_oe", 1, BsrFunction.CONTROL, "BC_1"),
        ("dq", 1, BsrFunction.BIDIR, "BC_7"),
        ("sensed", None, BsrFunction.OUTPUT2, "BC_2"),
    ]
    # A control cell comes right before the cell it enables.
    for cell in plan.cells:
        if cell.function is BsrFunction.BIDIR:
            assert cell.disable_cell_index == cell.cell_number - 1


def test_every_inout_bit_has_two_cells_two_mode_muxes_and_one_driver(design):
    cells = top_cells(design)
    by_type: dict[str, list[str]] = {}
    for name, cell in cells.items():
        by_type.setdefault(cell["type"], []).append(name)
    bits = [c for c in design.plan.cells if c.function is BsrFunction.BIDIR]
    controls = [c for c in design.plan.cells if c.function is BsrFunction.CONTROL]
    outputs = [c for c in design.plan.cells if c.function is BsrFunction.OUTPUT2]
    assert len(by_type["bc2_output2"]) == len(bits) + len(controls) + len(outputs)
    assert len(by_type["bsr_mode_mux"]) == len(bits) + len(controls) + len(outputs)
    ports = design.netlist.module(TOP).data["ports"]
    for cell in bits:
        position = 0 if cell.bit is None else cell.bit
        pad = ports[cell.port_name]["bits"][position]
        drivers = [
            name
            for name, c in cells.items()
            if c["type"] == "$mux" and pad in c["connections"]["Y"]
        ]
        # One tri-state driver per pad bit, which drives Z when the enable is 0: the design's
        # own driver no longer reaches the pad.
        assert len(drivers) == 1, (cell.port_name, drivers)
        driver = cells[drivers[0]]["connections"]
        assert driver["A"] == ["z"] and driver["Y"] == [pad]
        # The bidir cell captures the pad itself, whoever drives it.
        data = cells[f"warptap_bsr_{cell.cell_number}"]["connections"]
        assert data["pin"] == [pad]
        # Its mode mux feeds the driver's data, the control cell's its enable.
        data_mux = cells[f"warptap_bsr_{cell.cell_number}_mode"]["connections"]
        control_mux = cells[f"warptap_bsr_{cell.disable_cell_index}_mode"]["connections"]
        assert driver["B"] == data_mux["pin"]
        assert driver["S"] == control_mux["pin"]
        # The control cell captures the enable the pad is driven with, as an output cell
        # captures its pin.
        control = cells[f"warptap_bsr_{cell.disable_cell_index}"]["connections"]
        assert control["pin"] == control_mux["pin"]


def test_the_design_still_reads_the_pad(design):
    """No reader of the pad moved: the port's bits are what the design's logic reads."""
    data = design.netlist.module(TOP).data
    pad = data["ports"]["pad"]["bits"][0]
    readers = [
        name
        for name, c in data["cells"].items()
        if not name.startswith("warptap_")
        and pad in [b for p, bits in c["connections"].items() if p != "Y" for b in bits]
    ]
    assert readers, "nothing reads the pad"


def test_the_model_of_an_inout(fixtures_dir, yosys_command):
    plan = plan_for(load(fixtures_dir, yosys_command))
    pad_control, pad = (
        next(i for i, c in enumerate(plan.cells) if c.port_name == name)
        for name in ("pad_oe", "pad")
    )
    register = TwoStateBoundaryRegister(plan, core=0)
    # After a reset the register has released the pad: EXTEST doesn't drive it, so the
    # pad reads what the tester drives, and the bidir cell captures that.
    register.set_pad("pad", None, 1)
    register.capture(extest=True)
    assert register.drives(pad, extest=True) is False
    assert register.pin_value(pad, extest=True) == 1
    # Programmed to drive 0: the pad reads 0 whatever the tester does, the control cell
    # captures the enable.
    register._shift[pad_control] = 1
    register._shift[pad] = 0
    register.update()
    register.set_pad("pad", None, 1)
    assert register.drives(pad, extest=True) is True
    register.capture(extest=True)
    assert register._shift[pad_control] == 1
    assert register._shift[pad] == 0
    # Outside EXTEST the design's own enable and data are unknown to the model: its two
    # runs (core 0 and 1) disagree, so no bit that depends on them is a care bit.
    low, high = (TwoStateBoundaryRegister(plan, core=core) for core in (0, 1))
    for r in (low, high):
        r.set_pad("pad", None, 1)
    assert low.pin_value(pad, extest=False) != high.pin_value(pad, extest=False)
    assert low.pin_value(pad_control, extest=False) != high.pin_value(
        pad_control, extest=False
    )


def test_the_program_drives_and_checks_each_pad(design):
    program = program_for(design)
    data = program.to_json()
    count = len(program.cycles)
    assert data["version"] == 2
    inouts = [(p["port"], p["bit"]) for p in data["pins"] if p["direction"] == "inout"]
    assert inouts == [("pad", None), ("dq", 0), ("dq", 1)]
    for pin in data["pins"]:
        if pin["direction"] != "inout":
            assert "drive" not in pin
            continue
        assert all(len(pin[k]) == count for k in ("value", "drive", "care"))
        # The tester drives a pad only while the register has released it, and checks it
        # only while the register drives it: never both.
        assert not any(d == "1" and c == "1" for d, c in zip(pin["drive"], pin["care"]))
        driven = {v for v, d in zip(pin["value"], pin["drive"]) if d == "1"}
        checked = {v for v, c in zip(pin["value"], pin["care"]) if c == "1"}
        assert driven == {"0", "1"} and checked == {"0", "1"}, pin["port"]
        # Where neither, the value is 0.
        assert all(
            v == "0"
            for v, d, c in zip(pin["value"], pin["drive"], pin["care"])
            if d == "0" and c == "0"
        )


def test_the_program_reads_back_from_json(design):
    program = program_for(design)
    again = IntegrityProgram.from_json(json.loads(json.dumps(program.to_json())))
    assert again.to_json() == program.to_json()
    assert [(p.name, p.direction, p.drive) for p in again.pins] == [
        (p.name, p.direction, p.drive) for p in program.pins
    ]


def run(design, yosys_command, iverilog_command, vvp_command, netlist=None):
    program = program_for(design)
    tdo, pins = replay(
        netlist or design.netlist, TOP, program,
        yosys_command=yosys_command, iverilog_command=iverilog_command,
        vvp_command=vvp_command,
    )
    return check_integrity(program, tdo, pins)


def test_the_inserted_design_passes_its_program(
    design, yosys_command, iverilog_command, vvp_command
):
    result = run(design, yosys_command, iverilog_command, vvp_command)
    assert result.passed, result.failures
    assert result.compared > 200


def _mutations(design):
    """(name, edit) of single faults in an inout's hardware."""
    bidir = next(c for c in design.plan.cells if c.function is BsrFunction.BIDIR)
    data, control = bidir.cell_number, bidir.disable_cell_index
    driver = f"warptap_bsr_{data}_drive"
    assert top_cells(design)[driver]["connections"]["A"] == ["z"]

    def data_mux_swapped(cells):
        c = cells[f"warptap_bsr_{data}_mode"]["connections"]
        c["func"], c["test"] = c["test"], c["func"]

    def enable_mux_swapped(cells):
        c = cells[f"warptap_bsr_{control}_mode"]["connections"]
        c["func"], c["test"] = c["test"], c["func"]

    def enable_stuck_on(cells):
        cells[driver]["connections"]["S"] = ["1"]

    def enable_stuck_off(cells):
        cells[driver]["connections"]["S"] = ["0"]

    def captures_the_drive_not_the_pad(cells):
        mux = cells[f"warptap_bsr_{data}_mode"]["connections"]
        cells[f"warptap_bsr_{data}"]["connections"]["pin"] = mux["pin"]

    def control_captures_nothing_real(cells):
        cells[f"warptap_bsr_{control}"]["connections"]["pin"] = ["0"]

    return [
        ("data_mux_swapped", data_mux_swapped),
        ("enable_mux_swapped", enable_mux_swapped),
        ("enable_stuck_on", enable_stuck_on),
        ("enable_stuck_off", enable_stuck_off),
        ("captures_the_drive_not_the_pad", captures_the_drive_not_the_pad),
        ("control_captures_nothing_real", control_captures_nothing_real),
    ]


@pytest.mark.parametrize("index", range(6))
def test_a_broken_inout_fails_its_program(
    index, design, yosys_command, iverilog_command, vvp_command
):
    name, edit = _mutations(design)[index]
    broken = Netlist.from_json(copy.deepcopy(design.netlist.to_json()))
    edit(broken.module(TOP).data["cells"])
    result = run(design, yosys_command, iverilog_command, vvp_command, netlist=broken)
    assert not result.passed, name
    assert any(f.test.startswith("boundary") for f in result.failures), (name, result.failures)


def test_the_bsdl_declares_the_inouts(design):
    bsdl = parse(
        to_bsdl(
            TOP, tck_max_freq_hz=1e6, boundary=design.plan, ijtag_access_opcode=None,
            tdo_drive="low",
        )
    )
    assert bsdl.ports["pad"].mode == "inout"
    assert bsdl.ports["dq"].mode == "inout"
    cells = {(c.port, c.index, c.function): c for c in bsdl.boundary()}
    pad = cells[("pad", None, "bidir")]
    assert pad.cell == "BC_7" and pad.disable_result == "Z"
    control = next(c for c in bsdl.boundary() if c.number == pad.control)
    assert (control.port, control.function) == ("*", "control")
