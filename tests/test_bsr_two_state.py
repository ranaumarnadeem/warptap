"""The two-state boundary register (``build_bsr_plan(output_style="two_state")``): one cell
per port bit, no tri-state buffer and no control cell, each output's mode mux a cell of its own,
the instruction decode in one module, and the IJTAG network optionally on the same TAP.

What the inserted logic *does* is checked by playing ``warptap.tap_integrity``'s boundary
program on it (``test_boundary_integrity.py``); these tests are about its structure."""

from __future__ import annotations

import json

import pytest
from two_state_design import CLOCKS, EXCLUDED, SPECS, TOP, build, load, plan_for

from warptap.bsr_insert import BsrInsertError, insert_bsr
from warptap.bsr_plan import BsrFunction, build_bsr_plan
from warptap.icl_model import InstrumentNode, PhysicalGraph, SibNode
from warptap.sib_plan import build_sib_plan
from warptap.yosys_io import synthesize


def _top(design):
    return design.netlist.module(TOP).data


def _cells_of_type(design, cell_type):
    return {name: c for name, c in _top(design)["cells"].items() if c["type"] == cell_type}


def test_plan_gives_every_bit_one_cell_and_no_control_cell(fixtures_dir, yosys_command):
    plan = plan_for(load(fixtures_dir, yosys_command), network=False)
    assert plan.output_style == "two_state"
    assert [(c.port_name, c.bit, c.function, c.cell_type) for c in plan.cells] == [
        ("a", 0, BsrFunction.INPUT, "BC_1"),
        ("a", 1, BsrFunction.INPUT, "BC_1"),
        ("b", None, BsrFunction.INPUT, "BC_1"),
        ("mode_in", None, BsrFunction.INPUT, "BC_1"),
        ("y", 0, BsrFunction.OUTPUT2, "BC_2"),
        ("y", 1, BsrFunction.OUTPUT2, "BC_2"),
        ("z", None, BsrFunction.OUTPUT2, "BC_2"),
    ]
    assert [c.cell_number for c in plan.cells] == list(range(7))
    assert all(c.disable_cell_index is None for c in plan.cells)
    assert plan.skipped_ports == ["clk", "rst_n"]


def test_the_default_style_is_the_three_state_one(fixtures_dir, yosys_command):
    netlist = load(fixtures_dir, yosys_command)
    default = build_bsr_plan(netlist.module(TOP), clock_ports=CLOCKS, excluded_ports=EXCLUDED)
    explicit = build_bsr_plan(
        netlist.module(TOP), clock_ports=CLOCKS, excluded_ports=EXCLUDED,
        output_style="three_state",
    )
    assert default == explicit
    assert default.output_style == "three_state"
    assert any(c.function is BsrFunction.CONTROL for c in default.cells)


def test_an_unknown_style_is_refused_and_an_inout_is_served(fixtures_dir, yosys_command):
    netlist = load(fixtures_dir, yosys_command)
    with pytest.raises(ValueError, match="output_style"):
        build_bsr_plan(netlist.module(TOP), output_style="open_drain")
    from warptap.netlist import Netlist
    from warptap.yosys_io import ingest

    bidir = Netlist.from_json(
        ingest([fixtures_dir / "trivial_bidir.v"], "trivial_bidir", yosys_command=yosys_command)
    )
    plan = build_bsr_plan(
        bidir.module("trivial_bidir"), clock_ports=CLOCKS, output_style="two_state"
    )
    # An inout gets its control cell and its bidir cell in either style; the output a
    # two-state plan serves with one cell.
    two = [(c.port_name, c.function) for c in plan.cells if c.port_name in ("io", "io_oe")]
    assert two == [("io_oe", BsrFunction.CONTROL), ("io", BsrFunction.BIDIR)]
    assert [c.function for c in plan.cells if c.port_name == "sensed"] == [BsrFunction.OUTPUT2]


