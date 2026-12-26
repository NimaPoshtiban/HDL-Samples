#!/usr/bin/env python3
"""Parametric CMOS layout generator, version 2 — direct SCMOS MAG export.

Python 3.10+ standard library only. Does NOT require Tcl or Magic to create
the editable .mag file. Layout rectangles are converted to native SCMOS
tiles, including transistor channels and contacts; overlapping underlying
materials are removed in those areas. Python validates the file's logical
geometry and projection onto the original layers.

Examples:
  python3 magic_cmos_generator_v2.py --gate nand --inputs 4 --native-only
  python3 magic_cmos_generator_v2.py --gate nor --inputs 3
  python3 magic_cmos_generator_v2.py --expr "(A & B) | ~C" --name CUSTOM
  python3 magic_cmos_generator_v2.py --self-test

The default writes <cell>.mag FIRST, then attempts Magic batch verification
and extraction. --native-only (also --emit-only) skips that optional step.
Even if the Magic command or Tcl verification fails, the .mag remains.
Open the file with: cd <cell>_native_layout; magic -T scmos <cell>
For GUI verification, open the generated cell, then source <cell>_verify.tcl
in the Magic Tcl console, or run drc and extraction commands manually.

Education-only conventional two-metal SCMOS; NOT SKY130 or other PDKs.
Native names follow the standard scmos technology. A different tech file may
need a customized layer map. Real Magic readback, foundry DRC and full LVS
are not replaced by the offline tests. All layout coordinates are lambda.
Use --out-dir to choose a new directory; existing outputs are never replaced.

Outputs: .mag, .svg (concept preview), .json (native export + checks),
_truth.csv, _verify.tcl, and (if Magic succeeds) .ext/.spice and magic.log.
"""
from __future__ import annotations

import argparse
import ast
import csv
import html
import itertools
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

VERSION = "2.0"
MAX_INPUTS = 32
MAX_PRIMITIVES = 150
SAFE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
RESERVED = {"Y", "VDD", "GND"}
# Canonical tile names used by the traditional SCMOS .mag format.
# These are NOT arbitrary GDS layer names or GUI color names.
DEFAULT_LAYERS = {
    "nwell": "nwell", "pdiff": "pdiffusion", "ndiff": "ndiffusion",
    "nsd": "nsubstratendiff", "psd": "psubstratepdiff", "poly": "polysilicon",
    "m1": "metal1", "m2": "metal2",
    "pc": "pcontact", "pdc": "pdcontact", "ndc": "ndcontact",
    "nsc": "nsubstratencontact", "psc": "psubstratepcontact",
    "via": "m2contact", "nfet": "ntransistor", "pfet": "ptransistor",
}
PAINT_ORDER = (
    "nwell", "pdiff", "ndiff", "nsd", "psd", "poly", "m1", "m2",
    "pc", "pdc", "ndc", "nsc", "psc", "via",
)
CONTACT_PLANES = {
    "pc": ("poly", "m1"), "pdc": ("pdiff", "m1"),
    "ndc": ("ndiff", "m1"), "nsc": ("nsd", "m1"),
    "psc": ("psd", "m1"), "via": ("m1", "m2"),
}
# Dimensions (lambda), deliberately greater than generic minima:
# 6-wide M1/M2, 4x4 Magic contact tile with enclosure, 14 pitch on buses.
METAL_HALF = 3
CONTACT_HALF = 2
TRACK_PITCH = 14

class DesignError(RuntimeError):
    pass

def require(condition: bool, message: str) -> None:
    if not condition:
        raise DesignError(message)

@dataclass(frozen=True)
class Rect:
    layer: str
    x1: int
    y1: int
    x2: int
    y2: int

    def __post_init__(self):
        require(self.x2 > self.x1 and self.y2 > self.y1,
                f"Invalid rectangle: {self}")

    def contains(self, other: Rect) -> bool:
        return (self.x1 <= other.x1 and self.y1 <= other.y1
                and self.x2 >= other.x2 and self.y2 >= other.y2)

    def has(self, x: float, y: float) -> bool:
        return self.x1 <= x < self.x2 and self.y1 <= y < self.y2

    def overlap(self, other: Rect) -> tuple[int, int, int, int] | None:
        a, b = max(self.x1, other.x1), max(self.y1, other.y1)
        c, d = min(self.x2, other.x2), min(self.y2, other.y2)
        return (a, b, c, d) if a < c and b < d else None

    def joins(self, other: Rect) -> bool:
        # Positive-area overlap or a shared edge of positive length.
        dx = min(self.x2, other.x2) - max(self.x1, other.x1)
        dy = min(self.y2, other.y2) - max(self.y1, other.y1)
        return dx >= 0 and dy >= 0 and (dx > 0 or dy > 0)

@dataclass
class Gate:
    kind: str
    inputs: tuple[str, ...]
    output: str

@dataclass(frozen=True)
class Pin:
    name: str
    x: int
    y: int
    layer: str
    port: int | None = None
    cls: str = "inout"
    use: str = "signal"

@dataclass
class Device:
    # Gate-point, left/right points and body-contact point provide a genuinely
    # geometry-based cross-check rather than just validating the logic list.
    stage: int
    kind: str
    gate: str
    left: str
    right: str
    body: str
    width: int
    length: int
    channel: tuple[int, int, int, int]
    probes: tuple[tuple[str, float, float], ...]

