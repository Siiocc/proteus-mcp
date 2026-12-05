"""Read geometry out of a Proteus 8 project (.pdsprj = zip with ROOT.DSN).

ROOT.DSN is an undocumented binary. What we need (reverse engineered against
Proteus 8.10 SP?, FILEVER 826):

* every device used by the design is embedded in the file: its symbol, a list of
  pin records and a "{*DEVICE} ..." property block.  A pin record is

      u8 elec_type, u8 flags, u16 0, i32 x, i32 y, i16 rot10, i16 mirror,
      "$PINxxx\\0" name "\\0" number "\\0"

  (x, y) is the *body* end of the pin; the wire end ("node") is the pin
  symbol's $MKRNODE marker transformed by (mirror, rot).
* pin symbols ($PINDEFAULT, $PINSHORT ...) are defined once with a $MKRNODE
  marker, e.g. (-200 thou, 0) for $PINDEFAULT.
* each placed part (after the "ISIS CIRCUIT FILE" marker) has a record
      u8 len, device_name, i32 x, i32 y, i16 rot10, i16 mirror, u32 eid ...
  where eid matches the EID=... property in a netlist (SDF) made by ISIS.

Units: 1 thou = 2540 internal units, y axis points up (same as the status bar).
Transform order: mirror first (bit0 = flip x, bit1 = flip y), then rotate by
rot10/10 degrees counter-clockwise.
"""
from __future__ import annotations

import math
import re
import struct
import zipfile
from dataclasses import dataclass, field

UNIT = 2540  # internal units per thou


def tf(x, y, rot10, mirror):
    if mirror & 1:
        x = -x
    if mirror & 2:
        y = -y
    a = math.radians(rot10 / 10.0)
    c, s = round(math.cos(a)), round(math.sin(a))
    return x * c - y * s, x * s + y * c


@dataclass
class PinDef:
    name: str
    number: str
    symbol: str
    elec: int
    x: int  # body end, thou
    y: int
    rot10: int
    mirror: int
    node: tuple = (0, 0)  # wire end in symbol coordinates (thou)


@dataclass
class Device:
    name: str
    pins: list = field(default_factory=list)
    props: str = ""


@dataclass
class Part:
    device: str
    x: int
    y: int
    rot10: int
    mirror: int
    eid: int
    ref: str = ""
    offset: int = 0

    def pin_xy(self, pin: PinDef):
        dx, dy = tf(pin.node[0], pin.node[1], self.rot10, self.mirror)
        return int(round(self.x + dx)), int(round(self.y + dy))


_STYLE_WORDS = {w.encode() for w in (
    "COMPONENT PIN PORT MARKER ACTUATOR INDICATOR VPROBE IPROBE TAPE GENERATOR TERMINAL "
    "SUBCIRCUIT WIRE BORDER TEMPLATE LABEL NAME Arial").split()} | {b"Default Font", b"2D GRAPHIC",
                                                              b"WIRE DOT", b"BUS WIRE"}

ELEC = {0: "passive", 1: "input", 2: "output", 3: "bidir", 4: "tristate", 5: "pull-up",
        6: "pull-down", 7: "power"}


