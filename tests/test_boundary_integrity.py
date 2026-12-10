"""The boundary-register part of the TAP integrity program (``build_integrity_program(...,
boundary=plan)``, a ``warptap-tck-program`` version 2 with pin drives and expectations),
played on the inserted RTL: a two-state boundary register alone, and with an IJTAG network
on the same TAP. A design broken in one place must fail it."""

from __future__ import annotations

import json

import pytest
from boundary_replay import replay
from two_state_design import SPECS, TOP, build

from warptap.icl_model import (
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
)
from warptap.tap_integrity import (
    IntegrityProgram,
    TapConfig,
    TapIntegrityError,
    build_integrity_program,
    check_integrity,
)
from warptap.tap_model import IDCODE_VALUE, OPCODE_IJTAG_ACCESS

BOUNDARY_TESTS = [
    "boundary_sample", "boundary_extest", "boundary_isolation", "boundary_hold",
    "boundary_reset",
]


def program_for(design, **tap_options) -> IntegrityProgram:
    graph = design.graph or PhysicalGraph(chain=())
    root = design.root or ModuleInstance(name=TOP)
    tap_options.setdefault(
        "ijtag_access_opcode", None if design.graph is None else OPCODE_IJTAG_ACCESS
    )
    tap = TapConfig(has_boundary=True, **tap_options)
    return build_integrity_program(graph, root, tap=tap, boundary=design.plan)


def run(design, program, yosys_command, iverilog_command, vvp_command, netlist=None):
    tdo, pins = replay(
        netlist or design.netlist, TOP, program,
        yosys_command=yosys_command, iverilog_command=iverilog_command,
        vvp_command=vvp_command,
    )
    return check_integrity(program, tdo, pins)


@pytest.fixture(scope="module", params=[False, True], ids=["boundary", "boundary+ijtag"])
def design(request, fixtures_dir, yosys_command):
    return build(fixtures_dir, yosys_command, network=request.param)


def test_the_program_has_the_boundary_tests_and_its_pins(design):
    program = program_for(design)
    names = [name for name, _start, _stop in program.test_ranges()]
    assert [n for n in names if n.startswith("boundary")] == BOUNDARY_TESTS
    assert names[-1] == "tms_reset"
    data = program.to_json()
    assert data["version"] == 2
    assert data["tap"]["has_boundary"] is True
    inputs = [(p["port"], p["bit"]) for p in data["pins"] if p["direction"] == "input"]
    outputs = [(p["port"], p["bit"]) for p in data["pins"] if p["direction"] == "output"]
    mode_in = [] if design.graph else [("mode_in", None)]
    assert inputs == [("a", 0), ("a", 1), ("b", None), *mode_in]
    assert outputs == [("y", 0), ("y", 1), ("z", None)]
    # Outputs are checked only while EXTEST drives them, and then at both values.
    for pin in data["pins"]:
        assert len(pin["value"]) == len(program.cycles)
        if pin["direction"] == "output":
            cared = {v for v, c in zip(pin["value"], pin["care"]) if c == "1"}
            assert cared == {"0", "1"}, pin["port"]
            assert pin["care"].count("0") > 0


def test_the_program_reads_back_from_json(design):
    program = program_for(design)
    again = IntegrityProgram.from_json(json.loads(json.dumps(program.to_json())))
    assert again.to_json() == program.to_json()
    assert again.tap == program.tap
    assert [p.name for p in again.pins] == [p.name for p in program.pins]


def test_the_inserted_design_passes_it(design, yosys_command, iverilog_command, vvp_command):
    result = run(design, program_for(design), yosys_command, iverilog_command, vvp_command)
    assert result.passed, result.failures
    assert result.compared > 200