class Logic:
    def __init__(self, names: list[str]):
        self.inputs = names
        self.gates: list[Gate] = []
        self._counter = 0

    def primitive(self, kind: str, inputs: list[str] | tuple[str, ...]) -> str:
        require(kind in ("nand", "nor", "inv"), "Unknown primitive")
        require(len(inputs) == 1 if kind == "inv" else len(inputs) >= 2,
                f"Bad primitive fan-in: {kind}")
        require(len(inputs) <= MAX_INPUTS, f"Primitive fan-in is limited to {MAX_INPUTS}")
        require(len(self.gates) < MAX_PRIMITIVES, "Too many primitive gates")
        self._counter += 1
        out = f"NET_{self._counter:04d}"
        self.gates.append(Gate(kind, tuple(inputs), out))
        return out

    def make(self, kind: str, inputs: list[str]) -> str:
        kind = kind.lower()
        if kind in ("not", "inv"):
            return self.primitive("inv", inputs)
        if kind == "buf":
            return self.primitive("inv", [self.primitive("inv", inputs)])
        if kind in ("nand", "nor"):
            return self.primitive(kind, inputs)
        if kind in ("and", "or"):
            a = self.primitive("nand" if kind == "and" else "nor", inputs)
            return self.primitive("inv", [a])
        if kind in ("xor", "xnor"):
            require(len(inputs) >= 2, "XOR requires at least two inputs")
            a = inputs[0]
            for b in inputs[1:]:
                # Four NAND2 gates form a static-CMOS XOR.
                t = self.primitive("nand", [a, b])
                u = self.primitive("nand", [a, t])
                v = self.primitive("nand", [b, t])
                a = self.primitive("nand", [u, v])
            return self.primitive("inv", [a]) if kind == "xnor" else a
        raise DesignError(f"Unknown gate type: {kind}")

    def finish(self, result: str) -> None:
        if result in self.inputs:
            result = self.make("buf", [result])
        # The result is a gate output. Rename it to the external Y port.
        for g in self.gates:
            if g.output == result:
                g.output = "Y"
            g.inputs = tuple("Y" if x == result else x for x in g.inputs)

def input_names(n: int) -> list[str]:
    return [chr(65+i) if i < 23 else f"I{i+1}" for i in range(n)]
    # A..W, then I24.. ; avoids reserved Y and keeps names distinct.

def gate_function(kind: str, bits: list[int]) -> int:
    if kind in ("not", "inv"):
        return 1 - bits[0]
    if kind == "buf":
        return bits[0]
    if kind == "nand":
        return int(not all(bits))
    if kind == "nor":
        return int(not any(bits))
    if kind == "and":
        return int(all(bits))
    if kind == "or":
        return int(any(bits))
    if kind in ("xor", "xnor"):
        return (sum(bits) % 2) ^ int(kind == "xnor")
    raise DesignError(f"Unsupported function: {kind}")

def expression_logic(expression: str) -> tuple[Logic, Callable[[dict[str, int]], int]]:
    require(len(expression) <= 3000, "Expression is too long")
    try:
        tree = ast.parse(expression, mode="eval").body
    except SyntaxError as exc:
        raise DesignError(f"Invalid Boolean expression: {exc}") from exc
    names: list[str] = []
    def inspect(node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            n = node.id
            require(SAFE_NAME.fullmatch(n) is not None, f"Invalid input name: {n}")
            require(n.upper() not in RESERVED and not n.upper().startswith("NET_")
                    and not n.upper().startswith("LOCAL_"), f"Reserved input name: {n}")
            if n not in names:
                names.append(n)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
            inspect(node.operand)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.BitOr, ast.BitXor)):
            inspect(node.left)
            inspect(node.right)
        else:
            raise DesignError("Only input names, &, |, ^, ~ and parentheses are supported")
    inspect(tree)
    require(1 <= len(names) <= MAX_INPUTS, f"Use 1..{MAX_INPUTS} inputs")
    require(len({n.upper() for n in names}) == len(names), "Use case-distinct input names")
    logic = Logic(names)
    kinds = {ast.BitAnd: "and", ast.BitOr: "or", ast.BitXor: "xor"}
    def flatten(node: ast.AST, op: type) -> list[ast.AST]:
        if isinstance(node, ast.BinOp) and type(node.op) is op:
            return flatten(node.left, op) + flatten(node.right, op)
        return [node]
    def compile_node(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.UnaryOp):
            # Direct NAND/NOR for inversion of an AND/OR expression.
            child = node.operand
            if isinstance(child, ast.BinOp) and isinstance(child.op, (ast.BitAnd, ast.BitOr)):
                op = type(child.op)
                return logic.make("nand" if op is ast.BitAnd else "nor",
                                  [compile_node(x) for x in flatten(child, op)])
            return logic.make("not", [compile_node(child)])
        assert isinstance(node, ast.BinOp)
        op = type(node.op)
        return logic.make(kinds[op], [compile_node(x) for x in flatten(node, op)])
    logic.finish(compile_node(tree))
    def expected(values: dict[str, int]) -> int:
        def ev(node: ast.AST) -> int:
            if isinstance(node, ast.Name):
                return values[node.id]
            if isinstance(node, ast.UnaryOp):
                return 1 - ev(node.operand)
            assert isinstance(node, ast.BinOp)
            return gate_function(kinds[type(node.op)], [ev(node.left), ev(node.right)])
        return ev(tree)
    return logic, expected

def named_logic(kind: str, n: int) -> tuple[Logic, Callable[[dict[str, int]], int]]:
    require(1 <= n <= MAX_INPUTS, f"Inputs must be 1..{MAX_INPUTS}")
    if kind in ("not", "inv", "buf"):
        require(n == 1, f"{kind.upper()} has one input")
    else:
        require(n >= 2, f"{kind.upper()} requires at least two inputs")
    names = input_names(n)
    logic = Logic(names)
    logic.finish(logic.make(kind, names))
    return logic, lambda values: gate_function(kind, [values[x] for x in names])

