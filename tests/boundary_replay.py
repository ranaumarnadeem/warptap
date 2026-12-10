"""Play a ``warptap-tck-program`` with pins on an inserted design under Icarus: one TCK period
per line, TMS/TDI/TRST_N and the program's input pins applied after TCK falls, TDO and the
program's output pins sampled before it rises. An inout pad is driven by the testbench through
a tri-state buffer of its own (the program's ``value`` where its ``drive`` is 1, released
where it is 0) and sampled like an output. Every other input of the design is held at 0
(``tests/fixtures/two_state.v``'s ``rst_n`` among them, which keeps its core flops reset and
every core output a function of the inputs)."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Dict, List, Mapping, Tuple

from warptap.netlist import Netlist
from warptap.sim_io import run_verilog_testbench
from warptap.tap_integrity import IntegrityProgram
from warptap.yosys_io import write_verilog_from_json


def _testbench(netlist: Netlist, top: str, program: IntegrityProgram) -> Tuple[str, List[str]]:
    """The testbench text, and the names of the pins it samples, in order."""
    ports = netlist.module(top).ports()
    driven = [p for p in program.pins if p.direction == "input"]
    pads = [p for p in program.pins if p.direction == "inout"]
    observed = [p for p in program.pins if p.direction in ("output", "inout")]
    declare, connect, hold, tester = [], [], [], []
    for port in ports:
        kind = "reg" if port.direction == "input" else "wire"
        high = port.offset + len(port.bits) - 1
        rng = f"[{high}:{port.offset}] " if len(port.bits) > 1 else ""
        declare.append(f"    {kind} {rng}{port.name};")
        connect.append(f"        .{port.name}({port.name})")
        if port.direction == "input":
            hold.append(f"        {port.name} = 0;")

    def ref(pin) -> str:
        return pin.port if pin.bit is None else f"{pin.port}[{pin.bit}]"

    columns = ["tms", "tdi", "trst_n", *(ref(p) for p in driven)]
    for k, pin in enumerate(pads):
        declare.append(f"    reg pv{k}, pd{k};")
        hold.append(f"        pv{k} = 0; pd{k} = 0;")
        tester.append(f"    assign {ref(pin)} = pd{k} ? pv{k} : 1'bz;")
        columns += [f"pv{k}", f"pd{k}"]
    read = " ".join(["%d"] * len(columns))
    values = ", ".join(f"v{i}" for i in range(len(columns)))
    apply = "\n".join(f"            {name} = v{i};" for i, name in enumerate(columns))
    sampled = ", ".join(["tdo", *(ref(p) for p in observed)])
    shown = ",".join(["%b"] * (1 + len(observed)))
    text = f"""`timescale 1ns/1ps
module tb;
{chr(10).join(declare)}
{chr(10).join(tester)}
    {top} dut (
{("," + chr(10)).join(connect)}
    );
    integer fd, code, {values};
    initial begin
{chr(10).join(hold)}
        fd = $fopen("stimulus.txt", "r");
        code = $fscanf(fd, "{read}", {values});
        while (code == {len(columns)}) begin
            tck = 0;
            #1;
{apply}
            #4;
            $display("T,{shown}", {sampled});
            tck = 1;
            #5;
            code = $fscanf(fd, "{read}", {values});
        end
        $finish;
    end
endmodule
"""
    return text, [p.name for p in observed]


def _stimulus(program: IntegrityProgram) -> str:
    driven = [p for p in program.pins if p.direction == "input"]
    pads = [p for p in program.pins if p.direction == "inout"]
    lines = []
    for index, cycle in enumerate(program.cycles):
        values = [cycle.tms, cycle.tdi, cycle.trst_n]
        values += [int(p.value[index]) for p in driven]
        for pad in pads:
            values += [int(pad.value[index]) if pad.drive[index] == "1" else 0]
            values += [int(pad.drive[index])]
        lines.append(" ".join(str(v) for v in values))
    return "\n".join(lines) + "\n"


def replay(
    netlist: Netlist,
    top: str,
    program: IntegrityProgram,
    *,
    yosys_command: str,
    iverilog_command: str,
    vvp_command: str,
) -> Tuple[List[object], Dict[str, List[object]]]:
    """(TDO per cycle, {pin name: value per cycle}), each value 0/1 or the string the
    simulator printed (``x``/``z``)."""
    testbench, observed = _testbench(netlist, top, program)
    verilog = write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)
    with tempfile.TemporaryDirectory(prefix="warptap-boundary-") as tmp:
        (Path(tmp) / "design.v").write_text(verilog, encoding="utf-8")
        (Path(tmp) / "tb.v").write_text(testbench, encoding="utf-8")
        out = run_verilog_testbench(
            [Path(tmp) / "design.v", Path(tmp) / "tb.v"],
            extra_inputs={"stimulus.txt": _stimulus(program)},
            iverilog_command=iverilog_command,
            vvp_command=vvp_command,
        )

    def value(token: str) -> object:
        return int(token) if token in ("0", "1") else token

    rows = [line[2:].split(",") for line in out.splitlines() if line.startswith("T,")]
    assert len(rows) == len(program.cycles), out[-2000:]
    tdo = [value(row[0]) for row in rows]
    pins: Mapping[str, List[object]] = {
        name: [value(row[1 + i]) for row in rows] for i, name in enumerate(observed)
    }
    return tdo, dict(pins)
