"""Write wires and wire labels straight into ROOT.DSN (Proteus 8.10, FILEVER 826).

Format found by diffing files saved by ISIS before and after one GUI edit
(units: 1 thou = 2540; offsets are absolute file offsets into ROOT.DSN):

* The object list sits between the first "ISIS CIRCUIT FILE ... OBJECT DATA\\0"
  header and a 0xFF byte that directly precedes a second "ISIS CIRCUIT FILE"
  header.  The u32 right before the first header and one u32 in the tail that
  equals the second header's offset must be shifted when bytes are inserted.
* Components end with a table of one u32 per visible pin (same order as the
  device's pin records): offset of the wire attached to that pin, 0 = none.
  The table starts 25 bytes after the part's x field (x, y, rot, mirror, eid,
  9 more bytes).  Generators keep their single slot two bytes after their
  property text.
* A wire is   00 1d 00 00 00 00 c0 9e 00 00 00 40 00 00 01 ff ff ff 00
              ff ff ff 00 02 7f "WIRE\\0"  u16 nlabels  labels...
              u16 npoints  npoints * (i32 x, i32 y)
  A wire label is  ff lp(text) i32 x i32 y  <26 attribute bytes>
                   "Default Font\\0" "WIRE LABEL\\0" 00 00 00 00
* A free wire end (or a junction) is a node:  01 i32 x i32 y  4 * u32 wire
  offsets (unused = 0).  A wire record must directly follow its owner: the
  later of its end objects (ISIS writes node, its wires, node, its wires ...;
  a wire between two pins follows the later part).  We append at the end of
  the list as node + owned wires; pin-to-pin wires are split at a 2-way node
  so they too end on a node.  Loading a file that breaks this crashes ISIS
  (access violation in LXLCORE.DLL).
"""
from __future__ import annotations

import re
import shutil
import struct
import time
import zipfile

from . import dsn

U = dsn.UNIT
HEADER = b"ISIS CIRCUIT FILE"
WIRE_PREFIX = bytes.fromhex("00 1d 00 00 00 00 c0 9e 00 00 00 40 00 00 01 ff ff ff 00 ff ff ff 00 02 7f") + b"WIRE\0"
# copied from a label ISIS 8.10 placed itself
LABEL_ATTR = bytes.fromhex("00 00 00 00 00 00 30 00 00 00 30 e0 03 00 c0 19 03 00 00 00 00 00 01 20 ff 01")
# text records of a component instance, as ISIS 8.10 writes them (attributes, style)
TEXT_STYLES = [("0000000000003200000048d00500c0190300000000000120ff01", b"COMPONENT ID"),
               ("0000020000003500000030e00300c0190300000000000120ff01", b"COMPONENT VALUE"),
               ("0000020000003100000030e00300c0190300000000000020ff00", b"SUBCKT NAME"),
               ("0000000004003000000030e00300c0190300000000000120ff01", b"PROPERTIES")]
LABEL_TAIL = b"Default Font\0WIRE LABEL\0" + bytes(4)


LIBRARY_DIRS = [r"D:\Proteus 8 Professional\DATA\LIBRARY",
                r"C:\ProgramData\Labcenter Electronics\Proteus 8 Professional\DATA\LIBRARY",
                r"C:\Program Files (x86)\Labcenter Electronics\Proteus 8 Professional\DATA\LIBRARY"]
_PINOUT_CACHE = {}