class Layout:
    def __init__(self, logic: Logic, wn: int, wp: int, length: int, fixed: bool):
        require(4 <= wn <= 256 and 4 <= wp <= 256, "Reference W must be 4..256 lambda")
        require(2 <= length <= 32, "L must be 2..32 lambda")
        self.logic = logic
        self.wn, self.wp, self.length = wn, wp, length
        self.rectangles: list[Rect] = []
        self.pins: list[Pin] = []
        self.devices: list[Device] = []
        self.stage_info: list[dict] = []
        self.endpoints: dict[str, list[tuple[int, int]]] = defaultdict(list)
        sizes = [(wn * (len(g.inputs) if g.kind == "nand" and not fixed else 1),
                  wp * (len(g.inputs) if g.kind == "nor" and not fixed else 1))
                 for g in logic.gates]
        # Align the transistor rows and common rails across all primitive gates.
        self.n_y = 16
        n_top = self.n_y + max(w[0] for w in sizes)
        self.out_y = n_top + 10
        self.well_bottom = n_top + 18
        self.p_y = n_top + 28
        p_top = self.p_y + max(w[1] for w in sizes)
        self.vdd_y = p_top + 20
        self.gnd_y = 4
        self.well_top = self.vdd_y + 12
        self.pc_y = self.well_top + 12
        self.pin_via_y = self.pc_y + 14
        self.route_base = self.pin_via_y + 16
        x = 0
        for i, (g, (w_n, w_p)) in enumerate(zip(logic.gates, sizes)):
            x = self.primitive(i, g, x, w_n, w_p)
        self.width = x + 8
        self.rect("nwell", 0, self.well_bottom, self.width, self.well_top)
        self.rect("m1", 0, self.gnd_y - 4, self.width, self.gnd_y + 4)
        self.rect("m1", 0, self.vdd_y - 4, self.width, self.vdd_y + 4)
        self.route_signals()
        self.pins.extend([
            Pin("VDD", 5, self.vdd_y, "m1", len(logic.inputs)+2, "inout", "power"),
            Pin("GND", 5, self.gnd_y, "m1", len(logic.inputs)+3, "inout", "ground"),
        ])

    def rect(self, layer: str, x1: int, y1: int, x2: int, y2: int) -> None:
        self.rectangles.append(Rect(layer, x1, y1, x2, y2))

    def tile(self, layer: str, x: int, y: int, radius: int = CONTACT_HALF) -> None:
        self.rect(layer, x-radius, y-radius, x+radius, y+radius)

    def vwire(self, layer: str, x: int, y1: int, y2: int) -> None:
        r = METAL_HALF
        self.rect(layer, x-r, min(y1,y2)-r, x+r, max(y1,y2)+r)

    def hwire(self, layer: str, y: int, x1: int, x2: int) -> None:
        r = METAL_HALF
        self.rect(layer, min(x1,x2)-r, y-r, max(x1,x2)+r, y+r)

    def primitive(self, stage: int, gate: Gate, origin: int, wn: int, wp: int) -> int:
        n = len(gate.inputs)
        L = self.length
        c = [origin + 16 + j*(L+24) for j in range(n+1)]
        gl = [c[j]+12 for j in range(n)]
        gc = [x+L//2 for x in gl]
        active_left, active_right = c[0]-6, c[-1]+6
        out_x = active_right+14
        tap_x = out_x+18
        next_x = tap_x+18
        # PMOS and NMOS each use a single strip, with the same gate ordering.
        local = lambda row, j: f"LOCAL_{stage}_{row}_{j}"
        if gate.kind == "nand":
            p = ["VDD" if j % 2 == 0 else gate.output for j in range(n+1)]
            d = [gate.output] + [local("N", j) for j in range(1, n)] + ["GND"]
        elif gate.kind == "nor":
            p = ["VDD"] + [local("P", j) for j in range(1,n)] + [gate.output]
            d = ["GND" if j % 2 == 0 else gate.output for j in range(n+1)]
        else:
            p, d = ["VDD", gate.output], [gate.output, "GND"]
        self.rect("pdiff", active_left, self.p_y, active_right, self.p_y+wp)
        self.rect("ndiff", active_left, self.n_y, active_right, self.n_y+wn)
        # One well and one substrate tie per primitive; both to common rails.
        nt_y = self.vdd_y - 10
        pt_y = self.gnd_y
        self.tile("nsd", tap_x, nt_y, 3)
        self.tile("nsc", tap_x, nt_y)
        self.vwire("m1", tap_x, nt_y, self.vdd_y)
        self.tile("psd", tap_x, pt_y, 3)
        self.tile("psc", tap_x, pt_y)
        # Diffusion contacts and local rail/output routes.
        out_contacts = []
        for layer, contact, row_y, W, nets in (
                ("pdiff", "pdc", self.p_y, wp, p),
                ("ndiff", "ndc", self.n_y, wn, d)):
            cy = row_y + W//2
            for x, net in zip(c, nets):
                if net.startswith("LOCAL_"):
                    continue   # shared internal diffusion, no contact
                self.tile(contact, x, cy)
                if net == "VDD":
                    self.vwire("m1", x, cy, self.vdd_y)
                elif net == "GND":
                    self.vwire("m1", x, cy, self.gnd_y)
                else:
                    require(net == gate.output, "unexpected diffusion net")
                    self.vwire("m1", x, cy, self.out_y)
                    out_contacts.append(x)
            body = "VDD" if layer == "pdiff" else "GND"
            bulk_layer, bulk_y = ("nsd", nt_y) if body == "VDD" else ("psd", pt_y)
            for j, left in enumerate(gl):
                self.devices.append(Device(
                    stage, "pmos" if layer == "pdiff" else "nmos",
                    gate.inputs[j], nets[j], nets[j+1], body, W, L,
                    (left, row_y, left+L, row_y+W),
                    (("poly", left+L/2, row_y+W/2),
                     (layer, left-0.5, row_y+W/2),
                     (layer, left+L+0.5, row_y+W/2),
                     (bulk_layer, tap_x, bulk_y))))
        require(bool(out_contacts), "output has no diffusion connection")
        self.hwire("m1", self.out_y, min(out_contacts), out_x)
        # Signal lift to metal2 at output well away from active/poly.
        self.tile("via", out_x, self.out_y)
        self.endpoints[gate.output].append((out_x, self.out_y))
        # Gate stripes run to a field-poly pad above VDD/n-well. The input
        # poly contact and metal2 via are separated, never stacked.
        for x1, xc, net in zip(gl, gc, gate.inputs):
            self.rect("poly", x1, self.n_y-5, x1+L, self.pc_y+3)
            self.tile("poly", xc, self.pc_y, 3)
            self.tile("pc", xc, self.pc_y)
            self.vwire("m1", xc, self.pc_y, self.pin_via_y)
            self.tile("via", xc, self.pin_via_y)
            self.endpoints[net].append((xc, self.pin_via_y))
        self.stage_info.append({"index": stage, "kind": gate.kind, "inputs": list(gate.inputs),
                                "output": gate.output, "wn_lambda": wn, "wp_lambda": wp,
                                "length_lambda": L, "x_range": [origin, next_x]})
        return next_x

    def route_signals(self) -> None:
        # M1 horizontal net tracks over the cell row; M2 vertical escapes
        # cross other M1 tracks without connecting unless a via is painted.
        names = self.logic.inputs + [g.output for g in self.logic.gates]
        require(len(set(names)) == len(names), "Duplicate net name")
        ports = {n: i+1 for i,n in enumerate(self.logic.inputs)}
        ports["Y"] = len(self.logic.inputs)+1
        for i, net in enumerate(names):
            ep = self.endpoints[net]
            require(bool(ep), f"Net {net} has no route endpoints")
            y = self.route_base + i*TRACK_PITCH
            # Every track gets a deterministic access point at x=5.
            self.hwire("m1", y, 5, max(x for x,_ in ep))
            for x, from_y in ep:
                self.vwire("m2", x, from_y, y)
                self.tile("via", x, y)
            cls = "output" if net == "Y" else "input"
            self.pins.append(Pin(net, 5, y, "m1", ports.get(net),
                                 cls if net in ports else "inout", "signal"))
        self.height = self.route_base + (len(names)-1)*TRACK_PITCH + 8

class Union:
    def __init__(self, n: int):
        self.parents = list(range(n))
    def find(self, x: int) -> int:
        while self.parents[x] != x:
            self.parents[x] = self.parents[self.parents[x]]
            x = self.parents[x]
        return x
    def merge(self, a: int, b: int) -> None:
        a, b = self.find(a), self.find(b)
        if a != b:
            self.parents[b] = a

def subtract(rect: Rect, cut: Rect) -> list[Rect]:
    ov = rect.overlap(cut)
    if ov is None:
        return [rect]
    a,b,c,d = ov
    pieces = [(rect.x1,rect.y1,a,rect.y2), (c,rect.y1,rect.x2,rect.y2),
              (a,rect.y1,c,b), (a,d,c,rect.y2)]
    return [Rect(rect.layer,*q) for q in pieces if q[0] < q[2] and q[1] < q[3]]

def check_geometry(layout: Layout) -> list[dict]:
    """Connectivity via exact Manhattan rectangles and contact graph.
    Does not implement all Magic/MOSIS design rules or device extraction.
    """
    raw: dict[str,list[Rect]] = defaultdict(list)
    for r in layout.rectangles:
        raw[r.layer].append(r)
    well = raw["nwell"][0]
    for layer in ("pdiff","nsd"):
        require(all(well.contains(r) for r in raw[layer]), f"{layer} not inside N-well")
    for layer in ("ndiff","psd"):
        require(all(well.overlap(r) is None for r in raw[layer]), f"{layer} overlaps N-well")
    channels = []
    conductors: list[Rect] = []
    for layer in ("pdiff","ndiff"):
        for r in raw[layer]:
            pieces = [r]
            for poly in raw["poly"]:
                if (ov := r.overlap(poly)) is not None:
                    channels.append((layer, ov))
                    require(ov[1] == r.y1 and ov[3] == r.y2,
                            "Poly does not traverse full active width")
                    pieces = [q for p in pieces for q in subtract(p, poly)]
            conductors.extend(pieces)
    expected_channels = [("pdiff" if d.kind=="pmos" else "ndiff",d.channel)
                         for d in layout.devices]
    require(sorted(channels) == sorted(expected_channels), "Channel count/shape mismatch")
    for layer in ("poly","nsd","psd","m1","m2"):
        conductors.extend(raw[layer])
    ids: dict[str,list[int]] = defaultdict(list)
    for i,r in enumerate(conductors):
        ids[r.layer].append(i)
    union = Union(len(conductors))
    # Connect regions of the same conducting layer.
    for layer, ix in ids.items():
        # x sorting avoids checking clearly disjoint shapes.
        ix.sort(key=lambda i:conductors[i].x1)
        for a,i in enumerate(ix):
            r = conductors[i]
            for j in ix[a+1:]:
                other = conductors[j]
                if other.x1 > r.x2:
                    break
                if r.joins(other):
                    union.merge(i,j)
    # Contacts connect two specified planes, not arbitrary geometric overlap.
    for contact, (l1,l2) in CONTACT_PLANES.items():
        for r in raw[contact]:
            require(r.x2-r.x1 == 4 and r.y2-r.y1 == 4, f"Bad contact tile {r}")
            connected = []
            for layer in (l1,l2):
                full = [i for i in ids[layer] if conductors[i].contains(r)]
                require(bool(full), f"{contact} at {r.x1},{r.y1} lacks full {layer} overlap")
                connected.extend(full)
            for j in connected[1:]:
                union.merge(connected[0],j)
    def root_at(layer: str, x: float, y: float) -> int:
        roots = {union.find(i) for i in ids[layer] if conductors[i].has(x,y)}
        require(len(roots)==1,f"Unconnected or ambiguous probe on {layer} at ({x},{y})")
        return next(iter(roots))
    to_root: dict[str,int] = {}
    to_name: dict[int,str] = {}
    def bind(name: str, root: int) -> None:
        require(name not in to_root or to_root[name] == root, f"Open circuit on {name}")
        require(root not in to_name or to_name[root] == name,
                f"Short circuit: {name} and {to_name.get(root)}")
        to_root[name] = root
        to_name[root] = name
    for p in layout.pins:
        bind(p.name,root_at(p.layer,p.x,p.y))
    geometry_devices = []
    for d in layout.devices:
        roots = [root_at(*probe) for probe in d.probes]
        for name, root in zip((d.gate,d.left,d.right,d.body),roots):
            bind(name,root)
        geometry_devices.append({"stage":d.stage,"kind":d.kind,
            "gate":to_name[roots[0]],"left":to_name[roots[1]],
            "right":to_name[roots[2]],"bulk":to_name[roots[3]],
            "W_lambda":d.width,"L_lambda":d.length})
    require({union.find(i) for i in range(len(conductors))} == set(to_name),
            "Unintended floating conductor")
    # Selected generic spacing checks on disconnected conductors. Diffusion
    # across a channel is intentionally excluded from this simple check.
    for layer, minimum in (("m1",2),("m2",3),("poly",2)):
        ix = ids[layer]
        for a,i in enumerate(ix):
            r = conductors[i]
            for j in ix[a+1:]:
                s = conductors[j]
                if s.x1-r.x2 >= minimum:
                    break
                if union.find(i)==union.find(j):
                    continue
                dx=max(r.x1-s.x2,s.x1-r.x2,0)
                dy=max(r.y1-s.y2,s.y1-r.y2,0)
                require(dx*dx+dy*dy>=minimum*minimum,
                        f"Approximate {layer} spacing violation: {r} vs {s}")
    return geometry_devices

def simulate_stage(devices: list[dict], output: str, values: dict[str,int]) -> int:
    # Ideal DC switch model. A PMOS is on for a zero gate, an NMOS for one.
    edges: dict[str,set[str]] = defaultdict(set)
    for d in devices:
        on = values[d["gate"]] == (1 if d["kind"]=="nmos" else 0)
        if on:
            a,b = d["left"],d["right"]
            edges[a].add(b)
            edges[b].add(a)
    def reachable(start: str) -> set[str]:
        seen={start}
        stack=[start]
        while stack:
            for n in edges[stack.pop()]:
                if n not in seen:
                    seen.add(n)
                    stack.append(n)
        return seen
    h,l=reachable("VDD"),reachable("GND")
    require("GND" not in h, "DC rail short in switch model")
    require((output in h) != (output in l), f"Undriven/contending output: {output}")
    return int(output in h)

def vectors(n:int) -> list[tuple[int,...]]:
    if n <= 10:
        return list(itertools.product((0,1), repeat=n))
    rng=random.Random(44)
    out={(0,)*n,(1,)*n}
    for i in range(n):
        single=tuple(int(i==j) for j in range(n))
        out.add(single)
        out.add(tuple(1-v for v in single))
    out.update(tuple(rng.randrange(2) for _ in range(n)) for _ in range(256))
    return sorted(out)

def check_truth(layout: Layout, devices: list[dict], func: Callable) -> list[tuple]:
    by_stage: dict[int,list[dict]] = defaultdict(list)
    for d in devices:
        by_stage[d["stage"]].append(d)
    rows=[]
    for bits in vectors(len(layout.logic.inputs)):
        values=dict(zip(layout.logic.inputs,bits))
        expected=func(values)
        for i,g in enumerate(layout.logic.gates):
            values[g.output]=simulate_stage(by_stage[i],g.output,values)
        require(values["Y"]==expected, f"Truth mismatch: {bits}")
        rows.append((*bits,expected,values["Y"]))
    return rows

def write_preview(path: Path, layout: Layout, name: str) -> None:
    colors={"nwell":"#a8cbea","pdiff":"#d99f55","ndiff":"#3fbc91",
            "nsd":"#82cda5","psd":"#e6b975","poly":"#df4b4b",
            "m1":"#2d7bda","m2":"#8253be"}
    W,H=layout.width+22,layout.height+22
    lines=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{W*3}" height="{H*3}" viewBox="-11 -11 {W} {H}">',
           '<rect x="-11" y="-11" width="100%" height="100%" fill="#f7fafc"/>',
           f'<title>{html.escape(name)} — conceptual lambda geometry</title>',
           f'<g transform="translate(0 {layout.height}) scale(1 -1)">']
    order={l:i for i,l in enumerate(PAINT_ORDER)}
    for r in sorted(layout.rectangles,key=lambda x:order[x.layer]):
        color=colors.get(r.layer,"#202a36")
        opacity=.26 if r.layer=="nwell" else (.68 if r.layer in ("m1","m2","poly") else .92)
        lines.append(f'<rect x="{r.x1}" y="{r.y1}" width="{r.x2-r.x1}" height="{r.y2-r.y1}" fill="{color}" fill-opacity="{opacity}"/>')
    lines.append('</g>')
    for p in layout.pins:
        # all labels anchored on the left end of their corresponding track
        weight="bold" if p.port else "normal"
        lines.append(f'<text x="{p.x}" y="{layout.height-p.y-4}" font-size="5" font-family="Arial,sans-serif" font-weight="{weight}" fill="#142433">{html.escape(p.name)}</text>')
    lines.append('</svg>')
    path.write_text("\n".join(lines)+"\n",encoding="utf-8")

