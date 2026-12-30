"""OpenMic-inspired native Win32 Desktop Studio Window & System Tray app for Deadlock Coach.

- Double-click standalone Windows desktop experience (`DeadlockCoach.exe`) — zero terminal required.
- Single-instance Mutex + IPC events (`Local\\DeadlockCoach_Instance_Mutex`, `Show`, `Quit`) so
  second launches bring up the existing window and MSI upgrades/uninstalls exit cleanly.
- Native Win32 Dark-Mode window (`DwmSetWindowAttribute`) + `Shell_NotifyIconW` system tray icon
  that idles at 0.00% CPU when minimized to the tray.
- Zero-config persistence in `%LOCALAPPDATA%\\DeadlockCoach\\settings.json` and optional
  self-healing Windows Startup (`HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`).
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from deadlock.api_client import DeadlockAPIClient, default_app_data_dir
from deadlock.contact_sheets import draw_centered_text, load_font, measure_text, truncate_text
from deadlock.item_recommender import (
    LiveHudState,
    LiveRecommendation,
    RecommendedItem,
    build_shop_catalog,
    recommend_items,
)
from deadlock.live_overlay import (
    CARD_SIZE,
    MINI_PILL_SIZE,
    LiveHudController,
    _draw_optically_centered_pill,
    _draw_vertically_centered_left_text,
    _rounded_mask,
    enable_per_monitor_dpi_awareness,
    render_combat_mini_pill,
    render_live_hud_card,
    run_live_hud,
)
from deadlock.tab_vision import LocalOcrReader

APP_NAME = "Deadlock Coach"
APP_VERSION = "1.0.1"
STUDIO_SIZE: tuple[int, int] = (488, 434)

_MUTEX_NAME = "Local\\DeadlockCoach_Instance_Mutex"
_SHOW_EVENT_NAME = "Local\\DeadlockCoach_Show_Event"
_QUIT_EVENT_NAME = "Local\\DeadlockCoach_Quit_Event"
_STARTUP_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_VALUE_NAME = "DeadlockCoach"

_RESAMPLE_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS

# Warm-obsidian Anime.js / OpenMic Studio palette
_STUDIO_BG = (20, 20, 19, 255)
_STUDIO_PANEL = (28, 28, 26, 255)
_STUDIO_PANEL_HOVER = (35, 37, 36, 255)
_STUDIO_BORDER = (52, 52, 49, 255)
_STUDIO_BORDER_HOVER = (86, 152, 136, 255)
_STUDIO_INK_WHITE = (248, 248, 245, 255)
_STUDIO_INK_PRIMARY = (232, 232, 228, 255)
_STUDIO_INK_MUTED = (146, 146, 140, 255)
_STUDIO_TEAL = (76, 204, 174, 255)
_STUDIO_TEAL_BG = (22, 54, 47, 255)
_STUDIO_TEAL_BORDER = (72, 176, 150, 255)
_STUDIO_AMBER = (242, 166, 90, 255)
_STUDIO_AMBER_BG = (45, 33, 20, 255)
_STUDIO_AMBER_BORDER = (156, 102, 48, 255)


@dataclass
class DesktopSettings:
    """User-configurable Deadlock Coach desktop preferences."""

    paused: bool = False
    shop_guide: bool = True
    combat_pill: bool = True
    close_to_tray: bool = True
    start_with_windows: bool = False


def settings_file_path(app_data_dir: Path | None = None) -> Path:
    root = app_data_dir if app_data_dir is not None else default_app_data_dir()
    return root / "settings.json"


def load_settings(path: Path | None = None) -> DesktopSettings:
    p = path if path is not None else settings_file_path()
    if not p.is_file():
        return DesktopSettings()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return DesktopSettings()
        return DesktopSettings(
            paused=bool(raw.get("paused", False)),
            shop_guide=bool(raw.get("shop_guide", True)),
            combat_pill=bool(raw.get("combat_pill", True)),
            close_to_tray=bool(raw.get("close_to_tray", True)),
            start_with_windows=bool(raw.get("start_with_windows", False)),
        )
    except (OSError, ValueError):
        return DesktopSettings()


def save_settings(settings: DesktopSettings, path: Path | None = None) -> Path:
    p = path if path is not None else settings_file_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(settings), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)
    return p


def build_startup_command() -> str:
    """Build the self-healing Windows Run command pointing at the current executable or module."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --minimized'
    py_exe = Path(sys.executable).resolve()
    pyw = py_exe.with_name("pythonw.exe")
    launcher = pyw if pyw.is_file() else py_exe
    return f'"{launcher}" -m deadlock app --minimized'


def sync_windows_startup_registry(enabled: bool, command_str: str | None = None) -> bool:
    """Enable/self-heal or remove the per-user Windows Startup (`HKCU\\...\\Run`) entry."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            _STARTUP_RUN_KEY,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
        ) as key:
            if enabled:
                cmd = command_str if command_str is not None else build_startup_command()
                winreg.SetValueEx(key, _STARTUP_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, _STARTUP_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def build_app_icon_image(size: int = 256, *, state: str = "armed") -> Image.Image:
    """Render the crisp warm-obsidian Deadlock Coach squircle app/tray icon at any size."""
    sz = max(16, int(size))
    ss = 4 if sz <= 64 else 2
    s = sz * ss
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img, "RGBA")

    if state == "paused":
        bg_c = (38, 28, 18, 255)
        ring_c = (242, 166, 90, 255)
        core_c = (242, 166, 90, 255)
        accent_c = (210, 148, 86, 255)
    else:
        bg_c = (22, 24, 23, 255)
        ring_c = (64, 214, 180, 255)
        core_c = (245, 246, 244, 255)
        accent_c = (244, 194, 88, 255)

    pad = max(1, int(round(s * 0.045)))
    rad = max(3, int(round(s * 0.24)))
    rim_w = max(2, int(round(s * 0.068)))
    d.rounded_rectangle((pad, pad, s - 1 - pad, s - 1 - pad), radius=rad, fill=bg_c, outline=ring_c, width=rim_w)

    cx = (s - 1) * 0.5
    cy = (s - 1) * 0.5
    # Stylized geometric tactical diamond + 4 reticle ticks + inner gold keystone
    r_outer = s * 0.285
    diamond = [
        (cx, cy - r_outer),
        (cx + r_outer, cy),
        (cx, cy + r_outer),
        (cx - r_outer, cy),
    ]
    d.polygon(diamond, fill=(32, 54, 49, 255) if state != "paused" else (58, 42, 24, 255))
    d.line(diamond + [diamond[0]], fill=core_c, width=max(2, int(round(s * 0.055))), joint="curve")

    r_dot = s * 0.095
    d.ellipse((cx - r_dot, cy - r_dot, cx + r_dot, cy + r_dot), fill=accent_c)

    # Four subtle tactical cardinal ticks extending outward from the diamond vertices
    t0 = r_outer + s * 0.04
    t1 = r_outer + s * 0.115
    tw = max(2, int(round(s * 0.045)))
    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
        d.line((cx + dx * t0, cy + dy * t0, cx + dx * t1, cy + dy * t1), fill=ring_c, width=tw)

    return img.resize((sz, sz), _RESAMPLE_LANCZOS)


def write_app_ico(dest_path: Path) -> Path:
    """Generate a multi-size Windows `.ico` (`16..256 px`) for `DeadlockCoach.exe` and the `.msi`."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    base = build_app_icon_image(256, state="armed")
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    base.save(dest_path, format="ICO", sizes=sizes)
    return dest_path


