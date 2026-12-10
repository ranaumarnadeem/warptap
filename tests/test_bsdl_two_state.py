"""The BSDL of a two-state boundary register, with and without an IJTAG network on the same
TAP, read by ``bsdl_grammar`` (written from the BSDL grammar, sharing no code with the
emitter), and the inserted RTL driven with nothing but what the file says: which cell serves
which pin bit, how long the register is, the opcodes."""

from __future__ import annotations

import pytest
from bsdl_grammar import BsdlSyntaxError, parse
from jtag_bridge import Jtag, JtagBridge
from two_state_design import SPECS, TOP, build, load, plan_for, verilog_of

from warptap.bsdl_emit import BsdlEmitError, to_bsdl
from warptap.sib_plan import build_sib_plan

TCK_HZ = 2e7
IDCODE = 0x1B5CA001


@pytest.fixture(scope="module", params=[False, True], ids=["boundary", "boundary+ijtag"])
def design(request, fixtures_dir, yosys_command):
    return build(fixtures_dir, yosys_command, network=request.param, idcode_value=IDCODE)


def bsdl_of(design) -> str:
    return to_bsdl(
        TOP, tck_max_freq_hz=TCK_HZ, idcode_value=IDCODE, boundary=design.plan,
        tdo_drive="low", ijtag_network=design.graph is not None,
    )


def test_the_file_parses_and_declares_the_boundary_register(design):
    bsdl = parse(bsdl_of(design))
    assert bsdl.entity == TOP
    assert bsdl.integer("BOUNDARY_LENGTH") == len(design.plan.cells)
    cells = bsdl.boundary()
    # BSDL numbers from TDO: its cell k is the plan's cell n-1-k.
    assert [(c.port, c.index, c.function, c.cell, c.safe) for c in cells] == [
        (p.port_name, p.bit, p.function.value, p.cell_type, "X")
        for p in reversed(design.plan.cells)
    ]
    assert all(c.control is None for c in cells)
    assert bsdl.ports["a"].indices == (1, 0) and bsdl.ports["y"].mode == "out"
    assert bsdl.ports["clk"].mode == "in", "an excluded port is still declared"


def test_the_instructions_are_the_taps(design):
    bsdl = parse(bsdl_of(design))
    opcodes = bsdl.opcodes()
    assert opcodes["EXTEST"] == "0000" and opcodes["SAMPLE"] == opcodes["PRELOAD"] == "0010"
    assert opcodes["IDCODE"] == "0001" and opcodes["BYPASS"] == "1111"
    assert ("IJTAG_ACCESS" in opcodes) == (design.graph is not None)
    if design.graph is not None:
        assert opcodes["IJTAG_ACCESS"] == "1100"
    assert bsdl.register_access() == {
        "BOUNDARY": ["EXTEST", "SAMPLE", "PRELOAD"], "DEVICE_ID": ["IDCODE"],
    }
    warning = bsdl.text("DESIGN_WARNING")
    assert ("IJTAG_ACCESS (1100)" in warning) == (design.graph is not None)
    assert "clk, rst_n" in warning