def union_rects(rects: list[Rect], layer: str) -> list[Rect]:
    """Exact disjoint union by x-sweep; merge identical y spans across slabs."""
    events: dict[int, list[tuple[int,int,int]]] = defaultdict(list)
    for r in rects:
        events[r.x1].append((r.y1,r.y2,1))
        events[r.x2].append((r.y1,r.y2,-1))
    xs=sorted(events)
    active: dict[tuple[int,int],int] = {}
    open_spans: dict[tuple[int,int],int] = {}
    result=[]
    for i,x in enumerate(xs):
        for lo,hi,delta in events[x]:
            k=(lo,hi)
            c=active.get(k,0)+delta
            if c:
                active[k]=c
            else:
                active.pop(k,None)
        intervals=[]
        for lo,hi in sorted(active):
            if intervals and lo<=intervals[-1][1]:
                intervals[-1]=(intervals[-1][0],max(intervals[-1][1],hi))
            else:
                intervals.append((lo,hi))
        current=set(intervals) if i+1<len(xs) else set()
        for span,start in list(open_spans.items()):
            if span not in current:
                result.append(Rect(layer,start,span[0],x,span[1]))
                del open_spans[span]
        for span in current:
            open_spans.setdefault(span,x)
    return sorted(result,key=lambda r:(r.y1,r.x1,r.y2,r.x2))

