"""An inserted netlist's shape, free of bit ids and of Yosys's generated names: the top
module's ports, cells (type and parameters) and nets (as the pins they connect), and each
other module's ports. Two insertions with the same shape built the same circuit around the
same blocks."""

from __future__ import annotations

from typing import Any, Dict, List


def _cell_name(name: str, cell: Dict[str, Any]) -> str:
    return f"${cell['type']}" if name.startswith("$") else name


def shape(netlist: Dict[str, Any], top: str) -> Dict[str, Any]:
    module = netlist["modules"][top]
    nets: Dict[object, List[str]] = {}

    def endpoint(bit: object, where: str) -> None:
        nets.setdefault(bit if isinstance(bit, int) else f"const{bit}", []).append(where)

    for name, port in module["ports"].items():
        for i, bit in enumerate(port["bits"]):
            endpoint(bit, f"port:{name}[{i}]")
    cells = []
    for name, cell in module["cells"].items():
        label = _cell_name(name, cell)
        cells.append(
            [label, cell["type"], sorted(f"{k}={v}" for k, v in cell["parameters"].items())]
        )
        for pin, bits in cell["connections"].items():
            for i, bit in enumerate(bits):
                endpoint(bit, f"{label}.{pin}[{i}]")
    return {
        "ports": [
            [name, port["direction"], len(port["bits"])]
            for name, port in module["ports"].items()
        ],
        "cells": sorted(cells),
        "nets": sorted(sorted(ends) for ends in nets.values()),
        "modules": {
            name: sorted(
                [p, d["direction"], len(d["bits"])] for p, d in other["ports"].items()
            )
            for name, other in sorted(netlist["modules"].items())
            if name != top
        },
    }