def test_the_rtl_does_what_the_file_says(
    design, yosys_command, iverilog_command, vvp_command, tmp_path
):
    bsdl = parse(bsdl_of(design))
    cells = bsdl.boundary()
    opcodes = {name: int(code, 2) for name, code in bsdl.opcodes().items()}
    ir_length = bsdl.integer("INSTRUCTION_LENGTH")
    outputs = [c for c in cells if c.function == "output2"]
    inputs = [c for c in cells if c.function == "input"]

    (tmp_path / "design.v").write_text(
        verilog_of(design.netlist, yosys_command), encoding="utf-8"
    )
    ports = [
        (p.name, p.direction, len(p.bits)) for p in design.netlist.module(TOP).ports()
    ]
    drive = {c.port: 0 for c in inputs}
    values = {(c.port, c.index): (c.number % 2) ^ 1 for c in inputs}
    for (port, index), value in values.items():
        drive[port] |= value << (0 if index is None else index)
    pattern = {c.number: c.number % 3 == 0 for c in outputs}

    with JtagBridge(
        [tmp_path / "design.v"], TOP, ports, workdir=tmp_path,
        iverilog_command=iverilog_command, vvp_command=vvp_command,
    ) as bridge:
        jtag = Jtag(bridge)
        jtag.reset()
        for port, value in drive.items():
            bridge.drive(port, value)
        data = [int(pattern.get(k, False)) for k in range(len(cells))]
        jtag.ir(opcodes["PRELOAD"], ir_length)
        jtag.dr(data)
        jtag.ir(opcodes["EXTEST"], ir_length)
        for cell in outputs:
            got = bridge.pin_bit(cell.port, 0 if cell.index is None else cell.index)
            assert got == str(data[cell.number]), cell
        captured = jtag.dr(data)  # captured[k]: cell k, nearest TDO first
    for cell in inputs:
        assert captured[cell.number] == str(values[(cell.port, cell.index)]), cell
    for cell in outputs:
        assert captured[cell.number] == str(data[cell.number]), cell


def test_what_the_emitter_refuses(fixtures_dir, yosys_command, design):
    with pytest.raises(BsdlEmitError, match="ijtag_network"):
        to_bsdl("chip", tck_max_freq_hz=1e6, ijtag_network=True)
    with pytest.raises(BsdlEmitError, match="ijtag_access_opcode"):
        to_bsdl("two_state", tck_max_freq_hz=1e6, boundary=design.plan,
                ijtag_access_opcode=0b1100)
    three_state = plan_for(load(fixtures_dir, yosys_command), network=False,
                           style="three_state")
    with pytest.raises(BsdlEmitError, match="two_state"):
        to_bsdl("two_state", tck_max_freq_hz=1e6, boundary=three_state,
                ijtag_network=True)


@pytest.mark.parametrize(
    "broken",
    [
        'entity chip is\n  port (a : in bit)\nend chip;\n',
        'entity chip is\n  attribute BOUNDARY_LENGTH of chip : entity is 1\nend chip;\n',
        'entity chip is\n  frobnicate;\nend chip;\n',
        'entity chip is\nend other;\n',
    ],
)
def test_the_reader_rejects_broken_files(broken):
    with pytest.raises(BsdlSyntaxError):
        parse(broken)


def test_the_reader_rejects_a_register_that_does_not_add_up(design):
    line = f"attribute BOUNDARY_LENGTH of {TOP} : entity is "
    text = bsdl_of(design)
    count = len(design.plan.cells)
    assert f"{line}{count};" in text
    wrong = text.replace(f"{line}{count};", f"{line}{count + 1};")
    with pytest.raises(BsdlSyntaxError, match="don't number"):
        parse(wrong).boundary()


def test_the_shared_taps_network_gets_its_register(design):
    """network= beside ijtag_network: IJTAG_NETWORK of the reset length, two closed SIBs."""
    if design.graph is None:
        graph, _root = build_sib_plan(SPECS, top_name=TOP)
        with pytest.raises(BsdlEmitError, match="without ijtag_network"):
            to_bsdl(TOP, tck_max_freq_hz=TCK_HZ, boundary=design.plan, network=graph)
        return
    text = to_bsdl(
        TOP, tck_max_freq_hz=TCK_HZ, boundary=design.plan, ijtag_network=True, network=design.graph
    )
    assert '"IJTAG_NETWORK[2] (IJTAG_ACCESS)"' in text
    assert "BYPASS (EXTEST" not in text
    warning = parse(text).text("DESIGN_WARNING")
    assert "its length after a reset, 2, as IJTAG_NETWORK" in warning
    assert "not declared in REGISTER_ACCESS" not in warning