def native_tiles(layout: Layout) -> dict[str,list[Rect]]:
    """Construct native Magic tiles (not merely overlapping mask rectangles).
    Device tiles replace active + poly; contact tiles replace their two
    conductor regions. The N-well lies on its separate well plane.
    """
    raw: dict[str,list[Rect]]=defaultdict(list)
    for r in layout.rectangles:
        raw[r.layer].append(r)
    devices={"nfet":[],"pfet":[]}
    exclusions: dict[str,list[Rect]]=defaultdict(list)
    for d in layout.devices:
        layer="nfet" if d.kind=="nmos" else "pfet"
        t=Rect(layer,*d.channel)
        devices[layer].append(t)
        exclusions["poly"].append(t)
        exclusions["ndiff" if layer=="nfet" else "pdiff"].append(t)
    for contact,(a,b) in CONTACT_PLANES.items():
        exclusions[a].extend(raw[contact])
        exclusions[b].extend(raw[contact])
    tiles={}
    for layer,rs in raw.items():
        result=[]
        for r in rs:
            pieces=[r]
            for cut in exclusions[layer]:
                if r.overlap(cut) is not None:
                    pieces=[q for p in pieces for q in subtract(p,cut)]
            result.extend(pieces)
        tiles[layer]=union_rects(result,layer)
    for layer,rs in devices.items():
        # Keep each device explicitly represented; expected non-overlap.
        tiles[layer]=rs
    return tiles