def _draw_toggle_switch(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    is_on: bool,
    *,
    width: int = 38,
    height: int = 20,
) -> tuple[float, float, float, float]:
    box = (float(x0), float(y0), float(x0 + width), float(y0 + height))
    if is_on:
        track_bg = (31, 157, 133, 255)
        track_bd = (86, 214, 184, 255)
        knob_c = (248, 252, 250, 255)
        kx = x0 + width - height + 3
    else:
        track_bg = (46, 46, 44, 255)
        track_bd = (74, 74, 70, 255)
        knob_c = (158, 158, 152, 255)
        kx = x0 + 3
    draw.rounded_rectangle(box, radius=height // 2, fill=track_bg, outline=track_bd, width=1)
    knob_d = height - 6
    draw.ellipse((kx, y0 + 3, kx + knob_d, y0 + 3 + knob_d), fill=knob_c)
    return box


def render_studio_window_image(
    settings: DesktopSettings,
    status: dict[str, Any] | None = None,
    *,
    hovered_control: str | None = None,
    out_layout: dict[str, Any] | None = None,
) -> Image.Image:
    """Render the warm-obsidian `488x434` Deadlock Coach Desktop Studio UI at 1:1 physical pixels."""
    st = status or {}
    w, h = STUDIO_SIZE
    img = Image.new("RGBA", (w, h), _STUDIO_BG)
    draw = ImageDraw.Draw(img, "RGBA")

    controls: list[dict[str, Any]] = []
    pills: list[dict[str, Any]] = []

    f_title = load_font("bold", 17)
    f_sub = load_font("mono", 10)
    f_badge = load_font("mono_bold", 10)
    f_row_title = load_font("bold", 12)
    f_row_sub = load_font("regular", 11)
    f_btn = load_font("mono_bold", 11)

    pad = 18
    inner_w = w - pad * 2

    # --- 1. Header ---
    paused = bool(settings.paused)
    in_fg = bool(st.get("in_deadlock_fg", False))
    hero_name = str(st.get("active_hero_name") or "").strip()

    app_ic = build_app_icon_image(30, state=("paused" if paused else "armed"))
    img.alpha_composite(app_ic, (pad, 14))
    _draw_vertically_centered_left_text(draw, pad + 39, 12, 33, APP_NAME, f_title, _STUDIO_INK_WHITE)
    _draw_vertically_centered_left_text(
        draw,
        pad + 39,
        32,
        46,
        f"v{APP_VERSION} · 100% Local · VAC-Safe",
        f_sub,
        _STUDIO_INK_MUTED,
    )

    if paused:
        st_lbl = "PAUSED"
        st_bg, st_bd, st_fg = _STUDIO_AMBER_BG, _STUDIO_AMBER_BORDER, _STUDIO_AMBER
    elif in_fg and hero_name:
        st_lbl = f"ACTIVE · {hero_name.upper()}"
        st_bg, st_bd, st_fg = _STUDIO_TEAL_BG, _STUDIO_TEAL_BORDER, _STUDIO_TEAL
    else:
        st_lbl = "ARMED"
        st_bg, st_bd, st_fg = _STUDIO_TEAL_BG, _STUDIO_TEAL_BORDER, _STUDIO_TEAL

    st_w = int(math.ceil(measure_text(draw, st_lbl, f_badge)[0])) + 18
    _draw_optically_centered_pill(
        draw,
        w - pad - st_w,
        18,
        st_lbl,
        font=f_badge,
        bg=st_bg,
        border=st_bd,
        fg=st_fg,
        pad_x=9,
        height=22,
        radius=6,
        layout_records=pills,
        pill_id="studio_status",
    )

    draw.line((pad, 54, w - pad, 54), fill=_STUDIO_BORDER, width=1)

    # --- 2. Current-Patch ML Telemetry Card ---
    py0, py1 = 64, 128
    draw.rounded_rectangle((pad, py0, w - pad, py1), radius=8, fill=_STUDIO_PANEL, outline=_STUDIO_BORDER, width=1)

    sync_busy = bool(st.get("sync_in_progress", False))
    ref_txt = "SYNCING..." if sync_busy else "REFRESH PATCH"
    ref_w = int(math.ceil(measure_text(draw, ref_txt, f_badge)[0])) + 18
    ref_x0 = w - pad - 12 - ref_w
    ref_y0 = py0 + (py1 - py0 - 26) // 2
    ref_hov = hovered_control == "refresh_patch"
    _draw_optically_centered_pill(
        draw,
        ref_x0,
        ref_y0,
        ref_txt,
        font=f_badge,
        bg=((36, 56, 52, 255) if ref_hov else (34, 36, 35, 255)),
        border=(_STUDIO_TEAL_BORDER if ref_hov else (74, 78, 76, 255)),
        fg=(_STUDIO_TEAL if ref_hov else _STUDIO_INK_PRIMARY),
        pad_x=9,
        height=26,
        radius=6,
        layout_records=pills,
        pill_id="refresh_patch",
    )
    controls.append({"id": "refresh_patch", "box": (ref_x0, ref_y0, ref_x0 + ref_w, ref_y0 + 26)})

    patch_lbl = str(st.get("patch_label") or "Current Patch")
    item_cnt = int(st.get("shop_item_count") or st.get("cached_item_icons") or 0)
    hero_cnt = int(st.get("playable_hero_count") or st.get("cached_hero_icons") or 0)
    ocr_tag = "WinRT OCR ON" if st.get("ocr_available", True) else "Icon CV"
    max_info_w = max(120.0, float(ref_x0 - (pad + 12) - 10))

    _draw_vertically_centered_left_text(
        draw,
        pad + 12,
        py0 + 7,
        py0 + 22,
        "CURRENT-PATCH ML ENGINE",
        f_badge,
        _STUDIO_TEAL,
    )
    line1 = truncate_text(
        draw,
        f"{patch_lbl} · {item_cnt} items · {hero_cnt} heroes",
        f_row_title,
        max_info_w,
    )
    _draw_vertically_centered_left_text(draw, pad + 12, py0 + 22, py0 + 42, line1, f_row_title, _STUDIO_INK_WHITE)
    sub_msg = str(st.get("last_status_line") or f"{ocr_tag} · Click any card row to pin")
    line2 = truncate_text(draw, sub_msg, f_row_sub, max_info_w)
    _draw_vertically_centered_left_text(draw, pad + 12, py0 + 42, py0 + 58, line2, f_row_sub, _STUDIO_INK_MUTED)

    # --- 3. Five Tactile Toggle Rows ---
    rows = (
        (
            "toggle_armed",
            "Live Tactical Overlay",
            "3-pick Unified-Left card on TAB & Shop (click row to pin)",
            not settings.paused,
        ),
        (
            "toggle_shop_guide",
            "In-Shop Visual Highlighter",
            "Glowing item card reticles & color-tab arrows while shopping",
            settings.shop_guide,
        ),
        (
            "toggle_combat_pill",
            "Top-Left Combat Mini-Pill",
            "Compact SAVE / BUY NOW farm tracker (~0.02% CPU)",
            settings.combat_pill,
        ),
        (
            "toggle_startup",
            "Start Minimized with Windows",
            "Launch quietly in the system tray at Windows sign-in",
            settings.start_with_windows,
        ),
        (
            "toggle_close_to_tray",
            "Close (X) Minimizes to Tray",
            "Keep running silently in tray when this window closes",
            settings.close_to_tray,
        ),
    )

    ry = 138
    row_h = 42
    row_gap = 6
    for cid, title, desc, is_on in rows:
        is_hov = hovered_control == cid
        r_bg = _STUDIO_PANEL_HOVER if is_hov else _STUDIO_PANEL
        r_bd = _STUDIO_BORDER_HOVER if is_hov else _STUDIO_BORDER
        draw.rounded_rectangle((pad, ry, w - pad, ry + row_h), radius=7, fill=r_bg, outline=r_bd, width=1)
        _draw_toggle_switch(draw, w - pad - 12 - 38, ry + (row_h - 20) // 2, bool(is_on))
        avail_w = float(inner_w - 72)
        _draw_vertically_centered_left_text(
            draw, pad + 12, ry + 5, ry + 22, truncate_text(draw, title, f_row_title, avail_w), f_row_title, _STUDIO_INK_PRIMARY
        )
        _draw_vertically_centered_left_text(
            draw, pad + 12, ry + 22, ry + 38, truncate_text(draw, desc, f_row_sub, avail_w), f_row_sub, _STUDIO_INK_MUTED
        )
        controls.append({"id": cid, "box": (pad, ry, w - pad, ry + row_h)})
        ry += row_h + row_gap

    # --- 4. Footer Action Buttons ---
    by0 = 386
    btn_h = 32
    btn_gap = 8
    btn_w = (inner_w - btn_gap * 2) // 3
    footer_specs = (
        ("switch_hero", "Switch Hero", (32, 34, 33, 255), (68, 72, 70, 255), _STUDIO_INK_PRIMARY),
        ("hide_tray", "Hide to Tray", _STUDIO_TEAL_BG, _STUDIO_TEAL_BORDER, _STUDIO_TEAL),
        ("quit_app", "Quit", (44, 26, 28, 255), (124, 62, 66, 255), (242, 134, 138, 255)),
    )
    for idx, (cid, label, bg, bd, fg) in enumerate(footer_specs):
        bx0 = pad + idx * (btn_w + btn_gap)
        bx1 = (w - pad) if idx == 2 else (bx0 + btn_w)
        is_hov = hovered_control == cid
        if is_hov:
            bg = (min(255, bg[0] + 14), min(255, bg[1] + 14), min(255, bg[2] + 14), 255)
            bd = fg
        box = (float(bx0), float(by0), float(bx1), float(by0 + btn_h))
        draw.rounded_rectangle(box, radius=7, fill=bg, outline=bd, width=1)
        ink_box = draw_centered_text(draw, box, label, f_btn, fg)
        pills.append({"id": cid, "text": label, "box": box, "ink_box": ink_box})
        controls.append({"id": cid, "box": (bx0, by0, bx1, by0 + btn_h)})

    if out_layout is not None:
        out_layout["size"] = STUDIO_SIZE
        out_layout["controls"] = controls
        out_layout["pills"] = pills
    return img


def hit_test_studio_control(layout: dict[str, Any], lx: float, ly: float) -> str | None:
    for ctrl in layout.get("controls") or []:
        x0, y0, x1, y1 = ctrl["box"]
        if float(x0) <= float(lx) <= float(x1) and float(y0) <= float(ly) <= float(y1):
            return str(ctrl["id"])
    return None


def _signal_named_event(event_name: str) -> bool:
    if sys.platform != "win32":
        return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenEventW.restype = wintypes.HANDLE
    k32.SetEvent.argtypes = [wintypes.HANDLE]
    k32.SetEvent.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    ev = k32.OpenEventW(0x0002, False, event_name)  # EVENT_MODIFY_STATE
    if not ev:
        return False
    try:
        return bool(k32.SetEvent(ev))
    finally:
        k32.CloseHandle(ev)


def _create_hicon_from_pil(img: Image.Image) -> int:
    """Convert a 32x32 RGBA PIL image into a native Win32 HICON via CreateIconIndirect."""
    import win32gui  # type: ignore[import-untyped]

    icon_im = img.convert("RGBA").resize((32, 32), _RESAMPLE_LANCZOS)
    w, h = icon_im.size
    arr = np.asarray(icon_im, dtype=np.uint8)
    bgra = np.empty((h, w, 4), dtype=np.uint8)
    bgra[:, :, 0] = arr[:, :, 2]
    bgra[:, :, 1] = arr[:, :, 1]
    bgra[:, :, 2] = arr[:, :, 0]
    bgra[:, :, 3] = arr[:, :, 3]

    class _BITMAPV5HEADER(ctypes.Structure):
        _fields_ = [
            ("bV5Size", wintypes.DWORD),
            ("bV5Width", wintypes.LONG),
            ("bV5Height", wintypes.LONG),
            ("bV5Planes", wintypes.WORD),
            ("bV5BitCount", wintypes.WORD),
            ("bV5Compression", wintypes.DWORD),
            ("bV5SizeImage", wintypes.DWORD),
            ("bV5XPelsPerMeter", wintypes.LONG),
            ("bV5YPelsPerMeter", wintypes.LONG),
            ("bV5ClrUsed", wintypes.DWORD),
            ("bV5ClrImportant", wintypes.DWORD),
            ("bV5RedMask", wintypes.DWORD),
            ("bV5GreenMask", wintypes.DWORD),
            ("bV5BlueMask", wintypes.DWORD),
            ("bV5AlphaMask", wintypes.DWORD),
            ("bV5CSType", wintypes.DWORD),
            ("bV5Endpoints", ctypes.c_byte * 36),
            ("bV5GammaRed", wintypes.DWORD),
            ("bV5GammaGreen", wintypes.DWORD),
            ("bV5GammaBlue", wintypes.DWORD),
            ("bV5Intent", wintypes.DWORD),
            ("bV5ProfileData", wintypes.DWORD),
            ("bV5ProfileSize", wintypes.DWORD),
            ("bV5Reserved", wintypes.DWORD),
        ]

    class _ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wintypes.BOOL),
            ("xHotspot", wintypes.DWORD),
            ("yHotspot", wintypes.DWORD),
            ("hbmMask", wintypes.HBITMAP),
            ("hbmColor", wintypes.HBITMAP),
        ]

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
    gdi32.CreateBitmap.restype = wintypes.HBITMAP
    user32.CreateIconIndirect.argtypes = [ctypes.POINTER(_ICONINFO)]
    user32.CreateIconIndirect.restype = wintypes.HICON

    hdr = _BITMAPV5HEADER()
    hdr.bV5Size = ctypes.sizeof(_BITMAPV5HEADER)
    hdr.bV5Width = w
    hdr.bV5Height = -h
    hdr.bV5Planes = 1
    hdr.bV5BitCount = 32
    hdr.bV5Compression = 3  # BI_BITFIELDS
    hdr.bV5RedMask = 0x00FF0000
    hdr.bV5GreenMask = 0x0000FF00
    hdr.bV5BlueMask = 0x000000FF
    hdr.bV5AlphaMask = 0xFF000000

    bits = ctypes.c_void_p()
    hdc = user32.GetDC(0)
    try:
        hbmp_color = gdi32.CreateDIBSection(hdc, ctypes.byref(hdr), 0, ctypes.byref(bits), None, 0)
    finally:
        user32.ReleaseDC(0, hdc)
    if not hbmp_color or not bits.value:
        return int(win32gui.LoadIcon(0, 32512))

    raw = bgra.tobytes()
    ctypes.memmove(bits.value, raw, len(raw))
    hbmp_mask = gdi32.CreateBitmap(w, h, 1, 1, None)
    try:
        ii = _ICONINFO(True, 0, 0, hbmp_mask, hbmp_color)
        hicon = user32.CreateIconIndirect(ctypes.byref(ii))
        return int(hicon) if hicon else int(win32gui.LoadIcon(0, 32512))
    finally:
        if hbmp_color:
            gdi32.DeleteObject(hbmp_color)
        if hbmp_mask:
            gdi32.DeleteObject(hbmp_mask)


