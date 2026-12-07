"""A BSDL reader written from the language's own grammar (the VHDL subset IEEE 1149.1 Annex B
uses, and the BOUNDARY_REGISTER string syntax), not from what ``warptap.bsdl_emit`` writes:
it tokenizes the whole file, parses every statement of the entity -- generic, port, use,
attribute, constant -- and rejects anything it doesn't know. It shares no code with the
emitter, so a test reading a file through it checks the file as a boundary-scan tool would.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

_TOKEN = re.compile(
    r"""
    (?P<comment>--[^\n]*)
  | (?P<string>"(?:[^"\n]|"")*")
  | (?P<real>\d+(?:\.\d+)?[eE][+-]?\d+|\d+\.\d+)
  | (?P<int>\d+)
  | (?P<ident>[A-Za-z][A-Za-z0-9_]*)
  | (?P<punct>:=|=>|[():;,.&*])
  | (?P<space>\s+)
    """,
    re.VERBOSE,
)


class BsdlSyntaxError(ValueError):
    pass


@dataclass(frozen=True)
class Port:
    name: str
    mode: str  # in | out | inout | linkage | buffer
    indices: Optional[Tuple[int, ...]]  # a bit_vector's indices, left to right; None: bit


@dataclass(frozen=True)
class Cell:
    number: int
    cell: str
    port: str  # "*" for an internal or control cell
    index: Optional[int]
    function: str
    safe: str
    control: Optional[int] = None
    disable_value: Optional[str] = None
    disable_result: Optional[str] = None


@dataclass
class Bsdl:
    entity: str
    ports: Dict[str, Port] = field(default_factory=dict)
    attributes: Dict[Tuple[str, str], object] = field(default_factory=dict)
    constants: Dict[str, str] = field(default_factory=dict)
    uses: List[str] = field(default_factory=list)

    def text(self, attribute: str) -> str:
        value = self.attributes[(attribute, self.entity)]
        if not isinstance(value, str):
            raise BsdlSyntaxError(f"{attribute} is not a string")
        return value

    def integer(self, attribute: str) -> int:
        value = self.attributes[(attribute, self.entity)]
        if not isinstance(value, int):
            raise BsdlSyntaxError(f"{attribute} is not an integer")
        return value

    def opcodes(self) -> Dict[str, str]:
        return {name: body for name, body in _named_groups(self.text("INSTRUCTION_OPCODE"))}

    def register_access(self) -> Dict[str, List[str]]:
        """{register: instructions}; a register's own length, if given, is dropped."""
        access: Dict[str, List[str]] = {}
        for name, body in _named_groups(self.text("REGISTER_ACCESS")):
            access[name.split("[")[0]] = [part.strip() for part in body.split(",")]
        return access

    def boundary(self) -> List[Cell]:
        length = self.integer("BOUNDARY_LENGTH")
        cells = _boundary_cells(self.text("BOUNDARY_REGISTER"))
        numbers = sorted(c.number for c in cells)
        if numbers != list(range(length)):
            raise BsdlSyntaxError(f"cells {numbers} don't number 0..{length - 1}")
        for cell in cells:
            if cell.port != "*":
                port = self.ports.get(cell.port)
                if port is None:
                    raise BsdlSyntaxError(f"cell {cell.number} names no port {cell.port!r}")
                if (port.indices is None) != (cell.index is None) or (
                    cell.index is not None and cell.index not in port.indices
                ):
                    raise BsdlSyntaxError(
                        f"cell {cell.number}: {cell.port}({cell.index}) is not a bit of it"
                    )
            if cell.control is not None and not 0 <= cell.control < length:
                raise BsdlSyntaxError(f"cell {cell.number} has no control cell {cell.control}")
        return sorted(cells, key=lambda c: c.number)


def _named_groups(text: str) -> List[Tuple[str, str]]:
    """``"A (x, y), B (z)"`` split at the top level."""
    groups = []
    position = 0
    pattern = re.compile(r"\s*([A-Za-z0-9_]+(?:\[\d+\])?)\s*\(([^()]*)\)\s*(,|$)")
    while position < len(text):
        match = pattern.match(text, position)
        if not match:
            raise BsdlSyntaxError(f"can't read {text[position:]!r}")
        groups.append((match.group(1), match.group(2).strip()))
        position = match.end()
    return groups


def _boundary_cells(text: str) -> List[Cell]:
    cells = []
    position = 0
    port = r"(\*|[A-Za-z][A-Za-z0-9_]*)(?:\s*\(\s*(\d+)\s*\))?"
    entry = re.compile(
        rf"\s*(\d+)\s*\(\s*(\w+)\s*,\s*{port}\s*,\s*(\w+)\s*,\s*([X01])"
        r"(?:\s*,\s*(\d+)\s*,\s*([01])\s*,\s*(\w+))?\s*\)\s*(,|$)",
        re.IGNORECASE,
    )
    while position < len(text):
        match = entry.match(text, position)
        if not match:
            raise BsdlSyntaxError(f"bad boundary cell at {text[position:position + 60]!r}")
        number, cell, name, index, function, safe, control, value, result, _ = match.groups()
        cells.append(
            Cell(
                int(number), cell, name, None if index is None else int(index),
                function.lower(), safe.upper(),
                None if control is None else int(control), value, result,
            )
        )
        position = match.end()
    return cells