def area(rects: list[Rect]) -> int:
    return sum((r.x2-r.x1)*(r.y2-r.y1) for r in rects)

def verify_native(path: Path, layout: Layout, layers: dict[str,str]) -> dict:
    """Parse the written file and reconstruct its conductor projections.
    Check same-plane non-overlap and exact geometric set equality. This
    validates our serialization, not Magic's own interpretation or LVS.
    """
    lines=path.read_text(encoding="ascii").splitlines()
    require(lines[:2]==["magic","tech scmos"] and lines[-1]=="<< end >>",
            "Invalid MAG header/terminator")
    reverse={v:k for k,v in layers.items()}
    parsed: dict[str,list[Rect]]=defaultdict(list)
    labels=[]; ports=[]; section=""
    for line in lines[2:]:
        if line.startswith("<< ") and line.endswith(" >>"):
            section=line[3:-3]
        elif line.startswith("rect ") and section!="checkpaint":
            require(section in reverse,f"Unexpected native layer {section}")
            k=reverse[section]
            parsed[k].append(Rect(k,*map(int,line.split()[1:])))
        elif line.startswith("rlabel "):
            labels.append(line.split()[-1])
        elif line.startswith("port "):
            require(bool(labels),"Port before label")
            ports.append((int(line.split()[1]),labels[-1]))
    want=sorted((p.port,p.name) for p in layout.pins if p.port is not None)
    require(ports==want,"Native port ordering/labels differ from design")
    require(set(labels)=={p.name for p in layout.pins},"Native label mismatch")
    require(len(parsed["nfet"])+len(parsed["pfet"])==len(layout.devices),
            "Native transistor count mismatch")
    raw: dict[str,list[Rect]]=defaultdict(list)
    for r in layout.rectangles:
        raw[r.layer].append(r)
    # The projections reproduce the intended abstract geometry exactly,
    # including diffusion/poly where Magic's transistor tile replaces them.
    projections={k:list(parsed[k]) for k in raw}
    for contact,(a,b) in CONTACT_PLANES.items():
        projections.setdefault(a,[]).extend(parsed[contact])
        projections.setdefault(b,[]).extend(parsed[contact])
    for key,active in (("nfet","ndiff"),("pfet","pdiff")):
        projections.setdefault(active,[]).extend(parsed[key])
        projections.setdefault("poly",[]).extend(parsed[key])
    for layer,rs in raw.items():
        orig=union_rects(rs,layer)
        actual=union_rects(projections.get(layer,[]),layer)
        require(area(orig)==area(actual) and area(union_rects(orig+actual,layer))==area(orig),
                f"Native serialization changes geometry on {layer}")
    # Separate physical planes must be free of overlapping distinct types.
    # Active/poly share one plane with diffusion/contact/transistor tiles;
    # metal1 and metal2 each share it with their contact images.
    planes=[
        ["poly","ndiff","pdiff","nsd","psd","nfet","pfet","pc","ndc","pdc","nsc","psc"],
        ["m1","pc","ndc","pdc","nsc","psc","via"],["m2","via"]
    ]
    for plane in planes:
        rs=[r for k in plane for r in parsed[k]]
        require(area(union_rects(rs,"plane"))==area(rs),
                f"Native tile overlap on plane {plane}")
    return {"status":"PASS (native ASCII syntax and exact geometry projection)",
            "rectangles_by_section":{layers[k]:len(v) for k,v in parsed.items() if v},
            "native_mosfet_count":len(parsed["nfet"])+len(parsed["pfet"]),
            "ports":[p[1] for p in ports]}

def write_native(path: Path, layout: Layout, layers: dict[str,str]) -> dict:
    tiles=native_tiles(layout)
    lines=["magic","tech scmos",f"timestamp {int(time.time())}",
           "# Python generated SCMOS native tiles; coordinates are lambda.",
           "<< checkpaint >>",f"rect -1 -1 {layout.width+1} {layout.height+1}"]
    for key in (*PAINT_ORDER,"nfet","pfet"):
        rs=tiles.get(key,[])
        if rs:
            lines.append(f"<< {layers[key]} >>")
            lines.extend(f"rect {r.x1} {r.y1} {r.x2} {r.y2}" for r in rs)
    lines.append("<< labels >>")
    for p in sorted(layout.pins,key=lambda z:z.port or 100000):
        lines.append(f"rlabel {layers[p.layer]} {p.x} {p.y} {p.x} {p.y} 1 {p.name}")
        if p.port is not None:
            cls="bidirectional" if p.cls=="inout" else p.cls
            lines.append(f"port {p.port} nsew {p.use} {cls}")
    lines.append("<< end >>")
    path.write_text("\n".join(lines)+"\n",encoding="ascii")
    return verify_native(path,layout,layers)

def tcl_script(layout: Layout, name: str, do_extract: bool) -> str:
    """Optional verification only; the .mag is already written by Python.
    No load/label/paint or forced Magic namespace dependency.
    """
    s=["# Verification script only; open this cell first in Magic.",
       f"# From a terminal: magic -T scmos {name}",
       "# Then source this file in Magic's Tcl console (not tclsh).",
       "# The .mag file exists even if this optional procedure fails.",
       "drc on",
       "catch {drc ignore none}",
       "catch {units lambda}",
       f"catch {{box values -1 -1 {layout.width+1} {layout.height+1}}}",
       "catch {drc check}",
       "drc catchup",
       "drc count",
       "if {![catch {drc list count total} n] && [string is integer -strict $n]} {",
       "    puts \"CMOS_DRC_TOTAL $n\"",
       "    if {$n > 0} {catch {drc why}}",
       "} else {puts {CMOS_DRC_TOTAL UNKNOWN}}"]
    if do_extract:
        s.extend(["extract path .","extract all","ext2spice lvs",
                  "ext2spice subcircuit top on","ext2spice merge none",
                  "ext2spice -p ."])
    s.append("puts {CMOS_VERIFY_OK}")
    return "\n".join(s)+"\n"