def run_self_test(*, out_path: Path | None = None) -> dict[str, Any]:
    """Run a fast headless verification of Studio rendering, HUD card/pill rendering, settings, and WinRT OCR."""
    t0 = time.perf_counter()
    ocr = LocalOcrReader()
    ocr_ok = bool(ocr.available)
    ocr.close()

    # Render Studio UI headlessly & verify optical centering
    studio_lay: dict[str, Any] = {}
    studio_img = render_studio_window_image(
        DesktopSettings(),
        {
            "patch_label": "Patch 2026-09-29",
            "shop_item_count": 225,
            "playable_hero_count": 44,
            "ocr_available": ocr_ok,
        },
        out_layout=studio_lay,
    )
    max_studio_drift = 0.0
    for p in studio_lay.get("pills") or []:
        bx0, by0, bx1, by1 = p["box"]
        ix0, iy0, ix1, iy1 = p["ink_box"]
        max_studio_drift = max(
            max_studio_drift,
            abs(0.5 * (ix0 + ix1) - 0.5 * (bx0 + bx1)),
            abs(0.5 * (iy0 + iy1) - 0.5 * (by0 + by1)),
        )

    # Render Compact 3-Pick Tactical Card & Combat Mini-Pill offline
    dummy_assets: dict[str, Any] = {
        "items_by_id": {},
        "heroes_by_id": {7: {"id": 7, "name": "Wraith"}},
        "item_icon_paths": {},
        "hero_icon_paths": {},
    }
    opts = [
        RecommendedItem(1, "Juggernaut", "vitality", 4, 4800, 4800, False, None, "T4", 90.0, False, buy_prob_pct=49.0),
        RecommendedItem(2, "Bullet Resilience", "vitality", 3, 3200, 3200, False, None, "T3", 84.0, True, buy_prob_pct=27.0),
        RecommendedItem(3, "Battle Vest", "vitality", 2, 1600, 1600, False, None, "T2", 78.0, True, buy_prob_pct=24.0),
    ]
    st = LiveHudState(hero_id=7, hero_name="Wraith", unspent_souls=4470, match_time_s=1500.0, incoming_weapon_pct=88.0, incoming_spirit_pct=12.0)
    rec = LiveRecommendation(state=st, buy_now=opts[0], next_up=opts[1], options=opts, pulse="Heavy gun", latency_ms=1.2)
    card_lay: dict[str, Any] = {}
    card_img = render_live_hud_card(rec, dummy_assets, out_layout=card_lay)
    pill_img = render_combat_mini_pill(rec, dummy_assets)

    result = {
        "ok": bool(
            studio_img.size == STUDIO_SIZE
            and card_img.size == CARD_SIZE
            and pill_img.size == MINI_PILL_SIZE
            and max_studio_drift <= 2.0
        ),
        "version": APP_VERSION,
        "frozen": bool(getattr(sys, "frozen", False)),
        "ocr_available": ocr_ok,
        "studio_size": list(studio_img.size),
        "card_size": list(card_img.size),
        "pill_size": list(pill_img.size),
        "max_studio_optical_drift_px": round(max_studio_drift, 3),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def render_preview_pack(out_dir: Path) -> list[Path]:
    """Export deterministic 1:1 Studio & icon preview PNGs into `out_dir`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    studio_armed = render_studio_window_image(
        DesktopSettings(paused=False, shop_guide=True, combat_pill=True, close_to_tray=True, start_with_windows=True),
        {
            "active_hero_name": "Wraith",
            "in_deadlock_fg": True,
            "patch_label": "Patch 2026-09-29",
            "shop_item_count": 225,
            "playable_hero_count": 44,
            "ocr_available": True,
            "last_status_line": "WinRT OCR ON · Click any card row to pin target",
        },
        hovered_control="toggle_armed",
    )
    p1 = out_dir / "studio-armed.png"
    studio_armed.save(p1, format="PNG")
    saved.append(p1)

    p2 = out_dir / "icon-armed.png"
    build_app_icon_image(128, state="armed").save(p2, format="PNG")
    saved.append(p2)

    p3 = out_dir / "icon-paused.png"
    build_app_icon_image(128, state="paused").save(p3, format="PNG")
    saved.append(p3)
    return saved


def _run_desktop_gui(
    *,
    start_minimized: bool = False,
    smoke_test_ms: int | None = None,
    skip_hud_thread: bool = False,
) -> int:
    if sys.platform != "win32":
        print("Deadlock Coach desktop tray app is supported on Windows 10/11 only.")
        return 1

    import win32api  # type: ignore[import-untyped]
    import win32con  # type: ignore[import-untyped]
    import win32gui  # type: ignore[import-untyped]

    enable_per_monitor_dpi_awareness()

    is_smoke = smoke_test_ms is not None
    ipc_suffix = f"_Smoke_{os.getpid()}" if is_smoke else ""
    mutex_name = f"{_MUTEX_NAME}{ipc_suffix}"
    show_event_name = f"{_SHOW_EVENT_NAME}{ipc_suffix}"
    quit_event_name = f"{_QUIT_EVENT_NAME}{ipc_suffix}"

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    k32.WaitForMultipleObjects.restype = wintypes.DWORD
    k32.SetEvent.argtypes = [wintypes.HANDLE]
    k32.SetEvent.restype = wintypes.BOOL
    k32.ResetEvent.argtypes = [wintypes.HANDLE]
    k32.ResetEvent.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    mutex = k32.CreateMutexW(None, False, mutex_name)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        _signal_named_event(show_event_name)
        if mutex:
            k32.CloseHandle(mutex)
        return 0

    show_ev = k32.CreateEventW(None, True, False, show_event_name)
    quit_ev = k32.CreateEventW(None, True, False, quit_event_name)
    local_stop_ev = k32.CreateEventW(None, True, False, None)

    settings = load_settings()
    if not is_smoke and settings.start_with_windows:
        # Self-heal startup path across upgrades/moves (OpenMic pattern)
        sync_windows_startup_registry(True)

    controller = LiveHudController(
        paused=settings.paused,
        shop_guide_enabled=settings.shop_guide,
        combat_pill_enabled=settings.combat_pill,
    )

    hud_thread: threading.Thread | None = None
    if not skip_hud_thread:
        hud_thread = threading.Thread(
            target=run_live_hud,
            kwargs={
                "shop_guide": settings.shop_guide,
                "combat_pill": settings.combat_pill,
                "controller": controller,
            },
            name="deadlock-hud-engine",
            daemon=True,
        )
        hud_thread.start()

    WM_TRAY = win32con.WM_APP + 100
    WM_IPC_WAKE = win32con.WM_APP + 101
    TIMER_POLL = 1
    TIMER_SMOKE = 2
    TRAY_UID = 1
    CMD_OPEN = 1001
    CMD_TOGGLE_ARMED = 1002
    CMD_TOGGLE_SHOP = 1003
    CMD_TOGGLE_PILL = 1004
    CMD_REFRESH_PATCH = 1005
    CMD_SWITCH_HERO = 1006
    CMD_TOGGLE_STARTUP = 1007
    CMD_QUIT = 1008

    hicon_armed = _create_hicon_from_pil(build_app_icon_image(32, state="armed"))
    hicon_paused = _create_hicon_from_pil(build_app_icon_image(32, state="paused"))
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    dwmapi = ctypes.windll.dwmapi

    user32.AdjustWindowRectEx.argtypes = [
        ctypes.POINTER(wintypes.RECT),
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    user32.AdjustWindowRectEx.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    dwmapi.DwmSetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

    state_ui: dict[str, Any] = {
        "layout": {},
        "hovered": None,
        "dib_bytes": b"",
        "dib_size": STUDIO_SIZE,
        "last_sig": None,
        "tray_added": False,
        "tray_paused": settings.paused,
        "quitting": False,
        "paint_count": 0,
    }

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    gdi32.SetDIBitsToDevice.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
    ]
    gdi32.SetDIBitsToDevice.restype = ctypes.c_int

    hwnd_box: list[int] = [0]
    timer_active: list[bool] = [False]

    def _set_ui_timer(active: bool) -> None:
        hwnd = hwnd_box[0]
        if not hwnd:
            return
        want = bool(active)
        if want == timer_active[0]:
            return
        if want:
            user32.SetTimer(hwnd, TIMER_POLL, 250, None)
            timer_active[0] = True
        else:
            user32.KillTimer(hwnd, TIMER_POLL)
            timer_active[0] = False

    def _update_tray(force: bool = False) -> None:
        hwnd = hwnd_box[0]
        if not hwnd:
            return
        want_paused = bool(settings.paused)
        if state_ui["tray_added"] and not force and state_ui["tray_paused"] == want_paused:
            return
        icon_h = hicon_paused if want_paused else hicon_armed
        tip = "Deadlock Coach — Paused" if want_paused else "Deadlock Coach — Armed (Hold TAB or open Shop)"
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        nid = (hwnd, TRAY_UID, flags, WM_TRAY, icon_h, tip)
        try:
            if not state_ui["tray_added"]:
                win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
                state_ui["tray_added"] = True
            else:
                win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, nid)
            state_ui["tray_paused"] = want_paused
        except Exception:
            pass

    def _remove_tray() -> None:
        hwnd = hwnd_box[0]
        if hwnd and state_ui["tray_added"]:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, TRAY_UID))
            except Exception:
                pass
            state_ui["tray_added"] = False

    def _render_ui(force: bool = False) -> None:
        snap = controller.snapshot()
        sig = (
            asdict(settings),
            snap["active_hero_name"],
            snap["in_deadlock_fg"],
            snap["patch_label"],
            snap["shop_item_count"],
            snap["playable_hero_count"],
            snap["last_status_line"],
            snap["sync_in_progress"],
            state_ui["hovered"],
        )
        if not force and sig == state_ui["last_sig"]:
            return
        state_ui["last_sig"] = sig
        lay: dict[str, Any] = {}
        im = render_studio_window_image(settings, snap, hovered_control=state_ui["hovered"], out_layout=lay)
        arr = np.asarray(im.convert("RGBA"), dtype=np.uint8)
        bgra = np.empty_like(arr)
        bgra[:, :, 0] = arr[:, :, 2]
        bgra[:, :, 1] = arr[:, :, 1]
        bgra[:, :, 2] = arr[:, :, 0]
        bgra[:, :, 3] = 255
        state_ui["dib_bytes"] = bgra.tobytes()
        state_ui["dib_size"] = im.size
        state_ui["layout"] = lay
        hwnd = hwnd_box[0]
        if hwnd and win32gui.IsWindowVisible(hwnd):
            win32gui.InvalidateRect(hwnd, None, False)

    def _apply_settings() -> None:
        controller.paused = bool(settings.paused)
        controller.shop_guide_enabled = bool(settings.shop_guide)
        controller.combat_pill_enabled = bool(settings.combat_pill)
        controller.wake()
        save_settings(settings)
        _update_tray(force=True)
        _render_ui(force=True)

    def _show_window() -> None:
        hwnd = hwnd_box[0]
        if not hwnd:
            return
        _render_ui(force=True)
        _set_ui_timer(True)
        if is_smoke:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
            return
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def _hide_window() -> None:
        hwnd = hwnd_box[0]
        if not hwnd:
            return
        _set_ui_timer(False)
        win32gui.ShowWindow(hwnd, win32con.SW_HIDE)

    def _quit_app() -> None:
        if state_ui["quitting"]:
            return
        state_ui["quitting"] = True
        _set_ui_timer(False)
        controller.stop_event.set()
        controller.wake()
        if local_stop_ev:
            k32.SetEvent(local_stop_ev)
        _remove_tray()
        hwnd = hwnd_box[0]
        if hwnd:
            try:
                win32gui.DestroyWindow(hwnd)
            except Exception:
                pass

    def _handle_action(cid: str) -> None:
        if cid == "toggle_armed":
            settings.paused = not settings.paused
            _apply_settings()
        elif cid == "toggle_shop_guide":
            settings.shop_guide = not settings.shop_guide
            _apply_settings()
        elif cid == "toggle_combat_pill":
            settings.combat_pill = not settings.combat_pill
            _apply_settings()
        elif cid == "toggle_startup":
            settings.start_with_windows = not settings.start_with_windows
            sync_windows_startup_registry(settings.start_with_windows)
            _apply_settings()
        elif cid == "toggle_close_to_tray":
            settings.close_to_tray = not settings.close_to_tray
            _apply_settings()
        elif cid == "refresh_patch":
            controller.request_patch_sync_event.set()
            controller.wake()
            _render_ui(force=True)
        elif cid == "switch_hero":
            controller.request_picker_event.set()
            controller.wake()
        elif cid == "hide_tray":
            _hide_window()
        elif cid == "quit_app":
            _quit_app()

    def _show_tray_menu(hwnd: int) -> None:
        menu = win32gui.CreatePopupMenu()
        try:
            win32gui.AppendMenu(menu, win32con.MF_STRING, CMD_OPEN, "Open Deadlock Coach")
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(
                menu,
                win32con.MF_STRING | (win32con.MF_CHECKED if not settings.paused else 0),
                CMD_TOGGLE_ARMED,
                "Live Tactical Overlay (Armed)",
            )
            win32gui.AppendMenu(
                menu,
                win32con.MF_STRING | (win32con.MF_CHECKED if settings.shop_guide else 0),
                CMD_TOGGLE_SHOP,
                "In-Shop Visual Highlighter",
            )
            win32gui.AppendMenu(
                menu,
                win32con.MF_STRING | (win32con.MF_CHECKED if settings.combat_pill else 0),
                CMD_TOGGLE_PILL,
                "Top-Left Combat Mini-Pill",
            )
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, CMD_SWITCH_HERO, "Switch Hero Picker")
            win32gui.AppendMenu(menu, win32con.MF_STRING, CMD_REFRESH_PATCH, "Refresh Patch Data Now")
            win32gui.AppendMenu(
                menu,
                win32con.MF_STRING | (win32con.MF_CHECKED if settings.start_with_windows else 0),
                CMD_TOGGLE_STARTUP,
                "Start Minimized with Windows",
            )
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, CMD_QUIT, "Quit Deadlock Coach")

            px, py = win32gui.GetCursorPos()
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
            cmd = win32gui.TrackPopupMenu(
                menu,
                win32con.TPM_RIGHTALIGN | win32con.TPM_BOTTOMALIGN | win32con.TPM_RETURNCMD,
                px,
                py,
                0,
                hwnd,
                None,
            )
            if cmd == CMD_OPEN:
                _show_window()
            elif cmd == CMD_TOGGLE_ARMED:
                _handle_action("toggle_armed")
            elif cmd == CMD_TOGGLE_SHOP:
                _handle_action("toggle_shop_guide")
            elif cmd == CMD_TOGGLE_PILL:
                _handle_action("toggle_combat_pill")
            elif cmd == CMD_SWITCH_HERO:
                _handle_action("switch_hero")
            elif cmd == CMD_REFRESH_PATCH:
                _handle_action("refresh_patch")
            elif cmd == CMD_TOGGLE_STARTUP:
                _handle_action("toggle_startup")
            elif cmd == CMD_QUIT:
                _quit_app()
        finally:
            win32gui.DestroyMenu(menu)

    def _on_paint(hwnd: int, _msg: int, _wparam: int, _lparam: int) -> int:
        hdc, ps = win32gui.BeginPaint(hwnd)
        try:
            state_ui["paint_count"] += 1
            buf = state_ui["dib_bytes"]
            w_d, h_d = state_ui["dib_size"]
            if buf:
                bih = _BITMAPINFOHEADER()
                bih.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bih.biWidth = w_d
                bih.biHeight = -h_d
                bih.biPlanes = 1
                bih.biBitCount = 32
                bih.biCompression = 0  # BI_RGB
                gdi32.SetDIBitsToDevice(
                    hdc, 0, 0, w_d, h_d, 0, 0, 0, h_d, buf, ctypes.byref(bih), 0
                )
        finally:
            win32gui.EndPaint(hwnd, ps)
        return 0

    def _on_erasebkgnd(_hwnd: int, _msg: int, _wparam: int, _lparam: int) -> int:
        return 1

    def _on_mousemove(_hwnd: int, _msg: int, _wparam: int, lparam: int) -> int:
        u_lp = int(lparam) & 0xFFFFFFFF
        lx = ctypes.c_short(u_lp & 0xFFFF).value
        ly = ctypes.c_short((u_lp >> 16) & 0xFFFF).value
        hov = hit_test_studio_control(state_ui["layout"], lx, ly)
        if hov != state_ui["hovered"]:
            state_ui["hovered"] = hov
            _render_ui(force=True)
        return 0

    def _on_lbuttonup(_hwnd: int, _msg: int, _wparam: int, lparam: int) -> int:
        u_lp = int(lparam) & 0xFFFFFFFF
        lx = ctypes.c_short(u_lp & 0xFFFF).value
        ly = ctypes.c_short((u_lp >> 16) & 0xFFFF).value
        cid = hit_test_studio_control(state_ui["layout"], lx, ly)
        if cid is not None:
            _handle_action(cid)
        return 0

    def _on_tray(hwnd: int, _msg: int, _wparam: int, lparam: int) -> int:
        if lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
            _show_window()
        elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
            _show_tray_menu(hwnd)
        return 0

    def _on_ipc_wake(_hwnd: int, _msg: int, wparam: int, _lparam: int) -> int:
        if wparam == 1:
            _quit_app()
        elif wparam == 0:
            _show_window()
        return 0

    def _on_timer(hwnd: int, _msg: int, wparam: int, _lparam: int) -> int:
        if wparam == TIMER_POLL:
            if win32gui.IsWindowVisible(hwnd):
                _render_ui(force=False)
            else:
                _set_ui_timer(False)
            return 0
        if wparam == TIMER_SMOKE:
            user32.KillTimer(hwnd, TIMER_SMOKE)
            # Exercise hover hit-test, minimize-to-tray, restore (no-activate), and clean quit
            _on_mousemove(hwnd, win32con.WM_MOUSEMOVE, 0, (180 << 16) | 200)
            _hide_window()
            _show_window()
            _quit_app()
            return 0
        return 0

    def _on_close(_hwnd: int, _msg: int, _wparam: int, _lparam: int) -> int:
        if settings.close_to_tray and not state_ui["quitting"]:
            _hide_window()
            return 0
        _quit_app()
        return 0

    def _on_endsession(_hwnd: int, _msg: int, _wparam: int, _lparam: int) -> int:
        _quit_app()
        return 0

    def _on_destroy(_hwnd: int, _msg: int, _wparam: int, _lparam: int) -> int:
        _remove_tray()
        win32gui.PostQuitMessage(0)
        return 0

    hinst = win32api.GetModuleHandle(None)
    cls_name = f"DeadlockCoachStudioWindow_{os.getpid()}_{id(state_ui)}"
    wc = win32gui.WNDCLASS()
    # Native pywin32 message-map dict lets C DefWindowProcW handle all other messages without 64-bit lparam OverflowError
    wc.lpfnWndProc = {
        win32con.WM_PAINT: _on_paint,
        win32con.WM_ERASEBKGND: _on_erasebkgnd,
        win32con.WM_MOUSEMOVE: _on_mousemove,
        win32con.WM_LBUTTONUP: _on_lbuttonup,
        WM_TRAY: _on_tray,
        WM_IPC_WAKE: _on_ipc_wake,
        win32con.WM_TIMER: _on_timer,
        win32con.WM_CLOSE: _on_close,
        win32con.WM_ENDSESSION: _on_endsession,
        win32con.WM_DESTROY: _on_destroy,
    }
    wc.hInstance = hinst
    wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
    wc.hIcon = hicon_armed
    wc.lpszClassName = cls_name
    cls_atom = win32gui.RegisterClass(wc)

    style = win32con.WS_OVERLAPPED | win32con.WS_CAPTION | win32con.WS_SYSMENU | win32con.WS_MINIMIZEBOX
    rc_win = wintypes.RECT(0, 0, STUDIO_SIZE[0], STUDIO_SIZE[1])
    if user32.AdjustWindowRectEx(ctypes.byref(rc_win), style, False, 0):
        win_w = int(rc_win.right - rc_win.left)
        win_h = int(rc_win.bottom - rc_win.top)
    else:
        win_w = STUDIO_SIZE[0] + 16
        win_h = STUDIO_SIZE[1] + 39
    scr_w = max(win_w, int(user32.GetSystemMetrics(0)))
    scr_h = max(win_h, int(user32.GetSystemMetrics(1)))
    wx = max(0, (scr_w - win_w) // 2)
    wy = max(0, (scr_h - win_h) // 2)

    hwnd = win32gui.CreateWindowEx(
        0,
        cls_atom,
        f"{APP_NAME} {APP_VERSION}",
        style,
        wx,
        wy,
        win_w,
        win_h,
        0,
        0,
        hinst,
        None,
    )
    hwnd_box[0] = hwnd

    # Apply Windows 11 dark titlebar & rounded corners (exact OpenMic polish)
    dark = ctypes.c_int(1)
    if dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark)) != 0:
        dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark), ctypes.sizeof(dark))
    corner_round = ctypes.c_uint(2)
    dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner_round), ctypes.sizeof(corner_round))

    _render_ui(force=True)
    _update_tray(force=True)

    # Zero-CPU kernel waiter for single-instance IPC (--show / --quit) so tray idling uses 0 timers & 0 wakeups/sec
    def _ipc_wait_worker() -> None:
        handles = (wintypes.HANDLE * 3)(show_ev, quit_ev, local_stop_ev)
        INFINITE = 0xFFFFFFFF
        while not state_ui["quitting"]:
            res = int(k32.WaitForMultipleObjects(3, handles, False, INFINITE))
            if res == 0:  # show_ev
                k32.ResetEvent(show_ev)
                if hwnd_box[0]:
                    user32.PostMessageW(hwnd_box[0], WM_IPC_WAKE, 0, 0)
            elif res == 1:  # quit_ev
                k32.ResetEvent(quit_ev)
                if hwnd_box[0]:
                    user32.PostMessageW(hwnd_box[0], WM_IPC_WAKE, 1, 0)
                break
            else:  # local_stop_ev or error
                break

    ipc_thread = threading.Thread(target=_ipc_wait_worker, name="deadlock-ipc-wait", daemon=True)
    ipc_thread.start()

    if not start_minimized:
        _set_ui_timer(True)
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE if is_smoke else win32con.SW_SHOW)
        win32gui.UpdateWindow(hwnd)
    if is_smoke:
        user32.SetTimer(hwnd, TIMER_SMOKE, max(50, int(smoke_test_ms)), None)

    try:
        win32gui.PumpMessages()
    finally:
        controller.stop_event.set()
        controller.wake()
        if local_stop_ev:
            k32.SetEvent(local_stop_ev)
        _remove_tray()
        if hud_thread is not None:
            hud_thread.join(timeout=2.5)
        ipc_thread.join(timeout=1.0)
        try:
            win32gui.UnregisterClass(cls_atom, hinst)
        except Exception:
            pass
        try:
            user32.DestroyIcon(hicon_armed)
            user32.DestroyIcon(hicon_paused)
        except Exception:
            pass
        if show_ev:
            k32.CloseHandle(show_ev)
        if quit_ev:
            k32.CloseHandle(quit_ev)
        if local_stop_ev:
            k32.CloseHandle(local_stop_ev)
        if mutex:
            k32.CloseHandle(mutex)
    if is_smoke and not start_minimized and state_ui["paint_count"] < 1:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    # Guard GUI-subsystem (`--windowed`) PyInstaller launches where sys.stdout/stderr are None!
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    parser = argparse.ArgumentParser(prog="DeadlockCoach", description="Deadlock Coach Desktop Tray App")
    parser.add_argument("--minimized", "--tray", action="store_true", help="Start minimized in the Windows system tray.")
    parser.add_argument("--quit", "--exit", dest="quit_running", action="store_true", help="Gracefully stop a running instance.")
    parser.add_argument("--version", action="store_true", help="Print version and exit.")
    parser.add_argument("--self-test", action="store_true", help="Run headless self-test and exit.")
    parser.add_argument("--self-test-out", type=Path, default=None, help="Write JSON self-test result to this path.")
    parser.add_argument(
        "--gui-smoke-test",
        action="store_true",
        help="Launch real Win32 Studio window + tray icon without stealing focus, paint, hide/show, and quit.",
    )
    parser.add_argument("--render-preview", type=Path, default=None, help="Export headless Studio & icon PNGs and exit.")
    args = parser.parse_args(argv)

    if args.version:
        print(f"{APP_NAME} {APP_VERSION}")
        return 0
    if args.quit_running:
        _signal_named_event(_QUIT_EVENT_NAME)
        return 0
    if args.self_test:
        res = run_self_test(out_path=args.self_test_out)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.gui_smoke_test:
        return _run_desktop_gui(start_minimized=False, smoke_test_ms=220)
    if args.render_preview is not None:
        saved = render_preview_pack(args.render_preview)
        for p in saved:
            print(str(p))
        return 0

    return _run_desktop_gui(start_minimized=bool(args.minimized))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