def test_every_output_bit_has_its_cell_and_its_own_mode_mux(fixtures_dir, yosys_command):
    design = build(fixtures_dir, yosys_command)
    assert not _cells_of_type(design, "$tribuf")
    muxes = _cells_of_type(design, "bsr_mode_mux")
    cells = _cells_of_type(design, "bc2_output2")
    outputs = [c for c in design.plan.cells if c.function is BsrFunction.OUTPUT2]
    assert sorted(muxes) == sorted(f"warptap_bsr_{c.cell_number}_mode" for c in outputs)
    assert sorted(cells) == sorted(f"warptap_bsr_{c.cell_number}" for c in outputs)

    ports = _top(design)["ports"]
    old = _top(design)["netnames"]
    decode = _top(design)["cells"]["warptap_bsr_decode"]["connections"]
    for planned in outputs:
        name = f"warptap_bsr_{planned.cell_number}"
        mux = muxes[f"{name}_mode"]["connections"]
        cell = cells[name]["connections"]
        position = 0 if planned.bit is None else planned.bit
        pin = ports[planned.port_name]["bits"][position]
        func = old[f"{planned.port_name}_pre_bsr"]["bits"][position]
        # The mux alone drives the pin: func in normal mode, the cell's update stage in
        # EXTEST; the cell captures the pin, so under EXTEST it reads back what it drives.
        assert mux["pin"] == [pin]
        assert mux["func"] == [func]
        assert mux["test"] == cell["po"]
        assert mux["mode"] == decode["extest_mode"]
        assert cell["pin"] == [pin]
    for name, c in _top(design)["cells"].items():
        if name.startswith("warptap_"):
            assert not c["type"].startswith("$"), f"{name} is glue logic outside a module"


def test_the_cells_take_the_gated_strobes_of_the_decode_module(fixtures_dir, yosys_command):
    design = build(fixtures_dir, yosys_command)
    decode = _top(design)["cells"]["warptap_bsr_decode"]["connections"]
    tap = _top(design)["cells"]["warptap_tap_core"]
    assert tap["type"] == "tap_core"
    for name, c in _top(design)["cells"].items():
        if c["type"] in ("bc1_shift_only", "bc2_output2"):
            assert c["connections"]["capture_dr"] == decode["bsr_capture_dr"], name
            assert c["connections"]["shift_dr"] == decode["bsr_shift_dr"], name
        if c["type"] == "bc2_output2":
            assert c["connections"]["update_dr"] == decode["bsr_update_dr"], name
    assert tap["connections"]["external_dr_tdo"] == decode["external_dr_tdo"]
    assert decode["current_instruction"] == tap["connections"]["current_instruction"]


def test_the_chain_runs_from_tdi_through_cell_0_upwards(fixtures_dir, yosys_command):
    design = build(fixtures_dir, yosys_command)
    cells = _top(design)["cells"]
    previous = _top(design)["ports"]["tdi"]["bits"]
    for planned in design.plan.cells:
        cell = cells[f"warptap_bsr_{planned.cell_number}"]["connections"]
        assert cell["si"] == previous
        previous = cell["so"]
    assert cells["warptap_bsr_decode"]["connections"]["bsr_tdo"] == previous


def test_the_network_shares_the_tap(fixtures_dir, yosys_command):
    design = build(fixtures_dir, yosys_command, network=True)
    cells = _top(design)["cells"]
    assert cells["warptap_tap_core"]["type"] == "tap_core_access"
    assert len(_cells_of_type(design, "sib_cell")) == len(SPECS)
    decode = cells["warptap_bsr_decode"]["connections"]
    sib = cells["warptap_sib_mode_ctrl"]["connections"]
    assert sib["select"] == decode["ijtag_select"]
    assert decode["ijtag_tdo"] == cells["warptap_sib_y_status"]["connections"]["so"]
    # The network's SIBs take the TAP's own strobes, not the boundary register's.
    tap = cells["warptap_tap_core"]["connections"]
    assert sib["capture_dr"] == tap["capture_dr"] and sib["update_dr"] == tap["update_dr"]
    # mode_in is the WRITE instrument's now, driven by its TDR bit.
    ports = _top(design)["ports"]
    old = _top(design)["netnames"]["mode_in_pre_bsr"]["bits"]
    assert cells["warptap_sib_mode_ctrl_inst_0"]["connections"]["pin_out"] == old
    assert ports["mode_in"]["bits"] != old