def read_mag(path: Path) -> dict:
    require(path.is_file() and path.stat().st_size>0, "Magic output MAG is missing or empty")
    lines=path.read_text(encoding="utf-8",errors="replace").splitlines()
    require(bool(lines) and lines[0].strip()=="magic","Not a Magic database")
    tech=[l.split(maxsplit=1)[1] for l in lines if l.startswith("tech ")]
    require(tech and tech[0].lower()=="scmos","Unexpected MAG technology")
    section=None
    rects=defaultdict(int)
    for l in lines:
        if l.startswith("<<") and l.endswith(">>"):
            section=l[2:-2].strip()
        elif section and l.startswith("rect "):
            rects[section]+=1
    # A labels-only or well-only database must not be reported as success.
    require(sum(rects.values()) >= 8 and len(rects)>=4,
            f"Magic produced suspiciously little geometry: {dict(rects)}")
    return {"technology":tech[0],"rectangles_by_section":dict(rects)}

def inspect_spice(path: Path, expected_count: int, ports: list[str]) -> dict:
    require(path.is_file() and path.stat().st_size>0, "Magic did not produce SPICE netlist")
    lines=path.read_text(encoding="utf-8",errors="replace").splitlines()
    # Conventional SCMOS emits MOSFET lines starting with M. This count is a
    # sanity check, not an LVS comparison. Merging is explicitly disabled.
    m=[l for l in lines if re.match(r"^\s*[Mm]\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+",l)]
    sub=next((l.split()[2:] for l in lines if l.strip().lower().startswith(".subckt ")),[])
    # Handle continuation lines in a potentially long subcircuit header.
    for i,l in enumerate(lines):
        if l.strip().lower().startswith(".subckt "):
            j=i+1
            while j<len(lines) and lines[j].lstrip().startswith("+"):
                sub.extend(lines[j].lstrip()[1:].split())
                j+=1
            break
    warnings=[]
    if len(m)!=expected_count:
        warnings.append(f"Expected {expected_count} MOSFETs, counted {len(m)}; inspect extracted devices/models")
    if [p.casefold() for p in sub] != [p.casefold() for p in ports]:
        warnings.append(f"Extracted subcircuit ports {sub!r}; expected {ports!r}")
    return {"mosfet_line_count":len(m),"expected_count":expected_count,
            "subcircuit_ports":sub,"warnings":warnings}

def run_magic(directory: Path, name: str, executable: str, rcfile: str|None,
              timeout: int, do_extract: bool, count: int, ports: list[str]) -> dict:
    found=shutil.which(executable)
    if not found and Path(executable).is_file():
        found=str(Path(executable).resolve())
    require(bool(found), "Magic executable not found. The native MAG already exists. Use --magic /path/to/magic or --native-only.")
    cmd=[str(Path(found).resolve()),"-dnull","-noconsole","-T","scmos"]
    if rcfile:
        cmd.extend(["-rcfile",str(Path(rcfile).expanduser().resolve())])
    # Load the existing layout via Magic's command-line cell argument.
    # No Tcl load command, and no Magic painting in this process.
    cmd.append(name)
    driver=('if {[catch {source {' + name + '_verify.tcl}} msg opts]} {\n'
            '    puts stderr "CMOS_DRIVER_ERROR: $msg"\n'
            '    puts stderr [dict get $opts -errorinfo]\n'
            '    exit 1\n'
            '}\n'
            'puts {CMOS_DRIVER_OK}\n'
            'flush stdout\n'
            'quit -noprompt\n')
    log=directory/"magic.log"
    try:
        proc=subprocess.run(cmd,cwd=directory,input=driver,text=True,
                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                            timeout=timeout,check=False)
        log.write_text(proc.stdout or "",encoding="utf-8")
    except subprocess.TimeoutExpired as exc:
        partial=exc.stdout or ""
        if isinstance(partial,bytes):
            partial=partial.decode("utf-8","replace")
        log.write_text(partial+"\nMAGIC TIMED OUT\n",encoding="utf-8")
        raise DesignError(f"Magic timed out. Inspect {log}") from exc
    text=proc.stdout or ""
    require(proc.returncode==0 and "CMOS_DRIVER_OK" in text and "CMOS_VERIFY_OK" in text
            and "CMOS_BUILD_ERROR" not in text and "CMOS_DRIVER_ERROR" not in text,
            f"Magic failed (exit={proc.returncode}). Inspect {log}")
    info=read_mag(directory/f"{name}.mag")
    info["drc_log_lines"]=[line for line in text.splitlines()
                            if "CMOS_DRC_REPORT" in line or "CMOS_DRC_TOTAL" in line or "error tile" in line.lower()
                            or "drc error" in line.lower()]
    match=re.search(r"(?m)^CMOS_DRC_TOTAL\s+(\d+)\s*$", text)
    info["drc_error_count"]=int(match.group(1)) if match else None
    info["lvs_run"]=False
    if do_extract:
        require((directory/f"{name}.ext").is_file(), "Missing extracted .ext file; inspect magic.log")
        info["spice_check"]=inspect_spice(directory/f"{name}.spice",count,ports)
    return info

def read_layers(path: str|None) -> dict[str,str]:
    layers=DEFAULT_LAYERS.copy()
    if path:
        override=json.loads(Path(path).read_text(encoding="utf-8"))
        require(isinstance(override,dict), "Layer map must be a JSON object")
        for key,value in override.items():
            require(key in layers and isinstance(value,str) and SAFE_NAME.fullmatch(value) is not None,
                    f"Invalid layer override: {key}: {value}")
            layers[key]=value
    require(len(set(layers.values()))==len(layers), "Native layer mappings must be distinct")
    return layers

