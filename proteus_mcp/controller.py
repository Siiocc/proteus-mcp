"""High level Proteus operations used by the MCP server."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import win32con
import win32gui

from . import coords, dsn, dsnwrite, sdf, win

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "templates" / "blank.pdsprj"
SCHEMATIC_TAB = 8511  # global toolbar: Schematic Capture
CLOSE_PROJECT = 518
SHOTS = Path(os.environ.get("PROTEUS_MCP_OUT", ROOT / "out"))


class Session:
    def __init__(self):
        self.p: win.Proteus | None = None
        self.view: coords.ViewMap | None = None
        self.view_key = None
        self.project: str | None = None

    # ---------------------------------------------------------------- basics
    def proteus(self, launch=None) -> win.Proteus:
        if self.p and win32gui.IsWindow(self.p.main):
            try:
                self.p.refresh()
                return self.p
            except win.ProteusError:
                pass
        main = win.find_main()
        if main and " - Schematic Capture" not in win32gui.GetWindowText(main) and                 win32gui.GetWindowText(main).count(" - ") == 1:
            # a project is open but its schematic tab is not: open it (global toolbar button)
            win32gui.PostMessage(main, win32con.WM_COMMAND, SCHEMATIC_TAB, 0)
            time.sleep(2.5)
        self.p = win.attach(launch)
        self.view = None
        return self.p

    @staticmethod
    def is_file_dialog(h):
        return win.find_child(h, cls="ComboBoxEx32") is not None or win.find_child(h, cls="DirectUIHWND") is not None

    def wait_file_dialog(self, timeout=15, save_changes=False):
        p = self.proteus()
        t = time.time()
        while time.time() - t < timeout:
            for h, title in win.dialogs_of(p.pid):
                if win32gui.GetClassName(h) == "#32770" and self.is_file_dialog(h):
                    time.sleep(0.2)
                    return h
            self.close_popups(accept=save_changes)
            time.sleep(0.2)
        raise win.ProteusError("file dialog did not appear")

    def close_popups(self, accept=False):
        """Dismiss stray message boxes owned by Proteus (never file dialogs). Returns their texts."""
        p = self.proteus()
        out = []
        for h, title in win.dialogs_of(p.pid):
            if win32gui.GetClassName(h) != "#32770" or self.is_file_dialog(h):
                continue
            if title in ("Netlist Compiler",):
                continue
            msg = " | ".join(win.text(c) for c in win._children(h)
                             if win32gui.GetClassName(c) == "Static" and "=" not in win.text(c)[:3])
            out.append(f"{title}: {msg}".strip())
            ids = ([208, 1, 6] if accept else [209, 2, 7]) + [208, 1, 2]
            for cid in ids:
                b = win.dlg_item(h, cid)
                if b:
                    win.click_button(h, cid)
                    break
            time.sleep(0.3)
        return out

    def current_project(self):
        p = self.proteus()
        for path, cid in win.menu_tree(p.main):
            if path.startswith("File/1 "):
                f = path[len("File/1 "):].strip()
                return f if f.lower().endswith(".pdsprj") else f + ".pdsprj"
        return self.project

    def status(self):
        p = self.proteus()
        return {
            "title": p.title,
            "project": self.current_project(),
            "simulation": p.sim_state(),
            "devices_in_selector": p.list_items("DEVICES"),
            "dialogs": [t for _, t in win.dialogs_of(p.pid)],
            "view_calibrated": bool(self.view),
        }

    # -------------------------------------------------------------- projects
    def open(self, path):
        path = str(Path(path).resolve())
        if not os.path.exists(path):
            raise win.ProteusError(f"{path} does not exist")
        if not win.find_main():
            self.p = win.attach(path)
        else:
            p = self.proteus()
            p.command(win.CMD["open_project"], post=True, wait=0.5)
            # a "save changes?" prompt may come first -> answer No
            d = self.wait_file_dialog(save_changes=False)
            win.file_dialog_set(d, path)
            self._wait_title(Path(path).stem)
        self.project = path
        self.view = None
        return self.status()

    def _wait_title(self, stem, timeout=30):
        t = time.time()
        while time.time() - t < timeout:
            time.sleep(0.5)
            self.close_popups(accept=True)
            p = self.proteus()
            if p.title.lower().startswith(stem.lower() + " -"):
                time.sleep(1)
                p.refresh()
                return
        raise win.ProteusError(f"project {stem} did not finish loading (title: {self.proteus().title})")

    def new(self, path, open_it=True):
        path = Path(path).resolve()
        if path.suffix.lower() != ".pdsprj":
            path = path.with_suffix(".pdsprj")
        if path.exists():
            raise win.ProteusError(f"{path} already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(TEMPLATE, path)
        return self.open(path) if open_it else {"created": str(path)}

    def save(self, path=None):
        p = self.proteus()
        if not path:
            p.command(win.CMD["save"], wait=1.0)
            self.close_popups(accept=True)
            return self.current_project()
        path = str(Path(path).resolve())
        p.command(win.CMD["save_as"], post=True, wait=0.5)
        d = self.wait_file_dialog()
        win.file_dialog_set(d, path)
        time.sleep(1.0)
        self.close_popups(accept=True)  # overwrite?
        self._wait_title(Path(path).stem)
        self.project = path
        return path

    # -------------------------------------------------------------- netlist
    def netlist(self):
        p = self.proteus()
        out = Path(tempfile.gettempdir()) / f"proteus_mcp_{os.getpid()}.SDF"
        if out.exists():
            out.unlink()
        p.command(win.CMD["netlist"], post=True, wait=0.3)
        d = win.wait_dialog("Netlist Compiler", p.pid, timeout=10, cls="#32770")
        if not d:
            raise win.ProteusError("Netlist Compiler dialog did not appear")
        for cid in (513, 1025, 1537, 2049, 2560):  # File, Logical, Whole design, Flatten, SDF
            win.click_button(d, cid)
        win32gui.PostMessage(d, win32con.WM_COMMAND, 1, 0)
        f = self.wait_file_dialog()  # titled "Complile Netlist" (sic)
        win.file_dialog_set(f, str(out))
        t = time.time()
        while time.time() - t < 15 and not out.exists():
            time.sleep(0.2)
        time.sleep(0.3)
        self.close_popups(accept=True)
        if not out.exists():
            raise win.ProteusError("netlist was not written")
        text = out.read_text(encoding="latin-1")
        return sdf.parse(text), text

    def design(self, save=True):
        """Parts with absolute pin coordinates (saves the project first)."""
        if save:
            self.save()
        path = self.current_project()
        D = dsn.Design(path)
        nl, _ = self.netlist()
        D.assign_refs(sdf.eid_map(nl))
        return D, nl

    def parts_report(self, D: dsn.Design):
        out = []
        for part in D.parts:
            dev = D.devices.get(part.device)
            pins = {}
            if dev:
                for pd in dev.pins:
                    key = pd.name if pd.name else pd.number
                    if pd.elec == 7 and not pd.number:  # hidden power pins of gates
                        continue
                    pins[key] = {"xy": part.pin_xy(pd), "num": pd.number, "type": dsn.ELEC.get(pd.elec, pd.elec)}
            out.append({"ref": sdf._short(part.ref) if part.ref else f"#eid{part.eid}", "device": part.device, "xy": (part.x, part.y),
                        "rotation": -part.rot10 / 10 if part.rot10 else 0, "mirror": part.mirror, "pins": pins})
        return out

    # -------------------------------------------------------------- view
    def ensure_view(self, fg):
        p = self.proteus()
        _, _, cw, ch = win32gui.GetClientRect(p.canvas)
        key = (cw, ch, p.title)
        p.command(win.CMD["zoom_sheet"], wait=0.6)
        if self.view and self.view_key == key:
            return self.view
        cache = SHOTS / "calibration.json"
        skey = f"{cw}x{ch}|{p.title}"
        try:
            data = json.loads(cache.read_text())
        except Exception:
            data = {}
        if skey in data:
            v = data[skey]
            self.view = coords.ViewMap(v["ax"], v["bx"], v["ay"], v["by"], (cw, ch))
        else:
            self.view, obs = coords.calibrate(p, fg)
            data[skey] = self.view.as_dict()
            SHOTS.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data, indent=1))
        self.view_key = key
        return self.view

    def px(self, x, y):
        return self.view.to_px(x, y)

    # -------------------------------------------------------------- devices
    def pick(self, name):
        p = self.proteus()
        if name in p.list_items("DEVICES"):
            return name
        before = set(p.list_items("DEVICES"))
        p.command(win.CMD["pick_parts"], post=True, wait=0.5)
        d = win.wait_dialog("Pick Devices", p.pid, timeout=15, cls="QWidget")
        if not d:
            raise win.ProteusError("Pick Devices dialog did not appear")
        time.sleep(0.8)
        e = None
        for c in win._children(d):
            if win32gui.GetWindowText(c) == "keywordsEdit":
                e = c
        if not e:
            raise win.ProteusError("keyword box not found in Pick Devices")
        win.post_key(e, win32con.VK_END)
        for _ in range(40):
            win.post_key(e, win32con.VK_BACK)
        win.post_text(e, name)
        time.sleep(2.0)
        win.post_key(e, win32con.VK_RETURN)
        t = time.time()
        while time.time() - t < 8 and win32gui.IsWindow(d) and win32gui.IsWindowVisible(d):
            time.sleep(0.2)
        if win32gui.IsWindow(d) and win32gui.IsWindowVisible(d):
            win32gui.PostMessage(d, win32con.WM_CLOSE, 0, 0)
            raise win.ProteusError(f"no library match for {name!r}")
        added = [x for x in p.list_items("DEVICES") if x not in before]
        if name not in p.list_items("DEVICES"):
            raise win.ProteusError(f"Pick Devices added {added} instead of {name!r} (not in library?)")
        return name

    def set_orientation(self, rotation=0, mirror=""):
        """rotation: degrees counter-clockwise (0/90/180/270); mirror: '', 'x' or 'y'."""
        p = self.proteus()
        tb = p.toolbars["Orientation"]
        edit = win.find_child(win32gui.GetParent(tb), cls="Edit")

        def angle():
            s = "".join(ch for ch in win.text(edit) if ch in "-0123456789")
            return int(s or 0) % 360
        want = int(rotation) % 360
        for _ in range(4):
            if angle() == want:
                break
            p.toolbar_command("Orientation", win.ORIENT["ccw"], wait=0.1)
        for m, cid in (("x", win.ORIENT["mirror_x"]), ("y", win.ORIENT["mirror_y"])):
            on = p.button_checked("Orientation", cid)
            if on != (m in (mirror or "")):
                p.toolbar_command("Orientation", cid, wait=0.1)
        return angle()


    # -------------------------------------------------------------- placing
    TERMINAL_NODE = {"DEFAULT": (100, 0), "INPUT": (100, 0), "OUTPUT": (-100, 0), "BIDIR": (-100, 0),
                     "POWER": (0, -100), "GROUND": (0, 100), "CHASSIS": (0, 100), "BUS": (0, 100),
                     "NC": (100, 0), "DYNAMIC": (100, 0)}

    def node_of(self, kind, item, x, y, rotation=0, mirror=""):
        if kind == "terminal":
            off = self.TERMINAL_NODE.get(item.upper(), (0, 0))
        else:  # generators / probes connect at their origin
            off = (0, 0)
        m = (1 if "x" in (mirror or "") else 0) | (2 if "y" in (mirror or "") else 0)
        dx, dy = dsn.tf(off[0], off[1], int(rotation) * 10, m)
        return int(x + dx), int(y + dy)

    def place(self, item, x, y, kind="component", rotation=0, mirror="", fields=None, report=True):
        """Place one object with its origin at (x, y) thou. Returns its node / pins."""
        x, y = int(round(x / 10.0) * 10), int(round(y / 10.0) * 10)
        p = self.proteus()
        before = None
        if kind in ("component", "instrument") and report:
            D0, _ = self.design()
            before = {pt.eid for pt in D0.parts}
        if kind == "component":
            self.pick(item)
        p.set_mode(kind)
        pane = win.MODE_PANE.get(kind, "DEVICES")
        name = p.select_item(pane, item)
        self.set_orientation(rotation, mirror)
        with win.Foreground(p) as fg:
            self.ensure_view(fg)
            p.set_mode(kind)
            p.select_item(pane, name)
            px, py = self.px(x, y)
            fg.key(win32con.VK_ESCAPE)
            # small box around the symbol body: big enough to see the new object,
            # small enough not to include neighbours (which may change selection colour)
            if kind in ("generator", "probe"):
                cx, cy = self.px(x + 120, y + 60)
            else:
                cx, cy = px, py
            r = int(abs(self.view.ax) * 220)
            box = (int(cx - r), int(cy - r), int(cx + r), int(cy + r))
            fg.move(px, py)
            time.sleep(0.3)
            ref_img = win.client_capture(p.canvas).crop(box)
            placed = False
            for attempt in range(3):
                fg.click(px, py, settle=0.35)
                fg.click(px, py, settle=0.5)
                fg.key(win32con.VK_ESCAPE)
                time.sleep(0.2)
                if self._changed(ref_img, win.client_capture(p.canvas).crop(box)):
                    placed = True
                    break
                p.set_mode(kind)
                p.select_item(pane, name)
        p.set_mode("select")
        self.set_orientation(0, "")
        if not placed:
            raise win.ProteusError(f"{name} did not appear at {x},{y} (occupied spot or outside the sheet?)")
        out = {"placed": name, "kind": kind, "at": (x, y)}
        if kind in ("terminal", "generator", "probe"):
            out["node"] = self.node_of(kind, name, x, y, rotation, mirror)
            if fields:
                if kind == "terminal":
                    tx, ty = x, y
                else:  # click the generator/probe symbol, not its connection tip
                    hx, hy = dsn.tf(150, 50, int(rotation) * 10, 0)
                    tx, ty = x + hx, y + hy
                out["edited"] = self.edit((tx, ty), fields)
        elif report:
            D, _ = self.design()
            new = [pt for pt in D.parts if pt.eid not in before]
            if not new:
                raise win.ProteusError(f"{name} was not placed at {x},{y} (spot occupied or off-sheet?)")
            refs = {pt.ref or f"#eid{pt.eid}" for pt in new}
            rep = [r for r in self.parts_report(D) if r["ref"] in refs]
            out["parts"] = rep
            if fields:
                out["edited"] = self.edit(rep[0]["ref"], fields, D=D)
        return out

    @staticmethod
    def _changed(a, b, thresh=40):
        from PIL import ImageChops
        diff = ImageChops.difference(a.convert("L"), b.convert("L")).point(lambda v: 255 if v > 40 else 0)
        return sum(1 for v in diff.getdata() if v) > thresh

    # -------------------------------------------------------------- editing
    def body_point(self, D, ref):
        """A point inside a part's body (centre of its pins' bounding box)."""
        part = D.part(ref)
        dev = D.devices.get(part.device)
        pts = []
        for pd in dev.pins if dev else []:
            if pd.elec == 7 and not pd.number:
                continue
            bx, by = dsn.tf(pd.x, pd.y, part.rot10, part.mirror)
            pts.append((part.x + bx, part.y + by))
        if not pts:
            return part.x, part.y
        xs, ys = [q[0] for q in pts], [q[1] for q in pts]
        return (min(xs) + max(xs)) // 2, (min(ys) + max(ys)) // 2

    def _target_xy(self, target, D=None):
        if isinstance(target, (list, tuple)):
            return float(target[0]), float(target[1]), D
        if "," in str(target):
            a, b = str(target).split(",")
            return float(a), float(b), D
        if D is None:
            D, _ = self.design()
        x, y = self.body_point(D, self._ref(D, target))
        return x, y, D

    def edit(self, target, fields=None, checks=None, D=None):
        """Open the properties dialog of a part (ref) or object at (x,y), set fields by caption.

        fields: {"Part Reference": "U7", "Frequency (Hz)": "1k", ...} (trailing ':' optional)
        checks: {"Hidden": True, "Frequency (Hz)": True} for check boxes / radio buttons.
        With no fields/checks the dialog is read and cancelled."""
        p = self.proteus()
        x, y, D = self._target_xy(target, D)
        p.set_mode("select")
        before = {h for h, _ in win.dialogs_of(p.pid)}
        d = None
        with win.Foreground(p) as fg:
            self.ensure_view(fg)
            fg.key(win32con.VK_ESCAPE)
            for attempt in range(3):
                fg.click(*self.px(x, y), double=True, settle=0.5)
                t = time.time()
                while time.time() - t < 2 and not d:
                    for h, title in win.dialogs_of(p.pid):
                        if h not in before and win32gui.GetClassName(h) == "#32770":
                            d = h
                    time.sleep(0.15)
                if d:
                    break
        if not d:
            raise win.ProteusError(f"no properties dialog opened at {x},{y}")
        title = win32gui.GetWindowText(d)
        f, c = win.dialog_fields(d)
        norm = {k.rstrip(":").strip().lower(): v for k, v in f.items()}
        cnorm = {k.rstrip(":?").strip().lower(): v for k, v in c.items()}
        missing = []
        for k, v in (checks or {}).items():
            h = cnorm.get(k.rstrip(":?").strip().lower())
            if h:
                win.set_check(h, v)
            else:
                missing.append(k)
        for k, v in (fields or {}).items():
            h = norm.get(k.rstrip(":").strip().lower())
            if h:
                win.type_into(h, v)
            else:
                missing.append(k)
        values = {k: win.text(v) for k, v in f.items()}
        if missing:
            win.click_button(d, 2)
            raise win.ProteusError(f"fields {missing} not in '{title}'. Available: {list(values)} "
                                   f"checks: {list(c)}")
        win.click_button(d, 1 if (fields or checks) else 2)
        time.sleep(0.5)
        errs = self.close_popups(accept=True)
        return {"dialog": title, "values": values, "checks": list(c), "messages": errs}

    def _ref(self, D, ref):
        """Accept refs like 'U1:A', 'LOGIC ANALYSER', '$ILOGIC ANALYSER#000E'."""
        refs = [pt.ref for pt in D.parts if pt.ref]
        if ref in refs:
            return ref
        key = ref.upper().replace("$I", "")
        hits = [r for r in refs if r.upper() == key or r.upper().replace("$I", "").split("#")[0] == key]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise win.ProteusError(f"{ref!r} is ambiguous: {hits}")
        raise win.ProteusError(f"no part {ref!r}; parts: {refs}")

    def delete(self, target, D=None):
        p = self.proteus()
        x, y, D = self._target_xy(target, D)
        p.set_mode("select")
        with win.Foreground(p) as fg:
            self.ensure_view(fg)
            fg.key(win32con.VK_ESCAPE)
            fg.click(*self.px(x, y), settle=0.4)
            fg.key(win32con.VK_DELETE)
            time.sleep(0.4)
        return {"deleted_at": (x, y)}

    # -------------------------------------------------------------- wiring
    def resolve_point(self, D: dsn.Design, pt):
        if isinstance(pt, (list, tuple)):
            return int(pt[0]), int(pt[1]), None
        s = str(pt).strip()
        if "," in s and s.replace(",", "").replace("-", "").replace(" ", "").replace(".", "").replace("+", "").isdigit():
            a, b = s.split(",")
            return int(float(a)), int(float(b)), None
        ref, _, pin = s.rpartition(".")
        if not ref:
            raise win.ProteusError(f"point {s!r} must be 'REF.PIN' or 'x,y'")
        part = D.part(self._ref(D, ref))
        dev = D.devices[part.device]
        cands = [pd for pd in dev.pins if pd.name == pin] or [pd for pd in dev.pins if pd.number == pin] \
            or [pd for pd in dev.pins if pd.name.upper() == pin.upper()]
        if not cands:
            raise win.ProteusError(f"{part.ref} ({part.device}) has no pin {pin!r}; pins: "
                                   f"{[pd.name or pd.number for pd in dev.pins]}")
        x, y = part.pin_xy(cands[0])
        return x, y, (part, cands[0])

    def wire(self, points, D=None):
        """points: 'REF.PIN' strings and/or [x, y] corners (thou). Ends on a free point = dangling end."""
        if len(points) < 2:
            raise win.ProteusError("a wire needs at least two points")
        if D is None:
            D, _ = self.design(save=True)
        pts = [self.resolve_point(D, q) for q in points]
        p = self.proteus()
        p.set_mode("select")
        with win.Foreground(p) as fg:
            self.ensure_view(fg)
            fg.key(win32con.VK_ESCAPE)
            for i, (x, y, pin) in enumerate(pts):
                px, py = self.px(x, y)
                last = i == len(pts) - 1
                fg.click(px, py, double=(last and pin is None), settle=0.35)
            fg.key(win32con.VK_ESCAPE)
        return [(x, y) for x, y, _ in pts]

    def wires(self, connections):
        """Several wires with one design read. connections: [[pt, pt, ...], ...]."""
        D, _ = self.design(save=True)
        return [self.wire(c, D) for c in connections]

    def label(self, target, name, length=200, D=None):
        """Attach a wire label. target 'REF.PIN' -> draw a short stub out of the pin and label it.
        target [x, y] -> click an existing wire at that point."""
        if D is None:
            D, _ = self.design(save=True)
        x, y, pin = self.resolve_point(D, target)
        p = self.proteus()
        if pin:
            part, pd = pin
            bx, by = dsn.tf(pd.x, pd.y, part.rot10, part.mirror)
            bx, by = part.x + bx, part.y + by
            dx, dy = (x > bx) - (x < bx), (y > by) - (y < by)
            ex, ey = x + dx * length, y + dy * length
            p.set_mode("select")
            with win.Foreground(p) as fg:
                self.ensure_view(fg)
                fg.key(win32con.VK_ESCAPE)
                fg.click(*self.px(x, y), settle=0.35)
                fg.click(*self.px(ex, ey), double=True, settle=0.4)
                fg.key(win32con.VK_ESCAPE)
            lx, ly = (x + ex) / 2, (y + ey) / 2
        else:
            lx, ly = x, y
        p.set_mode("label")
        d = None
        with win.Foreground(p) as fg:
            self.ensure_view(fg)
            p.set_mode("label")
            for attempt in range(3):
                fg.click(*self.px(lx, ly), settle=0.5)
                d = win.wait_dialog("Wire Label", p.pid, timeout=1.5)
                if d:
                    break
        if not d:
            p.set_mode("select")
            raise win.ProteusError(f"no wire under {lx},{ly} to label")
        e = win.find_child(d, cls="Edit", cid=1001)
        win.type_into(e, name)
        win32gui.SendMessage(win.find_child(d, cls="Button", cid=1), win32con.BM_CLICK, 0, 0)
        time.sleep(0.4)
        p.set_mode("select")
        return {"label": name, "at": (lx, ly)}

    OFFLINE_FIELDS = {"part value", "part reference"}

    def offline_ok(self, spec):
        """Can this part spec be written straight into the file (no mouse)?"""
        fields = {k.lower() for k in (spec.get("fields") or {})}
        return (spec.get("kind", "component") == "component" and not spec.get("mirror")
                and int(spec.get("rotation", 0)) % 90 == 0 and fields <= self.OFFLINE_FIELDS)

    def build_offline(self, parts=(), wires=(), labels=(), reload=True):
        """Write components, wires and wire labels straight into ROOT.DSN, then reload the project.
        parts: [{"item", "x", "y", "rotation", "fields": {"Part Value", "Part Reference"}}] (components
        only; devices not in the design yet are picked from the library first).
        wires: [[pt, pt, ...]]; labels: [{"target": pt, "name": str}]; pt = 'REF.PIN' or [x, y].
        A label on a pin draws a 200-thou stub; a label on [x, y] goes on a wire from this batch."""
        D, nl = self.design(save=True)
        missing = sorted({p["item"] for p in parts or [] if p["item"] not in D.devices})
        if missing:
            for dev in missing:
                self.pick(dev)
            D, nl = self.design(save=True)
            still = [d for d in missing if d not in D.devices]
            if still:
                raise win.ProteusError(f"could not add {still} to the design")
        path = self.current_project()
        w = dsnwrite.Writer(path)
        w.D.assign_refs(sdf.eid_map(nl))
        new = []
        try:
            for p in parts or []:
                f = {k.lower(): v for k, v in (p.get("fields") or {}).items()}
                ref = w.part(p["item"], int(p["x"]), int(p["y"]), int(p.get("rotation", 0)) % 360 * 10, 0,
                             ref=f.get("part reference"), value=f.get("part value"))
                new.append({"placed": p["item"], "ref": ref, "at": [p["x"], p["y"]]})

            def pt(q):
                if isinstance(q, str) and "." in q and not q.replace(",", "").replace("-", "").isdigit():
                    ref, _, pin = q.rpartition(".")
                    xy = w.new_pin(ref, pin)
                    if xy:
                        return xy
                return self.resolve_point(D, q)[:2]

            for pts in wires or []:
                w.wire([pt(q) for q in pts])
            for l in labels or []:
                xy = pt(l["target"])
                if w.pin_at(xy):
                    w.label_pin(xy, l["name"])
                else:
                    w.label_on(xy, l["name"])
        except (dsnwrite.WriteError, KeyError) as e:
            raise win.ProteusError(str(e))
        info = w.save(path)
        info["parts"] = new
        if reload:
            self.reload()
        return info

    def connect_offline(self, wires=(), labels=(), reload=True):
        return self.build_offline((), wires, labels, reload)

    def reload(self):
        """Re-open the current project from disk after an offline edit. Opening the project that
        is already open crashes ISIS 8.10, so close it first."""
        path = self.current_project()
        stem = Path(path).stem.lower()
        main = self.proteus().main
        pid = self.p.pid
        win32gui.PostMessage(main, win32con.WM_COMMAND, CLOSE_PROJECT, 0)
        t = time.time()
        while time.time() - t < 15:
            time.sleep(0.4)
            for h, title in win.dialogs_of(pid):  # "save changes?" -> No (already saved)
                if win32gui.GetClassName(h) == "#32770" and not self.is_file_dialog(h):
                    for cid in (7, 2):
                        if win.dlg_item(h, cid):
                            win.click_button(h, cid)
                            break
            if not win32gui.GetWindowText(main).lower().startswith(stem + " -"):
                break
        else:
            raise win.ProteusError("could not close the project for reloading")
        self.p = None
        time.sleep(0.5)
        win32gui.PostMessage(main, win32con.WM_COMMAND, win.CMD["open_project"], 0)
        d = None
        t = time.time()
        while time.time() - t < 15 and not d:
            time.sleep(0.3)
            d = next((h for h, _ in win.dialogs_of(pid)
                      if win32gui.GetClassName(h) == "#32770" and self.is_file_dialog(h)), None)
        if not d:
            raise win.ProteusError("open dialog did not appear while reloading")
        win.file_dialog_set(d, path)
        t = time.time()
        while time.time() - t < 30:
            time.sleep(0.5)
            if any("Fatal" in title for _, title in win.dialogs_of(pid)):
                raise win.ProteusError(f"ISIS rejected the offline-edited file (backup: {path}.offline.bak)")
            if win32gui.GetWindowText(main).lower().startswith(stem + " -"):
                time.sleep(1.5)
                break
        self.proteus()
        self.view = None
        return path

    # -------------------------------------------------------------- simulation
    def sim(self, action):
        """play | pause | stop | step (Debug menu commands)."""
        p = self.proteus()
        if action not in win.DEBUG:
            raise win.ProteusError(f"action must be one of {list(win.DEBUG)}")
        p.command(win.DEBUG[action], post=True, wait=0.5)
        t = time.time()
        want = {"play": "running", "pause": "paused", "stop": "stopped"}.get(action)
        while want and time.time() - t < 15 and p.sim_state() != want:
            time.sleep(0.3)
        time.sleep(0.5)
        return {"simulation": p.sim_state(), "messages": self.close_popups(accept=True),
                "windows": self.popup_windows()}

    def popup_windows(self):
        p = self.proteus()
        out = []

        def cb(h, _):
            if (win32gui.IsWindowVisible(h) and h != p.main and
                    win.win32process.GetWindowThreadProcessId(h)[1] == p.pid and win32gui.GetWindowText(h)):
                out.append(win32gui.GetWindowText(h))
        win32gui.EnumWindows(cb, None)
        return out

    def run_for(self, seconds=2.0, pause=True):
        p = self.proteus()
        if p.sim_state() != "running":
            self.sim("play")
        time.sleep(float(seconds))
        if pause:
            self.sim("pause")
        return {"simulation": p.sim_state(), "messages": self.close_popups(accept=True),
                "windows": self.popup_windows()}

    def _popup(self, title):
        p = self.proteus()
        hits = []

        def cb(h, _):
            if (win32gui.IsWindowVisible(h) and title.lower() in win32gui.GetWindowText(h).lower()
                    and win.win32process.GetWindowThreadProcessId(h)[1] == p.pid):
                hits.append(h)
        win32gui.EnumWindows(cb, None)
        return hits[0] if hits else None

    def analyser_capture(self, timeout=60.0):
        """Run the simulation, arm the Logic Analyser's Capture button and wait until the capture
        buffer is full (button turns green), then pause. Returns the screenshot."""
        if self.proteus().sim_state() != "running":
            self.sim("play")
        h = None
        t = time.time()
        while time.time() - t < 10 and not h:
            h = self._popup("Logic Analyser")
            time.sleep(0.3)
        if not h:
            raise win.ProteusError("no Logic Analyser window (is a LOGIC ANALYSER placed and the simulation running?)")
        small = [c for c in win._children(h) if win32gui.GetClassName(c) == "CONTROL"
                 and (lambda r: r[2] - r[0] < 25 and r[3] - r[1] < 25)(win32gui.GetWindowRect(c))]
        if not small:
            raise win.ProteusError("Capture button not found in the Logic Analyser")
        btn = sorted(small, key=lambda c: win32gui.GetWindowRect(c)[1])[0]

        def colour():
            r, g, b = win.capture(btn).convert("RGB").resize((1, 1)).getpixel((0, 0))
            return "green" if g > r + 30 else ("armed" if r > g + 30 else "idle")
        for m, w in ((win32con.WM_LBUTTONDOWN, 1), (win32con.WM_LBUTTONUP, 0)):
            win32gui.PostMessage(btn, m, w, (7 << 16) | 7)
            time.sleep(0.1)
        time.sleep(0.5)
        # pink = armed (waiting for trigger), green = filling the buffer, grey again = done
        t = time.time()
        seen = []
        state = colour()
        while time.time() - t < timeout:
            state = colour()
            if not seen or seen[-1] != state:
                seen.append(state)
            if state == "idle" and len(seen) > 1:
                break
            time.sleep(0.4)
        self.sim("pause")
        time.sleep(0.8)
        return "complete" if state == "idle" and len(seen) > 1 else f"incomplete ({'>'.join(seen)})"

    # -------------------------------------------------------------- capture
    def screenshot(self, what="canvas", path=None, scale=1.0, crop=None):
        """what: 'canvas', 'window', or part of a popup window title (e.g. 'Logic Analyser').
        crop: [x1, y1, x2, y2] in schematic thou (canvas only, needs a calibrated view)."""
        p = self.proteus()
        SHOTS.mkdir(parents=True, exist_ok=True)
        if what == "window":
            with win.Unminimized(p.main):
                im = win.capture(p.main)
        elif what == "canvas":
            with win.Unminimized(p.main):
                im = win.client_capture(p.canvas)
            if crop and self.view:
                a = self.view.to_px(crop[0], crop[1])
                b = self.view.to_px(crop[2], crop[3])
                im = im.crop((int(min(a[0], b[0])), int(min(a[1], b[1])),
                              int(max(a[0], b[0])), int(max(a[1], b[1]))))
        else:
            hits = []

            def cb(h, _):
                if (win32gui.IsWindowVisible(h) and what.lower() in win32gui.GetWindowText(h).lower()
                        and win.win32process.GetWindowThreadProcessId(h)[1] == p.pid):
                    hits.append(h)
            win32gui.EnumWindows(cb, None)
            if not hits:
                raise win.ProteusError(f"no Proteus window titled like {what!r}; open: {self.popup_windows()}")
            im = win.composite_capture(hits[0])
        if scale != 1.0:
            im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))))
        stem = "".join(ch if ch.isalnum() else "_" for ch in what)
        path = Path(path) if path else SHOTS / f"{stem}_{time.strftime('%H%M%S')}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        im.save(path)
        return str(path), im
