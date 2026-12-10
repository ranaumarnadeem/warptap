"""Observe-only boundary cells on clock and reset pins: ``build_bsr_plan(...,
observe_clocks=True)`` gives each clock bit a BC_4 cell, the chip reset an input cell like
any other, and ``build_integrity_program(..., reset_pins=...)`` samples both at both levels,
holding the reset asserted during every TRST and whenever a clock is moving."""

from __future__ import annotations

import copy

import pytest
from boundary_replay import replay
from bsdl_grammar import parse
from two_state_design import SPECS, TOP, load

from warptap.bsdl_emit import to_bsdl
from warptap.bsr_insert import insert_bsr
from warptap.bsr_plan import BsrFunction, build_bsr_plan
from warptap.icl_model import ModuleInstance, PhysicalGraph
from warptap.netlist import Netlist
from warptap.sib_plan import build_sib_plan
from warptap.tap_integrity import (
    TapConfig,
    TapIntegrityError,
    build_integrity_program,
    check_integrity,
)
from warptap.tap_model import OPCODE_IJTAG_ACCESS

RESETS = {"rst_n": 0}


def plan_for(netlist, **options):
    options.setdefault("output_style", "two_state")
    options.setdefault("observe_clocks", True)
    excluded = options.pop("excluded_ports", frozenset())
    return build_bsr_plan(
        netlist.module(TOP), clock_ports=frozenset({"clk"}), excluded_ports=excluded, **options
    )


@pytest.fixture(scope="module", params=[False, True], ids=["boundary", "boundary+ijtag"])
def design(request, fixtures_dir, yosys_command):
    """(netlist, plan, graph, root): ``two_state.v`` with every pin in the register, but
    ``mode_in`` when a WRITE instrument takes it over."""
    netlist = load(fixtures_dir, yosys_command)
    excluded = frozenset({"mode_in"}) if request.param else frozenset()
    plan = plan_for(netlist, excluded_ports=excluded)
    graph = root = None
    options = {}
    if request.param:
        graph, root = build_sib_plan(SPECS, top_name=TOP)
        options = {"graph": graph, "chip_reset": "rst_n"}
    insert_bsr(
        netlist, TOP, plan, tdo_drive="low", yosys_command=yosys_command, **options
    )
    return netlist, plan, graph, root


def program_for(design, **options):
    netlist, plan, graph, root = design
    tap = TapConfig(
        has_boundary=True,
        ijtag_access_opcode=None if graph is None else OPCODE_IJTAG_ACCESS,
    )
    options.setdefault("reset_pins", RESETS)
    return build_integrity_program(
        graph or PhysicalGraph(chain=()),
        root or ModuleInstance(name=TOP),
        tap=tap,
        boundary=plan,
        **options,
    )


def test_a_clock_gets_a_bc4_cell_and_the_reset_an_input_cell(fixtures_dir, yosys_command):
    netlist = load(fixtures_dir, yosys_command)
    plan = plan_for(netlist)
    first, second = plan.cells[0], plan.cells[1]
    assert (first.port_name, first.cell_type, first.function) == ("clk", "BC_4", BsrFunction.CLOCK)
    assert (second.port_name, second.cell_type, second.function) == (
        "rst_n", "BC_1", BsrFunction.INPUT,
    )
    assert plan.skipped_ports == []
    # Without it a clock is skipped, as before.
    plain = plan_for(netlist, observe_clocks=False)
    assert plain.skipped_ports == ["clk"]
    assert [c.port_name for c in plain.cells][:1] == ["rst_n"]


def test_it_is_refused_where_it_can_not_work(fixtures_dir, yosys_command):
    netlist = load(fixtures_dir, yosys_command)
    with pytest.raises(ValueError, match="two_state"):
        plan_for(netlist, output_style="three_state")
    with pytest.raises(ValueError, match="input"):
        build_bsr_plan(
            netlist.module(TOP), clock_ports=frozenset({"z"}), output_style="two_state",
            observe_clocks=True,
        )


def test_the_bsdl_declares_the_clock_cell(fixtures_dir, yosys_command):
    netlist = load(fixtures_dir, yosys_command)
    plan = plan_for(netlist)
    bsdl = parse(
        to_bsdl(
            TOP, tck_max_freq_hz=1e6, boundary=plan, ijtag_access_opcode=None, tdo_drive="low"
        )
    )
    cells = {(c.port, c.index): c for c in bsdl.boundary()}
    assert len(cells) == len(plan.cells)
    assert (cells[("clk", None)].cell, cells[("clk", None)].function) == ("BC_4", "clock")
    assert cells[("rst_n", None)].function == "input"
    assert bsdl.ports["clk"].mode == "in"


def test_the_program_holds_the_reset_while_a_clock_moves(design):
    program = program_for(design)
    names = [name for name, _start, _stop in program.test_ranges()]
    assert names[-2:] == ["boundary_clock_reset", "tms_reset"]
    columns = {p.port: p.value for p in program.pins if p.direction == "input"}
    clock, reset = columns["clk"], columns["rst_n"]
    moving = [k for k, v in enumerate(clock) if v == "1"]
    assert moving
    for k in moving:
        assert program.cycles[k].test == "boundary_clock_reset"
        before_and_after = reset[k - 1] + reset[k] + reset[k + 1]
        assert before_and_after == "000", k
    for k, cycle in enumerate(program.cycles):
        if not cycle.trst_n:
            assert reset[k] == "0", k  # asserted through every TRST
        elif cycle.test != "boundary_clock_reset":
            assert reset[k] == "1", (k, cycle.test)  # and released otherwise
    assert program.cycles[0].trst_n == 0


def test_the_inserted_design_passes_it(design, yosys_command, iverilog_command, vvp_command):
    netlist = design[0]
    program = program_for(design)
    tdo, pins = replay(
        netlist, TOP, program, yosys_command=yosys_command,
        iverilog_command=iverilog_command, vvp_command=vvp_command,
    )
    result = check_integrity(program, tdo, pins)
    assert result.passed, result.failures


@pytest.mark.parametrize("port", ["clk", "rst_n"])
@pytest.mark.parametrize("stuck", ["0", "1"])
def test_a_cell_that_does_not_see_its_pin_fails_it(
    design, port, stuck, yosys_command, iverilog_command, vvp_command
):
    netlist, plan = design[0], design[1]
    number = next(c.cell_number for c in plan.cells if c.port_name == port)
    broken = Netlist.from_json(copy.deepcopy(netlist.to_json()))
    broken.module(TOP).data["cells"][f"warptap_bsr_{number}"]["connections"]["pi"] = [stuck]
    program = program_for(design)
    tdo, pins = replay(
        broken, TOP, program, yosys_command=yosys_command,
        iverilog_command=iverilog_command, vvp_command=vvp_command,
    )
    result = check_integrity(program, tdo, pins)
    assert not result.passed, (port, stuck)


def test_reset_pins_must_name_input_cells(design):
    with pytest.raises(TapIntegrityError, match="nope"):
        program_for(design, reset_pins={"nope": 0})
    with pytest.raises(TapIntegrityError, match="y"):
        program_for(design, reset_pins={"y": 0})