def library_pinout(key):
    """Text of a *PINOUT block from the installed device libraries (first 200 bytes) or None."""
    if key in _PINOUT_CACHE:
        return _PINOUT_CACHE[key]
    import glob
    import os
    files = []
    for dr in [os.environ.get("PROTEUS_LIBRARY", "")] + LIBRARY_DIRS:
        if dr and os.path.isdir(dr):
            files += sorted(glob.glob(os.path.join(dr, "*.LIB")))
    name = key[len(b"*PINOUT "):].strip().decode("latin-1").upper()
    files.sort(key=lambda f: 0 if os.path.basename(f).upper()[:3] in name else 1)
    out = None
    for f in files:
        try:
            with open(f, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        i = data.find(key)
        if i >= 0:
            out = data[i:i + 200]
            break
    _PINOUT_CACHE[key] = out
    return out


class WriteError(Exception):
    pass


def _sign(v):
    return (v > 0) - (v < 0)


def label_record(text, x, y):
    raw = text.encode("latin-1")
    if not raw or len(raw) > 250 or any(c < 32 for c in raw):
        raise WriteError(f"bad label text {text!r}")
    return b"\xff" + bytes([len(raw)]) + raw + struct.pack("<ii", x * U, y * U) + LABEL_ATTR + LABEL_TAIL


def wire_record(points, labels=()):
    """points: [(x, y), ...] thou; labels: [(text, x, y), ...] thou."""
    out = WIRE_PREFIX + struct.pack("<H", len(labels))
    out += b"".join(label_record(*l) for l in labels)
    out += struct.pack("<H", len(points)) + b"".join(struct.pack("<ii", x * U, y * U) for x, y in points)
    return out


def clean(points):
    """Drop duplicate and collinear vertices; check segments are orthogonal."""
    pts = []
    for p in points:
        p = (int(p[0]), int(p[1]))
        if pts and p == pts[-1]:
            continue
        while len(pts) >= 2 and (_sign(pts[-1][0] - pts[-2][0]), _sign(pts[-1][1] - pts[-2][1])) == \
                (_sign(p[0] - pts[-1][0]), _sign(p[1] - pts[-1][1])):
            pts.pop()
        pts.append(p)
    if len(pts) < 2:
        raise WriteError(f"wire {points} has no length")
    for a, b in zip(pts, pts[1:]):
        if a[0] != b[0] and a[1] != b[1]:
            raise WriteError(f"wire segment {a}->{b} is diagonal; add a corner")
    return pts


def route(a, b, da=None, db=None, lead=100):
    """Orthogonal path a -> b. da/db: unit exit directions of pins at the ends (or None)."""
    if a[0] == b[0] or a[1] == b[1]:
        if not da or (_sign(b[0] - a[0]), _sign(b[1] - a[1])) == da:
            return [a, b]
    aa = (a[0] + da[0] * lead, a[1] + da[1] * lead) if da else a
    bb = (b[0] + db[0] * lead, b[1] + db[1] * lead) if db else b
    horiz = (da and da[1] == 0) or (not da and db and db[1] == 0) or (not da and not db)
    if horiz and da and db and da[1] == 0 and db[1] == 0 and             (_sign(bb[0] - aa[0]) == -da[0] or _sign(aa[0] - bb[0]) == -db[0]) and aa[0] != bb[0]:
        # the pins face away from each other: go around above (or below) both parts
        yd = max(a[1], b[1]) + 500 if a[1] + b[1] >= 0 else min(a[1], b[1]) - 500
        return clean([a, aa, (aa[0], yd), (bb[0], yd), bb, b])
    if horiz:
        mx = (aa[0] + bb[0]) // 2
        mx = round(mx / 100) * 100 if mx % 100 else mx
        mid = [(mx, aa[1]), (mx, bb[1])]
    else:
        my = (aa[1] + bb[1]) // 2
        my = round(my / 100) * 100 if my % 100 else my
        mid = [(aa[0], my), (bb[0], my)]
    return clean([a, aa, *mid, bb, b])


class Writer:
    def __init__(self, path):
        self.path = path
        with zipfile.ZipFile(path) as z:
            self.infos = z.infolist()
            self.members = {i.filename: z.read(i) for i in self.infos}
            self.comment = z.comment
        self.dsn_name = next(n for n in self.members if n.upper().endswith(".DSN"))
        self.data = bytearray(self.members[self.dsn_name])
        d = self.data
        self.c1 = d.find(HEADER)
        self.c2 = d.find(HEADER, self.c1 + 1)
        if self.c1 < 4 or self.c2 < 0 or d[self.c2 - 1] != 0xFF:
            raise WriteError("unexpected DSN layout (object list end not found)")
        hits = [m.start() for m in re.finditer(re.escape(struct.pack("<I", self.c2)), bytes(d[self.c2:]))]
        if len(hits) != 1:
            raise WriteError(f"expected one pointer to the sheet tail, found {len(hits)}")
        self.p_tail = self.c2 + hits[0]
        self.p_head = self.c1 - 4
        if struct.unpack_from("<I", d, self.p_head)[0] <= self.c2:
            raise WriteError("unexpected header pointer")
        self.insert_at = self.c2 - 1
        self.D = dsn.Design(path)
        self.pins = self._pin_slots()
        self.nodes = []   # [[(x, y), [wire index, ...]]]
        self.wires = []   # [{"points": [...], "labels": [...]}]
        self.slot_patch = {}  # slot offset -> wire index
        self.new_parts = []

    # -- pins and their pointer slots ------------------------------------------
    def _pin_slots(self):
        d = self.data
        out = {}
        for p in self.D.parts:
            dev = self.D.devices[p.device]
            if struct.unpack_from("<H", d, p.offset - len(p.device) - 3)[0] != len(dev.pins):
                continue  # pin table not where we expect: leave this part alone
            for i, pd in enumerate(dev.pins):
                node = p.pin_xy(pd)
                bx, by = dsn.tf(pd.x, pd.y, p.rot10, p.mirror)
                body = (p.x + bx, p.y + by)
                direction = (_sign(node[0] - body[0]), _sign(node[1] - body[1]))
                out.setdefault(node, []).append({"slot": p.offset + 25 + 4 * i, "dir": direction,
                                                 "name": f"{p.ref or p.device}.{pd.name}"})
        for g in self.generators():
            out.setdefault((g["x"], g["y"]), []).append({"slot": g["slot"], "dir": g["dir"], "name": g["name"]})
        return out

    def generators(self):
        d = bytes(self.data)
        out = []
        for m in re.finditer(rb"(?=[\xbb\xbc\x39](.{4})(.{4}).{6}([\x01-\x20]))", d[self.c1:self.c2], re.S):
            s = self.c1 + m.start()
            x, y = struct.unpack("<ii", m.group(1) + m.group(2))
            if x % U or y % U:
                continue
            n1 = d[s + 15]
            q = s + 16 + n1
            dev = d[q + 1:q + 1 + d[q]]
            if not dev.startswith(b"$"):
                continue
            pr = d.find(b"PROPERTIES\0", q, q + 600)
            if pr < 0:
                continue
            lo = pr + 15
            ln = struct.unpack_from("<I", d, lo)[0]
            end = lo + 4 + ln
            if ln > 4000 or d[end:end + 2] != b"\x00\x01":
                continue
            rot = struct.unpack_from("<H", d, s + 9)[0]
            dx, dy = dsn.tf(1, 0, rot if rot % 900 == 0 else 0, 0)
            name = re.search(rb"\xff([\x01-\x20])", d[q:pr])
            label = d[q + name.start() + 2:q + name.start() + 2 + name.group(1)[0]].decode("latin-1") if name else ""
            out.append({"x": x // U, "y": y // U, "slot": end + 2, "dir": (dx, dy),
                        "eid": struct.unpack_from("<H", d, s + 13)[0],
                        "name": label or dev[1:].decode("latin-1")})
        return out

    def pin_at(self, xy):
        c = self.pins.get(tuple(xy))
        return c[0] if c else None

    # -- part objects (texts + properties + placement tail) -------------------
    def part_object(self, part):
        """Byte layout of a placed component: 00, four text records (ref, value, value/subckt,
        properties), u32 len + property text, then the tail (u16 npins, lp device, x, y, rot,
        mirror, eid, 9 bytes, npins * u32 wire pointers)."""
        d = self.data
        q = part.offset
        k = d.rfind(b"Default Font\0COMPONENT ID\0", self.c1, q)
        for n in range(0, 64):
            s = k - 26 - 8 - n - 3
            if d[s] in (0, 8) and d[s + 1] == 0xFF and d[s + 2] == n:
                break
        else:
            raise WriteError(f"cannot find the start of part {part.device} @ {part.x},{part.y}")
        pos, texts = s + 1, []
        for _ in range(4):
            if d[pos] != 0xFF:
                raise WriteError("unexpected part text layout")
            n = d[pos + 1]
            xy = pos + 2 + n
            e = d.index(b"\0", xy + 8 + 26)
            e = d.index(b"\0", e + 1) + 1 + 4
            texts.append({"at": pos, "text": bytes(d[pos + 2:xy]).decode("latin-1"), "xy": xy, "end": e})
            pos = e
        ln = struct.unpack_from("<I", d, pos)[0]
        # short property text is kept inside the 4th text record and not repeated here
        tail = pos + 4 + (0 if texts[3]["text"] else ln)
        npins = len(self.D.devices[part.device].pins)
        end = q + 25 + 4 * npins
        if tail + 2 + 1 + len(part.device) != q:
            raise WriteError("unexpected part tail layout")
        return {"start": s, "texts": texts, "props": (pos, tail), "tail": tail, "end": end, "ref": texts[0]["text"]}

    def refs(self):
        out = {}
        for p in self.D.parts:
            try:
                out[self.part_object(p)["ref"]] = p
            except (WriteError, ValueError):
                pass
        return out

    def symbol_bbox(self, device):
        """(left, bottom, right, top) of the device graphic in thou: union of the bounding boxes
        drawing primitives store after their style name; falls back to the pin extents."""
        d = bytes(self.data[:self.c1])
        nb = device.encode("latin-1")
        boxes = []
        for m in re.finditer(re.escape(bytes([len(nb)]) + nb), d):
            s = m.end()
            size = struct.unpack_from("<I", d, s + 4)[0] if s + 8 <= len(d) else 0
            if not (40 < size < 1 << 20):
                continue
            body = d[s + 8:s + 4 + size]
            stop = min([i for i in (body.find(b"$MKR"), body.find(b"$PIN")) if i >= 0] or [len(body)])
            for c in re.finditer(rb"COMPONENT\x00", body[:stop]):
                q = c.end()
                if q + 20 > len(body):
                    continue
                if c.start() >= 26 and body[c.start() - 26] == 1:  # box: x, y, 0, w, h
                    x, y, _, w, h = struct.unpack_from("<iiiii", body, q)
                    if all(v % U == 0 for v in (x, y, w, h)):
                        xs, ys = sorted((x, x + w)), sorted((y, y + h))
                        boxes.append((xs[0] // U, ys[0] // U, xs[1] // U, ys[1] // U))
                    continue
                n, x1, y1, x2, y2 = struct.unpack_from("<Iiiii", body, q)
                if 0 < n < 10000 and x1 <= x2 and y1 <= y2 and all(v % U == 0 for v in (x1, y1, x2, y2)):
                    boxes.append((x1 // U, y1 // U, x2 // U, y2 // U))
            if boxes:
                break
        if not boxes:
            pts = [(pd.x, pd.y) for pd in self.D.devices[device].pins] or [(0, 0)]
            return min(x for x, _ in pts), min(y for _, y in pts), max(x for x, _ in pts), max(y for _, y in pts)
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))

    def device_component_props(self, device):
        """Property text a new instance starts with: the device's {*COMPONENT} section."""
        props = self.D.devices[device].props
        i = props.find("{*COMPONENT}")
        if i < 0:
            return "", None
        sec = props[i + len("{*COMPONENT}"):]
        ends = [j for j in (sec.find("\n*"), sec.find("\n{*")) if j >= 0]
        sec = sec[:min(ends) + 1] if ends else sec
        sec = sec[1:] if sec.startswith("\n") else sec
        m = re.search(r"^\{VALUE=(.*)\}\n", sec, re.M)
        value = m.group(1) if m else None
        if m:
            sec = sec[:m.start()] + sec[m.end():]
        return sec, value

    def part(self, device, x, y, rot10=0, mirror=0, ref=None, value=None):
        """Place another instance of a device already used in the design (cloned from it)."""
        if device not in self.D.devices:
            raise WriteError(f"{device} is not in the design; pick it first (proteus_pick)")
        src = next((p for p in self.D.parts if p.device == device), None)
        if src is None:
            return self._part_new(device, x, y, rot10, mirror, ref, value)
        o = self.part_object(src)
        d = self.data
        eid = self._next_eid()
        if ref is None:
            ref = self.next_ref(device)
        dx, dy = x - src.x, y - src.y
        out = bytearray([d[o["start"]]])  # 0 = plain, 8 = animated (LED, 7-segment ...)
        for i, t in enumerate(o["texts"]):
            rec = bytearray(d[t["at"]:t["end"]])
            if i == 0 or (i == 1 and value is not None):
                raw = (ref if i == 0 else value).encode("latin-1")
                rec = bytearray(b"\xff" + bytes([len(raw)]) + raw) + rec[2 + rec[1]:]
            n = rec[1]
            tx, ty = struct.unpack_from("<ii", rec, 2 + n)
            # text offset relative to the source origin, rotated with the part
            ox, oy = tx // U - src.x, ty // U - src.y
            ox, oy = dsn.tf(*dsn.tf(ox, oy, -src.rot10, 0), rot10, 0) if (rot10 or src.rot10) else (ox, oy)
            struct.pack_into("<ii", rec, 2 + n, (x + ox) * U, (y + oy) * U)
            out += rec
        out += d[o["props"][0]:o["tail"]]
        tail = bytearray(d[o["tail"]:o["end"]])
        q = 2 + 1 + len(device)
        struct.pack_into("<iihhI", tail, q, x * U, y * U, rot10, mirror, eid)
        for i in range(len(self.D.devices[device].pins)):
            struct.pack_into("<I", tail, q + 25 + 4 * i, 0)
        out += tail
        self.new_parts.append({"device": device, "x": x, "y": y, "rot10": rot10, "mirror": mirror,
                               "eid": eid, "ref": ref, "bytes": bytes(out)})
        self._register_new_pins(len(self.new_parts) - 1)
        return ref

    def elements(self, device):
        """Gates per package, from the device's *PINOUT block (ELEMENTS=n)."""
        m = re.search(r"PINOUT=([^\n]+)", self.D.devices[device].props)
        name = (m.group(1).strip() if m else device).encode("latin-1")
        d = bytes(self.data[:self.c1])
        key = b"*PINOUT " + name + b"\n"
        i = d.find(key)
        blk = d[i:i + 200] if i >= 0 else library_pinout(key)
        m = re.search(rb"ELEMENTS=(\d+)", blk or b"")
        return int(m.group(1)) if m else 1

    def _register_new_pins(self, idx):
        n = self.new_parts[idx]
        part = dsn.Part(n["device"], n["x"], n["y"], n["rot10"], n["mirror"], n["eid"], n["ref"])
        n["part"] = part
        for i, pd in enumerate(self.D.devices[n["device"]].pins):
            node = part.pin_xy(pd)
            bx, by = dsn.tf(pd.x, pd.y, part.rot10, part.mirror)
            direction = (_sign(node[0] - part.x - bx), _sign(node[1] - part.y - by))
            self.pins.setdefault(node, []).append({"slot": ("new", idx, i), "dir": direction,
                                                   "name": f"{n['ref']}.{pd.name}"})

    def new_pin(self, ref, pin):
        """(x, y) of a pin of a part added in this batch, or None if ref is not one of them."""
        for n in self.new_parts:
            if n["ref"] == ref:
                pins = self.D.devices[n["device"]].pins
                c = [pd for pd in pins if pd.name == pin] or [pd for pd in pins if pd.number == pin] or                     [pd for pd in pins if pd.name.upper() == pin.upper()]
                if not c:
                    raise WriteError(f"{ref} ({n['device']}) has no pin {pin!r}")
                return n["part"].pin_xy(c[0])
        return None

    def _part_new(self, device, x, y, rot10, mirror, ref, value=None):
        """First instance of a picked device: texts laid out the way ISIS does it."""
        eid = self._next_eid()
        ref = ref or self.next_ref(device)
        props, default = self.device_component_props(device)
        value = value or default
        l, b, r, t = self.symbol_bbox(device)
        offs = [(l - 8, t + 8), (l - 8, b - 8), (l - 8, b - 108), (l - 8, b - 108)]
        texts = [ref, value or device, device, ""]
        out = bytearray(b"\x00")
        for i, (attr, style) in enumerate(TEXT_STYLES):
            raw = texts[i].encode("latin-1")
            ox, oy = dsn.tf(*offs[i], rot10, 0) if rot10 else offs[i]
            out += (b"\xff" + bytes([len(raw)]) + raw + struct.pack("<ii", (x + ox) * U, (y + oy) * U)
                    + bytes.fromhex(attr) + b"Default Font\x00" + style + b"\x00" + bytes(4))
        praw = props.encode("latin-1")
        out += struct.pack("<I", len(praw)) + praw
        npins = len(self.D.devices[device].pins)
        nb = device.encode("latin-1")
        out += struct.pack("<H", npins) + bytes([len(nb)]) + nb
        out += struct.pack("<iihhI", x * U, y * U, rot10, mirror, eid) + bytes(9) + bytes(4 * npins)
        self.new_parts.append({"device": device, "x": x, "y": y, "rot10": rot10, "mirror": mirror,
                               "eid": eid, "ref": ref, "bytes": bytes(out)})
        self._register_new_pins(len(self.new_parts) - 1)
        return ref

    def _next_eid(self):
        return max([p.eid for p in self.D.parts] + [g["eid"] for g in self.generators()]
                   + [n["eid"] for n in self.new_parts]
                   # probes / generators also carry their id as text ("P" or "M" + 8 hex digits)
                   + [int(m.group(1), 16) for m in re.finditer(rb"\t[A-Z]([0-9A-F]{8})", bytes(self.data))]
                   + [0]) + 1

    def next_ref(self, device):
        """U<n>:<gate> like ISIS: fill free gates of an existing package of this device first."""
        props = self.D.devices[device].props
        gates = self.elements(device)
        m = re.search(r"PREFIX=([A-Za-z_]+)", props)
        prefix = m.group(1) if m else "U"
        refs = self.refs()
        used = set(refs) | {n["ref"] for n in self.new_parts}
        same = [r for r, p in refs.items() if p.device == device] +                [n["ref"] for n in self.new_parts if n["device"] == device]
        if gates > 1:
            for r in sorted({x.split(":")[0] for x in same}, key=lambda r: int(re.sub(r"\D", "", r) or 0)):
                for g in "ABCDEFGHIJKLMNOP"[:gates]:
                    if f"{r}:{g}" not in used:
                        return f"{r}:{g}"
        nums = [int(m.group(1)) for r in used for m in [re.match(re.escape(prefix) + r"(\d+)", r)] if m]
        base = f"{prefix}{max(nums + [0]) + 1}"
        return f"{base}:A" if gates > 1 else base

    # -- building ---------------------------------------------------------------
    def _node(self, xy, wi):
        for n in self.nodes:
            if n[0] == xy:
                if len(n[1]) >= 4:
                    raise WriteError(f"more than 4 wires meet at {xy}")
                n[1].append(wi)
                return
        self.nodes.append([xy, [wi]])

    def _end(self, xy, wi):
        pin = self.pin_at(xy)
        if pin is None:
            self._node(xy, wi)
            return
        slot = pin["slot"]
        if slot in self.slot_patch or (not isinstance(slot, tuple) and struct.unpack_from("<I", self.data, slot)[0]):
            raise WriteError(f"pin {pin['name']} at {xy} already has a wire; connect to it with a label instead")
        self.slot_patch[slot] = wi

    def wire(self, points, labels=()):
        """Add a wire through [x, y] points (thou). labels: [(text, x, y)]."""
        a, b = tuple(map(int, points[0])), tuple(map(int, points[-1]))
        if len(points) == 2 and a[0] != b[0] and a[1] != b[1]:
            pa, pb = self.pin_at(a), self.pin_at(b)
            pts = route(a, b, pa and pa["dir"], pb and pb["dir"])
        else:
            pts = clean(points)
        if self.pin_at(pts[0]) and self.pin_at(pts[-1]):
            # every wire must follow a node it ends on: split pin-to-pin wires at a 2-way node
            if len(pts) > 2:
                k = len(pts) // 2
                first, second = pts[:k + 1], pts[k:]
            else:
                (x1, y1), (x2, y2) = pts
                m = ((x1 + x2) // 2, (y1 + y2) // 2)
                first, second = [pts[0], m], [m, pts[1]]
            self._add(first, [l for l in labels if self._on(first, l)])
            self._add(second, [l for l in labels if not self._on(first, l)])
        else:
            self._add(pts, list(labels))

    @staticmethod
    def _on(pts, label):
        _, x, y = label
        return any(min(a[0], b[0]) - 10 <= x <= max(a[0], b[0]) + 10 and
                   min(a[1], b[1]) - 10 <= y <= max(a[1], b[1]) + 10 for a, b in zip(pts, pts[1:]))

    def _add(self, pts, labels):
        wi = len(self.wires)
        self.wires.append({"points": pts, "labels": labels})
        self._end(pts[0], wi)
        self._end(pts[-1], wi)
        return wi

    def label_pin(self, xy, text, length=200):
        """Stub out of the pin at xy along its direction and put a wire label on it."""
        pin = self.pin_at(xy)
        if pin is None:
            raise WriteError(f"no pin at {xy}")
        dx, dy = pin["dir"]
        end = (xy[0] + dx * length, xy[1] + dy * length)
        mid = ((xy[0] + end[0]) // 2, (xy[1] + end[1]) // 2)
        pos = (mid[0], mid[1] + 8) if dy == 0 else (mid[0] + 8, mid[1])
        return self.wire([xy, end], [(text, *pos)])

    def label_on(self, xy, text):
        """Put a label on a wire added in this batch that passes through xy."""
        x, y = xy
        for w in self.wires:
            for a, b in zip(w["points"], w["points"][1:]):
                if (a[0] == b[0] == x and min(a[1], b[1]) <= y <= max(a[1], b[1])) or \
                        (a[1] == b[1] == y and min(a[0], b[0]) <= x <= max(a[0], b[0])):
                    w["labels"].append((text, x, y + 8) if a[1] == b[1] else (text, x + 8, y))
                    return
        raise WriteError(f"no new wire passes through {xy} to carry label {text!r}")

    # -- output -----------------------------------------------------------------
    def render(self):
        """Records go node, then the wires whose last node it is (as ISIS writes them)."""
        base = self.insert_at
        recs = [wire_record(w["points"], w["labels"]) for w in self.wires]
        owner = {}
        for ni, (_, ws) in enumerate(self.nodes):
            for wi in ws:
                owner[wi] = ni
        if len(owner) != len(self.wires):
            raise WriteError("internal: a wire without a node end")
        order = []
        for ni in range(len(self.nodes)):
            order.append(("n", ni))
            order += [("w", wi) for wi in range(len(self.wires)) if owner[wi] == ni]
        parts_blob = bytearray()
        pstart = []
        for n in self.new_parts:
            pstart.append(base + len(parts_blob))
            parts_blob += n["bytes"]
        off, woff = base + len(parts_blob), {}
        for kind, i in order:
            if kind == "w":
                woff[i] = off
            off += 25 if kind == "n" else len(recs[i])
        for slot, wi in self.slot_patch.items():
            if isinstance(slot, tuple):
                _, idx, i = slot
                n = self.new_parts[idx]
                npins = len(self.D.devices[n["device"]].pins)
                pos = pstart[idx] - base + len(n["bytes"]) - 4 * npins + 4 * i
                struct.pack_into("<I", parts_blob, pos, woff[wi])
        blob = bytes(parts_blob)
        for kind, i in order:
            if kind == "n":
                xy, ws = self.nodes[i]
                refs = [woff[w] for w in ws] + [0] * (4 - len(ws))
                blob += b"" + struct.pack("<ii", xy[0] * U, xy[1] * U) + struct.pack("<4I", *refs)
            else:
                blob += recs[i]
        d = bytearray(self.data)
        for slot, wi in self.slot_patch.items():
            if not isinstance(slot, tuple):
                struct.pack_into("<I", d, slot, woff[wi])
        n = len(blob)
        for p in (self.p_head, self.p_tail):
            struct.pack_into("<I", d, p, struct.unpack_from("<I", d, p)[0] + n)
        return bytes(d[:base]) + blob + bytes(d[base:])

    def save(self, path=None, backup=True):
        path = path or self.path
        new = self.render()
        if backup and path == self.path:
            shutil.copyfile(self.path, self.path + ".offline.bak")
        members = dict(self.members, **{self.dsn_name: new})
        tmp = path + ".tmp"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.comment = self.comment
            for info in self.infos:
                z.writestr(info, members[info.filename])
        for _ in range(20):
            try:
                shutil.move(tmp, path)
                break
            except PermissionError:
                time.sleep(0.25)
        else:
            raise WriteError(f"cannot replace {path} (locked?)")
        return {"wires": len(self.wires), "nodes": len(self.nodes), "bytes": len(new) - len(self.data)}