class Design:
    def __init__(self, path):
        self.path = path
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            dsn = next((n for n in names if n.upper().endswith(".DSN")), None)
            if not dsn:
                raise ValueError("no .DSN inside project")
            self.data = z.read(dsn)
        d = self.data
        self.circuit_at = d.find(b"ISIS CIRCUIT FILE")
        if self.circuit_at < 0:
            raise ValueError("ISIS CIRCUIT FILE marker not found")
        self.pin_symbols = self._pin_symbols()
        self.devices = self._devices()
        self.parts = self._parts()

    # -- pin symbols ($PINDEFAULT ...) --------------------------------------
    def _pin_symbols(self):
        d = self.data[: self.circuit_at]
        out = {}
        for m in re.finditer(rb"[\x04-\x20](\$PIN[A-Z0-9_]+)(?=[^\x00A-Z0-9_])", d):
            name = m.group(1).decode()
            if name in out or d[m.start()] != len(m.group(1)):
                continue
            j = d.find(b"$MKRNODE", m.end(), m.end() + 1500)
            if j < 0:
                continue
            x, y = struct.unpack("<ii", d[j - 12:j - 4])
            out[name] = (x // UNIT, y // UNIT)
        out.setdefault("$PINDEFAULT", (-200, 0))
        return out

    # -- devices embedded in the design --------------------------------------
    def _devices(self):
        d = self.data[: self.circuit_at]
        blocks = [m.start() for m in re.finditer(rb"\{\*DEVICE\}", d)]
        pins = []
        for m in re.finditer(rb"(\$PIN[A-Z0-9_]*)\x00([^\x00]{0,40})\x00([^\x00]{0,12})\x00", d):
            s = m.start()
            elec, flags = d[s - 16], d[s - 15]
            x, y, rot, mir = struct.unpack("<iihh", d[s - 12:s])
            if x % 2540 or y % 2540:
                continue
            sym = m.group(1).decode()
            pd = PinDef(m.group(2).decode("latin-1"), m.group(3).decode("latin-1"), sym, elec,
                        x // UNIT, y // UNIT, rot, mir)
            nx, ny = self.pin_symbols.get(sym, self.pin_symbols["$PINDEFAULT"])
            tx, ty = tf(nx, ny, rot, mir)
            pd.node = (pd.x + tx, pd.y + ty)
            pins.append((s, pd))
        devices = {}
        prev = 0
        for b in blocks:
            mine = [pd for s, pd in pins if prev <= s < b]
            # device name = last length-prefixed name record before the first pin
            first = min([s for s, pd in pins if prev <= s < b], default=b)
            name = self._name_before(prev, first)
            end = d.find(b"\x00", b)
            props = d[b:end].decode("latin-1", "replace")
            if name:
                dev = Device(name, mine, props)
                devices.setdefault(name, dev)
            prev = b
        return devices

    def _name_before(self, lo, hi):
        d = self.data
        best = None
        for m in re.finditer(rb"\x00([\x02-\x20])([$A-Za-z0-9][\x20-\x7e]{1,31})", d[lo:hi]):
            L = m.group(1)[0]
            s = m.group(2)[:L]
            if len(s) == L and re.fullmatch(rb"[$A-Za-z0-9][A-Za-z0-9_\-+./ ]*", s) and not s.startswith(b"$PIN") \
                    and not s.startswith(b"$MKR") and s not in _STYLE_WORDS:
                best = s.decode()
                break  # the symbol name is the first record of the block
        return best

    # -- placed parts ----------------------------------------------------------
    def _parts(self):
        d = self.data
        names = sorted(self.devices, key=len, reverse=True)
        out = []
        seen = set()
        for name in names:
            nb = name.encode()
            pat = bytes([len(nb)]) + nb
            i = self.circuit_at
            while True:
                i = d.find(pat, i)
                if i < 0:
                    break
                q = i + 1 + len(nb)
                x, y, rot, mir, eid = struct.unpack("<iihhI", d[q:q + 16])
                i = q
                if x % UNIT or y % UNIT or abs(x) > 2_000_000_000 // 2 or rot % 900 or not (0 < eid < 100000):
                    continue
                if d[q + 16:q + 20] == b"\x30\xe0\x03\x00":  # text label record (font block follows)
                    continue
                if eid in seen:
                    continue
                seen.add(eid)
                out.append(Part(name, x // UNIT, y // UNIT, rot, mir, eid, offset=q))
        out.sort(key=lambda p: p.eid)
        return out

    def assign_refs(self, eid_to_ref: dict):
        for p in self.parts:
            p.ref = eid_to_ref.get(p.eid, p.ref)

    def part(self, ref):
        for p in self.parts:
            if p.ref == ref:
                return p
        raise KeyError(ref)