class _Tokens:
    def __init__(self, text: str) -> None:
        self.items: List[Tuple[str, str]] = []
        position = 0
        while position < len(text):
            match = _TOKEN.match(text, position)
            if not match:
                raise BsdlSyntaxError(f"unreadable text at {text[position:position + 40]!r}")
            kind = match.lastgroup
            if kind not in ("comment", "space"):
                self.items.append((kind, match.group()))
            position = match.end()
        self.at = 0

    def peek(self) -> Tuple[str, str]:
        return self.items[self.at] if self.at < len(self.items) else ("end", "")

    def next(self) -> Tuple[str, str]:
        token = self.peek()
        self.at += 1
        return token

    def expect(self, text: str) -> str:
        kind, value = self.next()
        if value.lower() != text.lower():
            raise BsdlSyntaxError(f"expected {text!r}, found {value!r}")
        return value

    def accept(self, text: str) -> bool:
        if self.peek()[1].lower() == text.lower():
            self.at += 1
            return True
        return False

    def ident(self) -> str:
        kind, value = self.next()
        if kind != "ident":
            raise BsdlSyntaxError(f"expected a name, found {value!r}")
        return value

    def integer(self) -> int:
        kind, value = self.next()
        if kind != "int":
            raise BsdlSyntaxError(f"expected an integer, found {value!r}")
        return int(value)

    def string(self) -> str:
        """A string literal, or several joined by ``&``."""
        parts = []
        while True:
            kind, value = self.next()
            if kind != "string":
                raise BsdlSyntaxError(f"expected a string, found {value!r}")
            parts.append(value[1:-1].replace('""', '"'))
            if not self.accept("&"):
                return "".join(parts)


def _value(tokens: _Tokens) -> object:
    kind, text = tokens.peek()
    if kind == "string":
        return tokens.string()
    if kind == "int":
        return tokens.integer()
    if kind == "real":
        tokens.next()
        return float(text)
    if text == "(":
        tokens.next()
        items = [_value(tokens)]
        while tokens.accept(","):
            items.append(_value(tokens))
        tokens.expect(")")
        return tuple(items)
    return tokens.ident()


def _port_clause(tokens: _Tokens, bsdl: Bsdl) -> None:
    tokens.expect("(")
    while True:
        names = [tokens.ident()]
        while tokens.accept(","):
            names.append(tokens.ident())
        tokens.expect(":")
        mode = tokens.ident().lower()
        if mode not in ("in", "out", "inout", "linkage", "buffer"):
            raise BsdlSyntaxError(f"unknown port mode {mode!r}")
        kind = tokens.ident().lower()
        indices = None
        if kind == "bit_vector":
            tokens.expect("(")
            first = tokens.integer()
            direction = tokens.ident().lower()
            last = tokens.integer()
            tokens.expect(")")
            step = 1 if direction == "to" else -1
            if direction not in ("to", "downto") or (last - first) * step < 0:
                raise BsdlSyntaxError(f"bad range {first} {direction} {last}")
            indices = tuple(range(first, last + step, step))
        elif kind != "bit":
            raise BsdlSyntaxError(f"unknown port type {kind!r}")
        for name in names:
            if name in bsdl.ports:
                raise BsdlSyntaxError(f"port {name} declared twice")
            bsdl.ports[name] = Port(name, mode, indices)
        if tokens.accept(")"):
            tokens.expect(";")
            return
        tokens.expect(";")


def parse(text: str) -> Bsdl:
    tokens = _Tokens(text)
    tokens.expect("entity")
    bsdl = Bsdl(tokens.ident())
    tokens.expect("is")
    while not tokens.accept("end"):
        keyword = tokens.ident().lower()
        if keyword == "generic":
            depth = 0
            while True:
                _kind, value = tokens.next()
                depth += value == "("
                depth -= value == ")"
                if depth == 0 and value == ";":
                    break
        elif keyword == "port":
            _port_clause(tokens, bsdl)
        elif keyword == "use":
            name = tokens.ident()
            while tokens.accept("."):
                name += "." + tokens.ident()
            tokens.expect(";")
            bsdl.uses.append(name)
        elif keyword == "attribute":
            attribute = tokens.ident()
            tokens.expect("of")
            target = tokens.ident()
            tokens.expect(":")
            if tokens.ident().lower() not in ("entity", "signal"):
                raise BsdlSyntaxError(f"attribute {attribute}: not of an entity or signal")
            tokens.expect("is")
            key = (attribute.upper(), target)
            if key in bsdl.attributes:
                raise BsdlSyntaxError(f"attribute {attribute} of {target} twice")
            bsdl.attributes[key] = _value(tokens)
            tokens.expect(";")
        elif keyword == "constant":
            name = tokens.ident()
            tokens.expect(":")
            tokens.ident()
            tokens.expect(":=")
            bsdl.constants[name] = tokens.string()
            tokens.expect(";")
        else:
            raise BsdlSyntaxError(f"unknown statement {keyword!r}")
    if tokens.ident() != bsdl.entity:
        raise BsdlSyntaxError("the end line names another entity")
    tokens.expect(";")
    if tokens.peek()[0] != "end":
        raise BsdlSyntaxError("text after the entity")
    return bsdl
