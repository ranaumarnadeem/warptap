# Nested SIB networks

A SIB doesn't have to gate a single instrument directly: it can gate a whole nested
sub-network instead, at any depth. `HierarchySpec` models this: it takes a `name` and a list of
`children`, where each child is either an `InstrumentSpec` (a leaf) or another `HierarchySpec`
(another level of nesting). It composes with plain `InstrumentSpec`s in the same list
`build_sib_plan` already takes: nothing else about the API changes.

```python
from warptap import HierarchySpec, InstrumentSpec, build_sib_plan

specs = [
    HierarchySpec(
        "bank_a",
        children=[
            InstrumentSpec("deep_a", width=1, capture_value=0),
            InstrumentSpec("deep_b", width=1, capture_value=0),
        ],
    ),
    InstrumentSpec("top_level", width=1, capture_value=0),
]
graph, root = build_sib_plan(specs)
```

## Addressing stays flat

Even though `deep_a`/`deep_b` sit two SIBs deep (one for `bank_a`, one for the leaf itself),
`root`'s own children are still a flat sibling list: `deep_a`, `deep_b`, and `top_level` are
all direct children of `root`, matching the same dotted-address convention a non-nested network
uses. Target `deep_a` with `iTarget("deep_a")`, not a hierarchical path: `HierarchySpec` never
contributes a `ModuleInstance` of its own, only its leaf descendants do.

## What actually happens on real hardware

Opening a target nested `d` levels deep costs `d` separate Capture-Shift-Update rounds, not
one: a closed SIB's nested content isn't physically part of the live scan chain until its own
gating SIB opens, so reaching `deep_a` means first opening `bank_a`'s own SIB, then `deep_a`'s.
`PDLInterpreter.iApply` handles this transparently: it stages exactly as many rounds as the
target's real depth requires, and reuses whatever ancestor prefix is already open from a
previous `iApply` rather than re-opening it from scratch (retargeting two siblings under the
same open ancestor back to back costs less than two cold opens).

## Always-on registers

`InstrumentSpec(..., always_on=True)` gives an instrument no SIB. Its register sits in the chain
where the spec is listed, and it is on the scan path whenever that chain is: at the top level, on
every scan of the network; among a `HierarchySpec`'s children, while that SIB is open. Several in
a row are registers in series behind one SIB.

```python
from warptap import HierarchySpec, InstrumentDirection, InstrumentSpec, SignalBinding, build_sib_plan

specs = [
    InstrumentSpec(
        "mode", width=2, capture_value=0, direction=InstrumentDirection.WRITE,
        signal_bits=(SignalBinding("mode_in", 0), SignalBinding("mode_in", 1)), always_on=True,
    ),
    HierarchySpec(
        "core",
        children=[
            InstrumentSpec("status", width=4, capture_value=0, always_on=True),
            InstrumentSpec("trim", width=8, capture_value=0),
        ],
    ),
]
graph, root = build_sib_plan(specs)
```

Here a scan with every SIB closed is 3 bits long: `mode`, then `sib_core`. PDL targets an
always-on register by name like any other instrument, and a top-level one needs no opening round.

- **A WRITE register commits on every scan that keeps its chain on the path,** not only on scans
  meant for it. `PDLInterpreter` shifts its last written value back in each time, so it keeps that
  value while other instruments are targeted. Patterns from another source have to do the same.
- **After a chip reset** (`chip_reset=`), which clears the WRITE registers, the interpreter still
  has the old values and puts them back on the next scan through each register. Write the
  registers again after one.
- **Over-shift probes and integrity programs** shift 0 into the WRITE registers on their path, and
  an always-on one commits it. An integrity program also writes every WRITE register all 1s, all
  0s and alternating bits, one register at a time, and leaves it at 0: hold the design in reset
  while it plays if a control must not see those values.
- **With `ijtag_access_opcode=None`** (EXTEST selects the network), SAMPLE/PRELOAD shifts the
  always-on registers at the TDO end of the top-level chain, though it commits nothing. The BSDL's
  `DESIGN_WARNING` for that TAP says the network moves only under EXTEST, which is not true of
  those registers. The default TAP doesn't do this: SAMPLE/PRELOAD selects BYPASS there.

In a graph built by hand, an always-on register is an `InstrumentNode` placed directly in a chain:
`PhysicalGraph.chain`, `SibNode.nested` or `ScanArm.nested`. A nested chain of exactly one is
refused; give it as `instrument=` instead.
