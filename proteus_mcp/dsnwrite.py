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
LABEL_TAIL = b"Default Font\0WIRE LABEL\0" + bytes(4)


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
        for m in re.finditer(rb"\xbb(.{4})(.{4}).{6}([\x01-\x20])", d[self.c1:self.c2], re.S):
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
                        "name": label or dev[1:].decode("latin-1")})
        return out

    def pin_at(self, xy):
        c = self.pins.get(tuple(xy))
        return c[0] if c else None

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
        if struct.unpack_from("<I", self.data, slot)[0] or slot in self.slot_patch:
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
        off, woff = base, {}
        for kind, i in order:
            if kind == "w":
                woff[i] = off
            off += 25 if kind == "n" else len(recs[i])
        blob = b""
        for kind, i in order:
            if kind == "n":
                xy, ws = self.nodes[i]
                refs = [woff[w] for w in ws] + [0] * (4 - len(ws))
                blob += b"" + struct.pack("<ii", xy[0] * U, xy[1] * U) + struct.pack("<4I", *refs)
            else:
                blob += recs[i]
        d = bytearray(self.data)
        for slot, wi in self.slot_patch.items():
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
