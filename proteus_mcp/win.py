"""Low level Win32 plumbing for driving Proteus 8 ISIS.

Everything that can be done with window messages is done in the background.
Only canvas mouse work (placing, wiring) needs Proteus in the foreground,
because ISIS reads the real cursor position; those helpers save and restore
the user's cursor and foreground window.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as W
import os
import struct
import time

import win32api
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image

U = ctypes.windll.user32
K = ctypes.windll.kernel32
# Proteus is system-DPI aware; work in physical pixels so coordinates agree.
try:
    U.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass

PDS_EXE = os.environ.get("PROTEUS_PDS", r"D:\Proteus 8 Professional\BIN\PDS.EXE")

# ---- command ids (from the ISIS menu / toolbars of Proteus 8.10) -------------
CMD = {
    "new_project": 512, "open_project": 514, "save": 516, "save_as": 517, "close_project": 518,
    "undo": 336, "redo": 337, "select_all": 341, "clear_selection": 342,
    "cut": 338, "copy": 339, "paste": 340, "delete": 261,
    "redraw": 320, "toggle_grid": 327, "zoom_in": 329, "zoom_out": 330, "zoom_sheet": 331,
    "snap_10th": 326, "snap_50th": 4422, "snap_100": 8518, "snap_500": 12614,
    "annotate": 55, "erc": 57, "netlist": 59, "property_tool": 50,
    "simulate_graph": 83, "sim_log": 85, "export_graph": 86,
    "pick_parts": 208,
}
MODE = {  # left "Mode" toolbar
    "select": 4096, "component": 4097, "junction": 4098, "label": 4099, "script": 4100,
    "bus": 4101, "subcircuit": 4102, "terminal": 4112, "pin": 4113, "graph": 4114,
    "tape": 4115, "generator": 4116, "probe": 4117, "instrument": 4118, "line": 4128,
}
ORIENT = {"cw": 277, "ccw": 276, "mirror_x": 278, "mirror_y": 279}
ANIM = {"play": 584, "step": 585, "pause": 586, "stop": 587}
DEBUG = {"play": 560, "pause": 565, "stop": 566, "step": 571}
# which object-selector pane ISIS shows for each placement mode
MODE_PANE = {"component": "DEVICES", "terminal": "TERMINALS", "generator": "GENERATORS",
             "instrument": "INSTRUMENTS", "probe": "PROBES",
             "pin": "PINS", "graph": "GRAPHS"}


class ProteusError(RuntimeError):
    pass


# ---- window discovery ------------------------------------------------------
def _children(h):
    out = []
    win32gui.EnumChildWindows(h, lambda c, _: out.append(c), None)
    return out


def text(h) -> str:
    n = win32gui.SendMessage(h, win32con.WM_GETTEXTLENGTH, 0, 0)
    b = ctypes.create_unicode_buffer(n + 1)
    U.SendMessageW(h, win32con.WM_GETTEXT, n + 1, b)
    return b.value


def find_main():
    hits = []

    def cb(h, _):
        if win32gui.GetClassName(h) == "LX_APPLN_DClkNoDC" and "Proteus 8" in win32gui.GetWindowText(h):
            hits.append(h)
    win32gui.EnumWindows(cb, None)
    return hits[0] if hits else None


class Proteus:
    """Handles to one running PDS.EXE main window."""

    def __init__(self, main):
        self.main = main
        self.refresh()

    def refresh(self):
        kids = _children(self.main)
        cls = {c: win32gui.GetClassName(c) for c in kids}
        self.canvas = None
        best = 0
        for c in kids:  # the schematic canvas is the biggest OwnDC child
            if cls[c] == "LX_APPLN_OwnDC":
                l, t, r, b = win32gui.GetWindowRect(c)
                if (r - l) * (b - t) > best:
                    best, self.canvas = (r - l) * (b - t), c
        self.toolbars = {}
        for c in kids:
            if cls[c] == "ToolbarWindow32":
                p = win32gui.GetParent(c)
                self.toolbars[win32gui.GetWindowText(p) or hex(p)] = c
        self.panes = {}
        for c in kids:
            t = win32gui.GetWindowText(c)
            if cls[c] == "LX_APPLN_DClkNoDC" and t.isupper():
                for k in _children(c):
                    if win32gui.GetClassName(k) == "ListBox":
                        self.panes[t] = k
        # status bar: the coordinate readout is the wide window right of "Root sheet"
        sb = [c for c in kids if cls[c] == "LX_APPLN_NoDC" and win32gui.GetParent(c) and
              win32gui.GetClassName(win32gui.GetParent(c)) == "ReBarWindow32"]
        sb = [c for c in sb if not win32gui.GetWindowText(c)]
        self.status_cells = sorted(sb, key=lambda c: win32gui.GetWindowRect(c)[0])
        if not self.canvas:
            raise ProteusError("Schematic canvas not found - is the Schematic Capture tab open?")

    # ---- simple state ----
    @property
    def title(self):
        return win32gui.GetWindowText(self.main)

    @property
    def pid(self):
        return win32process.GetWindowThreadProcessId(self.main)[1]

    def command(self, cid, wait=0.3, post=False):
        f = win32gui.PostMessage if post else win32gui.SendMessage
        f(self.main, win32con.WM_COMMAND, cid, 0)
        time.sleep(wait)

    def toolbar_command(self, toolbar_title, cid, wait=0.3):
        tb = self.toolbars.get(toolbar_title)
        if not tb:
            raise ProteusError(f"toolbar {toolbar_title!r} not found")
        win32gui.SendMessage(win32gui.GetParent(tb), win32con.WM_COMMAND, cid, tb)
        time.sleep(wait)

    def button_checked(self, toolbar_title, cid):
        return bool(win32gui.SendMessage(self.toolbars[toolbar_title], 0x40A, cid, 0))

    def set_mode(self, mode):
        self.toolbar_command("Mode", MODE[mode])
        if not self.button_checked("Mode", MODE[mode]):
            raise ProteusError(f"could not switch to {mode} mode")

    def list_items(self, pane="DEVICES"):
        lb = self.panes.get(pane)
        if not lb:
            return []
        out = []
        for i in range(win32gui.SendMessage(lb, win32con.LB_GETCOUNT, 0, 0)):
            n = win32gui.SendMessage(lb, win32con.LB_GETTEXTLEN, i, 0)
            b = ctypes.create_unicode_buffer(n + 1)
            U.SendMessageW(lb, win32con.LB_GETTEXT, i, b)
            out.append(b.value)
        return out

    def select_item(self, pane, name):
        items = self.list_items(pane)
        if name not in items:
            low = [i.lower() for i in items]
            if name.lower() not in low:
                raise ProteusError(f"{name!r} not in {pane} list: {items}")
            name = items[low.index(name.lower())]
        lb = self.panes[pane]
        i = items.index(name)
        win32gui.SendMessage(lb, win32con.LB_SETCURSEL, i, 0)
        par = win32gui.GetParent(lb)
        win32gui.SendMessage(par, win32con.WM_COMMAND, (win32con.LBN_SELCHANGE << 16) | U.GetDlgCtrlID(lb), lb)
        time.sleep(0.2)
        return name

    def sim_state(self):
        """running / paused / stopped, from the enable state of the Debug menu items."""
        m = win32gui.GetMenu(self.main)
        for i in range(win32gui.GetMenuItemCount(m)):  # refresh enable flags of the Debug menu
            sub = win32gui.GetSubMenu(m, i)
            if sub:
                win32gui.SendMessage(self.main, 0x0117, sub, i)  # WM_INITMENUPOPUP
        enabled = lambda cid: not (U.GetMenuState(m, cid, 0) & 3)
        if enabled(DEBUG["pause"]):
            return "running"
        if enabled(DEBUG["stop"]):
            return "paused"
        return "stopped"


def attach(launch_path=None, timeout=60) -> Proteus:
    h = find_main()
    if h:
        return Proteus(h)
    if not launch_path:
        raise ProteusError("Proteus is not running (pass a project path to launch it)")
    os.startfile(PDS_EXE) if launch_path is True else win32api.ShellExecute(0, "open", PDS_EXE, f'"{launch_path}"', None, 1)
    t = time.time()
    while time.time() - t < timeout:
        time.sleep(1)
        h = find_main()
        if h and "Schematic Capture" in win32gui.GetWindowText(h):
            time.sleep(2)
            return Proteus(h)
    raise ProteusError("timed out waiting for Proteus to start")


# ---- dialogs ---------------------------------------------------------------
def wait_window(pred, timeout=10.0, interval=0.15):
    t = time.time()
    while time.time() - t < timeout:
        hits = []

        def cb(h, _):
            if win32gui.IsWindowVisible(h) and pred(h):
                hits.append(h)
        win32gui.EnumWindows(cb, None)
        if hits:
            return hits[0]
        time.sleep(interval)
    return None


def wait_dialog(title_part, pid=None, timeout=10.0, cls=None):
    def pred(h):
        if title_part not in win32gui.GetWindowText(h):
            return False
        if cls and win32gui.GetClassName(h) != cls:
            return False
        return pid is None or win32process.GetWindowThreadProcessId(h)[1] == pid
    return wait_window(pred, timeout)


def dialogs_of(pid):
    out = []

    def cb(h, _):
        if (win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] == pid
                and win32gui.GetClassName(h) in ("#32770", "QWidget")):
            out.append((h, win32gui.GetWindowText(h)))
    win32gui.EnumWindows(cb, None)
    return out


def dlg_item(d, cid):
    return U.GetDlgItem(d, cid)


def click_button(d, cid):
    win32gui.SendMessage(dlg_item(d, cid), win32con.BM_CLICK, 0, 0)


def set_text(h, s):
    U.SendMessageW(h, win32con.WM_SETTEXT, 0, ctypes.c_wchar_p(s))


def find_child(d, cls=None, cid=None, title=None):
    for c in _children(d):
        if cls and win32gui.GetClassName(c) != cls:
            continue
        if cid is not None and U.GetDlgCtrlID(c) != cid:
            continue
        if title is not None and title not in win32gui.GetWindowText(c):
            continue
        return c
    return None


def file_dialog_set(d, path):
    """Fill the standard Win32 save/open dialog and accept it."""
    e = None
    cb = find_child(d, cls="ComboBoxEx32") or find_child(d, cls="ComboBox", cid=1148)
    if cb:
        e = find_child(cb, cls="Edit")
    if not e:
        e = find_child(d, cls="Edit", cid=1148) or find_child(d, cls="Edit")
    if not e:
        raise ProteusError("edit box of the file dialog not found")
    set_text(e, path)
    time.sleep(0.1)
    win32gui.PostMessage(d, win32con.WM_COMMAND, 1, 0)


def post_key(h, vk, char=False):
    try:
        if char:
            win32gui.PostMessage(h, win32con.WM_CHAR, vk, 0)
        else:
            win32gui.PostMessage(h, win32con.WM_KEYDOWN, vk, 0)
            time.sleep(0.02)
            win32gui.PostMessage(h, win32con.WM_KEYUP, vk, 0xC0000001)
    except win32gui.error:  # window closed by the key (e.g. Enter on a dialog)
        pass
    time.sleep(0.03)


def post_text(h, s):
    for ch in s:
        post_key(h, ord(ch), char=True)


# ---- capture -----------------------------------------------------------------
def capture(h) -> Image.Image:
    """PrintWindow capture: works while the window is covered by other windows."""
    l, t, r, b = win32gui.GetWindowRect(h)
    w, hgt = r - l, b - t
    hdc = win32gui.GetWindowDC(h)
    dc = win32ui.CreateDCFromHandle(hdc)
    mem = dc.CreateCompatibleDC()
    bm = win32ui.CreateBitmap()
    bm.CreateCompatibleBitmap(dc, w, hgt)
    mem.SelectObject(bm)
    U.PrintWindow(h, mem.GetSafeHdc(), 2)
    info = bm.GetInfo()
    im = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bm.GetBitmapBits(True), "raw", "BGRX", 0, 1)
    win32gui.DeleteObject(bm.GetHandle())
    mem.DeleteDC()
    dc.DeleteDC()
    win32gui.ReleaseDC(h, hdc)
    return im.copy()


def composite_capture(h) -> Image.Image:
    """Capture a window and paint every child separately on top (instrument popups draw their
    traces into child windows that PrintWindow on the parent leaves blank)."""
    im = capture(h)
    l, t, _, _ = win32gui.GetWindowRect(h)
    for c in _children(h):
        if not win32gui.IsWindowVisible(c):
            continue
        cl, ct, cr, cb = win32gui.GetWindowRect(c)
        if cr - cl < 2 or cb - ct < 2:
            continue
        try:
            im.paste(capture(c), (cl - l, ct - t))
        except Exception:
            pass
    return im


def client_capture(h) -> Image.Image:
    """Capture only the client area of a child window (e.g. the canvas)."""
    im = capture(h)
    l, t, _, _ = win32gui.GetWindowRect(h)
    cx, cy = win32gui.ClientToScreen(h, (0, 0))
    _, _, cw, ch = win32gui.GetClientRect(h)
    return im.crop((cx - l, cy - t, cx - l + cw, cy - t + ch))


# ---- foreground input --------------------------------------------------------
class Foreground:
    """Context manager: bring Proteus to front, restore user's window + cursor."""

    def __init__(self, p: Proteus):
        self.p = p

    def __enter__(self):
        self.prev = win32gui.GetForegroundWindow()
        self.cursor = win32api.GetCursorPos()
        if win32gui.IsIconic(self.p.main):
            win32gui.ShowWindow(self.p.main, win32con.SW_RESTORE)
        if self.prev != self.p.main:
            win32api.keybd_event(0x12, 0, 0, 0)
            win32api.keybd_event(0x12, 0, 2, 0)
            try:
                win32gui.SetForegroundWindow(self.p.main)
            except Exception:
                pass
            time.sleep(0.35)
        if win32gui.GetForegroundWindow() != self.p.main:
            raise ProteusError("could not bring Proteus to the foreground")
        # give the canvas keyboard focus so the first click is not eaten as an activation click
        me = K.GetCurrentThreadId()
        tid = win32process.GetWindowThreadProcessId(self.p.main)[0]
        U.AttachThreadInput(me, tid, True)
        try:
            U.SetFocus(self.p.canvas)
        finally:
            U.AttachThreadInput(me, tid, False)
        time.sleep(0.1)
        return self

    def __exit__(self, *a):
        try:
            win32api.SetCursorPos(self.cursor)
        except Exception:
            pass
        if self.prev and self.prev != self.p.main and win32gui.IsWindow(self.prev):
            try:
                win32api.keybd_event(0x12, 0, 0, 0)
                win32api.keybd_event(0x12, 0, 2, 0)
                win32gui.SetForegroundWindow(self.prev)
            except Exception:
                pass

    # all coordinates are canvas client pixels (physical)
    def move(self, x, y, steps=3):
        sx, sy = win32gui.ClientToScreen(self.p.canvas, (int(x), int(y)))
        cx, cy = win32api.GetCursorPos()
        for i in range(1, steps + 1):
            win32api.SetCursorPos((cx + (sx - cx) * i // steps, cy + (sy - cy) * i // steps))
            time.sleep(0.02)
        time.sleep(0.05)

    def click(self, x, y, button="left", double=False, settle=0.25):
        self.move(x, y)
        down, up = (2, 4) if button == "left" else (8, 16)
        for _ in range(2 if double else 1):
            win32api.mouse_event(down, 0, 0, 0, 0)
            time.sleep(0.04)
            win32api.mouse_event(up, 0, 0, 0, 0)
            time.sleep(0.06)
        time.sleep(settle)

    def key(self, vk):
        win32api.keybd_event(vk, 0, 0, 0)
        time.sleep(0.03)
        win32api.keybd_event(vk, 0, 2, 0)
        time.sleep(0.05)


# ---- remote process memory (for toolbar enumeration) ------------------------
def toolbar_buttons(p: Proteus, tb):
    ph = K.OpenProcess(0x1F0FFF, 0, p.pid)
    K.VirtualAllocEx.restype = ctypes.c_void_p
    mem = K.VirtualAllocEx(ph, 0, 4096, 0x3000, 4)
    out = []
    try:
        for i in range(win32gui.SendMessage(tb, 0x418, 0, 0)):
            U.SendMessageW(tb, 0x417, i, ctypes.c_void_p(mem))
            b = ctypes.create_string_buffer(20)
            r = ctypes.c_size_t()
            K.ReadProcessMemory(ph, ctypes.c_void_p(mem), b, 20, ctypes.byref(r))
            out.append(struct.unpack("<ii", b.raw[:8])[1])
    finally:
        K.VirtualFreeEx(ph, ctypes.c_void_p(mem), 0, 0x8000)
        K.CloseHandle(ph)
    return out


def menu_tree(h):
    """Return [(path, id)] for every item of the window's menu bar."""
    out = []

    def walk(m, prefix):
        for i in range(win32gui.GetMenuItemCount(m)):
            b = ctypes.create_unicode_buffer(256)
            U.GetMenuStringW(m, i, b, 256, 0x400)
            name = b.value.split("\t")[0].replace("&", "").strip()
            sub = win32gui.GetSubMenu(m, i)
            if sub:
                walk(sub, prefix + name + "/")
            elif name:
                out.append((prefix + name, U.GetMenuItemID(m, i)))
    m = win32gui.GetMenu(h)
    if m:
        walk(m, "")
    return out


# ---- generic dialog field access ------------------------------------------------
def dialog_fields(d):
    """Map caption text -> control for visible edits/combos/checkboxes of a dialog.

    The caption of an edit is the visible Static/Button whose box sits left of it
    on the same row (ISIS dialogs are laid out that way)."""
    ctrls = [c for c in _children(d) if win32gui.IsWindowVisible(c)]
    caps = []
    edits = []
    checks = []
    for c in ctrls:
        cls = win32gui.GetClassName(c)
        t = win32gui.GetWindowText(c)
        style = win32gui.GetWindowLong(c, win32con.GWL_STYLE)
        if cls == "Edit" and not t.startswith("\x87"):
            edits.append(c)
        elif cls == "Edit":
            edits.append(c)
        elif cls == "ComboBox":
            edits.append(c)
        if cls in ("Static", "Button") and t and not t.startswith(("\x97", "\x93", "\x82", "\x9d")):
            caps.append((c, t))
            if cls == "Button" and (style & 0xF) in (2, 3, 4, 5, 6, 9):  # check boxes and radios
                checks.append((c, t))
    out = {}
    for e in edits:
        el, et, er, eb = win32gui.GetWindowRect(e)
        if win32gui.GetClassName(win32gui.GetParent(e)) == "ComboBox":
            continue
        ecy = (et + eb) / 2
        best, bd = None, 1e9
        for c, t in caps:
            l, tt, r, b = win32gui.GetWindowRect(c)
            if r <= el + 4 and tt - 6 <= ecy <= b + 6:
                dist = el - r
                if dist < bd:
                    best, bd = t, dist
        if not best:  # caption above the box
            for c, t in caps:
                l, tt, r, b = win32gui.GetWindowRect(c)
                if 0 <= et - b <= 30 and l - 10 <= el <= r and et - b < bd:
                    best, bd = t, et - b
        if best:
            key = best.replace("&", "").strip()
            out.setdefault(key, e)
    return out, {t.replace("&", "").strip(): c for c, t in checks}


def type_into(e, value):
    """Replace the contents of an edit/combobox as if typed (sends change notifications)."""
    if win32gui.GetClassName(e) == "ComboBox":
        inner = find_child(e, cls="Edit")
        if inner:
            e = inner
        else:  # drop-down list: select by text
            i = U.SendMessageW(e, win32con.CB_FINDSTRINGEXACT, -1, ctypes.c_wchar_p(str(value)))
            if i < 0:
                raise ProteusError(f"{value!r} is not an option of that list")
            win32gui.SendMessage(e, win32con.CB_SETCURSEL, i, 0)
            par = win32gui.GetParent(e)
            win32gui.SendMessage(par, win32con.WM_COMMAND, (win32con.CBN_SELCHANGE << 16) | U.GetDlgCtrlID(e), e)
            return
    win32gui.SendMessage(e, win32con.EM_SETSEL, 0, -1)
    win32gui.SendMessage(e, win32con.WM_CHAR, 8, 0)  # backspace clears the selection
    for ch in str(value):
        win32gui.SendMessage(e, win32con.WM_CHAR, ord(ch), 0)


def set_check(c, on):
    st = win32gui.SendMessage(c, win32con.BM_GETCHECK, 0, 0)
    style = win32gui.GetWindowLong(c, win32con.GWL_STYLE) & 0xF
    if style in (4, 9):  # radio
        if on and not st:
            win32gui.SendMessage(c, win32con.BM_CLICK, 0, 0)
        return
    if bool(st) != bool(on):
        win32gui.SendMessage(c, win32con.BM_CLICK, 0, 0)


def find_button(d, caption):
    cap = caption.replace("&", "").strip().lower()
    for c in _children(d):
        if win32gui.GetClassName(c) == "Button" and win32gui.IsWindowVisible(c) and \
                win32gui.GetWindowText(c).replace("&", "").strip().lower() == cap:
            return c
    return None


class Unminimized:
    """If the window is minimized, restore it fully transparent and click-through without
    activating it (so PrintWindow can render it), then minimize it again. The user sees nothing."""

    def __init__(self, h):
        self.h = h
        self.ex = None

    def __enter__(self):
        if win32gui.IsIconic(self.h):
            self.ex = win32gui.GetWindowLong(self.h, win32con.GWL_EXSTYLE)
            win32gui.SetWindowLong(self.h, win32con.GWL_EXSTYLE,
                                   self.ex | win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT)
            win32gui.SetLayeredWindowAttributes(self.h, 0, 0, win32con.LWA_ALPHA)
            win32gui.ShowWindow(self.h, win32con.SW_SHOWNOACTIVATE)
            time.sleep(0.8)
        return self

    def __exit__(self, *exc):
        if self.ex is not None:
            win32gui.ShowWindow(self.h, win32con.SW_SHOWMINNOACTIVE)
            time.sleep(0.2)
            win32gui.SetWindowLong(self.h, win32con.GWL_EXSTYLE, self.ex)
        return False