def test_synthesis_with_flatten_keeps_every_boundary_cell(fixtures_dir, yosys_command):
    design = build(fixtures_dir, yosys_command)
    synthesized = synthesize(
        design.netlist.to_json(), synth_script=f"synth -top {TOP}", yosys_command=yosys_command
    )
    kept = synthesized["modules"][TOP]["cells"]
    for planned in design.plan.cells:
        name = f"warptap_bsr_{planned.cell_number}"
        assert name in kept
        if planned.function is BsrFunction.OUTPUT2:
            assert f"{name}_mode" in kept
    assert "warptap_bsr_decode" in kept


def test_a_plan_that_cannot_be_a_register_is_refused(fixtures_dir, yosys_command):
    netlist = load(fixtures_dir, yosys_command)
    plan = plan_for(netlist, network=False)
    with pytest.raises(BsrInsertError, match="no cells"):
        insert_bsr(netlist, TOP, plan._replace(cells=[]), yosys_command=yosys_command)
    wrong = [c._replace(port_name="a", bit=0) if c.port_name == "z" else c for c in plan.cells]
    with pytest.raises(BsrInsertError, match="output2 cell.*input port 'a'"):
        insert_bsr(netlist, TOP, plan._replace(cells=wrong), yosys_command=yosys_command)
    assert "tck" not in netlist.module(TOP).data["ports"], "refused before editing"


def test_what_the_two_state_insertion_refuses(fixtures_dir, yosys_command):
    graph, _root = build_sib_plan(SPECS, top_name=TOP)
    netlist = load(fixtures_dir, yosys_command)
    three_state = plan_for(netlist, network=True, style="three_state")
    with pytest.raises(BsrInsertError, match="two_state"):
        insert_bsr(netlist, TOP, three_state, graph=graph, yosys_command=yosys_command)
    netlist = load(fixtures_dir, yosys_command)
    with pytest.raises(BsrInsertError, match="chip_reset"):
        insert_bsr(
            netlist, TOP, plan_for(netlist, network=False), chip_reset="rst_n",
            yosys_command=yosys_command,
        )
    netlist = load(fixtures_dir, yosys_command)
    with pytest.raises(BsrInsertError, match="mode_in"):
        # A WRITE instrument can't take over a port the boundary register serves.
        insert_bsr(
            netlist, TOP, plan_for(netlist, network=False), graph=graph,
            yosys_command=yosys_command,
        )
    netlist = load(fixtures_dir, yosys_command)
    with pytest.raises(BsrInsertError, match="IJTAG_ACCESS opcode"):
        insert_bsr(
            netlist, TOP, plan_for(netlist, network=True), graph=graph,
            ijtag_access_opcode=0b0010, yosys_command=yosys_command,
        )
    for netlist_after in (netlist,):
        assert "tck" not in netlist_after.module(TOP).data["ports"], "refused before editing"


def test_an_always_on_register_commits_on_the_shared_taps_network_decode(
    fixtures_dir, yosys_command
):
    """Its WRITE cells' select is the decode's ijtag_select, so EXTEST can't commit them."""
    specs = [SPECS[0]._replace(always_on=True), SPECS[1]]
    graph, _root = build_sib_plan(specs, top_name=TOP)
    design = build(fixtures_dir, yosys_command, network=True, graph=graph)
    cells = design.netlist.to_json()["modules"][TOP]["cells"]
    select = cells["warptap_aon_mode_ctrl_inst_0"]["connections"]["select"]
    assert select == cells["warptap_bsr_decode"]["connections"]["ijtag_select"]


def test_a_network_cell_named_like_a_boundary_cell_is_refused(fixtures_dir, yosys_command):
    netlist = load(fixtures_dir, yosys_command)
    graph = PhysicalGraph(chain=(SibNode("bsr_0", InstrumentNode("x", 1, 0)),))
    before = json.dumps(netlist.to_json(), sort_keys=True)
    with pytest.raises(BsrInsertError, match="warptap_bsr_0"):
        insert_bsr(
            netlist, TOP, plan_for(netlist, network=True), graph=graph, yosys_command=yosys_command
        )
    assert json.dumps(netlist.to_json(), sort_keys=True) == before
