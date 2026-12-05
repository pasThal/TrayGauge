#!/usr/bin/env python3
"""TrayGauge — Windows System Tray AI Usage Monitor.

Features:
  - Dual-ring taskbar tray icon(s):
      * Outer colored ring = 5-hour / current period remaining %
      * Inner high-contrast dark ring = Weekly remaining %
  - Dark popover card inspired by the ChatGPT/Codex usage card (left-click tray icon)
  - Requires sign-in before any provider wheel is active (no fake demo data)
  - Remembers sign-in securely via Windows DPAPI (CryptProtectData) tied to your
    Windows user account—no plaintext tokens or cookies are ever written to disk.
  - Most-recently-changed rule in single-icon mode (defaults to lowest remaining).

Requirements:
  pip install pystray pillow pywebview
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import json
import math
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import subprocess

from PIL import Image, ImageDraw

try:
    import tkinter as tk
except ImportError:
    tk = None  # type: ignore[assignment]


@dataclass
class ProviderQuota:
    key: str
    label: str
    plan: str
    period_left: float | None  # 0..100 (outer ring)
    weekly_left: float | None  # 0..100 (inner ring)
    credits_text: str = ""
    reset_text: str = ""
    live: bool = False


# Exact colors sampled from user's drawings
GEMINI_STOPS = [
    (0.0, (254, 53, 59)),
    (90.0, (49, 134, 251)),
    (180.0, (1, 166, 90)),
    (270.0, (253, 199, 3)),
    (360.0, (254, 53, 59)),
]

GPT_STOPS = [
    (0.0, (140, 140, 140)),
    (90.0, (109, 109, 109)),
    (180.0, (116, 116, 116)),
    (270.0, (29, 29, 29)),
    (360.0, (140, 140, 140)),
]


def _dpapi_store_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    # Keep the existing per-user storage location for older installs.
    d = base / "ChargeGPT"
    d.mkdir(parents=True, exist_ok=True)
    return d / "session.dpapi"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _dpapi_protect(raw: bytes) -> bytes:
    """Encrypt bytes using Windows DPAPI (bound to current Windows user)."""
    if sys.platform != "win32":
        raise RuntimeError("DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = _DATA_BLOB(len(raw), in_buf)
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x01
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "TrayGauge", None, None, None, 0x01, ctypes.byref(out_blob)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(enc: bytes) -> bytes:
    """Decrypt bytes using Windows DPAPI (fails on any other user/machine)."""
    if sys.platform != "win32":
        raise RuntimeError("DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = (ctypes.c_byte * len(enc)).from_buffer_copy(enc)
    in_blob = _DATA_BLOB(len(enc), in_buf)
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def save_encrypted_sessions(providers: dict[str, dict[str, Any]]) -> None:
    if sys.platform != "win32":
        return
    payload = json.dumps(providers).encode("utf-8")
    encrypted = _dpapi_protect(payload)
    _dpapi_store_path().write_bytes(encrypted)


def load_encrypted_sessions() -> dict[str, dict[str, Any]]:
    if sys.platform != "win32":
        return {}
    path = _dpapi_store_path()
    if not path.exists():
        return {}
    try:
        raw = _dpapi_unprotect(path.read_bytes())
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clear_encrypted_sessions() -> None:
    path = _dpapi_store_path()
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass


def _interp_stops(stops: list[tuple[float, tuple[int, int, int]]], angle_deg: float) -> tuple[int, int, int, int]:
    a = angle_deg % 360.0
    for i in range(len(stops) - 1):
        a0, c0 = stops[i]
        a1, c1 = stops[i + 1]
        if a0 <= a <= a1:
            t = (a - a0) / (a1 - a0)
            return (
                int(c0[0] + (c1[0] - c0[0]) * t),
                int(c0[1] + (c1[1] - c0[1]) * t),
                int(c0[2] + (c1[2] - c0[2]) * t),
                255,
            )
    return (*stops[0][1], 255)


def _provider_color(key: str, angle_deg: float) -> tuple[int, int, int, int]:
    if key == "claude":
        return (255, 144, 72, 255)
    if key == "gemini":
        return _interp_stops(GEMINI_STOPS, angle_deg)
    return _interp_stops(GPT_STOPS, angle_deg)


def _draw_ring(
    draw: ImageDraw.ImageDraw,
    center: float,
    radius: float,
    thickness: float,
    percent_left: float | None,
    fill_fn: Any,
    track_rgba: tuple[int, int, int, int],
    outline_rgba: tuple[int, int, int, int],
    outline_w: int,
) -> None:
    pct = max(0.0, min(100.0, percent_left or 0.0))
    w = max(2, int(round(thickness)))
    bbox = [center - radius, center - radius, center + radius, center + radius]

    if pct < 99.5:
        draw.ellipse(bbox, outline=track_rgba, width=w)
    if pct <= 0.5:
        return

    sweep = (pct / 100.0) * 360.0
    step = 2.5
    cur = 0.0
    while cur < sweep:
        seg = min(step, sweep - cur)
        start_pil = -90.0 + cur
        end_pil = start_pil + seg + 0.8
        draw.arc(bbox, start=start_pil, end=end_pil, fill=fill_fn(cur + seg * 0.5), width=w)
        cur += step

    if pct < 99.5:
        end_rad = math.radians(-90.0 + sweep)
        mid_r = radius - w / 2.0
        cap_x = center + mid_r * math.cos(end_rad)
        cap_y = center + mid_r * math.sin(end_rad)
        cap_r = w / 2.0
        draw.ellipse([cap_x - cap_r, cap_y - cap_r, cap_x + cap_r, cap_y + cap_r], fill=fill_fn(sweep))

    draw.arc(bbox, start=-90.0, end=-90.0 + sweep, fill=outline_rgba, width=outline_w)
    inner_edge_r = radius - w + outline_w
    if inner_edge_r > 2:
        draw.arc(
            [center - inner_edge_r, center - inner_edge_r, center + inner_edge_r, center + inner_edge_r],
            start=-90.0,
            end=-90.0 + sweep,
            fill=outline_rgba,
            width=outline_w,
        )


def _enable_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows so tkinter renders razor-sharp."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_work_area(win: Any) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of the primary monitor work area (excluding taskbar)."""
    if sys.platform == "win32":
        rect = ctypes.wintypes.RECT()
        # SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, win.winfo_screenwidth(), win.winfo_screenheight() - 48


