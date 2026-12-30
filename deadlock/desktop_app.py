"""OpenMic-inspired ultra-lightweight native Win32 Desktop Studio & System Tray host for Deadlock Coach.

- Strict zero-third-party top-level imports: launching `--minimized` in the Windows system tray
  uses ONLY Python stdlib + pure 64-bit `ctypes` Win32 (zero NumPy, zero Pillow, zero WinRT OCR,
  zero requests, zero ML models loaded in RAM while Deadlock is closed).
- On-demand `--hud-worker` subprocess lifecycle: detects Deadlock via `FindWindowW` (`0.0000%` CPU)
  and spawns the ML/OCR HUD engine ONLY while Deadlock is running, then terminates it cleanly once
  Deadlock closes so the OS reclaims 100% of ML/NumPy/WinRT memory back to the system.
- Lazy Pillow-only Studio renderer (zero NumPy: uses Pillow's C `tobytes("raw", "BGRA")`) plus
  `SetProcessWorkingSetSize(-1, -1)` working-set trimming on tray idle & window hide.
- Single-instance Mutex + IPC events (`Local\\DeadlockCoach_Instance_Mutex`, `Show`, `Quit`) so
  second launches bring up the existing window and MSI upgrades/uninstalls exit cleanly.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
from functools import lru_cache
import gc
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable

APP_NAME = "Deadlock Coach"
APP_VERSION = "1.0.3"
STUDIO_SIZE: tuple[int, int] = (540, 496)
CARD_SIZE: tuple[int, int] = (300, 194)
MINI_PILL_SIZE: tuple[int, int] = (300, 70)

_MUTEX_NAME = "Local\\DeadlockCoach_Instance_Mutex"
_SHOW_EVENT_NAME = "Local\\DeadlockCoach_Show_Event"
_QUIT_EVENT_NAME = "Local\\DeadlockCoach_Quit_Event"
_STARTUP_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_VALUE_NAME = "DeadlockCoach"

# Warm-obsidian Anime.js / OpenMic Studio palette
_STUDIO_BG = (20, 20, 19, 255)
_STUDIO_PANEL = (28, 28, 26, 255)
_STUDIO_PANEL_HOVER = (35, 37, 36, 255)
_STUDIO_BORDER = (52, 52, 49, 255)
_STUDIO_BORDER_HOVER = (86, 152, 136, 255)
_STUDIO_INK_WHITE = (248, 248, 245, 255)
_STUDIO_INK_PRIMARY = (238, 238, 234, 255)
_STUDIO_INK_MUTED = (172, 172, 166, 255)
_STUDIO_TEAL = (76, 204, 174, 255)
_STUDIO_TEAL_BG = (22, 54, 47, 255)
_STUDIO_TEAL_BORDER = (72, 176, 150, 255)
_STUDIO_AMBER = (242, 166, 90, 255)
_STUDIO_AMBER_BG = (45, 33, 20, 255)
_STUDIO_AMBER_BORDER = (156, 102, 48, 255)

_FONT_PATHS: dict[str, tuple[str, ...]] = {
    "regular": (r"C:\Windows\Fonts\segoeui.ttf",),
    "bold": (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
    "mono": (r"C:\Windows\Fonts\consola.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
    "mono_bold": (r"C:\Windows\Fonts\consolab.ttf", r"C:\Windows\Fonts\consola.ttf"),
}


@dataclass
class DesktopSettings:
    """User-configurable Deadlock Coach desktop preferences."""

    paused: bool = False
    shop_guide: bool = True
    combat_pill: bool = True
    close_to_tray: bool = True
    start_with_windows: bool = False


def default_app_data_dir() -> Path:
    """Pure-stdlib cache/config root (`%LOCALAPPDATA%\\DeadlockCoach` when frozen, `<repo>/.cache` from source)."""
    env_override = os.environ.get("DEADLOCK_COACH_DATA_DIR")
    if env_override and env_override.strip():
        return Path(env_override.strip())
    if getattr(sys, "frozen", False):
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "DeadlockCoach"
        return Path.home() / "AppData" / "Local" / "DeadlockCoach"
    return Path(__file__).resolve().parent.parent / ".cache"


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


def trim_process_working_set() -> None:
    """Run GC and ask Windows to trim cold pages from this process's working set (OpenMic pattern)."""
    gc.collect()
    if sys.platform != "win32":
        return
    try:
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
        k32.SetProcessWorkingSetSize.restype = wintypes.BOOL
        k32.SetProcessWorkingSetSize(k32.GetCurrentProcess(), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
    except Exception:
        pass


def _enable_dpi_awareness_stdlib() -> None:
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.windll.user32
        u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _query_window_dpi(hwnd: int | None = None) -> int:
    """Query exact Per-Monitor V2 DPI for `hwnd` (or system DPI), falling back to 96."""
    if sys.platform != "win32":
        return 96
    try:
        u32 = ctypes.windll.user32
        if hwnd:
            try:
                u32.GetDpiForWindow.argtypes = [wintypes.HWND]
                u32.GetDpiForWindow.restype = wintypes.UINT
                dpi = int(u32.GetDpiForWindow(hwnd) or 0)
                if dpi > 0:
                    return dpi
            except Exception:
                pass
        try:
            u32.GetDpiForSystem.argtypes = []
            u32.GetDpiForSystem.restype = wintypes.UINT
            dpi = int(u32.GetDpiForSystem() or 0)
            if dpi > 0:
                return dpi
        except Exception:
            pass
    except Exception:
        pass
    return 96


def _adjust_window_rect_for_dpi(
    client_w: int,
    client_h: int,
    style: int,
    ex_style: int,
    dpi: int,
) -> tuple[int, int]:
    """Return outer window `(width, height)` for physical client size at exact `dpi`."""
    user32 = ctypes.windll.user32
    rc = wintypes.RECT(0, 0, int(client_w), int(client_h))
    try:
        user32.AdjustWindowRectExForDpi.argtypes = [
            ctypes.POINTER(wintypes.RECT),
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
            wintypes.UINT,
        ]
        user32.AdjustWindowRectExForDpi.restype = wintypes.BOOL
        if user32.AdjustWindowRectExForDpi(ctypes.byref(rc), style, False, ex_style, int(dpi)):
            return (int(rc.right - rc.left), int(rc.bottom - rc.top))
    except Exception:
        pass
    if user32.AdjustWindowRectEx(ctypes.byref(rc), style, False, ex_style):
        return (int(rc.right - rc.left), int(rc.bottom - rc.top))
    scale = max(1.0, float(dpi) / 96.0)
    return (int(client_w) + int(round(16 * scale)), int(client_h) + int(round(39 * scale)))


def _is_deadlock_window_open_ctypes() -> bool:
    """Check if Deadlock is open anywhere on Windows (`< 1 us`, zero OpenProcess, zero third-party deps)."""
    if sys.platform != "win32":
        return False
    try:
        u32 = ctypes.windll.user32
        u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u32.FindWindowW.restype = wintypes.HWND
        for title in ("Deadlock", "Project8", "Citadel"):
            if u32.FindWindowW("SDL_app", title):
                return True
            if u32.FindWindowW(None, title):
                return True
        return False
    except Exception:
        return False


def _read_cached_patch_summary(app_data_dir: Path | None = None) -> dict[str, Any]:
    """Read compact patch metadata strictly from local `patch_sync_state.json` (0 heavy imports)."""
    root = app_data_dir if app_data_dir is not None else default_app_data_dir()
    state_path = root / "analytics" / "patch_sync_state.json"
    summary: dict[str, Any] = {
        "patch_label": "Current Patch",
        "shop_item_count": 225,
        "playable_hero_count": 44,
    }
    if not state_path.is_file():
        return summary
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return summary
        p_iso = str(raw.get("last_patch_iso") or "").strip()
        if p_iso:
            summary["patch_label"] = f"Patch {p_iso}"
        item_cnt = int(raw.get("shop_item_count") or len(raw.get("item_icon_urls") or {}) or 0)
        hero_cnt = int(raw.get("playable_hero_count") or len(raw.get("hero_card_urls") or {}) or 0)
        if item_cnt > 0:
            summary["shop_item_count"] = item_cnt
        if hero_cnt > 0:
            summary["playable_hero_count"] = hero_cnt
    except (OSError, ValueError, TypeError):
        pass
    return summary


# ---------------------------------------------------------------------------
# Lazy Pillow Studio & Icon Renderers (NEVER imported at tray startup; ZERO NumPy)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=32)
def _studio_load_font(role: str = "regular", size: int = 14) -> Any:
    from PIL import ImageFont

    candidates = _FONT_PATHS.get(role, _FONT_PATHS["regular"])
    for path_str in candidates:
        p = Path(path_str)
        if p.is_file():
            try:
                return ImageFont.truetype(str(p), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _studio_measure_text(draw: Any, text: str, font: Any) -> tuple[float, float, tuple[int, int, int, int]]:
    bbox = draw.textbbox((0, 0), text, font=font)
    x0, y0, x1, y1 = bbox
    return (float(x1 - x0), float(y1 - y0), bbox)


def _studio_truncate_text(draw: Any, text: str, font: Any, max_width: float) -> str:
    if not text:
        return ""
    w, _, _ = _studio_measure_text(draw, text, font)
    if w <= max_width:
        return text
    ellipsis = "..."
    ew, _, _ = _studio_measure_text(draw, ellipsis, font)
    if ew >= max_width:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cw, _, _ = _studio_measure_text(draw, text[:mid].rstrip() + ellipsis, font)
        if cw <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ellipsis


def _studio_draw_centered_text(
    draw: Any,
    box: tuple[float, float, float, float],
    text: str,
    font: Any,
    fill: tuple[int, int, int, int],
) -> tuple[float, float, float, float]:
    bx0, by0, bx1, by1 = draw.textbbox((0, 0), text, font=font)
    x0, y0, x1, y1 = box
    draw_x = (float(x0) + float(x1)) / 2.0 - (float(bx0) + float(bx1)) / 2.0
    draw_y = (float(y0) + float(y1)) / 2.0 - (float(by0) + float(by1)) / 2.0
    draw.text((draw_x, draw_y), text, font=font, fill=fill)
    return (draw_x + bx0, draw_y + by0, draw_x + bx1, draw_y + by1)


def _studio_draw_vertically_centered_left_text(
    draw: Any,
    x: float,
    y0: float,
    y1: float,
    text: str,
    font: Any,
    fill: tuple[int, int, int, int],
) -> tuple[float, float, float, float]:
    bx0, by0, bx1, by1 = draw.textbbox((0, 0), text, font=font)
    draw_x = float(x) - float(bx0)
    draw_y = (float(y0) + float(y1)) / 2.0 - (float(by0) + float(by1)) / 2.0
    draw.text((draw_x, draw_y), text, font=font, fill=fill)
    return (draw_x + bx0, draw_y + by0, draw_x + bx1, draw_y + by1)


def _studio_draw_optically_centered_pill(
    draw: Any,
    x: int,
    y: int,
    text: str,
    *,
    font: Any,
    bg: tuple[int, int, int, int],
    border: tuple[int, int, int, int],
    fg: tuple[int, int, int, int],
    pad_x: int = 8,
    height: int = 22,
    radius: int = 5,
    layout_records: list[dict[str, Any]] | None = None,
    pill_id: str = "",
) -> int:
    ink_w, _, _ = _studio_measure_text(draw, text, font)
    pw = int(math.ceil(ink_w)) + pad_x * 2
    box = (float(x), float(y), float(x + pw), float(y + height))
    draw.rounded_rectangle(box, radius=radius, fill=bg, outline=border, width=1)
    ink_box = _studio_draw_centered_text(draw, box, text, font, fg)
    if layout_records is not None:
        layout_records.append(
            {
                "id": pill_id or text,
                "text": text,
                "box": box,
                "ink_box": ink_box,
            }
        )
    return pw


def build_app_icon_image(size: int = 256, *, state: str = "armed") -> Any:
    """Render the crisp warm-obsidian Deadlock Coach squircle app/tray icon at any size."""
    from PIL import Image, ImageDraw

    resample_lanczos = getattr(Image, "Resampling", Image).LANCZOS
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

    t0 = r_outer + s * 0.04
    t1 = r_outer + s * 0.115
    tw = max(2, int(round(s * 0.045)))
    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
        d.line((cx + dx * t0, cy + dy * t0, cx + dx * t1, cy + dy * t1), fill=ring_c, width=tw)

    return img.resize((sz, sz), resample_lanczos)


def write_app_ico(dest_path: Path) -> Path:
    """Generate a multi-size Windows `.ico` (`16..256 px`) for `DeadlockCoach.exe` and the `.msi`."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    base = build_app_icon_image(256, state="armed")
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    base.save(dest_path, format="ICO", sizes=sizes)
    return dest_path


def _draw_toggle_switch(
    draw: Any,
    x0: int,
    y0: int,
    is_on: bool,
    *,
    width: int = 44,
    height: int = 24,
    border_w: int = 1,
) -> tuple[float, float, float, float]:
    box = (float(x0), float(y0), float(x0 + width), float(y0 + height))
    inset = max(3, int(round(height * 0.14)))
    if is_on:
        track_bg = (31, 157, 133, 255)
        track_bd = (86, 214, 184, 255)
        knob_c = (248, 252, 250, 255)
        kx = x0 + width - height + inset
    else:
        track_bg = (46, 46, 44, 255)
        track_bd = (74, 74, 70, 255)
        knob_c = (158, 158, 152, 255)
        kx = x0 + inset
    draw.rounded_rectangle(box, radius=height // 2, fill=track_bg, outline=track_bd, width=max(1, border_w))
    knob_d = max(6, height - inset * 2)
    draw.ellipse((kx, y0 + inset, kx + knob_d, y0 + inset + knob_d), fill=knob_c)
    return box


def render_studio_window_image(
    settings: DesktopSettings,
    status: dict[str, Any] | None = None,
    *,
    hovered_control: str | None = None,
    out_layout: dict[str, Any] | None = None,
    dpi_scale: float = 1.0,
) -> Any:
    """Render the warm-obsidian Deadlock Coach Desktop Studio UI natively scaled for Windows DPI."""
    from PIL import Image, ImageDraw

    st = status or {}
    s = max(0.75, min(3.0, float(dpi_scale)))

    def px(val: float) -> int:
        return max(1, int(round(float(val) * s)))

    w, h = px(STUDIO_SIZE[0]), px(STUDIO_SIZE[1])
    bw = max(1, int(round(1.0 * s)))
    img = Image.new("RGBA", (w, h), _STUDIO_BG)
    draw = ImageDraw.Draw(img, "RGBA")

    controls: list[dict[str, Any]] = []
    pills: list[dict[str, Any]] = []

    f_title = _studio_load_font("bold", px(20))
    f_sub = _studio_load_font("regular", px(12))
    f_badge = _studio_load_font("mono_bold", px(11.5))
    f_row_title = _studio_load_font("bold", px(14.5))
    f_row_sub = _studio_load_font("regular", px(12.5))
    f_btn = _studio_load_font("bold", px(13))

    pad = px(18)
    inner_w = w - pad * 2

    # --- 1. Header ---
    paused = bool(settings.paused)
    in_fg = bool(st.get("in_deadlock_fg", False))
    hero_name = str(st.get("active_hero_name") or "").strip()

    ic_sz = px(34)
    app_ic = build_app_icon_image(ic_sz, state=("paused" if paused else "armed"))
    img.alpha_composite(app_ic, (pad, px(14)))
    tx_hdr = pad + ic_sz + px(11)
    _studio_draw_vertically_centered_left_text(draw, tx_hdr, px(11), px(35), APP_NAME, f_title, _STUDIO_INK_WHITE)
    _studio_draw_vertically_centered_left_text(
        draw,
        tx_hdr,
        px(35),
        px(52),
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

    st_pad_x = px(10)
    st_w = int(math.ceil(_studio_measure_text(draw, st_lbl, f_badge)[0])) + st_pad_x * 2
    _studio_draw_optically_centered_pill(
        draw,
        w - pad - st_w,
        px(19),
        st_lbl,
        font=f_badge,
        bg=st_bg,
        border=st_bd,
        fg=st_fg,
        pad_x=st_pad_x,
        height=px(26),
        radius=px(6),
        layout_records=pills,
        pill_id="studio_status",
    )

    draw.line((pad, px(60), w - pad, px(60)), fill=_STUDIO_BORDER, width=bw)

    # --- 2. Current-Patch ML Telemetry Card ---
    py0, py1 = px(70), px(144)
    draw.rounded_rectangle((pad, py0, w - pad, py1), radius=px(8), fill=_STUDIO_PANEL, outline=_STUDIO_BORDER, width=bw)

    sync_busy = bool(st.get("sync_in_progress", False))
    ref_txt = "SYNCING..." if sync_busy else "REFRESH PATCH"
    ref_pad_x = px(11)
    ref_h = px(30)
    ref_w = int(math.ceil(_studio_measure_text(draw, ref_txt, f_badge)[0])) + ref_pad_x * 2
    ref_x0 = w - pad - px(13) - ref_w
    ref_y0 = py0 + (py1 - py0 - ref_h) // 2
    ref_hov = hovered_control == "refresh_patch"
    _studio_draw_optically_centered_pill(
        draw,
        ref_x0,
        ref_y0,
        ref_txt,
        font=f_badge,
        bg=((36, 56, 52, 255) if ref_hov else (34, 36, 35, 255)),
        border=(_STUDIO_TEAL_BORDER if ref_hov else (74, 78, 76, 255)),
        fg=(_STUDIO_TEAL if ref_hov else _STUDIO_INK_PRIMARY),
        pad_x=ref_pad_x,
        height=ref_h,
        radius=px(6),
        layout_records=pills,
        pill_id="refresh_patch",
    )
    controls.append({"id": "refresh_patch", "box": (ref_x0, ref_y0, ref_x0 + ref_w, ref_y0 + ref_h)})

    patch_lbl = str(st.get("patch_label") or "Current Patch")
    item_cnt = int(st.get("shop_item_count") or st.get("cached_item_icons") or 0)
    hero_cnt = int(st.get("playable_hero_count") or st.get("cached_hero_icons") or 0)
    ocr_tag = "WinRT OCR ON" if st.get("ocr_available", True) else "Icon CV"
    info_x = pad + px(14)
    max_info_w = max(float(px(140)), float(ref_x0 - info_x - px(12)))

    _studio_draw_vertically_centered_left_text(
        draw,
        info_x,
        py0 + px(7),
        py0 + px(24),
        "CURRENT-PATCH ML ENGINE",
        f_badge,
        _STUDIO_TEAL,
    )
    line1 = _studio_truncate_text(
        draw,
        f"{patch_lbl} · {item_cnt} items · {hero_cnt} heroes",
        f_row_title,
        max_info_w,
    )
    _studio_draw_vertically_centered_left_text(draw, info_x, py0 + px(24), py0 + px(47), line1, f_row_title, _STUDIO_INK_WHITE)
    sub_msg = str(st.get("last_status_line") or f"{ocr_tag} · Click any card row to pin")
    line2 = _studio_truncate_text(draw, sub_msg, f_row_sub, max_info_w)
    _studio_draw_vertically_centered_left_text(draw, info_x, py0 + px(47), py0 + px(66), line2, f_row_sub, _STUDIO_INK_MUTED)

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

    ry = px(154)
    row_h = px(48)
    row_gap = px(7)
    tog_w = px(44)
    tog_h = px(24)
    for cid, title, desc, is_on in rows:
        is_hov = hovered_control == cid
        r_bg = _STUDIO_PANEL_HOVER if is_hov else _STUDIO_PANEL
        r_bd = _STUDIO_BORDER_HOVER if is_hov else _STUDIO_BORDER
        draw.rounded_rectangle((pad, ry, w - pad, ry + row_h), radius=px(8), fill=r_bg, outline=r_bd, width=bw)
        _draw_toggle_switch(
            draw,
            w - pad - px(14) - tog_w,
            ry + (row_h - tog_h) // 2,
            bool(is_on),
            width=tog_w,
            height=tog_h,
            border_w=bw,
        )
        avail_w = float(inner_w - tog_w - px(42))
        _studio_draw_vertically_centered_left_text(
            draw,
            pad + px(14),
            ry + px(6),
            ry + px(26),
            _studio_truncate_text(draw, title, f_row_title, avail_w),
            f_row_title,
            _STUDIO_INK_PRIMARY,
        )
        _studio_draw_vertically_centered_left_text(
            draw,
            pad + px(14),
            ry + px(26),
            ry + px(43),
            _studio_truncate_text(draw, desc, f_row_sub, avail_w),
            f_row_sub,
            _STUDIO_INK_MUTED,
        )
        controls.append({"id": cid, "box": (pad, ry, w - pad, ry + row_h)})
        ry += row_h + row_gap

    # --- 4. Footer Action Buttons ---
    by0 = px(438)
    btn_h = px(38)
    btn_gap = px(10)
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
        draw.rounded_rectangle(box, radius=px(8), fill=bg, outline=bd, width=bw)
        ink_box = _studio_draw_centered_text(draw, box, label, f_btn, fg)
        pills.append({"id": cid, "text": label, "box": box, "ink_box": ink_box})
        controls.append({"id": cid, "box": (bx0, by0, bx1, by0 + btn_h)})

    if out_layout is not None:
        out_layout["size"] = (w, h)
        out_layout["dpi_scale"] = s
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


def _hicon_from_bgra_bytes(raw_bgra: bytes, w: int = 32, h: int = 32) -> int:
    """Create a 32-bit ARGB Win32 HICON directly from BGRA bytes via pure 64-bit `ctypes`."""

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
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON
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
    hdc = user32.GetDC(None)
    try:
        hbmp_color = gdi32.CreateDIBSection(hdc, ctypes.byref(hdr), 0, ctypes.byref(bits), None, 0)
    finally:
        user32.ReleaseDC(None, hdc)
    if not hbmp_color or not bits.value:
        return int(user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR)) or 0)

    ctypes.memmove(bits.value, raw_bgra, len(raw_bgra))
    hbmp_mask = gdi32.CreateBitmap(w, h, 1, 1, None)
    try:
        ii = _ICONINFO(True, 0, 0, hbmp_mask, hbmp_color)
        hicon = user32.CreateIconIndirect(ctypes.byref(ii))
        return int(hicon) if hicon else int(user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR)) or 0)
    finally:
        if hbmp_color:
            gdi32.DeleteObject(hbmp_color)
        if hbmp_mask:
            gdi32.DeleteObject(hbmp_mask)


def _create_tray_hicon_stdlib(state: str = "armed") -> int:
    """Synthesize a crisp antialiased 32x32 tray HICON in pure Python stdlib (0 Pillow/NumPy imports)."""
    if state == "paused":
        bg = (18, 28, 38)       # BGR
        ring = (90, 166, 242)
        inner = (24, 42, 58)
        core = (90, 166, 242)
        dot = (86, 148, 210)
    else:
        bg = (23, 24, 22)
        ring = (180, 214, 64)
        inner = (49, 54, 32)
        core = (244, 246, 245)
        dot = (88, 194, 244)

    size = 32
    half = 15.5
    box_half = 13.8
    corner_r = 6.2
    rim_t = 2.0
    dia_r = 9.0
    dot_r = 3.1

    buf = bytearray(size * size * 4)
    idx = 0
    for py in range(size):
        for px in range(size):
            sb = sg = sr = sa = 0
            for oy in (-0.25, 0.25):
                dy = (py + oy) - half
                ay = abs(dy)
                for ox in (-0.25, 0.25):
                    dx = (px + ox) - half
                    ax = abs(dx)
                    # Rounded-square SDF
                    qx = ax - (box_half - corner_r)
                    qy = ay - (box_half - corner_r)
                    sdf_sq = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - corner_r
                    if sdf_sq > 0.0:
                        continue
                    sa += 255
                    if sdf_sq >= -rim_t:
                        c = ring
                    else:
                        dist_c = math.hypot(dx, dy)
                        l1 = ax + ay
                        if dist_c <= dot_r:
                            c = dot
                        elif abs(l1 - dia_r) <= 1.25:
                            c = core
                        elif l1 < dia_r:
                            c = inner
                        elif (ax <= 0.95 and dia_r + 1.2 <= ay <= dia_r + 3.4) or (
                            ay <= 0.95 and dia_r + 1.2 <= ax <= dia_r + 3.4
                        ):
                            c = ring
                        else:
                            c = bg
                    sb += c[0]
                    sg += c[1]
                    sr += c[2]
            if sa:
                buf[idx] = sb >> 2
                buf[idx + 1] = sg >> 2
                buf[idx + 2] = sr >> 2
                buf[idx + 3] = sa >> 2
            idx += 4

    return _hicon_from_bgra_bytes(bytes(buf), size, size)


def _create_hicon_from_pil(img: Any) -> int:
    """Convert a PIL image into a native 32x32 Win32 HICON via Pillow's C BGRA packer (zero NumPy)."""
    from PIL import Image

    resample_lanczos = getattr(Image, "Resampling", Image).LANCZOS
    icon_im = img.convert("RGBA").resize((32, 32), resample_lanczos)
    return _hicon_from_bgra_bytes(icon_im.tobytes("raw", "BGRA"), 32, 32)


def run_self_test(*, out_path: Path | None = None) -> dict[str, Any]:
    """Run a fast headless verification of Studio rendering, HUD card/pill rendering, settings, and WinRT OCR."""
    from deadlock.item_recommender import LiveHudState, LiveRecommendation, RecommendedItem
    from deadlock.live_overlay import render_combat_mini_pill, render_live_hud_card
    from deadlock.tab_vision import LocalOcrReader

    t0 = time.perf_counter()
    ocr = LocalOcrReader()
    ocr_ok = bool(ocr.available)
    ocr.close()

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


# ---------------------------------------------------------------------------
# On-Demand Subprocess Supervisor (0 MB ML/OCR/NumPy in RAM when Deadlock is closed!)
# ---------------------------------------------------------------------------

def _worker_base_cmd() -> list[str]:
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve())]
    return [str(Path(sys.executable).resolve()), "-m", "deadlock.desktop_app"]