def generate(args) -> int:
    if args.expr:
        require(args.inputs is None,"--inputs is inferred from --expr")
        logic,func=expression_logic(args.expr)
        name=args.name or "CUSTOM"
        label=args.expr
    else:
        kind=args.gate or "nand"
        n=args.inputs if args.inputs is not None else (1 if kind in ("not","inv","buf") else 2)
        logic,func=named_logic(kind,n)
        name=args.name or f"{kind.upper()}{n}"
        label=f"{kind.upper()}({n})"
    require(SAFE_NAME.fullmatch(name) is not None,"Use a simple alphanumeric cell name")
    layout=Layout(logic,args.wn,args.wp,args.length,args.fixed_width)
    devices=check_geometry(layout)
    rows=check_truth(layout,devices,func)
    layers=read_layers(args.layer_map)
    directory=Path(args.out_dir or f"{name}_native_layout").expanduser().resolve()
    require(not directory.exists(),f"Output directory already exists: {directory}; choose --out-dir")
    directory.mkdir(parents=True)
    native=write_native(directory/f"{name}.mag",layout,layers)
    (directory/f"{name}_verify.tcl").write_text(tcl_script(layout,name,not args.no_extract),encoding="utf-8")
    write_preview(directory/f"{name}.svg",layout,name)
    with (directory/f"{name}_truth.csv").open("w",newline="",encoding="utf-8") as f:
        writer=csv.writer(f)
        writer.writerow([*logic.inputs,"expected_Y","geometry_switch_Y"])
        writer.writerows(rows)
    ports=logic.inputs+["Y","VDD","GND"]
    manifest={"generator_version":VERSION,"cell":name,"logic":label,"technology":"scmos",
              "bounds_lambda":[layout.width,layout.height],
              "ports":ports,"reference_sizes_lambda":{"Wn":args.wn,"Wp":args.wp,"L":args.length},
              "series_stack_width_scaling":not args.fixed_width,
              "layer_map":layers,"stages":layout.stage_info,"device_count":len(devices),
              "devices":devices,"rectangle_count":len(layout.rectangles),
              "geometry_check":"PASS (abstract Manhattan/contact connectivity only)",
              "truth_check":{"status":"PASS","vectors":len(rows),
                             "exhaustive":len(logic.inputs)<=10},
              "native_mag":native,"magic":{"status":"not run"}}
    mf=directory/f"{name}.json"
    def save_manifest():
        mf.write_text(json.dumps(manifest,indent=2)+"\n",encoding="utf-8")
    save_manifest()
    print(f"Geometry/logic PASS: {len(devices)} MOSFETs, {len(rows)} vectors, {len(logic.gates)} primitives")
    print(f"Native MAG exported and checked: {directory/name}.mag")
    print(f"Preview, verification Tcl and truth table: {directory}")
    if args.emit_only:
        print("Native-only: editable MAG written; real Magic DRC/extraction not performed.")
        return 0
    try:
        info=run_magic(directory,name,args.magic,args.rcfile,args.timeout,
                       not args.no_extract,len(devices),ports)
        manifest["magic"]={"status":"verified by batch commands (not LVS)",**info}
        save_manifest()
        print(f"Opened native Magic database: {directory/name}.mag")
        print(f"Review DRC and extraction in {directory/'magic.log'}; no LVS was performed.")
        warnings=list(info.get("spice_check",{}).get("warnings",[]))
        drc_total=info.get("drc_error_count")
        if drc_total is None:
            warnings.append("DRC error count unavailable; inspect magic.log")
        elif drc_total:
            warnings.append(f"Magic DRC reports {drc_total} error tile(s); inspect magic.log")
        else:
            print("Magic reports zero DRC errors for the active SCMOS rule set.")
        for w in warnings:
            print("WARNING:",w,file=sys.stderr)
        return 2 if warnings else 0
    except (DesignError,OSError) as exc:
        manifest["magic"]={"status":"verification failed; native MAG retained","error":str(exc)}
        save_manifest()
        print(f"WARNING: {exc}",file=sys.stderr)
        print(f"The editable native layout was retained: {directory/name}.mag",file=sys.stderr)
        return 2

def self_test() -> None:
    tests=0
    with tempfile.TemporaryDirectory() as d:
        export=Path(d)/"selftest.mag"
        return self_test_native(export)

def self_test_native(export: Path) -> None:
    tests=0
    for kind in ("nand","nor","and","or","xor","xnor","not","buf"):
        ns=(1,) if kind in ("not","buf") else (2,3,5,8)
        for n in ns:
            logic,func=named_logic(kind,n)
            for w,l,fixed in ((6,2,False),(8,3,True)):
                layout=Layout(logic,w,12,l,fixed)
                d=check_geometry(layout)
                check_truth(layout,d,func)
                write_native(export,layout,DEFAULT_LAYERS)
                tests+=1
    for expression in ("~(A & B & C)","~(A | B | C | D)",
                       "(A & B) | (~C & D)", "A ^ B ^ C ^ D",
                       "~((A | B) & (C | D))","A & A", "~A", "A"):
        logic,func=expression_logic(expression)
        layout=Layout(logic,6,12,2,False)
        check_truth(layout,check_geometry(layout),func)
        write_native(export,layout,DEFAULT_LAYERS)
        tests+=1
    print(f"PASS {tests} geometry/truth/native MAG projection tests; actual Magic not invoked.")

def main() -> int:
    p=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    group=p.add_mutually_exclusive_group()
    group.add_argument("--gate",choices=("nand","nor","and","or","xor","xnor","not","inv","buf"))
    group.add_argument("--expr",help="Boolean expression with &, |, ^, ~ and parentheses")
    p.add_argument("--inputs",type=int,help="Fan-in; default 2, or 1 for NOT/BUF")
    p.add_argument("--name",help="Output cell name (letters/digits/underscore)")
    p.add_argument("--wn",type=int,default=6,help="Reference inverter NMOS width in lambda")
    p.add_argument("--wp",type=int,default=12,help="Reference inverter PMOS width in lambda")
    p.add_argument("--length",type=int,default=2,help="Channel length in lambda")
    p.add_argument("--fixed-width",action="store_true",help="Do not multiply series-stack widths")
    p.add_argument("--out-dir",help="New output directory; default <cell>_native_layout")
    p.add_argument("--magic",default="magic",help="Magic executable name or absolute path")
    p.add_argument("--rcfile",help="Optional SCMOS-specific Magic startup file")
    p.add_argument("--layer-map",help="JSON overrides for native Magic tile names (SCMOS only)")
    p.add_argument("--timeout",type=int,default=180,help="Batch timeout in seconds")
    p.add_argument("--native-only","--emit-only",dest="emit_only",action="store_true",help="Write editable MAG directly; skip Magic batch verification")
    p.add_argument("--no-extract",action="store_true",help="Run DRC only; skip SPICE extraction")
    p.add_argument("--self-test",action="store_true",help="Run offline geometry/truth/native export regression tests")
    args=p.parse_args()
    try:
        require(args.timeout>0,"Timeout must be positive")
        if args.self_test:
            self_test()
            return 0
        return generate(args)
    except (DesignError,OSError,ValueError,RecursionError) as exc:
        print(f"ERROR: {exc}",file=sys.stderr)
        return 1

if __name__=="__main__":
    sys.exit(main())