def is_light_taskbar() -> bool:
    """Read Windows SystemUsesLightTheme from registry (defaults to True on non-Windows)."""
    if sys.platform != "win32":
        return True
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
            return bool(val)
    except Exception:
        return True


def render_signed_out_icon(size: int = 64, light_taskbar: bool | None = None) -> Image.Image:
    """Muted ring opposite the Windows taskbar theme indicating sign-in is required."""
    if light_taskbar is None:
        light_taskbar = is_light_taskbar()
    fg = (50, 54, 62, 210) if light_taskbar else (225, 228, 232, 210)
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    c = s / 2.0
    r = s * 0.46
    w = max(3, int(round(s * 0.16)))
    draw.ellipse([c - r, c - r, c + r, c + r], outline=fg, width=w)
    dot_r = s * 0.09
    draw.ellipse([c - dot_r, c - dot_r, c + dot_r, c + dot_r], fill=fg)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def render_drawing_icon(quota: ProviderQuota, size: int = 64, light_taskbar: bool | None = None) -> Image.Image:
    """Render dual-ring tray icon adapting inner ring & tracks opposite the taskbar theme."""
    if light_taskbar is None:
        light_taskbar = is_light_taskbar()

    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    c = s / 2.0
    outline_rgba = (18, 18, 18, 255) if light_taskbar else (235, 235, 235, 230)
    outline_w = max(3, int(round(s * 0.022)))

    outer_track = (0, 0, 0, 52) if light_taskbar else (255, 255, 255, 48)
    inner_fill = (32, 34, 38, 255) if light_taskbar else (245, 245, 245, 255)
    inner_track = (0, 0, 0, 48) if light_taskbar else (255, 255, 255, 48)
    inner_outline = (245, 245, 245, 220) if light_taskbar else (24, 24, 24, 230)

    # Outer colored ring = 5-hour / current period remaining %
    _draw_ring(
        draw,
        center=c,
        radius=s * 0.49,
        thickness=s * 0.18,
        percent_left=quota.period_left,
        fill_fn=lambda ang: _provider_color(quota.key, ang),
        track_rgba=outer_track,
        outline_rgba=outline_rgba,
        outline_w=outline_w,
    )

    # Inner ring = weekly remaining % (dark on light taskbar, white on dark taskbar)
    _draw_ring(
        draw,
        center=c,
        radius=s * 0.27,
        thickness=s * 0.135,
        percent_left=quota.weekly_left,
        fill_fn=lambda _ang: inner_fill,
        track_rgba=inner_track,
        outline_rgba=inner_outline,
        outline_w=max(2, int(round(s * 0.015))),
    )

    return img.resize((size, size), Image.Resampling.LANCZOS)