def test_a_design_with_its_own_idcode_and_opcode_passes(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    design = build(
        fixtures_dir, yosys_command, network=True, idcode_value=0x0BADF00D,
        ijtag_access_opcode=0b0110,
    )
    program = program_for(design, idcode_value=0x0BADF00D, ijtag_access_opcode=0b0110)
    assert run(design, program, yosys_command, iverilog_command, vvp_command).passed
    # A program for the default opcode doesn't reach this TAP's network.
    default = program_for(design, idcode_value=0x0BADF00D)
    assert not run(design, default, yosys_command, iverilog_command, vvp_command).passed


def test_the_default_tristate_tdo_passes(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    design = build(fixtures_dir, yosys_command, tdo_drive="tristate")
    assert run(design, program_for(design), yosys_command, iverilog_command, vvp_command).passed


def _cells(netlist):
    return netlist.module(TOP).data["cells"]


def _mutations(design):
    """(name, edit) of single faults a boundary register can have in its wiring."""
    first_out = next(c.cell_number for c in design.plan.cells if c.function.value == "output2")
    cell = f"warptap_bsr_{first_out}"
    mux = f"{cell}_mode"

    def ungated_strobes(cells):
        # The cell takes tap_core's own strobes, which fire in every DR scan. (Ungating
        # the update alone changes nothing: the gated shift stage holds what the update
        # stage already has.)
        tap = cells["warptap_tap_core"]["connections"]
        for strobe in ("capture_dr", "shift_dr", "update_dr"):
            cells[cell]["connections"][strobe] = tap[strobe]

    def swapped_mux(cells):
        c = cells[mux]["connections"]
        c["func"], c["test"] = c["test"], c["func"]

    def mode_stuck_low(cells):
        cells[mux]["connections"]["mode"] = ["0"]

    def captures_the_design_not_the_pin(cells):
        cells[cell]["connections"]["pin"] = cells[mux]["connections"]["func"]

    def two_cells_swapped(cells):
        a, b = cells["warptap_bsr_0"]["connections"], cells["warptap_bsr_1"]["connections"]
        a["pi"], b["pi"] = b["pi"], a["pi"]

    def update_stage_stuck(cells):
        cells[mux]["connections"]["test"] = ["0"]

    return [
        ("ungated_strobes", ungated_strobes),
        ("swapped_mux", swapped_mux),
        ("mode_stuck_low", mode_stuck_low),
        ("captures_the_design_not_the_pin", captures_the_design_not_the_pin),
        ("two_cells_swapped", two_cells_swapped),
        ("update_stage_stuck", update_stage_stuck),
    ]


@pytest.mark.parametrize("index", range(6))
def test_a_broken_boundary_register_fails(
    index, design, yosys_command, iverilog_command, vvp_command
):
    import copy

    from warptap.netlist import Netlist

    name, edit = _mutations(design)[index]
    broken = Netlist.from_json(copy.deepcopy(design.netlist.to_json()))
    edit(_cells(broken))
    result = run(
        design, program_for(design), yosys_command, iverilog_command, vvp_command,
        netlist=broken,
    )
    assert not result.passed, name
    assert any(f.test.startswith("boundary") for f in result.failures), (name, result.failures)


def test_check_integrity_needs_the_pins_of_a_program_that_expects_them(design):
    program = program_for(design)
    with pytest.raises(TapIntegrityError, match="pin"):
        check_integrity(program, [0] * len(program.cycles))


def test_what_the_builder_refuses(design):
    graph = design.graph or PhysicalGraph(chain=())
    root = design.root or ModuleInstance(name=TOP)
    with pytest.raises(TapIntegrityError, match="has_boundary"):
        build_integrity_program(graph, root, boundary=design.plan)
    with pytest.raises(TapIntegrityError, match="boundary"):
        tap = TapConfig(has_boundary=True, ijtag_access_opcode=None)
        build_integrity_program(graph, root, tap=tap)
    three_state = design.plan._replace(output_style="three_state")
    with pytest.raises(TapIntegrityError, match="two_state"):
        build_integrity_program(
            graph, root, tap=TapConfig(has_boundary=True, ijtag_access_opcode=None),
            boundary=three_state,
        )
    if design.graph is None:
        with pytest.raises(TapIntegrityError, match="IJTAG"):
            build_integrity_program(
                graph, root, tap=TapConfig(has_boundary=True), boundary=design.plan
            )
    else:
        with pytest.raises(TapIntegrityError, match="IJTAG"):
            build_integrity_program(
                graph, root, tap=TapConfig(has_boundary=True, ijtag_access_opcode=None),
                boundary=design.plan,
            )


def test_a_program_without_a_boundary_stays_version_1():
    graph = PhysicalGraph(chain=())
    program = build_integrity_program(graph, ModuleInstance(name="top"), tap=TapConfig())
    data = program.to_json()
    assert data["version"] == 1
    assert "pins" not in data
    assert "has_boundary" not in data["tap"]
    assert data["tap"]["idcode_value"] == IDCODE_VALUE


def test_a_network_with_always_on_registers_and_a_mux_passes(
    fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """Beside the boundary register: an always-on WRITE register at the top level, a mux with an
    arm on value 0, and a live always-on READ register in a SIB's segment."""
    ctrl, status = (
        InstrumentNode(s.name, s.width, s.capture_value, s.direction, s.signal_bits) for s in SPECS
    )
    graph = PhysicalGraph(chain=(
        ctrl,
        ScanMuxNode("mux_a", 2, arms=(
            ScanArm((0,), instrument=InstrumentNode("p", 3, 0b011)),
            ScanArm((2,), instrument=InstrumentNode("q", 1, 1)),
        )),
        SibNode("sib_s", None, nested=(status, SibNode("sib_x", InstrumentNode("x", 2, 0b01)))),
    ))
    names = ("mode_ctrl", "p", "q", "y_status", "x")
    root = ModuleInstance(TOP, children=tuple(ModuleInstance(n) for n in names))
    design = build(fixtures_dir, yosys_command, network=True, graph=graph)
    design = design._replace(graph=graph, root=root)
    program = program_for(design)
    result = run(design, program, yosys_command, iverilog_command, vvp_command)
    assert result.passed, result.failures
    assert "write_readback_mode_ctrl" in [name for name, _start, _stop in program.test_ranges()]