def _default_spawn_worker(cmd: list[str]) -> subprocess.Popen[str]:
    creation_flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        bufsize=1,
        creationflags=creation_flags,
    )


class _HudWorkerSupervisor:
    """Spawns `--hud-worker` ONLY when Deadlock opens and offloads it completely when Deadlock closes."""

    def __init__(
        self,
        settings: DesktopSettings,
        *,
        is_game_open_fn: Callable[[], bool] | None = None,
        spawn_fn: Callable[[list[str]], Any] | None = None,
        poll_interval_s: float = 1.5,
        close_grace_polls: int = 3,
        app_data_dir: Path | None = None,
        on_status_change: Callable[[], None] | None = None,
    ) -> None:
        self._is_game_open = is_game_open_fn if is_game_open_fn is not None else _is_deadlock_window_open_ctypes
        self._spawn = spawn_fn if spawn_fn is not None else _default_spawn_worker
        self._poll_interval_s = max(0.02, float(poll_interval_s))
        self._close_grace_polls = max(1, int(close_grace_polls))
        self._on_status_change = on_status_change

        cached = _read_cached_patch_summary(app_data_dir)
        self._lock = threading.Lock()
        self._settings = DesktopSettings(**asdict(settings))
        self._status: dict[str, Any] = {
            "paused": bool(settings.paused),
            "shop_guide_enabled": bool(settings.shop_guide),
            "combat_pill_enabled": bool(settings.combat_pill),
            "active_hero_name": None,
            "in_deadlock_fg": False,
            "cached_item_icons": int(cached["shop_item_count"]),
            "cached_hero_icons": int(cached["playable_hero_count"]),
            "playable_hero_count": int(cached["playable_hero_count"]),
            "shop_item_count": int(cached["shop_item_count"]),
            "ocr_available": True,
            "patch_label": str(cached["patch_label"]),
            "last_status_line": (
                "Paused · Engine unloaded (0 MB ML)"
                if settings.paused
                else "Standby in tray · Engine unloaded until Deadlock opens"
            ),
            "sync_in_progress": False,
        }
        self._stop_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._proc: Any | None = None
        self._reader_thread: threading.Thread | None = None
        self._pending_cmds: list[dict[str, Any]] = []
        self._manual_hold_until: float = 0.0
        self._closed_streak: int = 0
        self._thread: threading.Thread | None = None
        self._sync_thread: threading.Thread | None = None

    @property
    def is_worker_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="deadlock-tray-supervisor", daemon=True)
        self._thread.start()

    def update_settings(self, settings: DesktopSettings) -> None:
        with self._lock:
            self._settings = DesktopSettings(**asdict(settings))
            self._status["paused"] = bool(settings.paused)
            self._status["shop_guide_enabled"] = bool(settings.shop_guide)
            self._status["combat_pill_enabled"] = bool(settings.combat_pill)
            if settings.paused:
                self._manual_hold_until = 0.0
                self._status["in_deadlock_fg"] = False
                self._status["last_status_line"] = "Paused · Engine unloaded (0 MB ML)"
            elif self._proc is None or self._proc.poll() is not None:
                self._status["last_status_line"] = "Standby in tray · Engine unloaded until Deadlock opens"
            cmd = {
                "cmd": "settings",
                "paused": bool(settings.paused),
                "shop_guide": bool(settings.shop_guide),
                "combat_pill": bool(settings.combat_pill),
            }
            if not settings.paused and self._proc is not None and self._proc.poll() is None:
                self._send_locked(cmd)
        self._wake_ev.set()

    def request_picker(self) -> None:
        with self._lock:
            if self._settings.paused:
                return
            self._manual_hold_until = max(self._manual_hold_until, time.monotonic() + 60.0)
            if self._proc is not None and self._proc.poll() is None:
                self._send_locked({"cmd": "open_picker"})
            else:
                self._pending_cmds.append({"cmd": "open_picker"})
        self._wake_ev.set()

    def request_patch_sync(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                self._status["sync_in_progress"] = True
                self._send_locked({"cmd": "refresh_patch"})
                self._wake_ev.set()
                return
            if self._status.get("sync_in_progress"):
                return
            self._status["sync_in_progress"] = True
            self._status["last_status_line"] = "Checking latest Deadlock patch..."
        if self._on_status_change:
            self._on_status_change()

        def _oneshot() -> None:
            try:
                cmd = [*_worker_base_cmd(), "--sync-patch-once"]
                proc = self._spawn(cmd)
                out_text = ""
                if proc.stdout is not None:
                    out_text = proc.stdout.read() or ""
                try:
                    proc.wait(timeout=30.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                info: dict[str, Any] = {}
                for line in reversed(out_text.splitlines()):
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            info = json.loads(line)
                            break
                        except ValueError:
                            pass
                with self._lock:
                    p_iso = str(info.get("patch_iso") or "").strip()
                    if p_iso:
                        self._status["patch_label"] = f"Patch {p_iso}"
                    if int(info.get("shop_item_count") or 0) > 0:
                        self._status["shop_item_count"] = int(info["shop_item_count"])
                    if int(info.get("playable_hero_count") or 0) > 0:
                        self._status["playable_hero_count"] = int(info["playable_hero_count"])
                    refreshed = int(info.get("refreshed_icons") or 0)
                    if p_iso:
                        self._status["last_status_line"] = f"Synced {p_iso} ({refreshed} icons) · Standby"
                    else:
                        self._status["last_status_line"] = "Patch check complete · Engine unloaded"
                    self._status["sync_in_progress"] = False
            except Exception:
                with self._lock:
                    self._status["last_status_line"] = "Offline cache mode · Engine unloaded"
                    self._status["sync_in_progress"] = False
            finally:
                trim_process_working_set()
                if self._on_status_change:
                    self._on_status_change()

        self._sync_thread = threading.Thread(target=_oneshot, name="deadlock-patch-sync-once", daemon=True)
        self._sync_thread.start()

    def _send_locked(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except Exception:
            pass

    def _start_worker(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            st_copy = DesktopSettings(**asdict(self._settings))
            cmd = [
                *_worker_base_cmd(),
                "--hud-worker",
                "--parent-pid",
                str(os.getpid()),
            ]
            if not st_copy.shop_guide:
                cmd.append("--no-shop-guide")
            if not st_copy.combat_pill:
                cmd.append("--no-combat-pill")
            try:
                proc = self._spawn(cmd)
            except Exception:
                return
            self._proc = proc
            self._closed_streak = 0
            self._status["last_status_line"] = "Deadlock detected · Loading ML & WinRT OCR..."
            self._send_locked(
                {
                    "cmd": "settings",
                    "paused": bool(st_copy.paused),
                    "shop_guide": bool(st_copy.shop_guide),
                    "combat_pill": bool(st_copy.combat_pill),
                }
            )
            pending = list(self._pending_cmds)
            self._pending_cmds.clear()
            for item in pending:
                self._send_locked(item)

        def _read_worker_stdout(p: Any) -> None:
            stdout = getattr(p, "stdout", None)
            if stdout is None:
                return
            try:
                for raw_line in stdout:
                    line = str(raw_line).strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict) or msg.get("type") != "status":
                        continue
                    with self._lock:
                        for k in (
                            "active_hero_name",
                            "in_deadlock_fg",
                            "cached_item_icons",
                            "cached_hero_icons",
                            "playable_hero_count",
                            "shop_item_count",
                            "ocr_available",
                            "patch_label",
                            "last_status_line",
                            "sync_in_progress",
                        ):
                            if k in msg:
                                self._status[k] = msg[k]
                    if self._on_status_change:
                        self._on_status_change()
            except Exception:
                pass

        self._reader_thread = threading.Thread(
            target=_read_worker_stdout,
            args=(proc,),
            name="deadlock-worker-stdout",
            daemon=True,
        )
        self._reader_thread.start()
        if self._on_status_change:
            self._on_status_change()

    def _stop_worker(self, *, reason_line: str) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._closed_streak = 0
            self._status["in_deadlock_fg"] = False
            self._status["active_hero_name"] = None
            self._status["sync_in_progress"] = False
            self._status["last_status_line"] = reason_line
        if proc is not None:
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
                    proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
        trim_process_working_set()
        if self._on_status_change:
            self._on_status_change()

    def _loop(self) -> None:
        while not self._stop_ev.is_set():
            with self._lock:
                paused = bool(self._settings.paused)
                manual_hold = time.monotonic() < self._manual_hold_until
                proc = self._proc
            alive = proc is not None and proc.poll() is None

            if paused:
                if alive or proc is not None:
                    self._stop_worker(reason_line="Paused · Engine unloaded (0 MB ML)")
                # 0 wakeups/sec while paused — blocks in kernel until resumed or stopped
                self._wake_ev.wait()
                self._wake_ev.clear()
                continue

            game_open = False
            try:
                game_open = bool(self._is_game_open())
            except Exception:
                game_open = False

            if game_open or manual_hold:
                self._closed_streak = 0
                if not alive:
                    self._start_worker()
            else:
                if alive:
                    self._closed_streak += 1
                    if self._closed_streak >= self._close_grace_polls:
                        self._stop_worker(reason_line="Standby in tray · Engine unloaded until Deadlock opens")
                elif proc is not None:
                    # Reap exited worker cleanly
                    self._stop_worker(reason_line="Standby in tray · Engine unloaded until Deadlock opens")

            self._wake_ev.wait(timeout=self._poll_interval_s)
            self._wake_ev.clear()

        self._stop_worker(reason_line="Stopped")

    def stop(self) -> None:
        self._stop_ev.set()
        self._wake_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None
        else:
            self._stop_worker(reason_line="Stopped")


def _run_hud_worker(*, parent_pid: int | None = None, shop_guide: bool = True, combat_pill: bool = True) -> int:
    """In-game ML/OCR HUD engine subprocess (loaded ONLY while Deadlock is open, freed on exit)."""
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")

    proto_out = sys.stdout
    proto_in = sys.stdin
    # Redirect run_live_hud console prints away from the JSON-lines IPC pipe
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    from deadlock.live_overlay import LiveHudController, run_live_hud

    controller = LiveHudController(
        paused=False,
        shop_guide_enabled=bool(shop_guide),
        combat_pill_enabled=bool(combat_pill),
    )

    proto_lock = threading.Lock()

    def _emit_status(snap: dict[str, Any]) -> None:
        if proto_out is None:
            return
        payload = {"type": "status", **snap}
        with proto_lock:
            try:
                proto_out.write(json.dumps(payload) + "\n")
                proto_out.flush()
            except Exception:
                pass

    if parent_pid is not None and parent_pid > 0 and sys.platform == "win32":
        def _watch_parent() -> None:
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            h = k32.OpenProcess(0x00100000, False, int(parent_pid))  # SYNCHRONIZE
            if not h:
                controller.stop_event.set()
                controller.wake()
                return
            try:
                k32.WaitForSingleObject(h, 0xFFFFFFFF)
            finally:
                k32.CloseHandle(h)
                controller.stop_event.set()
                controller.wake()

        threading.Thread(target=_watch_parent, name="deadlock-parent-watch", daemon=True).start()

    def _read_stdin_cmds() -> None:
        if proto_in is None:
            return
        try:
            for raw_line in proto_in:
                line = str(raw_line).strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                cmd = str(msg.get("cmd") or "")
                if cmd == "stop":
                    controller.stop_event.set()
                    controller.wake()
                    return
                if cmd == "settings":
                    controller.update(
                        paused=bool(msg.get("paused", controller.paused)),
                        shop_guide_enabled=bool(msg.get("shop_guide", controller.shop_guide_enabled)),
                        combat_pill_enabled=bool(msg.get("combat_pill", controller.combat_pill_enabled)),
                    )
                    controller.wake()
                elif cmd == "open_picker":
                    controller.request_picker_event.set()
                    controller.wake()
                elif cmd == "refresh_patch":
                    controller.request_patch_sync_event.set()
                    controller.wake()
        except Exception:
            pass
        finally:
            controller.stop_event.set()
            controller.wake()

    threading.Thread(target=_read_stdin_cmds, name="deadlock-worker-stdin", daemon=True).start()

    def _emit_status_loop() -> None:
        last_snap: dict[str, Any] | None = None
        while not controller.stop_event.is_set():
            snap = controller.snapshot()
            if snap != last_snap:
                last_snap = snap
                _emit_status(snap)
            controller.stop_event.wait(timeout=0.35)

    threading.Thread(target=_emit_status_loop, name="deadlock-worker-status", daemon=True).start()

    try:
        run_live_hud(
            shop_guide=bool(shop_guide),
            combat_pill=bool(combat_pill),
            controller=controller,
        )
    finally:
        controller.stop_event.set()
    return 0


def _run_sync_patch_once() -> int:
    """One-shot patch sync subprocess so HTTP/SSL/items.json memory exits immediately when done."""
    from deadlock.api_client import DeadlockAPIClient

    api = DeadlockAPIClient()
    try:
        info = api.sync_with_latest_patch(force_check=True, timeout_s=10.0)
        print(json.dumps(info), flush=True)
        return 0
    finally:
        api.close()


def _run_worker_smoke_test() -> int:
    """Verify spawning `--hud-worker`, receiving live status (WinRT OCR + assets), and clean stop."""
    cmd = [*_worker_base_cmd(), "--hud-worker", "--parent-pid", str(os.getpid())]
    proc = _default_spawn_worker(cmd)
    got_status: dict[str, Any] | None = None
    deadline = time.monotonic() + 15.0
    try:
        def _reader() -> None:
            nonlocal got_status
            if proc.stdout is None:
                return
            for line in proc.stdout:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "status" and int(msg.get("shop_item_count") or 0) > 0:
                    got_status = msg
                    return

        rt = threading.Thread(target=_reader, daemon=True)
        rt.start()
        while got_status is None and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)

        if proc.stdin is not None and proc.poll() is None:
            try:
                proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
                proc.stdin.flush()
            except Exception:
                pass
        rc = proc.wait(timeout=6.0)
        if got_status is None or rc != 0:
            return 1
        print(
            json.dumps(
                {
                    "ok": True,
                    "worker_exit": rc,
                    "shop_item_count": got_status.get("shop_item_count"),
                    "playable_hero_count": got_status.get("playable_hero_count"),
                    "ocr_available": got_status.get("ocr_available"),
                }
            ),
            flush=True,
        )
        return 0
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return 1


# ---------------------------------------------------------------------------
# Pure 64-bit `ctypes` Win32 Tray & Studio Host (0 `pywin32`, 0 `numpy`, lazy `PIL`)
# ---------------------------------------------------------------------------

def _run_desktop_gui(
    *,
    start_minimized: bool = False,
    show_no_activate: bool = False,
    smoke_test_ms: int | None = None,
    skip_hud_thread: bool = False,
) -> int:
    if sys.platform != "win32":
        print("Deadlock Coach desktop tray app is supported on Windows 10/11 only.")
        return 1

    _enable_dpi_awareness_stdlib()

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
    k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k32.GetModuleHandleW.restype = wintypes.HINSTANCE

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
        sync_windows_startup_registry(True)

    # Pure 64-bit Win32 ctypes types & declarations
    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HICON),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", wintypes.RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", WPARAM),
            ("lParam", LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
            ("lPrivate", wintypes.DWORD),
        ]

    class _NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
        ]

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

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    shell32 = ctypes.windll.shell32
    dwmapi = ctypes.windll.dwmapi

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.UpdateWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
    user32.InvalidateRect.restype = wintypes.BOOL
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    user32.EndPaint.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadCursorW.restype = wintypes.HICON
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, ctypes.POINTER(wintypes.RECT),
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.AdjustWindowRectEx.argtypes = [
        ctypes.POINTER(wintypes.RECT), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    user32.AdjustWindowRectEx.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    gdi32.SetDIBitsToDevice.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
    ]
    gdi32.SetDIBitsToDevice.restype = ctypes.c_int
    dwmapi.DwmSetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

    # Win32 constants
    WM_DESTROY = 0x0002
    WM_PAINT = 0x000F
    WM_CLOSE = 0x0010
    WM_ERASEBKGND = 0x0014
    WM_ENDSESSION = 0x0016
    WM_CONTEXTMENU = 0x007B
    WM_TIMER = 0x0113
    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_DPICHANGED = 0x02E0
    WM_APP = 0x8000
    WM_TRAY = WM_APP + 100
    WM_IPC_WAKE = WM_APP + 101
    WM_STATUS_UPDATE = WM_APP + 102

    WS_OVERLAPPED = 0x00000000
    WS_CAPTION = 0x00C00000
    WS_SYSMENU = 0x00080000
    WS_MINIMIZEBOX = 0x00020000
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SW_HIDE = 0
    SW_SHOW = 5
    SW_SHOWNOACTIVATE = 4
    SW_RESTORE = 9
    IDC_ARROW = 32512

    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004

    MF_STRING = 0x00000000
    MF_CHECKED = 0x00000008
    MF_SEPARATOR = 0x00000800
    TPM_RIGHTALIGN = 0x0008
    TPM_BOTTOMALIGN = 0x0020
    TPM_RETURNCMD = 0x0100

    TIMER_POLL = 1
    TIMER_SMOKE = 2
    TIMER_TRIM = 3
    TRAY_UID = 1
    CMD_OPEN = 1001
    CMD_TOGGLE_ARMED = 1002
    CMD_TOGGLE_SHOP = 1003
    CMD_TOGGLE_PILL = 1004
    CMD_REFRESH_PATCH = 1005
    CMD_SWITCH_HERO = 1006
    CMD_TOGGLE_STARTUP = 1007
    CMD_QUIT = 1008

    hwnd_box: list[int] = [0]
    timer_active: list[bool] = [False]

    def _notify_ui_refresh() -> None:
        hwnd = hwnd_box[0]
        if hwnd and user32.IsWindowVisible(hwnd):
            user32.PostMessageW(hwnd, WM_STATUS_UPDATE, 0, 0)

    supervisor = _HudWorkerSupervisor(settings, on_status_change=_notify_ui_refresh)
    if not skip_hud_thread:
        supervisor.start()

    # Pure-stdlib antialiased 32x32 tray icons (0 Pillow / 0 NumPy imported at boot!)
    hicon_armed = _create_tray_hicon_stdlib("armed")
    hicon_paused = _create_tray_hicon_stdlib("paused")

    init_dpi = _query_window_dpi(None)
    init_scale = max(1.0, min(3.0, float(init_dpi) / 96.0))
    style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX

    state_ui: dict[str, Any] = {
        "layout": {},
        "hovered": None,
        "dib_bytes": b"",
        "dib_size": (int(round(STUDIO_SIZE[0] * init_scale)), int(round(STUDIO_SIZE[1] * init_scale))),
        "dpi": init_dpi,
        "dpi_scale": init_scale,
        "last_sig": None,
        "tray_added": False,
        "tray_paused": settings.paused,
        "quitting": False,
        "paint_count": 0,
    }

    def _set_ui_timer(active: bool) -> None:
        hwnd = hwnd_box[0]
        if not hwnd:
            return
        want = bool(active)
        if want == timer_active[0]:
            return
        if want:
            user32.SetTimer(hwnd, TIMER_POLL, 500, None)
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
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = TRAY_UID
        nid.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = hicon_paused if want_paused else hicon_armed
        nid.szTip = (
            "Deadlock Coach — Paused"
            if want_paused
            else "Deadlock Coach — Armed (Hold TAB or open Shop)"
        )
        msg_cmd = NIM_MODIFY if state_ui["tray_added"] else NIM_ADD
        if shell32.Shell_NotifyIconW(msg_cmd, ctypes.byref(nid)):
            state_ui["tray_added"] = True
            state_ui["tray_paused"] = want_paused

    def _remove_tray() -> None:
        hwnd = hwnd_box[0]
        if hwnd and state_ui["tray_added"]:
            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = TRAY_UID
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            state_ui["tray_added"] = False

    def _render_ui(force: bool = False) -> None:
        snap = supervisor.snapshot()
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
            round(float(state_ui["dpi_scale"]), 3),
        )
        if not force and sig == state_ui["last_sig"]:
            return
        state_ui["last_sig"] = sig
        lay: dict[str, Any] = {}
        im = render_studio_window_image(
            settings,
            snap,
            hovered_control=state_ui["hovered"],
            out_layout=lay,
            dpi_scale=float(state_ui["dpi_scale"]),
        )
        # Zero-NumPy RGBA -> BGRA pack inside Pillow's C core
        state_ui["dib_bytes"] = im.convert("RGBA").tobytes("raw", "BGRA")
        state_ui["dib_size"] = im.size
        state_ui["layout"] = lay
        hwnd = hwnd_box[0]
        if hwnd and user32.IsWindowVisible(hwnd):
            user32.InvalidateRect(hwnd, None, False)

    def _apply_settings() -> None:
        supervisor.update_settings(settings)
        save_settings(settings)
        _update_tray(force=True)
        hwnd = hwnd_box[0]
        if hwnd and user32.IsWindowVisible(hwnd):
            _render_ui(force=True)

    def _show_window() -> None:
        hwnd = hwnd_box[0]
        if not hwnd:
            return
        _render_ui(force=True)
        _set_ui_timer(True)
        if is_smoke:
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            user32.UpdateWindow(hwnd)
            return
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.UpdateWindow(hwnd)
        user32.SetForegroundWindow(hwnd)

    def _hide_window() -> None:
        hwnd = hwnd_box[0]
        if not hwnd:
            return
        _set_ui_timer(False)
        user32.ShowWindow(hwnd, SW_HIDE)
        state_ui["dib_bytes"] = b""
        state_ui["last_sig"] = None
        trim_process_working_set()

    def _quit_app() -> None:
        if state_ui["quitting"]:
            return
        state_ui["quitting"] = True
        _set_ui_timer(False)
        if local_stop_ev:
            k32.SetEvent(local_stop_ev)
        _remove_tray()
        hwnd = hwnd_box[0]
        if hwnd:
            user32.DestroyWindow(hwnd)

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
            supervisor.request_patch_sync()
            hwnd = hwnd_box[0]
            if hwnd and user32.IsWindowVisible(hwnd):
                _render_ui(force=True)
        elif cid == "switch_hero":
            supervisor.request_picker()
        elif cid == "hide_tray":
            _hide_window()
        elif cid == "quit_app":
            _quit_app()

    def _show_tray_menu(hwnd: int) -> None:
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            user32.AppendMenuW(menu, MF_STRING, CMD_OPEN, "Open Deadlock Coach")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(
                menu,
                MF_STRING | (MF_CHECKED if not settings.paused else 0),
                CMD_TOGGLE_ARMED,
                "Live Tactical Overlay (Armed)",
            )
            user32.AppendMenuW(
                menu,
                MF_STRING | (MF_CHECKED if settings.shop_guide else 0),
                CMD_TOGGLE_SHOP,
                "In-Shop Visual Highlighter",
            )
            user32.AppendMenuW(
                menu,
                MF_STRING | (MF_CHECKED if settings.combat_pill else 0),
                CMD_TOGGLE_PILL,
                "Top-Left Combat Mini-Pill",
            )
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, CMD_SWITCH_HERO, "Switch Hero Picker")
            user32.AppendMenuW(menu, MF_STRING, CMD_REFRESH_PATCH, "Refresh Patch Data Now")
            user32.AppendMenuW(
                menu,
                MF_STRING | (MF_CHECKED if settings.start_with_windows else 0),
                CMD_TOGGLE_STARTUP,
                "Start Minimized with Windows",
            )
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, CMD_QUIT, "Quit Deadlock Coach")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = int(
                user32.TrackPopupMenu(
                    menu,
                    TPM_RIGHTALIGN | TPM_BOTTOMALIGN | TPM_RETURNCMD,
                    pt.x,
                    pt.y,
                    0,
                    hwnd,
                    None,
                )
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
            user32.DestroyMenu(menu)

    def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == WM_PAINT:
                ps = _PAINTSTRUCT()
                hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                try:
                    state_ui["paint_count"] += 1
                    buf = state_ui["dib_bytes"]
                    w_d, h_d = state_ui["dib_size"]
                    if buf and hdc:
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
                    user32.EndPaint(hwnd, ctypes.byref(ps))
                return 0
            if msg == WM_ERASEBKGND:
                return 1
            if msg == WM_MOUSEMOVE:
                u_lp = int(lparam) & 0xFFFFFFFF
                lx = ctypes.c_short(u_lp & 0xFFFF).value
                ly = ctypes.c_short((u_lp >> 16) & 0xFFFF).value
                hov = hit_test_studio_control(state_ui["layout"], lx, ly)
                if hov != state_ui["hovered"]:
                    state_ui["hovered"] = hov
                    _render_ui(force=True)
                return 0
            if msg == WM_LBUTTONUP:
                u_lp = int(lparam) & 0xFFFFFFFF
                lx = ctypes.c_short(u_lp & 0xFFFF).value
                ly = ctypes.c_short((u_lp >> 16) & 0xFFFF).value
                cid = hit_test_studio_control(state_ui["layout"], lx, ly)
                if cid is not None:
                    _handle_action(cid)
                return 0
            if msg == WM_TRAY:
                ev = int(lparam) & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    _show_window()
                elif ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    _show_tray_menu(hwnd)
                return 0
            if msg == WM_IPC_WAKE:
                if wparam == 1:
                    _quit_app()
                elif wparam == 0:
                    _show_window()
                return 0
            if msg == WM_STATUS_UPDATE:
                if user32.IsWindowVisible(hwnd):
                    _render_ui(force=False)
                return 0
            if msg == WM_DPICHANGED:
                new_dpi = int(wparam) & 0xFFFF
                if new_dpi > 0:
                    new_scale = max(1.0, min(3.0, float(new_dpi) / 96.0))
                    state_ui["dpi"] = new_dpi
                    state_ui["dpi_scale"] = new_scale
                    cw = int(round(STUDIO_SIZE[0] * new_scale))
                    ch = int(round(STUDIO_SIZE[1] * new_scale))
                    ow, oh = _adjust_window_rect_for_dpi(cw, ch, style, 0, new_dpi)
                    try:
                        sug = ctypes.cast(lparam, ctypes.POINTER(wintypes.RECT)).contents
                        user32.SetWindowPos(
                            hwnd, None, int(sug.left), int(sug.top), ow, oh, SWP_NOZORDER | SWP_NOACTIVATE
                        )
                    except Exception:
                        user32.SetWindowPos(
                            hwnd, None, 0, 0, ow, oh, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE
                        )
                    _render_ui(force=True)
                return 0
            if msg == WM_TIMER:
                if wparam == TIMER_POLL:
                    if user32.IsWindowVisible(hwnd):
                        _render_ui(force=False)
                    else:
                        _set_ui_timer(False)
                    return 0
                if wparam == TIMER_TRIM:
                    user32.KillTimer(hwnd, TIMER_TRIM)
                    if not user32.IsWindowVisible(hwnd):
                        trim_process_working_set()
                    return 0
                if wparam == TIMER_SMOKE:
                    user32.KillTimer(hwnd, TIMER_SMOKE)
                    _wnd_proc(hwnd, WM_MOUSEMOVE, 0, (180 << 16) | 200)
                    _hide_window()
                    _show_window()
                    _quit_app()
                    return 0
                return 0
            if msg == WM_CLOSE:
                if settings.close_to_tray and not state_ui["quitting"]:
                    _hide_window()
                    return 0
                _quit_app()
                return 0
            if msg == WM_ENDSESSION:
                _quit_app()
                return 0
            if msg == WM_DESTROY:
                _remove_tray()
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    wnd_proc_ref = WNDPROC(_wnd_proc)
    hinst = k32.GetModuleHandleW(None)
    cls_name = f"DeadlockCoachStudioWindow_{os.getpid()}_{id(state_ui)}"

    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.lpfnWndProc = wnd_proc_ref
    wc.hInstance = hinst
    wc.hIcon = hicon_armed
    wc.hIconSm = hicon_armed
    wc.hCursor = user32.LoadCursorW(None, ctypes.cast(IDC_ARROW, wintypes.LPCWSTR))
    wc.lpszClassName = cls_name
    cls_atom = user32.RegisterClassExW(ctypes.byref(wc))
    if not cls_atom:
        raise RuntimeError(f"RegisterClassExW failed for {cls_name}")

    init_cw = int(round(STUDIO_SIZE[0] * init_scale))
    init_ch = int(round(STUDIO_SIZE[1] * init_scale))
    win_w, win_h = _adjust_window_rect_for_dpi(init_cw, init_ch, style, 0, init_dpi)
    scr_w = max(win_w, int(user32.GetSystemMetrics(0)))
    scr_h = max(win_h, int(user32.GetSystemMetrics(1)))
    wx = max(0, (scr_w - win_w) // 2)
    wy = max(0, (scr_h - win_h) // 2)

    hwnd = user32.CreateWindowExW(
        0,
        cls_name,
        f"{APP_NAME} {APP_VERSION}",
        style,
        wx,
        wy,
        win_w,
        win_h,
        None,
        None,
        hinst,
        None,
    )
    if not hwnd:
        user32.UnregisterClassW(cls_name, hinst)
        raise RuntimeError("CreateWindowExW failed for Studio window")
    hwnd_box[0] = int(hwnd)

    actual_dpi = _query_window_dpi(hwnd)
    if actual_dpi != init_dpi and actual_dpi > 0:
        actual_scale = max(1.0, min(3.0, float(actual_dpi) / 96.0))
        state_ui["dpi"] = actual_dpi
        state_ui["dpi_scale"] = actual_scale
        cw2 = int(round(STUDIO_SIZE[0] * actual_scale))
        ch2 = int(round(STUDIO_SIZE[1] * actual_scale))
        ow2, oh2 = _adjust_window_rect_for_dpi(cw2, ch2, style, 0, actual_dpi)
        user32.SetWindowPos(hwnd, None, 0, 0, ow2, oh2, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)

    # Apply Windows 11 dark titlebar & rounded corners (exact OpenMic polish)
    dark = ctypes.c_int(1)
    if dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark)) != 0:
        dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark), ctypes.sizeof(dark))
    corner_round = ctypes.c_uint(2)
    dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner_round), ctypes.sizeof(corner_round))

    _update_tray(force=True)

    # Zero-CPU kernel waiter for single-instance IPC (--show / --quit)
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
            else:
                break

    ipc_thread = threading.Thread(target=_ipc_wait_worker, name="deadlock-ipc-wait", daemon=True)
    ipc_thread.start()

    if not start_minimized:
        _render_ui(force=True)
        _set_ui_timer(True)
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE if (is_smoke or show_no_activate) else SW_SHOW)
        user32.UpdateWindow(hwnd)
    else:
        # Trim startup working set once tray initialization settles (0 Pillow / 0 NumPy loaded!)
        user32.SetTimer(hwnd, TIMER_TRIM, 800, None)

    if is_smoke:
        user32.SetTimer(hwnd, TIMER_SMOKE, max(50, int(smoke_test_ms)), None)

    msg = _MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        if local_stop_ev:
            k32.SetEvent(local_stop_ev)
        _remove_tray()
        # Ensure child --hud-worker exits and unlocks files BEFORE releasing the instance mutex
        supervisor.stop()
        ipc_thread.join(timeout=1.0)
        user32.UnregisterClassW(cls_name, hinst)
        if hicon_armed:
            user32.DestroyIcon(hicon_armed)
        if hicon_paused:
            user32.DestroyIcon(hicon_paused)
        if show_ev:
            k32.CloseHandle(show_ev)
        if quit_ev:
            k32.CloseHandle(quit_ev)
        if local_stop_ev:
            k32.CloseHandle(local_stop_ev)
        if mutex:
            k32.CloseHandle(mutex)

    if is_smoke and not start_minimized and (state_ui["paint_count"] < 1):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="DeadlockCoach", description="Deadlock Coach Desktop Tray App")
    parser.add_argument("--minimized", "--tray", action="store_true", help="Start minimized in the Windows system tray.")
    parser.add_argument("--show-noactivate", action="store_true", help="Open the Studio window without stealing focus.")
    parser.add_argument("--quit", "--exit", dest="quit_running", action="store_true", help="Gracefully stop a running instance.")
    parser.add_argument("--version", action="store_true", help="Print version and exit.")
    parser.add_argument("--self-test", action="store_true", help="Run headless self-test and exit.")
    parser.add_argument("--self-test-out", type=Path, default=None, help="Write JSON self-test result to this path.")
    parser.add_argument(
        "--gui-smoke-test",
        action="store_true",
        help="Launch real Win32 Studio window + tray icon without stealing focus, paint, hide/show, and quit.",
    )
    parser.add_argument(
        "--worker-smoke-test",
        action="store_true",
        help="Spawn on-demand --hud-worker, verify WinRT OCR + catalog init, and cleanly unload.",
    )
    parser.add_argument("--hud-worker", action="store_true", help="Internal: run live ML/OCR HUD engine subprocess.")
    parser.add_argument("--parent-pid", type=int, default=None, help="Internal: parent Tray Host PID to monitor.")
    parser.add_argument("--no-shop-guide", action="store_true", help="Internal: start HUD worker with shop guide off.")
    parser.add_argument("--no-combat-pill", action="store_true", help="Internal: start HUD worker with combat pill off.")
    parser.add_argument("--sync-patch-once", action="store_true", help="Internal: sync current patch once and exit.")
    parser.add_argument("--render-preview", type=Path, default=None, help="Export headless Studio & icon PNGs and exit.")
    args = parser.parse_args(argv)

    if args.hud_worker:
        return _run_hud_worker(
            parent_pid=args.parent_pid,
            shop_guide=(not args.no_shop_guide),
            combat_pill=(not args.no_combat_pill),
        )
    if args.sync_patch_once:
        return _run_sync_patch_once()

    # Guard GUI-subsystem (`--windowed`) PyInstaller launches where sys.stdout/stderr are None
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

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
        return _run_desktop_gui(start_minimized=False, smoke_test_ms=220, skip_hud_thread=True)
    if args.worker_smoke_test:
        return _run_worker_smoke_test()
    if args.render_preview is not None:
        saved = render_preview_pack(args.render_preview)
        for p in saved:
            print(str(p))
        return 0

    return _run_desktop_gui(
        start_minimized=bool(args.minimized),
        show_no_activate=bool(args.show_noactivate),
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