class TrayGaugeTrayApp:
    """Stable Windows system-tray app with dark usage popover card."""

    KEYS = ("chatgpt", "claude", "gemini")
    LABELS = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini": "Gemini"}
    CHATGPT_REFRESH_SECONDS = 15
    CLAUDE_REFRESH_SECONDS = 30
    GEMINI_REFRESH_SECONDS = 60
    RETRY_SECONDS = 30

    def __init__(self, show_all: bool = False) -> None:
        try:
            import pystray
        except ImportError as exc:
            raise RuntimeError("Requires 'pystray' and 'pillow' (`pip install pystray pillow`).") from exc

        import ai_usage

        self.pystray = pystray
        self.client = ai_usage.MultiAIUsageClient(config_path=None)
        self.quotas: dict[str, ProviderQuota] = {}
        self.last_changed_key: str | None = None
        self.show_all = show_all
        self.stop_event = threading.Event()
        self.refresh_events = {key: threading.Event() for key in self.KEYS}
        self.session_lock = threading.Lock()
        self.sign_out_revision = 0
        self.refresh_errors: dict[str, str] = {}
        self.provider_notices: dict[str, str] = {}
        self.signing_in: set[str] = set()
        self.gemini_process: subprocess.Popen | None = None
        self.icon_state: dict[str, tuple] = {}
        self.single_icon: Any = None
        self.provider_icons: dict[str, Any] = {}
        self._popover_open = False
        self._ui_commands: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._ui_root: Any = None

        # Restore DPAPI-encrypted sessions if previously signed in
        saved = load_encrypted_sessions()
        for key, cfg in saved.items():
            if key in self.KEYS and isinstance(cfg, dict):
                self.client.set_provider_memory(key, cfg)

    def _active_key(self) -> str | None:
        available = {
            key: quota for key, quota in self.quotas.items()
            if quota.period_left is not None or quota.weekly_left is not None
        }
        if not available:
            return None
        if self.last_changed_key in available:
            return self.last_changed_key
        return min(
            available.keys(),
            key=lambda k: min(
                value for value in (available[k].period_left, available[k].weekly_left)
                if value is not None
            ),
        )

    @staticmethod
    def _format_percent(value: float | None) -> str:
        return "Unavailable" if value is None else f"{value:.0f}% left"

    def _provider_title(self, key: str) -> str:
        quota = self.quotas.get(key)
        label = self.LABELS[key]
        if quota:
            status = " (stale)" if key in self.refresh_errors else " (snapshot)" if key == "gemini" and not quota.live else ""
            period = "?" if quota.period_left is None else f"{quota.period_left:.0f}%"
            weekly = "?" if quota.weekly_left is None else f"{quota.weekly_left:.0f}%"
            return f"{label}: {period} current | {weekly} wk{status}"
        state = self.refresh_errors.get(key) or self.provider_notices.get(key)
        return f"{label}: {state or ('Waiting for usage' if key in self.signed_in_keys() else 'Sign in required')}"

    def _tooltip_text(self) -> str:
        signed_in = self.signed_in_keys()
        if not signed_in:
            return "TrayGauge | Click to sign in"
        return "\n".join(self._provider_title(key) for key in self.KEYS if key in signed_in)[:127]

    def signed_in_keys(self) -> set[str]:
        return set(self.client.configured_providers())

    def update_icons(self) -> None:
        icons = dict(self.provider_icons)
        if self.single_icon is not None:
            icons["single"] = self.single_icon
        for key, icon in icons.items():
            quota = self.quotas.get(self._active_key() if key == "single" else key)
            if key == "single":
                title = self._tooltip_text()
            else:
                title = self._provider_title(key)
            image_state = (quota.key, quota.period_left, quota.weekly_left) if quota else ()
            old_image, old_title = self.icon_state.get(key, (None, None))
            if image_state != old_image:
                icon.icon = render_drawing_icon(quota, size=64) if quota else render_signed_out_icon(size=64)
            if title != old_title:
                icon.title = title
            self.icon_state[key] = (image_state, title)

    def poll_once(self, key: str) -> int | None:
        from ai_usage import UsageHTTPError

        with self.session_lock:
            session = self.client.providers.get(key)
            if session is None:
                return None
            config = session.copy()

        quota = None
        error = None
        notice = None
        clear_quota = False
        delay = {
            "chatgpt": self.CHATGPT_REFRESH_SECONDS,
            "claude": self.CLAUDE_REFRESH_SECONDS,
            "gemini": None,
        }[key]
        try:
            info = self.client.fetch_session(key, config)
            limits = {window["slot"]: window["used_percent"] for window in info["windows"]}
            period = limits.get("period")
            weekly = limits.get("weekly")
            if period is None and weekly is None:
                if info.get("message"):
                    notice = str(info["message"])
                    clear_quota = True
                else:
                    raise RuntimeError("No current or weekly quota available")
            else:
                credits = (info.get("raw") or {}).get("credits")
                quota = ProviderQuota(
                    key=key,
                    label=self.LABELS[key],
                    plan=str(info.get("plan") or ("Plus" if key == "chatgpt" else "Pro")).title(),
                    period_left=None if period is None else 100.0 - period,
                    weekly_left=None if weekly is None else 100.0 - weekly,
                    credits_text=f"{credits['balance']} credits" if isinstance(credits, dict) and "balance" in credits else "",
                    live=key == "gemini" and config.get("live") is True,
                )
        except Exception as exc:
            error = "Usage unavailable" if key == "gemini" else "Refresh failed"
            if isinstance(exc, UsageHTTPError):
                if exc.status in (401, 403):
                    error = "Reconnect in Settings"
                elif exc.status == 429:
                    error = "Rate limited"
            if key != "gemini":
                delay = 60 if error == "Rate limited" else self.RETRY_SECONDS

        with self.session_lock:
            if self.stop_event.is_set() or self.client.providers.get(key) is not session:
                return None
            if config != session:
                self.client.set_provider_memory(key, config)
                try:
                    self._save_sessions()
                except OSError as exc:
                    print(f"[TrayGauge] Could not save renewed session: {exc}", file=sys.stderr)
            if error:
                self.refresh_errors[key] = error
                self.provider_notices.pop(key, None)
            else:
                self.refresh_errors.pop(key, None)
                if notice:
                    self.provider_notices[key] = notice
                else:
                    self.provider_notices.pop(key, None)
            if clear_quota:
                self.quotas.pop(key, None)
            elif quota is not None:
                previous = self.quotas.get(key)
                if previous and any(
                    old is not None and new is not None and old != new
                    for old, new in (
                        (previous.period_left, quota.period_left),
                        (previous.weekly_left, quota.weekly_left),
                    )
                ):
                    self.last_changed_key = key
                self.quotas[key] = quota
            self.update_icons()
        return delay

    def _poll_loop(self, key: str) -> None:
        event = self.refresh_events[key]
        while not self.stop_event.is_set():
            event.clear()
            started = time.monotonic()
            try:
                delay = self.poll_once(key)
            except Exception as exc:
                print(f"[TrayGauge] {key} refresh failed: {type(exc).__name__}", file=sys.stderr)
                delay = self.RETRY_SECONDS
            if not self.stop_event.is_set():
                event.wait(None if delay is None else max(0, started + delay - time.monotonic()))

    def refresh_now(self) -> None:
        for key in ("chatgpt", "claude"):
            self.refresh_events[key].set()
        with self.session_lock:
            proc = self.gemini_process
            if proc is not None and proc.stdin is not None:
                try:
                    proc.stdin.write("refresh\n")
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    self.refresh_errors["gemini"] = "Live session ended; reconnect in Settings"

    def _save_sessions(self) -> None:
        sessions = self.client.providers.copy()
        if "gemini" in sessions:
            sessions["gemini"] = {key: value for key, value in sessions["gemini"].items() if key != "live"}
        save_encrypted_sessions(sessions)

    def _stop_gemini(self) -> None:
        if self.gemini_process is not None:
            if self.gemini_process.stdin is not None:
                self.gemini_process.stdin.close()
            self.gemini_process = None
            quota = self.quotas.get("gemini")
            if quota and quota.live:
                self.quotas["gemini"] = replace(quota, live=False)
                self.refresh_errors.setdefault("gemini", "Live session ended")
                self.update_icons()

    def _watch_gemini(self, command: list[str], revision: int, options: dict[str, Any]) -> None:
        received = False
        received_config = False
        with self.session_lock:
            if revision != self.sign_out_revision or self.stop_event.is_set():
                return
            self._stop_gemini()
            proc = subprocess.Popen(
                [*command, "--auth-helper", "gemini", "--watch-gemini"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                **options,
            )
            self.gemini_process = proc
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    cfg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(cfg, dict):
                    continue
                with self.session_lock:
                    if self.gemini_process is not proc:
                        return
                    if cfg.get("error") or (cfg.get("message") and "gemini" in self.quotas):
                        self.refresh_errors["gemini"] = cfg.get("error") or "Usage unavailable"
                        self.provider_notices.pop("gemini", None)
                        self.update_icons()
                        received = True
                        continue
                    first_update = not received_config
                    received = True
                    received_config = True
                    self.client.set_provider_memory("gemini", cfg)
                    self.refresh_errors.pop("gemini", None)
                    if first_update:
                        self.last_changed_key = "gemini"
                        self._save_sessions()
                        self._update_menus()
                self.poll_once("gemini")
        finally:
            with self.session_lock:
                if self.gemini_process is proc:
                    self._stop_gemini()
                    if received:
                        self._save_sessions()
            if proc.stdout is not None:
                proc.stdout.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait()
        if not received and revision == self.sign_out_revision and not self.stop_event.is_set():
            raise RuntimeError("Gemini sign-in closed before usage was captured.")

    def sign_in(self, provider: str) -> None:
        with self.session_lock:
            if provider != "gemini":
                if provider in self.signing_in:
                    return
                self.signing_in.add(provider)
            revision_at_launch = self.sign_out_revision

        def _worker() -> None:
            try:
                if getattr(sys, "frozen", False):
                    command = [str(Path(sys.executable).with_name("TrayGaugeAuth.exe"))]
                else:
                    command = [sys.executable, str(Path(__file__).resolve())]
                options = {
                    "text": True,
                    "encoding": "utf-8",
                    "env": {**os.environ, "PYTHONIOENCODING": "utf-8"},
                    "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
                }
                if provider == "gemini":
                    self._watch_gemini(command, revision_at_launch, options)
                    return
                proc = subprocess.run(
                    [*command, "--auth-helper", provider], capture_output=True, check=False, **options
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or "Sign-in failed").strip()
                    raise RuntimeError(err)
                cfg = json.loads(proc.stdout.strip())
                with self.session_lock:
                    if revision_at_launch != self.sign_out_revision or self.stop_event.is_set():
                        return
                    self.client.set_provider_memory(provider, cfg)
                    self.quotas.pop(provider, None)
                    self.refresh_errors.pop(provider, None)
                    self.provider_notices.pop(provider, None)
                    self.last_changed_key = provider
                    self._save_sessions()
                    self._update_menus()
                self.refresh_events[provider].set()
            except Exception as exc:
                if getattr(sys, "frozen", False):
                    ctypes.windll.user32.MessageBoxW(None, str(exc), f"TrayGauge: {provider} sign-in failed", 0x10)
                else:
                    print(f"[TrayGauge] {provider} sign-in failed: {exc}", file=sys.stderr)
            finally:
                with self.session_lock:
                    self.signing_in.discard(provider)

        threading.Thread(target=_worker, daemon=True).start()

    def sign_out_all(self) -> None:
        with self.session_lock:
            self.sign_out_revision += 1
            self._stop_gemini()
            self.client.clear_all()
            self.refresh_errors.clear()
            self.provider_notices.clear()
            self.quotas.clear()
            self.last_changed_key = None
            clear_encrypted_sessions()
            self.update_icons()
            self._update_menus()
        self.refresh_now()

    def _update_menus(self) -> None:
        for icon in [self.single_icon, *self.provider_icons.values()]:
            if icon is not None:
                icon.update_menu()

    def open_popover(self, _icon: Any = None, _item: Any = None) -> None:
        if tk is None:
            return
        self._ui_commands.put("open")

    def _pump_ui_commands(self) -> None:
        """Run tray callback requests on Tk's owning (main) thread."""
        if self._ui_root is None:
            return
        try:
            while True:
                command = self._ui_commands.get_nowait()
                if command == "open" and not self._popover_open:
                    # Keep pumping while wait_window runs its nested Tk loop.
                    self._ui_root.after(50, self._pump_ui_commands)
                    self._run_popover()
                    return
                elif command == "quit":
                    self._ui_root.destroy()
                    return
        except queue.Empty:
            pass
        if self._ui_root is not None:
            self._ui_root.after(50, self._pump_ui_commands)

    def _run_popover(self) -> None:
        """Render the dark usage popover inspired by ChatGPT's native usage card."""
        self._popover_open = True
        try:
            _enable_dpi_awareness()
            if self._ui_root is None:
                return
            win = tk.Toplevel(self._ui_root)
            dpi_scale = max(1.0, win.winfo_fpixels("1i") / 96.0)
            pad_x = int(round(11 * dpi_scale))
            pad_y = int(round(7 * dpi_scale))
            wrap_w = int(round(205 * dpi_scale))
            min_w = int(round(215 * dpi_scale))
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            bg = "#1E1E1E"
            border = "#333333"
            muted = "#9A9A9A"
            fg = "#ECECEC"
            win.configure(bg=border)

            card = tk.Frame(win, bg=bg, padx=pad_x, pady=pad_y)
            card.pack(fill="both", expand=True, padx=1, pady=1)
            update_job: str | None = None

            def _close_popover() -> None:
                nonlocal update_job
                if update_job is not None:
                    try:
                        win.after_cancel(update_job)
                    except tk.TclError:
                        pass
                    update_job = None
                if win.winfo_exists():
                    win.destroy()

            def _divider() -> None:
                tk.Frame(card, bg=border, height=1).pack(fill="x", pady=int(round(5 * dpi_scale)))

            def _open_signin_menu(event: Any) -> None:
                menu = tk.Menu(
                    win,
                    tearoff=0,
                    bg="#252526",
                    fg=fg,
                    activebackground="#3A3D41",
                    activeforeground="#FFFFFF",
                    font=("Segoe UI", 8),
                )
                signed_in = self.signed_in_keys()
                unsigned = [key for key in self.KEYS if key not in signed_in]
                for key in unsigned:
                    menu.add_command(
                        label=f"Sign in to {self.LABELS[key]}",
                        command=lambda k=key: (win.after(10, _close_popover), self.sign_in(k)),
                    )
                if signed_in:
                    if unsigned:
                        menu.add_separator()
                    for key in self.KEYS:
                        if key in signed_in:
                            menu.add_command(
                                label=f"Reconnect {self.LABELS[key]}",
                                command=lambda k=key: (win.after(10, _close_popover), self.sign_in(k)),
                            )
                    menu.add_separator()
                    menu.add_command(
                        label="Sign out all",
                        command=lambda: (win.after(10, _close_popover), self.sign_out_all()),
                    )
                menu.tk_popup(event.x_root, event.y_root)

            previous = None

            def update_card() -> None:
                nonlocal previous, update_job
                with self.session_lock:
                    quotas = self.quotas.copy()
                    signed_in = self.signed_in_keys()
                    errors = self.refresh_errors.copy()
                    notices = self.provider_notices.copy()
                state = (quotas, signed_in, errors, notices)
                if state != previous:
                    previous = state
                    for child in card.winfo_children():
                        child.destroy()
                    draw_card(quotas, signed_in, errors, notices)
                update_job = win.after(1000, update_card)

            def draw_card(
                quotas: dict[str, ProviderQuota], signed_in: set[str],
                errors: dict[str, str], notices: dict[str, str],
            ) -> None:
                if not quotas and not signed_in:
                    tk.Label(
                        card,
                        text="TrayGauge — Sign in required",
                        bg=bg,
                        fg=muted,
                        font=("Segoe UI", 8),
                        anchor="w",
                    ).pack(fill="x")
                    _divider()
                    btn_border = tk.Frame(card, bg="#44474E", padx=1, pady=1)
                    btn_border.pack(fill="x", pady=(0, 4))
                    signin_card_btn = tk.Label(
                        btn_border,
                        text="Sign in to ChatGPT, Claude, or Gemini to display your usage wheels.  ▾",
                        bg="#2A2B2F",
                        fg=fg,
                        font=("Segoe UI", 8, "italic"),
                        wraplength=wrap_w - int(round(16 * dpi_scale)),
                        justify="left",
                        anchor="w",
                        padx=int(round(10 * dpi_scale)),
                        pady=int(round(7 * dpi_scale)),
                        cursor="hand2",
                    )
                    signin_card_btn.pack(fill="x")
                    signin_card_btn.bind("<Button-1>", _open_signin_menu)
                    signin_card_btn.bind("<Enter>", lambda _e: signin_card_btn.configure(bg="#34363C", fg="#FFFFFF"))
                    signin_card_btn.bind("<Leave>", lambda _e: signin_card_btn.configure(bg="#2A2B2F", fg=fg))
                else:
                    for idx, q in enumerate(quotas.values()):
                        if idx > 0:
                            _divider()
                        tk.Label(
                            card,
                            text=f"Usage source: {q.label} ({q.plan})" + (" · Snapshot" if q.key == "gemini" and not q.live else ""),
                            bg=bg,
                            fg=muted,
                            font=("Segoe UI", 8),
                            anchor="w",
                        ).pack(fill="x")
                        if q.key in errors:
                            tk.Label(card, text=f"Stale · {errors[q.key]}", bg=bg, fg=muted,
                                     font=("Segoe UI", 8), anchor="w").pack(fill="x")
                        elif q.key in notices:
                            tk.Label(card, text=notices[q.key], bg=bg, fg=muted,
                                     font=("Segoe UI", 8), anchor="w").pack(fill="x")
                        _divider()

                        for label_txt, val_txt in (
                            ("Current limit", self._format_percent(q.period_left)),
                            ("Weekly limit", self._format_percent(q.weekly_left)),
                        ):
                            row = tk.Frame(card, bg=bg)
                            row.pack(fill="x", pady=1)
                            tk.Label(row, text=label_txt, bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="left")
                            tk.Label(row, text=val_txt, bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="right")

                        if q.credits_text:
                            row = tk.Frame(card, bg=bg)
                            row.pack(fill="x", pady=1)
                            tk.Label(row, text="Credits", bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="left")
                            tk.Label(row, text=q.credits_text, bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="right")

                for key in self.KEYS:
                    if key in signed_in and key not in quotas:
                        status = errors.get(key) or notices.get(key) or "Waiting for usage"
                        tk.Label(card, text=f"{self.LABELS[key]}: {status}", bg=bg, fg=muted,
                                 font=("Segoe UI", 8), anchor="w").pack(fill="x")

                _divider()
                footer = tk.Frame(card, bg=bg)
                footer.pack(fill="x")

                def _action_btn(text: str, cmd: Any) -> None:
                    lbl = tk.Label(footer, text=text, bg=bg, fg=fg, font=("Segoe UI", 8), cursor="hand2")
                    lbl.pack(side="left", padx=(0, 12))
                    lbl.bind("<Button-1>", lambda _e, c=cmd: c())
                    lbl.bind("<Enter>", lambda _e: lbl.configure(fg="#FFFFFF"))
                    lbl.bind("<Leave>", lambda _e: lbl.configure(fg=fg))

                if signed_in:
                    signin_btn = tk.Label(footer, text="Settings ▾", bg=bg, fg=fg, font=("Segoe UI", 8), cursor="hand2")
                    signin_btn.pack(side="left", padx=(0, 12))
                    signin_btn.bind("<Button-1>", _open_signin_menu)
                    signin_btn.bind("<Enter>", lambda _e: signin_btn.configure(fg="#FFFFFF"))
                    signin_btn.bind("<Leave>", lambda _e: signin_btn.configure(fg=fg))
                    _action_btn("Refresh", self.refresh_now)
                else:
                    footer.pack_forget()

                win.update_idletasks()
                w = max(min_w, win.winfo_reqwidth())
                h = win.winfo_reqheight()
                _wl, _wt, work_r, work_b = _get_work_area(win)
                margin = int(round(10 * dpi_scale))
                win.geometry(f"{w}x{h}+{work_r - w - margin}+{work_b - h - margin}")
            update_card()
            win.bind("<FocusOut>", lambda _e: _close_popover())
            win.focus_force()
            win.wait_window()
        finally:
            self._popover_open = False

    def _build_menu(self) -> Any:
        pystray = self.pystray
        def sign_in_item(provider: str) -> Any:
            return pystray.MenuItem(
                f"Sign In: {self.LABELS[provider]}",
                lambda _icon, _item: self.sign_in(provider),
                visible=lambda _item: provider not in self.signed_in_keys(),
            )

        return pystray.Menu(
            pystray.MenuItem("Open TrayGauge", self.open_popover, default=True),
            *(sign_in_item(key) for key in self.KEYS),
            pystray.MenuItem("Refresh Now", lambda _i, _m: self.refresh_now()),
            pystray.MenuItem("Sign Out All", lambda _i, _m: self.sign_out_all()),
            pystray.MenuItem("Quit", self._on_quit),
        )

    def _on_quit(self, _icon: Any, _item: Any) -> None:
        self.stop_event.set()
        with self.session_lock:
            self._stop_gemini()
            if self.client.providers.get("gemini", {}).get("live"):
                try:
                    self._save_sessions()
                except OSError as exc:
                    print(f"[TrayGauge] Could not save Gemini snapshot: {exc}", file=sys.stderr)
        for event in self.refresh_events.values():
            event.set()
        if self.single_icon is not None:
            self.single_icon.stop()
        for icon in self.provider_icons.values():
            icon.stop()
        if self._ui_root is not None:
            self._ui_commands.put("quit")

    def run(self) -> None:
        pystray = self.pystray
        if self.show_all:
            for key in self.KEYS:
                self.provider_icons[key] = pystray.Icon(
                    f"traygauge_{key}",
                    render_signed_out_icon(size=64),
                    f"{self.LABELS[key]}: Sign in required",
                    self._build_menu(),
                )
        else:
            self.single_icon = pystray.Icon(
                "traygauge",
                render_signed_out_icon(size=64),
                self._tooltip_text(),
                self._build_menu(),
            )

        for key in self.KEYS:
            threading.Thread(target=self._poll_loop, args=(key,), daemon=True).start()

        icons = [self.single_icon] if self.single_icon is not None else list(self.provider_icons.values())
        if tk is not None:
            # Tcl/Tk must be created and destroyed on the main thread. pystray's
            # detached mode leaves that thread available for Tk's event loop.
            _enable_dpi_awareness()
            self._ui_root = tk.Tk()
            self._ui_root.withdraw()
            for icon in icons:
                icon.run_detached()
            self._ui_root.after(50, self._pump_ui_commands)
            try:
                self._ui_root.mainloop()
            finally:
                self._ui_root = None
                for icon in icons:
                    icon.stop()
        elif self.single_icon is not None:
            self.single_icon.run()
        else:
            threads = [threading.Thread(target=icon.run) for icon in icons]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()


def export_preview_strip(out_path: Path) -> None:
    """Render a light-taskbar preview of the updated high-contrast dual rings."""
    samples = [
        ProviderQuota("chatgpt", "ChatGPT", "Plus", 76, 94),
        ProviderQuota("claude", "Claude", "Pro", 78, 30),
        ProviderQuota("gemini", "Gemini", "Free", 92, 55),
    ]
    strip = Image.new("RGBA", (260, 64), (243, 243, 243, 255))
    x = 20
    for q in samples:
        strip.alpha_composite(render_drawing_icon(q, size=40), (x, 12))
        x += 76
    strip.save(out_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TrayGauge Windows system tray monitor.")
    parser.add_argument("--all", action="store_true", help="Pin one stable icon per provider.")
    parser.add_argument("--preview", type=Path, help="Export a light-taskbar PNG preview and exit.")
    parser.add_argument("--auth-helper", choices=("chatgpt", "claude", "gemini"), help=argparse.SUPPRESS)
    parser.add_argument("--watch-gemini", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.auth_helper:
        import ai_usage
        if args.auth_helper == "chatgpt":
            cfg = ai_usage.login_chatgpt_ephemeral()
        elif args.auth_helper == "claude":
            cfg = ai_usage.login_claude_ephemeral()
        elif args.watch_gemini:
            stopped = threading.Event()
            refresh_requested = threading.Event()

            def listen_to_parent() -> None:
                for command in sys.stdin:
                    if command.strip().lower() == "refresh":
                        refresh_requested.set()
                stopped.set()

            threading.Thread(target=listen_to_parent, daemon=True).start()
            ai_usage.login_gemini_ephemeral(
                emit=lambda update: print(json.dumps(update), flush=True),
                stopped=stopped,
                refresh_requested=refresh_requested,
                interval=TrayGaugeTrayApp.GEMINI_REFRESH_SECONDS,
            )
            return 0
        else:
            cfg = ai_usage.login_gemini_ephemeral()
        print(json.dumps(cfg))
        return 0

    if args.preview:
        export_preview_strip(args.preview)
        print(f"Saved preview to {args.preview}")
        return 0

    app = TrayGaugeTrayApp(show_all=args.all)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
