# Several instruments in one apply

`iApply` applies every `iWrite` and `iRead` queued since the last one, whatever instruments they
address. Queue for as many as you like, then apply once:

```python
pdl.iTarget("mode")
pdl.iWrite(0b10)
pdl.iTarget("threshold")
pdl.iWrite(0x2A)
pdl.iApply()               # writes both

pdl.iTarget("busy")
pdl.iRead(0)
pdl.iTarget("version")
pdl.iRead(0x13)
pdl.iApply()               # checks both
```

That is shorter than an `iApply` for each: the network is opened once, for all of them, and one
scan carries every value, so the registers it writes all change on the same Update-DR.

A few things to know:

- **Different arms of one ScanMux take a scan each.** Only one arm is on the scan path at a time,
  so an `iApply` that addresses two of them shifts more than one payload. Each instrument goes
  into the first scan that can reach it, in the order they were queued.
- **A read sees what the register held before the apply.** The scan that writes a register
  captures it first, so an `iRead` queued with an `iWrite` of the same register expects the old
  value. To read back what you wrote, or an effect it has on another instrument, use a second
  `iApply`.
- **Nothing stays queued.** Writing the same bits twice before an `iApply` keeps the later value,
  and so does reading them twice.
- **With nothing queued**, `iApply` still opens the current `iTarget`'s path and scans it.

!!! warning "Up to 0.0.9"
    `iApply` covered only the current `iTarget`'s instrument. Writes and reads queued for the
    others were left out, without an error. Regenerate patterns from a program that groups them.
