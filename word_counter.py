"""WordCounter: local, aggregate Windows typing statistics (no text logging).

Requires: pynput, psutil, pystray, pillow. Windows only.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox
import winreg

import psutil
import pystray
from PIL import Image, ImageDraw
from pynput import keyboard

APP_NAME = "WordCounter"
ROOT = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME
DATA_FILE = ROOT / "daily.json"
CONFIG_FILE = ROOT / "config.json"
SAVE_INTERVAL_SECONDS = 600  # 10 minutes. Writes only when dirty.
WATCHDOG_INTERVAL_SECONDS = 60    # how often the listener health is checked
LISTENER_REFRESH_SECONDS = 900    # defensive re-arm cadence: Windows can silently drop a
                                   # low-level keyboard hook (e.g. around lock/unlock or sleep)
                                   # without the listener thread itself dying or erroring.
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEFAULT_CONFIG = {
    "privacy_mode": False,  # True = only track specifically allowed executables
    "allowed_processes": ["notepad.exe", "winword.exe", "code.exe"],
    "excluded_processes": [
        "keepass.exe", "keepassxc.exe", "bitwarden.exe", "1password.exe",
        "lastpass.exe", "credentialuibroker.exe"
    ],
    # Page estimate settings (A4, 2.54 cm margins). See WORDS_PER_A4_PAGE for supported values.
    "page_font": "Courier New",
    "page_font_size": 14,
    "page_line_spacing": 1.5,
}

# Approximate words per A4 page (plain continuous text, 2.54 cm margins).
# Times New Roman 12pt anchors on https://pocketnote.app/uk/tools/words-to-pages (~500 single / ~250 double); the rest are
# estimates from character widths and line heights, not measured values.
WORDS_PER_A4_PAGE = {
    ("Times New Roman", 12, 1.5): 333, ("Times New Roman", 12, 2.0): 250,
    ("Times New Roman", 14, 1.5): 245, ("Times New Roman", 14, 2.0): 184,
    ("Arial", 12, 1.5): 300, ("Arial", 12, 2.0): 225,
    ("Arial", 14, 1.5): 220, ("Arial", 14, 2.0): 165,
    ("Courier New", 12, 1.5): 247, ("Courier New", 12, 2.0): 185,
    ("Courier New", 14, 1.5): 181, ("Courier New", 14, 2.0): 136,
}

user32 = ctypes.windll.user32
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
# Virtual-key codes used to verify that a tracked modifier is still physically held.
MODIFIER_VKS = {"ctrl": (0x11,), "alt": (0x12,), "win": (0x5B, 0x5C)}
# O(1) lookups for the global-hook hot path (runs on every keystroke system-wide).
MODIFIER_KEYS = {
    keyboard.Key.ctrl: "ctrl", keyboard.Key.ctrl_l: "ctrl", keyboard.Key.ctrl_r: "ctrl",
    keyboard.Key.alt: "alt", keyboard.Key.alt_l: "alt", keyboard.Key.alt_r: "alt",
    keyboard.Key.alt_gr: "alt",
    keyboard.Key.cmd: "win", keyboard.Key.cmd_l: "win", keyboard.Key.cmd_r: "win",
}
NAV_KEYS = frozenset({
    keyboard.Key.space, keyboard.Key.enter, keyboard.Key.tab, keyboard.Key.backspace,
    keyboard.Key.delete, keyboard.Key.left, keyboard.Key.right, keyboard.Key.up,
    keyboard.Key.down, keyboard.Key.home, keyboard.Key.end, keyboard.Key.esc,
})
SPI_GETWORKAREA = 0x0030
user32.SystemParametersInfoW.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
user32.SystemParametersInfoW.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
SM_CXSCREEN, SM_CYSCREEN = 0, 1
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def work_area():
    """Screen area excluding the taskbar, or None if the query fails."""
    rect = RECT()
    if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    return None


def corner_geometry(width, height, corner, margin=20):
    """tk geometry string placing a width x height window in a screen corner.

    corner: "bottom-right" or "top-right". Uses the taskbar-aware work area
    when available, falling back to the full primary-monitor resolution.
    """
    area = work_area()
    if area:
        left, top, right, bottom = area
    else:
        left, top = 0, 0
        right, bottom = user32.GetSystemMetrics(SM_CXSCREEN), user32.GetSystemMetrics(SM_CYSCREEN)
    x = right - width - margin
    y = (bottom - height - margin) if corner == "bottom-right" else (top + margin)
    return f"{width}x{height}+{x}+{y}"


def position_on_screen(x, y, width, height):
    """Whether a width x height window at (x, y) still overlaps some monitor.

    Checks the full multi-monitor virtual desktop, not just the primary screen,
    so a position remembered on a secondary monitor remains valid.
    """
    left = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    top = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    right = left + user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    bottom = top + user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    return x + width > left and x < right and y + height > top and y < bottom


def read_json(path: Path, default):
    try:
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def write_json_atomic(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def normalize_process_names(value):
    if not isinstance(value, list):
        return set()
    return {v.strip().lower() for v in value if isinstance(v, str) and v.strip()}


def startup_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    interpreter = Path(sys.executable)
    if interpreter.name.lower() == "python.exe":
        candidate = interpreter.with_name("pythonw.exe")
        if candidate.is_file():
            interpreter = candidate
    return f'"{interpreter}" "{Path(__file__).resolve()}"'


def is_autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            current, _ = winreg.QueryValueEx(key, APP_NAME)
        return current == startup_command()
    except OSError:
        return False


def set_autostart(enabled):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


class WordCounter:
    def __init__(self):
        self.lock = threading.RLock()
        raw = read_json(DATA_FILE, {})
        self.counts = {k: v for k, v in raw.items()
                       if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0} if isinstance(raw, dict) else {}
        config = read_json(CONFIG_FILE, {})
        if not isinstance(config, dict):
            config = {}
        self._apply_config(config)
        self.paused = False
        self.in_word = False
        self.active_day = date.today().isoformat()
        self.last_window = None
        self.last_process = None
        self.last_process_name = None
        self.dirty = False
        self.f9_down = False
        self.modifiers = set()
        self.stop_event = threading.Event()
        self.icon = None
        self.listener = None
        self.stats_window_open = False
        self.today_overlay_open = False
        self.today_overlay_pos = None  # In-memory only: reset to the default corner on app restart.

    def _apply_config(self, config):
        self.config = {**DEFAULT_CONFIG, **config}
        # Pre-normalized once per config change instead of on every keystroke.
        self.excluded_processes = normalize_process_names(self.config.get("excluded_processes"))
        self.allowed_processes = normalize_process_names(self.config.get("allowed_processes"))

    def save(self, force=False):
        with self.lock:
            if not self.dirty and not force:
                return
            # Keep the lock during write so concurrent writes cannot overwrite newer totals.
            write_json_atomic(DATA_FILE, self.counts)
            self.dirty = False

    def save_config(self):
        with self.lock:
            write_json_atomic(CONFIG_FILE, self.config)

    def roll_day(self):
        today = date.today().isoformat()
        if today != self.active_day:
            self.active_day = today
            self.in_word = False

    def foreground_allowed(self):
        hwnd = user32.GetForegroundWindow()
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        # Reset word boundary across windows (including two windows of one process).
        if (hwnd, pid.value) != self.last_window:
            self.in_word = False
            self.last_window = (hwnd, pid.value)
        if pid.value != self.last_process:
            self.last_process = pid.value
            try:
                self.last_process_name = psutil.Process(pid.value).name().lower()
            except (psutil.Error, OSError):
                self.last_process_name = None  # Unknown = do not track.
        name = self.last_process_name
        if not name:
            return False
        if name in self.excluded_processes:
            return False
        if self.config.get("privacy_mode", False):
            return name in self.allowed_processes
        return True

    @staticmethod
    def modifier_name(key):
        return MODIFIER_KEYS.get(key)

    def on_press(self, key):
        with self.lock:
            if key == keyboard.Key.f9:
                if not self.f9_down:
                    self.paused = not self.paused
                    self.in_word = False
                    self.refresh_menu()
                self.f9_down = True
                return
            modifier = self.modifier_name(key)
            if modifier:
                self.modifiers.add(modifier)
                return
            # Release events are lost when the secure desktop takes over (Win+L, Ctrl+Alt+Del),
            # so drop modifiers that are no longer actually held.
            self.modifiers = {m for m in self.modifiers
                              if any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in MODIFIER_VKS[m])}
            self.roll_day()
            if self.paused or self.modifiers or not self.foreground_allowed():
                self.in_word = False
                return
            char = getattr(key, "char", None)
            if isinstance(char, str) and char:
                # Never store characters; only inspect a boolean character class.
                is_word_char = char.isalnum()
                if is_word_char and not self.in_word:
                    self.counts[self.active_day] = self.counts.get(self.active_day, 0) + 1
                    self.dirty = True
                self.in_word = is_word_char
            elif key in NAV_KEYS:
                self.in_word = False

    def on_release(self, key):
        with self.lock:
            if key == keyboard.Key.f9:
                self.f9_down = False
            modifier = self.modifier_name(key)
            if modifier:
                self.modifiers.discard(modifier)

    def start_listener(self):
        self.listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        self.listener.start()

    def restart_listener(self, icon=None, item=None):
        old = self.listener
        if old:
            old.stop()
        with self.lock:
            self.modifiers.clear()
            self.f9_down = False
            self.in_word = False
        self.start_listener()

    def watchdog_loop(self):
        since_refresh = 0
        while not self.stop_event.wait(WATCHDOG_INTERVAL_SECONDS):
            since_refresh += WATCHDOG_INTERVAL_SECONDS
            crashed = not (self.listener and self.listener.is_alive())
            if crashed or since_refresh >= LISTENER_REFRESH_SECONDS:
                since_refresh = 0
                try:
                    self.restart_listener()
                except Exception:
                    pass  # Retry on the next tick; keep the watchdog itself alive.

    def refresh_menu(self):
        if self.icon:
            self.icon.update_menu()

    def toggle_pause(self, icon=None, item=None):
        with self.lock:
            self.paused = not self.paused
            self.in_word = False
        self.refresh_menu()

    def toggle_privacy(self, icon=None, item=None):
        with self.lock:
            self.config["privacy_mode"] = not self.config.get("privacy_mode", False)
            self.in_word = False
            self.save_config()
        self.refresh_menu()

    def toggle_autostart(self, icon=None, item=None):
        try:
            set_autostart(not is_autostart_enabled())
        except OSError as exc:
            self.show_error(f"Cannot modify Windows startup setting:\n{exc}")
        self.refresh_menu()

    def show_error(self, msg):
        def show():
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(APP_NAME, msg, parent=root)
            root.destroy()
        threading.Thread(target=show, daemon=True).start()

    def _open_window(self, flag_attr, build):
        """Run `build()` in its own thread, guarded so only one instance is open at a time."""
        with self.lock:
            if getattr(self, flag_attr):
                return
            setattr(self, flag_attr, True)

        def run():
            try:
                build()
            finally:
                with self.lock:
                    setattr(self, flag_attr, False)
        threading.Thread(target=run, daemon=True).start()

    def _snapshot_counts(self):
        with self.lock:
            self.roll_day()
            return dict(self.counts)

    def page_setup(self):
        """(font, size, spacing, words_per_page) from config, falling back to defaults if invalid."""
        with self.lock:
            font = self.config.get("page_font")
            size = self.config.get("page_font_size")
            spacing = self.config.get("page_line_spacing")
        try:
            key = (font, int(size), float(spacing))
        except (TypeError, ValueError):
            key = None
        if key not in WORDS_PER_A4_PAGE:
            key = (DEFAULT_CONFIG["page_font"], DEFAULT_CONFIG["page_font_size"],
                   DEFAULT_CONFIG["page_line_spacing"])
        return (*key, WORDS_PER_A4_PAGE[key])

    def summary(self, counts=None):
        if counts is None:
            counts = self._snapshot_counts()
        today = date.today()
        def total(days):
            values = [counts.get((today - timedelta(days=i)).isoformat(), 0) for i in range(days)]
            return sum(values), sum(v > 0 for v in values)
        t7, a7 = total(7)
        t30, a30 = total(30)
        recorded_days = sorted(counts)
        return {
            "Today": counts.get(today.isoformat(), 0),
            "Yesterday": counts.get((today - timedelta(days=1)).isoformat(), 0),
            "7-day average (calendar days)": int(round(t7 / 7, 0)),
            "30-day average (calendar days)": int(round(t30 / 30, 0)),
            "7-day average (active days)": int(round(t7 / a7, 0)) if a7 else 0,
            "30-day average (active days)": int(round(t30 / a30, 0)) if a30 else 0,
            "Best day": max(counts.values(), default=0),
            "All-time total": sum(counts.values()),
            "First recorded day": recorded_days[0] if recorded_days else "—",
            "Last recorded day": recorded_days[-1] if recorded_days else "—",
        }

    def recent_daily_counts(self, days=7, counts=None):
        """Oldest-to-newest (date, count) pairs for the last `days` calendar days."""
        if counts is None:
            counts = self._snapshot_counts()
        today = date.today()
        return [((today - timedelta(days=i)).isoformat(),
                  counts.get((today - timedelta(days=i)).isoformat(), 0))
                for i in range(days - 1, -1, -1)]

    def show_stats(self, icon=None, item=None):
        self._open_window("stats_window_open", self._run_stats_window)

    def _run_stats_window(self):
        root = tk.Tk()
        root.title("WordCounter")
        width, height = 470, 580
        root.geometry(corner_geometry(width, height, "bottom-right"))
        root.resizable(False, False)
        frame = ttk.Frame(root, padding=18)
        frame.pack(fill="both", expand=True)
        header = ttk.Frame(frame)
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="Typing statistics", font=("Segoe UI", 11, "bold")).pack(side="left")

        def close():
            with self.lock:
                self.stats_window_open = False
            root.destroy()

        def switch_to_overlay():
            close()
            self.show_today_overlay()

        ttk.Button(header, text="Today's count", command=switch_to_overlay).pack(side="right")
        rows = {}
        for label in self.summary():
            row = ttk.Frame(frame)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label).pack(side="left")
            pages = ttk.Label(row, width=10, anchor="e", foreground="#666666")
            pages.pack(side="right")
            value = ttk.Label(row, font=("Segoe UI", 10, "bold"))
            value.pack(side="right")
            rows[label] = (value, pages)
        ttk.Separator(frame).pack(fill="x", pady=12)
        ttk.Label(frame, text="Last 7 days", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        histogram = tk.Canvas(frame, width=430, height=150, highlightthickness=0)
        histogram.pack(fill="x", pady=(4, 12))
        ttk.Separator(frame).pack(fill="x", pady=(0, 12))
        status = ttk.Label(frame, wraplength=430)
        status.pack(anchor="w")
        ttk.Label(frame, text=f"Local data: {DATA_FILE}", wraplength=430).pack(anchor="w", pady=7)

        def redraw():
            if not root.winfo_exists():
                return
            counts = self._snapshot_counts()
            font, size, spacing, wpp = self.page_setup()
            for name, value in self.summary(counts).items():
                value_label, pages_label = rows[name]
                numeric = isinstance(value, (int, float))
                value_label.configure(text=f"{value:,}" if numeric else str(value))
                pages_label.configure(text=f"≈ {value / wpp:,.1f} p." if numeric else "")
            self.draw_histogram(histogram, self.recent_daily_counts(7, counts))
            with self.lock:
                status.configure(text=("PAUSED" if self.paused else "TRACKING") +
                                 (" · Allowlist privacy mode" if self.config.get("privacy_mode")
                                  else " · Exclusion-list mode") +
                                 f"\nPages: {font} {size}pt, spacing {spacing:g} (~{wpp} words/page)")
            root.after(1000, redraw)

        root.protocol("WM_DELETE_WINDOW", close)
        redraw()
        root.mainloop()

    def show_today_overlay(self, icon=None, item=None):
        self._open_window("today_overlay_open", self._run_today_overlay)

    def _run_today_overlay(self):
        root = tk.Tk()
        root.title("WordCounter — Today")
        width, height = 230, 60
        pos = self.today_overlay_pos
        if pos and position_on_screen(*pos, width, height):
            root.geometry(f"{width}x{height}+{pos[0]}+{pos[1]}")
        else:
            root.geometry(corner_geometry(width, height, "top-right"))
        root.resizable(False, False)
        root.attributes("-topmost", True)
        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        value = ttk.Label(frame, font=("Segoe UI", 10, "bold"))
        value.pack(side="left")

        # The title bar alone isn't always draggable for a tiny topmost window,
        # so also allow dragging by the window's background and the counter label.
        def start_drag(event):
            root._drag_offset = (event.x_root - root.winfo_x(), event.y_root - root.winfo_y())

        def do_drag(event):
            offset = getattr(root, "_drag_offset", None)
            if offset is None:
                return
            ox, oy = offset
            root.geometry(f"+{event.x_root - ox}+{event.y_root - oy}")

        for widget in (root, frame, value):
            widget.bind("<ButtonPress-1>", start_drag)
            widget.bind("<B1-Motion>", do_drag)

        def close():
            with self.lock:
                self.today_overlay_pos = (root.winfo_x(), root.winfo_y())
                self.today_overlay_open = False
            root.destroy()

        def switch_to_stats():
            close()
            self.show_stats()

        ttk.Button(frame, text="More", command=switch_to_stats).pack(side="right")

        def redraw():
            if not root.winfo_exists():
                return
            with self.lock:
                self.roll_day()
                today_count = self.counts.get(self.active_day, 0)
            wpp = self.page_setup()[3]
            value.configure(text=f"{today_count:,} w. ~ {today_count / wpp:,.1f} p.")
            root.after(1000, redraw)

        root.protocol("WM_DELETE_WINDOW", close)
        redraw()
        root.mainloop()

    def open_settings(self, icon=None, item=None):
        try:
            ROOT.mkdir(parents=True, exist_ok=True)
            if not CONFIG_FILE.exists():
                self.save_config()
            os.startfile(str(CONFIG_FILE))
        except OSError as exc:
            self.show_error(str(exc))

    def reload_settings(self, icon=None, item=None):
        loaded = read_json(CONFIG_FILE, {})
        if not isinstance(loaded, dict):
            self.show_error("Settings file is not a JSON object.")
            return
        with self.lock:
            self._apply_config(loaded)
            self.in_word = False
        self.refresh_menu()

    def exit(self, icon=None, item=None):
        self.stop_event.set()
        if self.listener:
            self.listener.stop()
        try:
            self.save()
        except OSError as exc:
            self.show_error(f"Could not save statistics: {exc}")
        if self.icon:
            self.icon.stop()

    def save_loop(self):
        while not self.stop_event.wait(SAVE_INTERVAL_SECONDS):
            try:
                self.save()
            except OSError:
                # Retry next interval, retain counters in memory.
                pass

    @staticmethod
    def make_icon():
        im = Image.new("RGBA", (64, 64), (33, 52, 82, 255))
        draw = ImageDraw.Draw(im)
        draw.rounded_rectangle((7, 17, 57, 48), radius=5, fill="white")
        for y in (23, 31):
            for x in (14, 23, 32, 41):
                draw.rectangle((x, y, x + 5, y + 4), fill=(33, 52, 82))
        draw.rectangle((20, 40, 44, 43), fill=(33, 52, 82))
        return im

    @staticmethod
    def draw_histogram(canvas, data):
        """Simple bar chart of oldest-to-newest (date, count) pairs onto a tk.Canvas."""
        canvas.delete("all")
        width = canvas.winfo_width() or int(canvas["width"])
        height = canvas.winfo_height() or int(canvas["height"])
        axis_y = height - 18
        max_value = max((v for _, v in data), default=0) or 1
        slot = width / len(data) if data else width
        for i, (day, value) in enumerate(data):
            x0, x1 = i * slot + 6, (i + 1) * slot - 6
            bar_h = (value / max_value) * (axis_y - 16)
            y0, y1 = axis_y - bar_h, axis_y
            canvas.create_rectangle(x0, y0, x1, y1, fill="#3B6EA5", outline="")
            canvas.create_text((x0 + x1) / 2, y0 - 8, text=f"{value:,}", font=("Segoe UI", 8))
            label = datetime.fromisoformat(day).strftime("%d.%m")
            canvas.create_text((x0 + x1) / 2, axis_y + 9, text=label, font=("Segoe UI", 8))

    def run(self):
        self.start_listener()
        threading.Thread(target=self.save_loop, daemon=True).start()
        threading.Thread(target=self.watchdog_loop, daemon=True).start()
        self.icon = pystray.Icon(APP_NAME, self.make_icon(), APP_NAME,
            menu=pystray.Menu(
                pystray.MenuItem("Today's count", self.show_today_overlay, default=True),
                pystray.MenuItem("Advanced statistics", self.show_stats),
                pystray.MenuItem("Pause / Resume (F9)", self.toggle_pause,
                                 checked=lambda item: self.paused),
                pystray.MenuItem("Privacy Mode: allowlist only", self.toggle_privacy,
                                 checked=lambda item: bool(self.config.get("privacy_mode"))),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Open settings JSON", self.open_settings),
                pystray.MenuItem("Reload settings JSON", self.reload_settings),
                pystray.MenuItem("Restart keyboard listener", self.restart_listener),
                pystray.MenuItem("Start with Windows", self.toggle_autostart,
                                 checked=lambda item: is_autostart_enabled()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Exit", self.exit),
            ))
        try:
            self.icon.run()
        finally:
            self.stop_event.set()
            self.listener.stop()
            self.save()


if __name__ == "__main__":
    if sys.platform != "win32":
        raise SystemExit("WordCounter currently supports Windows only.")
    WordCounter().run()
