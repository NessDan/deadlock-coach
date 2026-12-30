"""100% local, VAC-safe click-through Win32 Tactical Card HUD overlay for Deadlock.

- Zero process memory reads, zero DLL/DirectX hooks, zero cloud/LLM calls.
- Zero background screenshots while playing: captures 1 single in-memory frame ONLY when
  the user holds `Tab` (instant 0ms cached card pop-up, 40ms scan settle default) while Deadlock
  is focused, then immediately discards it.
- Renders a 32-bit per-pixel-alpha warm-obsidian Tactical Card via Win32 `UpdateLayeredWindow`
  with official Valve Deadlock item icons, ink-bounds optical centering, and crisp 150ms transitions.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
import gc
import itertools
import json
import math
import os
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Any, Callable

# Prevent OpenBLAS from reserving huge multi-thread virtual commit arenas (~620 MB) on high-core CPUs
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
from PIL import Image, ImageDraw, ImageGrab

from deadlock.api_client import DeadlockAPIClient
from deadlock.contact_sheets import (
    draw_centered_text,
    load_font,
    measure_text,
    truncate_text,
)
from deadlock.item_recommender import (
    EnemyHeroState,
    LiveHudState,
    LiveRecommendation,
    RecommendedItem,
    SHOP_TAB_META,
    build_shop_catalog,
    effective_purchase_cost,
    get_playable_heroes,
    merge_session_owned_items,
    recommend_items,
)
from deadlock.steam_local import (
    discover_local_steam_identity,
    discover_shop_tab_meta,
)
from deadlock.tab_vision import (
    IconCatalogMatcher,
    LocalOcrReader,
    MatchStateTracker,
    OcrResult,
    ShopUiDetection,
    combat_souls_capture_region,
    detect_self_hero,
    detect_shop_ui,
    detect_spectating_or_dead,
    estimate_shop_tier_quadrant_box,
    extract_combat_souls_poll,
    extract_hud_state,
    extract_unspent_souls_from_hud,
    has_souls_flame_hud,
)

CARD_SIZE: tuple[int, int] = (300, 194)
MINI_PILL_SIZE: tuple[int, int] = (300, 70)
TOP_LEFT_CARD_OFFSET_1080P: tuple[float, float] = (16.0, 14.0)
SHOP_LEFT_CARD_OFFSET_1080P: tuple[float, float] = (16.0, 114.0)
MINI_PILL_OFFSET_1080P: tuple[float, float] = (16.0, 14.0)
_RESAMPLE_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS
_REAL_TIME_SLEEP = time.sleep


def _format_tab_label(tab_color_name: str, tab_key: str) -> str:
    """Format shop category label (`GREEN`, `ORANGE`, `PURPLE`), omitting confusing digit keys (`4`/`5`/`6`)."""
    k = str(tab_key or "").strip()
    if k and not k.isdigit():
        return f"{tab_color_name} [{k}]"
    return tab_color_name


def top_left_card_screen_rect(
    monitor_rect: tuple[int, int, int, int],
    card_size: tuple[int, int] = CARD_SIZE,
) -> tuple[int, int, int, int]:
    """Return `(x0, y0, x1, y1)` for the top-left Tactical Card anchored cleanly with the 1-row pill."""
    mon_l, mon_t, _mon_w, mon_h = monitor_rect
    s = max(0.5, float(mon_h) / 1080.0)
    x0 = int(mon_l) + int(round(TOP_LEFT_CARD_OFFSET_1080P[0] * s))
    y0 = int(mon_t) + int(round(TOP_LEFT_CARD_OFFSET_1080P[1] * s))
    return (x0, y0, x0 + int(card_size[0]), y0 + int(card_size[1]))


def shop_left_card_screen_rect(
    monitor_rect: tuple[int, int, int, int],
    card_size: tuple[int, int] = CARD_SIZE,
) -> tuple[int, int, int, int]:
    """Return `(x0, y0, x1, y1)` for the left-docked Tactical Card below Deadlock's Shop Quick Buy box."""
    mon_l, mon_t, _mon_w, mon_h = monitor_rect
    s = max(0.5, float(mon_h) / 1080.0)
    x0 = int(mon_l) + int(round(SHOP_LEFT_CARD_OFFSET_1080P[0] * s))
    y0 = int(mon_t) + int(round(SHOP_LEFT_CARD_OFFSET_1080P[1] * s))
    return (x0, y0, x0 + int(card_size[0]), y0 + int(card_size[1]))


def combat_mini_pill_screen_pos(
    monitor_rect: tuple[int, int, int, int],
) -> tuple[int, int]:
    """Return top-left `(screen_x, screen_y)` for the compact always-on combat mini-pill."""
    mon_l, mon_t, _mon_w, mon_h = monitor_rect
    s = max(0.5, float(mon_h) / 1080.0)
    return (
        int(mon_l) + int(round(MINI_PILL_OFFSET_1080P[0] * s)),
        int(mon_t) + int(round(MINI_PILL_OFFSET_1080P[1] * s)),
    )

# Warm-obsidian Anime.js / Analogue HUD palette (per-pixel RGBA)
_BG_CARD = (24, 24, 23, 244)
_BG_SURFACE = (32, 32, 30, 255)
_BORDER_OUTER = (64, 64, 60, 248)
_BORDER_DIVIDER = (46, 46, 44, 244)

_INK_WHITE = (255, 255, 255, 255)
_INK_PRIMARY = (237, 237, 236, 255)
_INK_SECONDARY = (196, 196, 190, 255)
_INK_MUTED = (138, 138, 133, 255)
_INK_TEAL = (114, 224, 196, 255)
_INK_GOLD = (217, 182, 117, 255)

_COLOR_ORANGE = (229, 139, 58, 255)
_COLOR_PURPLE = (168, 117, 245, 255)

_SLOT_THEME: dict[str, dict[str, tuple[int, int, int, int]]] = {
    "weapon": {
        "bg": (43, 32, 20, 255),
        "border": (146, 94, 45, 255),
        "text": (242, 166, 90, 255),
    },
    "vitality": {
        "bg": (22, 39, 28, 255),
        "border": (55, 118, 74, 255),
        "text": (109, 211, 140, 255),
    },
    "spirit": {
        "bg": (36, 26, 51, 255),
        "border": (110, 78, 158, 255),
        "text": (194, 155, 255, 255),
    },
}


_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_SRCCOPY = 0x00CC0020

_ICON_CACHE_LOCK = threading.Lock()


def _set_below_normal_priority() -> None:
    """Lower helper process priority on Windows so Deadlock's render/input threads always win CPU."""
    if sys.platform != "win32":
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass.restype = wintypes.BOOL
        k32.SetPriorityClass(k32.GetCurrentProcess(), _BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass


def enable_per_monitor_dpi_awareness() -> None:
    """Ensure crisp 1:1 physical pixel capture and overlay sizing on scaled Windows displays."""
    if sys.platform != "win32":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


@lru_cache(maxsize=64)
def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    """Create and cache a 2x supersampled anti-aliased rounded rectangle alpha mask."""
    w, h = size
    scale = 2
    hi = Image.new("L", (w * scale, h * scale), 0)
    d = ImageDraw.Draw(hi)
    d.rounded_rectangle(
        (0, 0, w * scale - 1, h * scale - 1),
        radius=radius * scale,
        fill=255,
    )
    return hi.resize((w, h), _RESAMPLE_LANCZOS)


def _path_mtime_ns(path_str: str | None) -> tuple[str, int]:
    if not path_str:
        return ("", 0)
    try:
        st = Path(path_str).stat()
        return (str(path_str), int(st.st_mtime_ns))
    except OSError:
        return ("", 0)


@lru_cache(maxsize=512)
def _build_cached_item_icon(
    path_str: str,
    mtime_ns: int,
    size: int,
    slot_type: str,
    initials: str,
) -> Image.Image:
    _ = mtime_ns  # participates in cache invalidation key
    theme = _SLOT_THEME.get(slot_type, _SLOT_THEME["spirit"])
    tile = Image.new("RGBA", (size, size), theme["bg"])
    loaded = False
    if path_str:
        try:
            with Image.open(path_str) as raw:
                tile = raw.convert("RGBA").resize((size, size), _RESAMPLE_LANCZOS)
            loaded = True
        except OSError:
            pass
    if not loaded:
        draw = ImageDraw.Draw(tile)
        draw_centered_text(
            draw,
            (0, 0, size, size),
            initials,
            load_font("mono_bold", max(11, size // 3)),
            theme["text"],
        )

    mask = _rounded_mask((size, size), radius=max(4, size // 8))
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(tile, (0, 0), mask)
    border_draw = ImageDraw.Draw(out, "RGBA")
    border_draw.rounded_rectangle(
        (0, 0, size - 1, size - 1),
        radius=max(4, size // 8),
        outline=theme["border"],
        width=1,
    )
    return out


def _load_item_icon(
    item_id: int,
    assets: dict[str, Any],
    size: int,
    slot_type: str,
    name: str,
) -> Image.Image:
    """Load official Deadlock shop item icon resized cleanly (cached in RAM), with monogram fallback."""
    icon_paths = assets.get("item_icon_paths") or {}
    path_str = icon_paths.get(item_id) or icon_paths.get(str(item_id))
    resolved_path, mtime_ns = _path_mtime_ns(str(path_str) if path_str else None)
    initials = "".join(part[0] for part in name.split()[:2]).upper() or "?"
    with _ICON_CACHE_LOCK:
        return _build_cached_item_icon(resolved_path, mtime_ns, int(size), str(slot_type), initials)


@lru_cache(maxsize=512)
def _build_cached_hero_icon(
    path_str: str,
    mtime_ns: int,
    size: int,
    initials: str,
) -> Image.Image:
    _ = mtime_ns
    tile = Image.new("RGBA", (size, size), (40, 42, 46, 255))
    loaded = False
    if path_str:
        try:
            with Image.open(path_str) as raw:
                tile = raw.convert("RGBA").resize((size, size), _RESAMPLE_LANCZOS)
            loaded = True
        except OSError:
            pass
    if not loaded:
        draw = ImageDraw.Draw(tile)
        draw_centered_text(
            draw,
            (0, 0, size, size),
            initials,
            load_font("mono_bold", max(9, int(round(size * 0.44)))),
            _INK_SECONDARY,
        )

    radius = max(4, size // 5)
    mask = _rounded_mask((size, size), radius=radius)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(tile, (0, 0), mask)
    border_draw = ImageDraw.Draw(out, "RGBA")
    border_draw.rounded_rectangle(
        (0, 0, size - 1, size - 1),
        radius=radius,
        outline=(68, 70, 74, 255),
        width=1,
    )
    return out


def _load_hero_icon(
    hero_id: int | None,
    assets: dict[str, Any],
    size: int,
    name: str,
) -> Image.Image:
    """Load official Deadlock hero icon resized cleanly (cached in RAM), with slate monogram fallback."""
    icon_paths = assets.get("hero_icon_paths") or {}
    path_str = None
    if hero_id is not None:
        path_str = icon_paths.get(hero_id) or icon_paths.get(str(hero_id))
    resolved_path, mtime_ns = _path_mtime_ns(str(path_str) if path_str else None)
    initials = "".join(part[0] for part in str(name or "?").split()[:2]).upper() or "?"
    with _ICON_CACHE_LOCK:
        return _build_cached_hero_icon(resolved_path, mtime_ns, int(size), initials)


def _draw_vertically_centered_left_text(
    draw: ImageDraw.ImageDraw,
    x: float,
    y0: float,
    y1: float,
    text: str,
    font: Any,
    fill: tuple[int, int, int, int],
) -> tuple[float, float, float, float]:
    """Draw left-aligned text optically centered vertically from exact glyph ink bounds."""
    bx0, by0, bx1, by1 = draw.textbbox((0, 0), text, font=font)
    draw_x = float(x) - float(bx0)
    draw_y = (float(y0) + float(y1)) / 2.0 - (float(by0) + float(by1)) / 2.0
    draw.text((draw_x, draw_y), text, font=font, fill=fill)
    return (draw_x + bx0, draw_y + by0, draw_x + bx1, draw_y + by1)


def _draw_optically_centered_pill(
    draw: ImageDraw.ImageDraw,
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
    """Draw a rounded pill whose label is optically centered from real glyph ink bounds."""
    ink_w, _, _ = measure_text(draw, text, font)
    pw = int(math.ceil(ink_w)) + pad_x * 2
    box = (float(x), float(y), float(x + pw), float(y + height))
    draw.rounded_rectangle(box, radius=radius, fill=bg, outline=border, width=1)
    ink_box = draw_centered_text(draw, box, text, font, fg)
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


@lru_cache(maxsize=32)
def _render_tier_emblem(
    tier: int,
    size: int = 18,
) -> tuple[Image.Image, tuple[float, float, float, float]]:
    """Render a distinct per-tier geometric `#` emblem (`1..4`) with pixel-ink optical centering.

    Each tier gets a distinct silhouette and escalating rim treatment (4x supersampled vector art):
    - Tier 1 (`1`): Pewter circular coin medallion
    - Tier 2 (`2`): Steel-cyan rotated 4-point diamond with inner bevel
    - Tier 3 (`3`): Amethyst pointed 6-vertex tactical hex-crest with inner keyline
    - Tier 4 (`4`): Gilded gold 8-point starburst octagram with inner circular ring
    """
    t = max(1, min(4, int(tier)))
    sz = max(14, int(size))
    ss = 4
    s_px = sz * ss
    hi = Image.new("RGBA", (s_px, s_px), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hi, "RGBA")
    cx = (s_px - 1) * 0.5
    cy = (s_px - 1) * 0.5

    if t == 1:
        pad = 1.2 * ss
        fill_c = (38, 39, 42, 255)
        rim_c = (142, 146, 152, 255)
        fg_c = (234, 235, 238, 255)
        hd.ellipse(
            (pad, pad, s_px - 1 - pad, s_px - 1 - pad),
            fill=fill_c,
            outline=rim_c,
            width=max(2, int(round(1.35 * ss))),
        )
    elif t == 2:
        pad = 0.8 * ss
        fill_c = (24, 44, 46, 255)
        rim_c = (104, 200, 198, 255)
        inner_c = (62, 134, 136, 175)
        fg_c = (240, 252, 252, 255)
        outer_pts = [(cx, pad), (s_px - 1 - pad, cy), (cx, s_px - 1 - pad), (pad, cy)]
        hd.polygon(outer_pts, fill=fill_c)
        w_rim = max(2, int(round(1.4 * ss)))
        hd.line(outer_pts + [outer_pts[0]], fill=rim_c, width=w_rim, joint="curve")
        ipad = pad + 2.3 * ss
        inner_pts = [(cx, ipad), (s_px - 1 - ipad, cy), (cx, s_px - 1 - ipad), (ipad, cy)]
        hd.line(inner_pts + [inner_pts[0]], fill=inner_c, width=max(1, int(round(0.75 * ss))))
    elif t == 3:
        fill_c = (44, 29, 58, 255)
        rim_c = (186, 140, 248, 255)
        inner_c = (128, 88, 186, 185)
        fg_c = (250, 245, 255, 255)
        r_out = s_px * 0.5 - 0.9 * ss
        hex_pts = [
            (
                cx + r_out * math.cos(math.radians(-90.0 + k * 60.0)),
                cy + r_out * math.sin(math.radians(-90.0 + k * 60.0)),
            )
            for k in range(6)
        ]
        hd.polygon(hex_pts, fill=fill_c)
        hd.line(hex_pts + [hex_pts[0]], fill=rim_c, width=max(2, int(round(1.45 * ss))), joint="curve")
        r_in = r_out - 2.2 * ss
        hex_in = [
            (
                cx + r_in * math.cos(math.radians(-90.0 + k * 60.0)),
                cy + r_in * math.sin(math.radians(-90.0 + k * 60.0)),
            )
            for k in range(6)
        ]
        hd.line(hex_in + [hex_in[0]], fill=inner_c, width=max(1, int(round(0.75 * ss))))
    else:
        fill_c = (52, 36, 15, 255)
        rim_c = (246, 196, 88, 255)
        inner_c = (206, 150, 56, 205)
        fg_c = (255, 246, 218, 255)
        r_out = s_px * 0.5 - 0.5 * ss
        r_in = r_out * 0.78
        star_pts = [
            (
                cx + (r_out if k % 2 == 0 else r_in) * math.cos(math.radians(-90.0 + k * 22.5)),
                cy + (r_out if k % 2 == 0 else r_in) * math.sin(math.radians(-90.0 + k * 22.5)),
            )
            for k in range(16)
        ]
        hd.polygon(star_pts, fill=fill_c)
        hd.line(star_pts + [star_pts[0]], fill=rim_c, width=max(2, int(round(1.35 * ss))), joint="curve")
        r_ring = r_out * 0.62
        hd.ellipse(
            (cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring),
            outline=inner_c,
            width=max(1, int(round(0.85 * ss))),
        )

    emblem = hi.resize((sz, sz), _RESAMPLE_LANCZOS)

    # Render numeral onto transparent scratch layer and optically center from actual pixel ink bounds
    font_sz = max(10, int(round(sz * 0.58)))
    f_tier = load_font("mono_bold", font_sz)
    digit = str(t)
    txt_layer = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    draw_centered_text(ImageDraw.Draw(txt_layer, "RGBA"), (0.0, 0.0, float(sz), float(sz)), digit, f_tier, fg_c)
    alpha = np.asarray(txt_layer)[:, :, 3]
    ys, xs = np.nonzero(alpha >= 64)
    if len(xs) > 0:
        target_c = (sz - 1) * 0.5
        px_cx = 0.5 * (float(xs.min()) + float(xs.max()))
        px_cy = 0.5 * (float(ys.min()) + float(ys.max()))
        dx = int(round(target_c - px_cx))
        dy = int(round(target_c - px_cy))
        if dx != 0 or dy != 0:
            shifted = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
            shifted.paste(txt_layer, (dx, dy))
            txt_layer = shifted
            alpha = np.asarray(txt_layer)[:, :, 3]
            ys, xs = np.nonzero(alpha >= 64)
        ink_box = (float(xs.min()), float(ys.min()), float(xs.max()) + 1.0, float(ys.max()) + 1.0)
    else:
        ink_box = (0.0, 0.0, float(sz), float(sz))

    emblem.alpha_composite(txt_layer, (0, 0))
    return (emblem, ink_box)


_TACTICAL_ROW_PAD_X = 8
_TACTICAL_ROW_SPECS: tuple[tuple[int, int, int, int], ...] = (
    (8, 54, 38, 7),
    (66, 48, 34, 6),
    (118, 48, 34, 6),
)


def hit_test_tactical_card_row(
    lx: float,
    ly: float,
    num_options: int = 3,
) -> int | None:
    """Return clicked/hovered option index (`0`, `1`, or `2`) inside the compact Tactical Card."""
    n = max(0, min(len(_TACTICAL_ROW_SPECS), int(num_options)))
    if n <= 0:
        return None
    x = float(lx)
    y = float(ly)
    if x < float(_TACTICAL_ROW_PAD_X) or x > float(CARD_SIZE[0] - _TACTICAL_ROW_PAD_X):
        return None
    for idx in range(n):
        ry, row_h, _, _ = _TACTICAL_ROW_SPECS[idx]
        if float(ry) <= y <= float(ry + row_h):
            return idx
    return None


def render_live_hud_card(
    rec: LiveRecommendation,
    assets: dict[str, Any],
    *,
    out_layout: dict[str, Any] | None = None,
    shop_tab_meta: dict[str, tuple[str, str]] | None = None,
    pinned_option_index: int = 0,
    hovered_option_index: int | None = None,
) -> Image.Image:
    """Render the compact `300x194` Unified-Left 3-Pick Tactical Card RGBA image at 1:1 physical pixels."""
    w, h = CARD_SIZE
    card = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    # Anti-aliased translucent obsidian card background
    fill_layer = Image.new("RGBA", (w, h), _BG_CARD)
    card_mask = _rounded_mask((w, h), radius=10)
    card.paste(fill_layer, (0, 0), card_mask)

    draw = ImageDraw.Draw(card, "RGBA")
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=10, outline=_BORDER_OUTER, width=1)

    pills_layout: list[dict[str, Any]] = []
    tier_badges_layout: list[dict[str, Any]] = []
    icon_boxes_layout: list[dict[str, Any]] = []
    row_boxes_layout: list[dict[str, Any]] = []

    f_badge_sm = load_font("mono_bold", 10)
    f_mono_sm = load_font("mono", 10)
    f_cost = load_font("mono_bold", 11)
    f_row1_title = load_font("bold", 13)
    f_row_title = load_font("bold", 12)

    eff_tab_meta = shop_tab_meta if shop_tab_meta is not None else SHOP_TAB_META
    display_options: list[RecommendedItem] = list(rec.options) if rec.options else [rec.buy_now]
    if len(display_options) == 1 and rec.next_up is not None and rec.next_up.item_id != rec.buy_now.item_id:
        display_options.append(rec.next_up)
    display_options = display_options[:3]
    pinned_idx = max(0, min(len(display_options) - 1, int(pinned_option_index)))
    hovered_idx = (
        int(hovered_option_index)
        if (hovered_option_index is not None and 0 <= int(hovered_option_index) < len(display_options))
        else None
    )
    state = rec.state
    model_lbl = rec.model_source or "Patch ML"
    hdr_r_txt = f"{model_lbl} · Shop -> #{pinned_idx + 1}" if pinned_idx > 0 else f"{model_lbl} · Buy %"

    pad = _TACTICAL_ROW_PAD_X
    rx_max = w - pad - 7

    for opt_idx, opt in enumerate(display_options):
        ry, row_h, icon_sz, row_rad = _TACTICAL_ROW_SPECS[opt_idx]
        is_prim = opt_idx == 0
        is_pinned = opt_idx == pinned_idx
        is_hovered = hovered_idx == opt_idx
        opt_theme = _SLOT_THEME.get(opt.slot_type, _SLOT_THEME["spirit"])
        tab_color_name, tab_key = eff_tab_meta.get(opt.slot_type, ("PURPLE", "5"))

        if is_pinned and is_hovered:
            row_bg = (35, 44, 41, 255)
            row_border = (114, 224, 196, 255)
        elif is_pinned:
            row_bg = (29, 36, 34, 255)
            row_border = (82, 184, 158, 255) if opt.affordable_now else (70, 150, 130, 255)
        elif is_hovered:
            row_bg = (37, 40, 39, 255)
            row_border = (96, 152, 138, 255)
        elif is_prim:
            row_bg = (33, 33, 31, 255)
            row_border = (56, 56, 52, 255)
        else:
            row_bg = (29, 29, 27, 255)
            row_border = (46, 46, 43, 255)

        row_boxes_layout.append(
            {
                "index": opt_idx,
                "item_id": int(opt.item_id),
                "box": (pad, ry, w - pad, ry + row_h),
            }
        )

        draw.rounded_rectangle(
            (pad, ry, w - pad, ry + row_h),
            radius=row_rad,
            fill=row_bg,
            outline=row_border,
            width=1,
        )
        # Left category accent stripe
        draw.rounded_rectangle(
            (pad + 3, ry + 6, pad + 5, ry + row_h - 6),
            radius=1,
            fill=opt_theme["text"],
        )

        # Official Valve Deadlock item icon
        icon_x = pad + 10
        icon_y = ry + (row_h - icon_sz) // 2
        opt_icon = _load_item_icon(opt.item_id, assets, icon_sz, opt.slot_type, opt.name)
        card.alpha_composite(opt_icon, (icon_x, icon_y))
        icon_boxes_layout.append(
            {
                "id": f"opt_{opt_idx}_icon",
                "item_id": int(opt.item_id),
                "box": (icon_x, icon_y, icon_x + icon_sz, icon_y + icon_sz),
            }
        )

        tx = icon_x + icon_sz + 8
        top_y0 = ry + (4 if is_prim else 3)
        top_y1 = top_y0 + 19

        # Top-right: ML Buy % pill + Souls cost
        rc = rx_max
        if opt.buy_prob_pct > 0.0:
            prob_txt = f"{int(round(opt.buy_prob_pct))}%"
            prob_w = int(math.ceil(measure_text(draw, prob_txt, f_badge_sm)[0])) + 10
            prob_x0 = rc - prob_w
            _draw_optically_centered_pill(
                draw,
                prob_x0,
                top_y0 + 1,
                prob_txt,
                font=f_badge_sm,
                bg=((24, 46, 42, 255) if is_prim else (36, 38, 37, 255)),
                border=((70, 152, 132, 255) if is_prim else (68, 72, 70, 255)),
                fg=(_INK_TEAL if is_prim else _INK_SECONDARY),
                pad_x=5,
                height=18,
                radius=4,
                layout_records=pills_layout,
                pill_id=("opt1_prob" if is_prim else f"alt_{opt_idx}_prob"),
            )
            rc = prob_x0 - 6

        cost_txt = f"{opt.effective_cost:,}n" if opt.upgrades_from_name else f"{opt.effective_cost:,}"
        cw, _, _ = measure_text(draw, cost_txt, f_cost)
        cost_x0 = rc - int(math.ceil(cw))
        _draw_vertically_centered_left_text(
            draw,
            cost_x0,
            top_y0,
            top_y1,
            cost_txt,
            f_cost,
            (_INK_GOLD if opt.affordable_now else _INK_SECONDARY),
        )

        # Top-left: Item Name
        title_font = f_row1_title if is_prim else f_row_title
        title_fg = _INK_WHITE if is_prim else _INK_PRIMARY
        title_str = truncate_text(draw, opt.name, title_font, max(54.0, float(cost_x0 - tx - 6)))
        _draw_vertically_centered_left_text(draw, tx, top_y0, top_y1, title_str, title_font, title_fg)

        # Bottom line: [Per-Tier Geometric `#` Emblem] [Shop Tab Pill] ... [BUY NOW / SAVE +X]
        bot_y = ry + (30 if is_prim else 26)
        tier_sz = 18
        tier_img, (tix0, tiy0, tix1, tiy1) = _render_tier_emblem(opt.tier, size=tier_sz)
        card.alpha_composite(tier_img, (tx, bot_y))
        tier_badges_layout.append(
            {
                "id": f"opt_{opt_idx}_tier",
                "tier": max(1, min(4, int(opt.tier))),
                "box": (float(tx), float(bot_y), float(tx + tier_sz), float(bot_y + tier_sz)),
                "ink_box": (float(tx) + tix0, float(bot_y) + tiy0, float(tx) + tix1, float(bot_y) + tiy1),
            }
        )

        # Right-aligned Action Status pill (`BUY NOW` / `SAVE +X` / `+X`)
        if opt.affordable_now:
            st_txt = "BUY NOW"
            st_bg = (22, 54, 47, 255)
            st_border = (76, 184, 156, 255)
            st_fg = _INK_TEAL
            st_pad_x = 6
        else:
            need = max(1, int(opt.effective_cost) - int(state.unspent_souls))
            st_txt = f"SAVE +{need:,}" if is_prim else f"+{need:,}"
            st_bg = (43, 32, 20, 255) if is_prim else (38, 31, 22, 255)
            st_border = (146, 94, 45, 255) if is_prim else (116, 82, 44, 255)
            st_fg = (242, 166, 90, 255)
            st_pad_x = 6 if is_prim else 5

        st_w = int(math.ceil(measure_text(draw, st_txt, f_badge_sm)[0])) + st_pad_x * 2
        st_x0 = rx_max - st_w
        _draw_optically_centered_pill(
            draw,
            st_x0,
            bot_y,
            st_txt,
            font=f_badge_sm,
            bg=st_bg,
            border=st_border,
            fg=st_fg,
            pad_x=st_pad_x,
            height=18,
            radius=4,
            layout_records=pills_layout,
            pill_id=("header_status" if is_prim else f"opt_{opt_idx}_status"),
        )

        # Shop Tab pill right after Tier emblem (clipped cleanly before status pill)
        tab_x0 = tx + tier_sz + 5
        raw_tab_txt = _format_tab_label(tab_color_name, tab_key)
        tab_pad_x = 5
        max_tab_ink_w = max(32.0, float(st_x0 - tab_x0 - 5 - tab_pad_x * 2))
        tab_pill_txt = truncate_text(draw, raw_tab_txt, f_badge_sm, max_tab_ink_w)
        tab_pill_id = "buy_shop_tab" if is_prim else ("next_shop_tab" if opt_idx == 1 else f"alt_{opt_idx}_shop_tab")
        _draw_optically_centered_pill(
            draw,
            tab_x0,
            bot_y,
            tab_pill_txt,
            font=f_badge_sm,
            bg=opt_theme["bg"],
            border=opt_theme["border"],
            fg=opt_theme["text"],
            pad_x=tab_pad_x,
            height=18,
            radius=4,
            layout_records=pills_layout,
            pill_id=tab_pill_id,
        )

    # --- Whisper Footer (`y = 171..194`): Gun/Spirit micro-bar + Hero & Bank ---
    foot_div_y = 171
    draw.line((pad, foot_div_y, w - pad, foot_div_y), fill=_BORDER_DIVIDER, width=1)
    foot_y0 = 173
    foot_y1 = 191

    # Left: 34x5 Gun/Spirit split micro-bar + dominant damage percentage
    bar_w, bar_h = 34, 5
    bar_x, bar_y = pad + 2, 180
    bar_layer = Image.new("RGBA", (bar_w, bar_h), (42, 42, 40, 255))
    bar_draw = ImageDraw.Draw(bar_layer)
    gun_w = max(0, min(bar_w, int(round(bar_w * (state.incoming_weapon_pct / 100.0)))))
    if gun_w > 0:
        bar_draw.rectangle((0, 0, gun_w - 1, bar_h - 1), fill=_COLOR_ORANGE)
    if bar_w - gun_w > 0:
        bar_draw.rectangle((gun_w, 0, bar_w - 1, bar_h - 1), fill=_COLOR_PURPLE)
    card.paste(bar_layer, (bar_x, bar_y), _rounded_mask((bar_w, bar_h), radius=2))

    if state.incoming_weapon_pct >= 50.0:
        dmg_txt = f"{state.incoming_weapon_pct:.0f}% Gun"
        dmg_fg = _COLOR_ORANGE
    else:
        dmg_txt = f"{state.incoming_spirit_pct:.0f}% Spi"
        dmg_fg = _COLOR_PURPLE
    dmg_x = bar_x + bar_w + 5
    dmg_w, _, _ = measure_text(draw, dmg_txt, f_mono_sm)
    _draw_vertically_centered_left_text(draw, dmg_x, foot_y0, foot_y1, dmg_txt, f_mono_sm, dmg_fg)

    # Right: [14x14 Hero Icon] Hero · Bank (plus `· #N` when F5-pinned to #2/#3)
    bank_suffix = f" · {state.unspent_souls:,}"
    pin_suffix = f" · #{pinned_idx + 1}" if pinned_idx > 0 else ""
    bank_w, _, _ = measure_text(draw, bank_suffix, f_mono_sm)
    pin_w = measure_text(draw, pin_suffix, f_badge_sm)[0] if pin_suffix else 0.0
    hero_icon_sz = 14
    left_limit = dmg_x + int(math.ceil(dmg_w)) + 8
    max_hero_w = max(32.0, float((w - pad - 2) - left_limit - hero_icon_sz - 5) - bank_w - pin_w)
    hero_label = truncate_text(draw, state.hero_name or "Hero", f_mono_sm, max_hero_w)
    hlw, _, _ = measure_text(draw, hero_label, f_mono_sm)

    total_r_w = hero_icon_sz + 5 + int(math.ceil(hlw + bank_w + pin_w))
    hero_x0 = (w - pad - 2) - total_r_w
    hero_icon = _load_hero_icon(state.hero_id, assets, hero_icon_sz, state.hero_name or "Hero")
    card.alpha_composite(hero_icon, (hero_x0, 175))
    text_x0 = hero_x0 + hero_icon_sz + 5
    hero_ink = _draw_vertically_centered_left_text(draw, text_x0, foot_y0, foot_y1, hero_label, f_mono_sm, _INK_SECONDARY)
    bank_x = text_x0 + int(math.ceil(hlw))
    _draw_vertically_centered_left_text(draw, bank_x, foot_y0, foot_y1, bank_suffix, f_mono_sm, _INK_TEAL)
    if pin_suffix:
        _draw_vertically_centered_left_text(
            draw,
            bank_x + int(math.ceil(bank_w)),
            foot_y0,
            foot_y1,
            pin_suffix,
            f_badge_sm,
            _INK_GOLD,
        )

    if out_layout is not None:
        out_layout["card_size"] = (w, h)
        out_layout["pills"] = pills_layout
        out_layout["tier_badges"] = tier_badges_layout
        out_layout["icon_boxes"] = icon_boxes_layout
        out_layout["row_boxes"] = row_boxes_layout
        out_layout["hero_badge_ink"] = hero_ink
        out_layout["pinned_option_index"] = pinned_idx
        out_layout["hovered_option_index"] = hovered_idx
        out_layout["other_options_header"] = hdr_r_txt

    return card


# ---------------------------------------------------------------------------
# In-Shop On-Screen Visual Highlighter ("Click GREEN [6]" + Item Reticle!)
# ---------------------------------------------------------------------------

_SHOP_GLOW_ACCENT: dict[str, tuple[int, int, int, int]] = {
    "weapon": (248, 178, 62, 255),
    "vitality": (122, 232, 112, 255),
    "spirit": (200, 146, 255, 255),
}


@dataclass
class ShopGuidePlan:
    """Computed on-screen highlight plan for an open Deadlock Shop frame."""

    mode: str  # "tab" | "items" | "tier_hint" | "none"
    primary_item: RecommendedItem | None = None
    secondary_item: RecommendedItem | None = None
    primary_rank: int = 1
    secondary_rank: int = 2
    tab_box: tuple[int, int, int, int] | None = None
    item_boxes: dict[int, tuple[int, int, int, int]] = field(default_factory=dict)
    tier_box: tuple[int, int, int, int] | None = None
    shop_tab_meta: dict[str, tuple[str, str]] | None = None
    alt_tab_item: RecommendedItem | None = None
    alt_tab_box: tuple[int, int, int, int] | None = None

    def signature(self) -> tuple[Any, ...]:
        """Quantized change-detection key (<= 4px jitter ignored for 0% idle DWM churn)."""
        def _q(box: tuple[int, int, int, int] | None) -> tuple[int, ...] | None:
            return tuple(v // 4 for v in box) if box is not None else None

        return (
            self.mode,
            self.primary_item.item_id if self.primary_item else None,
            self.secondary_item.item_id if self.secondary_item else None,
            self.primary_rank,
            _q(self.tab_box),
            tuple(sorted((iid, _q(b)) for iid, b in self.item_boxes.items())),
            _q(self.tier_box),
            self.secondary_rank,
            bool(self.primary_item.affordable_now) if self.primary_item else None,
            bool(self.secondary_item.affordable_now) if self.secondary_item else None,
            int(round(self.primary_item.buy_prob_pct)) if self.primary_item else None,
            int(self.primary_item.effective_cost) if self.primary_item else None,
            int(round(self.secondary_item.buy_prob_pct)) if self.secondary_item else None,
            int(self.secondary_item.effective_cost) if self.secondary_item else None,
            self.alt_tab_item.item_id if self.alt_tab_item else None,
            _q(self.alt_tab_box),
        )


def _is_shop_header_hover_blurred(
    frame: Image.Image,
    grid_box: tuple[int, int, int, int],
    h_scale: float,
) -> bool:
    """Detect Deadlock's Gaussian-blurred tab-hover preview overlay over the Shop catalog."""
    w, h = frame.size
    s = max(0.3, float(h_scale))
    gx0, gy0, gx1, gy1 = grid_box
    x0 = max(0, min(w - 2, int(round(gx0 + 40.0 * s))))
    y0 = max(0, min(h - 2, int(round(gy0 + 20.0 * s))))
    x1 = max(x0 + 2, min(w, int(round(min(gx1, gx0 + 500.0 * s)))))
    y1 = max(y0 + 2, min(h, int(round(min(gy1, gy0 + 115.0 * s)))))
    if (x1 - x0) < 16 or (y1 - y0) < 12:
        return False
    arr = np.asarray(frame.crop((x0, y0, x1, y1)).convert("RGB"), dtype=np.float32)
    luma = arr.mean(axis=2)
    sd = float(luma.std())
    if sd < 6.0:
        return False
    grad = float(np.abs(np.diff(luma, axis=1)).mean() + np.abs(np.diff(luma, axis=0)).mean())
    return grad < 2.4


def plan_shop_guide(
    detection: ShopUiDetection,
    rec: LiveRecommendation,
    matcher: IconCatalogMatcher | None,
    frame: Image.Image,
    *,
    pinned_option_index: int = 0,
    shop_tab_meta: dict[str, tuple[str, str]] | None = None,
) -> ShopGuidePlan:
    """Decide whether to highlight the category tab, exact shop item card(s), or tier quadrant."""
    if not detection.is_open:
        return ShopGuidePlan(mode="none")

    opts = list(rec.options) if rec.options else [rec.buy_now]
    if len(opts) == 1 and rec.next_up is not None and rec.next_up.item_id != opts[0].item_id:
        opts.append(rec.next_up)
    top_opts = opts[:3]
    p_idx = max(0, min(len(opts) - 1, int(pinned_option_index)))
    primary = opts[p_idx]

    secondary: RecommendedItem | None = None
    sec_rank = 2
    if not primary.affordable_now and rec.spend_now is not None and rec.spend_now.item_id != primary.item_id:
        secondary = rec.spend_now
        for idx, o in enumerate(opts):
            if o.item_id == secondary.item_id:
                sec_rank = idx + 1
                break
    else:
        for idx, o in enumerate(opts):
            if o.item_id != primary.item_id:
                secondary = o
                sec_rank = idx + 1
                break

    hover_blurred = _is_shop_header_hover_blurred(frame, detection.grid_box, detection.h_scale)

    # When the player is on a different color category tab (`weapon`/`vitality`/`spirit` != `primary.slot_type`):
    # - During Deadlock's Gaussian-blurred tab-hover preview, point directly at `#1`'s bookmark tab instead
    #   of flashing a misaligned `tier_hint` box over blurred cards.
    # - If not explicitly pinned to another option via F5 (`p_idx == 0`) AND at least one Top-3 option belongs
    #   to `detection.active_tab` (e.g. player clicked GREEN directly to buy #2 SPEND NOW Healbane), locate and
    #   highlight that tab's Top-3 option(s) directly with their true #2/#3 rank badges AND attach a simultaneous
    #   `alt_tab_item` / `alt_tab_box` bookmark callout pointing at `#1`'s color tab!
    # - Otherwise (active tab holds none of Top-3, or user explicitly pinned another option via F5), take the
    #   0ms fast-path (zero icon search) pointing directly at `primary`'s bookmark tab!
    if detection.active_tab in ("weapon", "vitality", "spirit") and detection.active_tab != primary.slot_type:
        if hover_blurred and primary.slot_type in detection.tab_boxes:
            return ShopGuidePlan(
                mode="tab",
                primary_item=primary,
                secondary_item=secondary,
                primary_rank=p_idx + 1,
                secondary_rank=sec_rank,
                tab_box=detection.tab_boxes[primary.slot_type],
                shop_tab_meta=shop_tab_meta,
            )
        tab_matches = (
            [(idx + 1, o) for idx, o in enumerate(top_opts) if o.slot_type == detection.active_tab]
            if p_idx == 0
            else []
        )
        alt_box = detection.tab_boxes.get(primary.slot_type) if p_idx == 0 else None
        alt_item = primary if (p_idx == 0 and alt_box is not None) else None
        if tab_matches:
            if (
                len(tab_matches) >= 2
                and not primary.affordable_now
                and rec.spend_now is not None
                and tab_matches[0][1].item_id != rec.spend_now.item_id
                and any(o.item_id == rec.spend_now.item_id for _, o in tab_matches)
            ):
                tab_matches.sort(
                    key=lambda pair: (0 if pair[1].item_id == rec.spend_now.item_id else 1, pair[0])
                )
            tab_targets = tab_matches[:2]
            found_raw = (
                matcher.locate_shop_items(
                    frame,
                    [o.item_id for _, o in tab_targets],
                    detection.grid_box,
                    h_scale=detection.h_scale,
                )
                if matcher is not None
                else {}
            )
            item_boxes = {iid: (b[0], b[1], b[2], b[3]) for iid, b in found_raw.items()}
            found_matches = [(rank, o) for rank, o in tab_targets if o.item_id in item_boxes]
            if found_matches:
                t_prim_rank, t_prim = found_matches[0]
                t_sec_rank, t_sec = found_matches[1] if len(found_matches) >= 2 else (2, None)
                return ShopGuidePlan(
                    mode="items",
                    primary_item=t_prim,
                    secondary_item=t_sec,
                    primary_rank=t_prim_rank,
                    secondary_rank=t_sec_rank,
                    item_boxes=item_boxes,
                    shop_tab_meta=shop_tab_meta,
                    alt_tab_item=alt_item,
                    alt_tab_box=alt_box,
                )
            if hover_blurred:
                return ShopGuidePlan(mode="none")
            t_prim_rank, t_prim = tab_targets[0]
            t_sec_rank, t_sec = tab_targets[1] if len(tab_targets) >= 2 else (2, None)
            tier_box = estimate_shop_tier_quadrant_box(
                detection.grid_box, t_prim.slot_type, t_prim.tier, detection.h_scale
            )
            return ShopGuidePlan(
                mode="tier_hint",
                primary_item=t_prim,
                secondary_item=t_sec,
                primary_rank=t_prim_rank,
                secondary_rank=t_sec_rank,
                tier_box=tier_box,
                shop_tab_meta=shop_tab_meta,
                alt_tab_item=alt_item,
                alt_tab_box=alt_box,
            )

        if primary.slot_type in detection.tab_boxes:
            return ShopGuidePlan(
                mode="tab",
                primary_item=primary,
                secondary_item=secondary,
                primary_rank=p_idx + 1,
                secondary_rank=sec_rank,
                tab_box=detection.tab_boxes[primary.slot_type],
                shop_tab_meta=shop_tab_meta,
            )

    # On a specific category tab, search primary + the best other Top-3 item on that same tab;
    # on `other` (Builds/All Items), search primary + overall secondary (`spend_now` or next option)
    # so items already inside the player's Build highlight directly!
    search_secondary = secondary
    search_sec_rank = sec_rank
    if detection.active_tab in ("weapon", "vitality", "spirit"):
        if search_secondary is None or search_secondary.slot_type != detection.active_tab:
            search_secondary = None
            for idx, o in enumerate(top_opts):
                if o.item_id != primary.item_id and o.slot_type == detection.active_tab:
                    search_secondary = o
                    search_sec_rank = idx + 1
                    break

    target_ids: list[int] = [primary.item_id]
    if search_secondary is not None:
        target_ids.append(search_secondary.item_id)

    found_raw = (
        matcher.locate_shop_items(frame, target_ids, detection.grid_box, h_scale=detection.h_scale)
        if matcher is not None
        else {}
    )
    item_boxes = {iid: (b[0], b[1], b[2], b[3]) for iid, b in found_raw.items()}

    # Case 1: Primary item is visible right now in `#ShopModListsContainer` -> highlight exact item card(s)!
    if primary.item_id in item_boxes:
        return ShopGuidePlan(
            mode="items",
            primary_item=primary,
            secondary_item=(
                search_secondary if (search_secondary and search_secondary.item_id in item_boxes) else None
            ),
            primary_rank=p_idx + 1,
            secondary_rank=search_sec_rank,
            item_boxes=item_boxes,
            shop_tab_meta=shop_tab_meta,
        )

    # Case 2: Player is on a different tab -> point right at the Weapon/Vitality/Spirit bookmark tab!
    if detection.active_tab != primary.slot_type and primary.slot_type in detection.tab_boxes:
        return ShopGuidePlan(
            mode="tab",
            primary_item=primary,
            secondary_item=secondary,
            primary_rank=p_idx + 1,
            secondary_rank=sec_rank,
            tab_box=detection.tab_boxes[primary.slot_type],
            shop_tab_meta=shop_tab_meta,
        )

    # Case 3: Already on primary's color tab (or icon occluded/scrolled) -> highlight exact Tier quadrant!
    if hover_blurred:
        return ShopGuidePlan(mode="none")
    tier_box = estimate_shop_tier_quadrant_box(
        detection.grid_box, primary.slot_type, primary.tier, detection.h_scale
    )
    return ShopGuidePlan(
        mode="tier_hint",
        primary_item=primary,
        secondary_item=secondary,
        primary_rank=p_idx + 1,
        secondary_rank=sec_rank,
        tier_box=tier_box,
        shop_tab_meta=shop_tab_meta,
    )


BUY_FLASH_PULSES_PER_BURST: int = 4
BUY_FLASH_PULSE_PERIOD_S: float = 0.36
BUY_FLASH_REPEAT_INTERVAL_S: float = 10.0
_BUY_FLASH_QUANT_STEPS: int = 4


def _lerp_rgba(
    c0: tuple[int, int, int, int],
    c1: tuple[int, int, int, int],
    t: float,
) -> tuple[int, int, int, int]:
    k = max(0.0, min(1.0, float(t)))
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * k)),
        int(round(c0[1] + (c1[1] - c0[1]) * k)),
        int(round(c0[2] + (c1[2] - c0[2]) * k)),
        int(round(c0[3] + (c1[3] - c0[3]) * k)),
    )


def compute_buy_now_flash_phase(
    elapsed_s: float,
    *,
    pulses: int = BUY_FLASH_PULSES_PER_BURST,
    pulse_period_s: float = BUY_FLASH_PULSE_PERIOD_S,
    repeat_interval_s: float = BUY_FLASH_REPEAT_INTERVAL_S,
) -> tuple[float, bool]:
    """Return `(flash_phase_0_to_1, is_burst_active)` for the Combat Mini-Pill buy reminder.

    Fires `pulses` crisp raised-cosine pulses (`~180ms` rise + `~180ms` settle each), then
    settles cleanly to `(0.0, False)` (`0%` animation work) until `repeat_interval_s` elapses.
    """
    t = max(0.0, float(elapsed_s))
    p_count = max(1, int(pulses))
    p_period = max(0.05, float(pulse_period_s))
    burst_dur = float(p_count) * p_period
    cycle = max(burst_dur, float(repeat_interval_s))
    in_cycle = t % cycle
    if in_cycle >= burst_dur:
        return (0.0, False)
    u = (in_cycle % p_period) / p_period
    phase = 0.5 * (1.0 - math.cos(2.0 * math.pi * u))
    return (float(phase), True)


def render_combat_mini_pill(
    rec: LiveRecommendation,
    assets: dict[str, Any],
    *,
    shop_tab_meta: dict[str, tuple[str, str]] | None = None,
    pinned_option_index: int = 0,
    flash_phase: float = 0.0,
    out_layout: dict[str, Any] | None = None,
) -> Image.Image:
    """Render the collapsed single-row `300x70` top-left card matching Row #1 of the Tactical Card."""
    w, h = MINI_PILL_SIZE
    eff_tab_meta = shop_tab_meta if shop_tab_meta is not None else SHOP_TAB_META
    opts: list[RecommendedItem] = list(rec.options[:3]) if rec.options else [rec.buy_now]
    idx = pinned_option_index if 0 <= int(pinned_option_index) < len(opts) else 0
    target = opts[idx]
    slot_theme = _SLOT_THEME.get(target.slot_type, _SLOT_THEME["spirit"])
    tab_color_name, tab_key = eff_tab_meta.get(target.slot_type, ("PURPLE", ""))
    fp = max(0.0, min(1.0, float(flash_phase))) if target.affordable_now else 0.0

    # Outer card shell — exact same 300px width, radius=10, and pad=8 as `render_live_hud_card`
    bg_fill = _lerp_rgba(_BG_CARD, (26, 104, 88, 252), fp) if target.affordable_now else _BG_CARD
    pill = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    fill_layer = Image.new("RGBA", (w, h), bg_fill)
    pill.paste(fill_layer, (0, 0), _rounded_mask((w, h), radius=10))
    draw = ImageDraw.Draw(pill, "RGBA")

    if target.affordable_now:
        outer_bd = _lerp_rgba((72, 176, 150, 255), (182, 255, 236, 255), fp)
        draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=10, outline=outer_bd, width=2)
        if fp >= 0.35:
            spec_a = int(round(205.0 * fp))
            draw.rounded_rectangle((1, 1, w - 2, h - 2), radius=9, outline=(236, 255, 250, spec_a), width=1)
    else:
        draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=10, outline=_BORDER_OUTER, width=1)

    pad = _TACTICAL_ROW_PAD_X
    ry, row_h, icon_sz, row_rad = _TACTICAL_ROW_SPECS[0]  # (8, 54, 38, 7)
    rx_max = w - pad - 7

    if target.affordable_now:
        row_bg = _lerp_rgba((29, 36, 34, 255), (24, 92, 78, 255), fp)
        row_border = _lerp_rgba((82, 184, 158, 255), (172, 255, 232, 255), fp)
    else:
        row_bg = (29, 36, 34, 255)
        row_border = (70, 150, 130, 255)

    draw.rounded_rectangle(
        (pad, ry, w - pad, ry + row_h),
        radius=row_rad,
        fill=row_bg,
        outline=row_border,
        width=1,
    )
    # Left category accent stripe
    stripe_col = _lerp_rgba(slot_theme["text"], (220, 255, 246, 255), 0.5 * fp) if fp > 0.0 else slot_theme["text"]
    draw.rounded_rectangle(
        (pad + 3, ry + 6, pad + 5, ry + row_h - 6),
        radius=1,
        fill=stripe_col,
    )

    # Official Valve Deadlock item icon (38x38, exact same coordinate as Row #1)
    icon_x = pad + 10
    icon_y = ry + (row_h - icon_sz) // 2
    icon_img = _load_item_icon(target.item_id, assets, icon_sz, target.slot_type, target.name)
    pill.alpha_composite(icon_img, (icon_x, icon_y))
    if target.affordable_now and fp >= 0.35:
        draw.rounded_rectangle(
            (icon_x - 1, icon_y - 1, icon_x + icon_sz, icon_y + icon_sz),
            radius=6,
            outline=(168, 255, 230, int(round(225.0 * fp))),
            width=1,
        )

    f_badge_sm = load_font("mono_bold", 10)
    f_cost = load_font("mono_bold", 11)
    f_row1_title = load_font("bold", 13)
    pills_layout: list[dict[str, Any]] = []

    tx = icon_x + icon_sz + 8
    top_y0 = ry + 4
    top_y1 = top_y0 + 19

    # Top-right: ML Buy % pill + Souls cost
    rc = rx_max
    if target.buy_prob_pct > 0.0:
        prob_txt = f"{int(round(target.buy_prob_pct))}%"
        prob_w = int(math.ceil(measure_text(draw, prob_txt, f_badge_sm)[0])) + 10
        prob_x0 = rc - prob_w
        p_bg = _lerp_rgba((24, 46, 42, 255), (20, 72, 62, 255), fp) if fp > 0.0 else (24, 46, 42, 255)
        p_bd = _lerp_rgba((70, 152, 132, 255), (168, 255, 230, 255), fp) if fp > 0.0 else (70, 152, 132, 255)
        p_fg = _lerp_rgba(_INK_TEAL, (236, 255, 248, 255), fp) if fp > 0.0 else _INK_TEAL
        _draw_optically_centered_pill(
            draw,
            prob_x0,
            top_y0 + 1,
            prob_txt,
            font=f_badge_sm,
            bg=p_bg,
            border=p_bd,
            fg=p_fg,
            pad_x=5,
            height=18,
            radius=4,
            layout_records=pills_layout,
            pill_id="mini_prob",
        )
        rc = prob_x0 - 6

    cost_txt = f"{target.effective_cost:,}n" if target.upgrades_from_name else f"{target.effective_cost:,}"
    cw, _, _ = measure_text(draw, cost_txt, f_cost)
    cost_x0 = rc - int(math.ceil(cw))
    cost_col = (
        _lerp_rgba(_INK_GOLD, (255, 246, 198, 255), fp)
        if target.affordable_now
        else _INK_SECONDARY
    )
    _draw_vertically_centered_left_text(draw, cost_x0, top_y0, top_y1, cost_txt, f_cost, cost_col)

    # Top-left: Item Name
    title_str = truncate_text(draw, target.name, f_row1_title, max(54.0, float(cost_x0 - tx - 6)))
    _draw_vertically_centered_left_text(draw, tx, top_y0, top_y1, title_str, f_row1_title, _INK_WHITE)

    # Bottom line: [Per-Tier Geometric `#` Emblem] [Shop Tab Color Pill] ... [BUY NOW / SAVE +X]
    bot_y = ry + 30
    tier_sz = 18
    tier_img, _ = _render_tier_emblem(target.tier, size=tier_sz)
    pill.alpha_composite(tier_img, (tx, bot_y))

    if target.affordable_now:
        status_txt = "BUY NOW"
        st_bg = _lerp_rgba((22, 54, 47, 255), (98, 246, 208, 255), fp)
        st_border = _lerp_rgba((76, 184, 156, 255), (235, 255, 248, 255), fp)
        st_fg = _lerp_rgba(_INK_TEAL, (12, 26, 22, 255), fp)
        st_pad_x = 6
    else:
        deficit = max(1, int(target.effective_cost) - int(rec.state.unspent_souls))
        status_txt = f"SAVE +{deficit:,}"
        st_bg = (43, 32, 20, 255)
        st_border = (146, 94, 45, 255)
        st_fg = (242, 166, 90, 255)
        st_pad_x = 6

    st_w = int(math.ceil(measure_text(draw, status_txt, f_badge_sm)[0])) + st_pad_x * 2
    st_x0 = rx_max - st_w
    _draw_optically_centered_pill(
        draw,
        st_x0,
        bot_y,
        status_txt,
        font=f_badge_sm,
        bg=st_bg,
        border=st_border,
        fg=st_fg,
        pad_x=st_pad_x,
        height=18,
        radius=4,
        layout_records=pills_layout,
        pill_id="mini_status",
    )

    tab_x0 = tx + tier_sz + 5
    raw_tab_txt = _format_tab_label(tab_color_name, tab_key)
    tab_pad_x = 5
    max_tab_ink_w = max(32.0, float(st_x0 - tab_x0 - 5 - tab_pad_x * 2))
    tab_pill_txt = truncate_text(draw, raw_tab_txt, f_badge_sm, max_tab_ink_w)
    tab_fg = _lerp_rgba(slot_theme["text"], (236, 255, 248, 255), 0.45 * fp) if fp > 0.0 else slot_theme["text"]
    _draw_optically_centered_pill(
        draw,
        tab_x0,
        bot_y,
        tab_pill_txt,
        font=f_badge_sm,
        bg=slot_theme["bg"],
        border=slot_theme["border"],
        fg=tab_fg,
        pad_x=tab_pad_x,
        height=18,
        radius=4,
        layout_records=pills_layout,
        pill_id="mini_shop_tab",
    )

    if out_layout is not None:
        out_layout["size"] = MINI_PILL_SIZE
        out_layout["pills"] = pills_layout
        out_layout["target_item_id"] = int(target.item_id)
        out_layout["affordable_now"] = bool(target.affordable_now)
        out_layout["status_text"] = status_txt
        out_layout["flash_phase"] = fp
    return pill


def _rects_overlap(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
    pad: int = 6,
) -> bool:
    return not (
        (a[2] + pad) <= b[0]
        or (b[2] + pad) <= a[0]
        or (a[3] + pad) <= b[1]
        or (b[3] + pad) <= a[1]
    )


def _draw_glow_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    accent: tuple[int, int, int, int],
    *,
    radius: int = 8,
    width: int = 3,
) -> None:
    x0, y0, x1, y1 = box
    r, g, b, _ = accent
    # Soft outer glow rings + crisp bright border + inner white specular keyline
    draw.rounded_rectangle((x0 - 5, y0 - 5, x1 + 5, y1 + 5), radius=radius + 4, outline=(r, g, b, 55), width=3)
    draw.rounded_rectangle((x0 - 2, y0 - 2, x1 + 2, y1 + 2), radius=radius + 2, outline=(r, g, b, 130), width=2)
    draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, outline=accent, width=width)
    draw.rounded_rectangle((x0 + width, y0 + width, x1 - width, y1 - width), radius=max(2, radius - 2), outline=(255, 255, 255, 115), width=1)


def render_shop_guide_overlay(
    plan: ShopGuidePlan,
    *,
    monitor_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    avoid_rect: tuple[int, int, int, int] | None = None,
    out_layout: dict[str, Any] | None = None,
) -> tuple[Image.Image, int, int] | None:
    """Render a compact, tight-cropped RGBA click-through shop highlight overlay `(img, screen_x, screen_y)`."""
    if plan.mode == "none" or plan.primary_item is None:
        return None

    mon_l, mon_t, mon_w, mon_h = monitor_rect
    mon_r = mon_l + mon_w
    mon_b = mon_t + mon_h

    primary = plan.primary_item
    secondary = plan.secondary_item
    eff_tab_meta = plan.shop_tab_meta if plan.shop_tab_meta is not None else SHOP_TAB_META
    tab_color_name, tab_key = eff_tab_meta.get(primary.slot_type, ("PURPLE", "5"))
    slot_theme = _SLOT_THEME.get(primary.slot_type, _SLOT_THEME["spirit"])
    accent = _SHOP_GLOW_ACCENT.get(primary.slot_type, _INK_TEAL)

    f_badge = load_font("mono_bold", 11)
    f_badge_sm = load_font("mono_bold", 10)
    f_title = load_font("bold", 14)
    f_mono = load_font("mono", 11)
    f_mono_bold = load_font("mono_bold", 12)
    pills_layout: list[dict[str, Any]] = []

    # --- Mode A: Bookmark Tab Callout ("CLICK GREEN [6]") ---
    if plan.mode == "tab" and plan.tab_box is not None:
        tx0, ty0, tx1, ty1 = plan.tab_box
        # Convert frame-relative coordinates to screen coordinates
        stx0, sty0, stx1, sty1 = mon_l + tx0, mon_t + ty0, mon_l + tx1, mon_t + ty1
        has_sec = secondary is not None
        callout_w = 304
        callout_h = 88 if has_sec else 68
        arrow_gap = 14
        tab_cy = (sty0 + sty1) // 2

        place_left = (stx0 - arrow_gap - callout_w) >= (mon_l + 8)
        if place_left:
            cx0 = stx0 - arrow_gap - callout_w
            cx1 = cx0 + callout_w
        else:
            cx0 = min(mon_r - callout_w - 8, stx1 + arrow_gap)
            cx1 = cx0 + callout_w
        cy0 = max(mon_t + 8, min(mon_b - callout_h - 8, tab_cy - callout_h // 2))
        cy1 = cy0 + callout_h
        if avoid_rect is not None and place_left and _rects_overlap((cx0, cy0, cx1, cy1), avoid_rect, pad=8):
            place_left = False
            cx0 = min(mon_r - callout_w - 8, stx1 + arrow_gap)
            cx1 = cx0 + callout_w

        pad = 12
        ov_x0 = max(mon_l, min(stx0, cx0) - pad)
        ov_y0 = max(mon_t, min(sty0, cy0) - pad)
        ov_x1 = min(mon_r, max(stx1, cx1) + pad)
        ov_y1 = min(mon_b, max(sty1, cy1) + pad)
        ow, oh = max(1, ov_x1 - ov_x0), max(1, ov_y1 - ov_y0)

        canvas = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas, "RGBA")

        # Local coordinates inside tight overlay canvas
        lt = (stx0 - ov_x0, sty0 - ov_y0, stx1 - ov_x0, sty1 - ov_y0)
        lc = (cx0 - ov_x0, cy0 - ov_y0, cx1 - ov_x0, cy1 - ov_y0)

        _draw_glow_rect(draw, lt, accent, radius=8, width=3)

        # Callout card background
        draw.rounded_rectangle(lc, radius=8, fill=(22, 22, 21, 246), outline=accent, width=2)

        # Pointer triangle connecting callout card cleanly to the target bookmark tab
        ptr_y = max(lc[1] + 14, min(lc[3] - 14, tab_cy - ov_y0))
        if place_left:
            tri = [(lc[2] - 1, ptr_y - 8), (lc[2] - 1, ptr_y + 8), (lt[0] - 4, ptr_y)]
        else:
            tri = [(lc[0] + 1, ptr_y - 8), (lc[0] + 1, ptr_y + 8), (lt[2] + 4, ptr_y)]
        draw.polygon(tri, fill=accent)

        # Row 1: Action pill (`CLICK GREEN`) + Probability pill (`50%`)
        action_txt = f"CLICK {_format_tab_label(tab_color_name, tab_key)}"
        _draw_optically_centered_pill(
            draw,
            lc[0] + 10,
            lc[1] + 9,
            action_txt,
            font=f_badge,
            bg=slot_theme["bg"],
            border=accent,
            fg=slot_theme["text"],
            pad_x=8,
            height=22,
            radius=5,
            layout_records=pills_layout,
            pill_id="shop_tab_action",
        )
        if primary.buy_prob_pct > 0.0:
            ptxt = f"{int(round(primary.buy_prob_pct))}%"
            pw_est = int(math.ceil(measure_text(draw, ptxt, f_badge)[0])) + 14
            _draw_optically_centered_pill(
                draw,
                lc[2] - 10 - pw_est,
                lc[1] + 10,
                ptxt,
                font=f_badge,
                bg=(24, 46, 42, 255),
                border=(70, 152, 132, 255),
                fg=_INK_TEAL,
                pad_x=7,
                height=20,
                radius=4,
                layout_records=pills_layout,
                pill_id="shop_tab_prob",
            )

        # Row 2: Target item name + Tier + Cost
        cost_txt = f"{primary.effective_cost:,}"
        cw, _, _ = measure_text(draw, cost_txt, f_mono_bold)
        _draw_vertically_centered_left_text(
            draw, lc[2] - 10 - int(math.ceil(cw)), lc[1] + 38, lc[1] + 58, cost_txt, f_mono_bold, _INK_GOLD
        )
        iname = truncate_text(
            draw,
            f"#{plan.primary_rank} {primary.name} (T{primary.tier})",
            f_title,
            max(70.0, (lc[2] - 10 - int(math.ceil(cw)) - 8) - (lc[0] + 10)),
        )
        _draw_vertically_centered_left_text(draw, lc[0] + 10, lc[1] + 38, lc[1] + 58, iname, f_title, _INK_WHITE)

        if has_sec and secondary is not None:
            f_sec_mono = load_font("mono", 10)
            sec_verb = "SPEND" if ((not primary.affordable_now) and secondary.affordable_now) else "ALT"
            sec_line = truncate_text(
                draw,
                f"F5 · #{plan.secondary_rank} {sec_verb}: {secondary.name} ({secondary.effective_cost:,})",
                f_sec_mono,
                float(callout_w - 20),
            )
            _draw_vertically_centered_left_text(
                draw, lc[0] + 10, lc[1] + 62, lc[1] + 80, sec_line, f_sec_mono, _INK_TEAL
            )

        if out_layout is not None:
            out_layout["mode"] = "tab"
            out_layout["overlay_rect"] = (ov_x0, ov_y0, ow, oh)
            out_layout["pills"] = pills_layout
        return (canvas, ov_x0, ov_y0)

    # Optional simultaneous `#1` bookmark-tab callout when Mode B / Mode C highlights `#2/#3` on another tab
    alt_spec: dict[str, Any] | None = None
    if plan.alt_tab_item is not None and plan.alt_tab_box is not None and plan.mode in ("items", "tier_hint"):
        atx0, aty0, atx1, aty1 = plan.alt_tab_box
        satx0, saty0, satx1, saty1 = mon_l + atx0, mon_t + aty0, mon_l + atx1, mon_t + aty1
        alt_item = plan.alt_tab_item
        alt_color, alt_key = eff_tab_meta.get(alt_item.slot_type, ("PURPLE", "5"))
        alt_theme = _SLOT_THEME.get(alt_item.slot_type, _SLOT_THEME["spirit"])
        alt_accent = _SHOP_GLOW_ACCENT.get(alt_item.slot_type, _INK_TEAL)
        tmp_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        pct_part = f" {int(round(alt_item.buy_prob_pct))}%" if alt_item.buy_prob_pct > 0.0 else ""
        prefix = f"CLICK {_format_tab_label(alt_color, alt_key)} · #1 "
        avail_left = max(140.0, float((satx0 - 14) - (mon_l + 8)))
        prefix_w = measure_text(tmp_draw, prefix + pct_part, f_badge)[0]
        max_name_w = max(56.0, min(150.0, avail_left - prefix_w - 20.0))
        alt_name = truncate_text(tmp_draw, alt_item.name, f_badge, max_name_w)
        alt_lbl = f"{prefix}{alt_name}{pct_part}"
        alt_pill_h = 24
        alt_pw = int(math.ceil(measure_text(tmp_draw, alt_lbl, f_badge)[0])) + 16
        alt_tab_cy = (saty0 + saty1) // 2
        alt_place_left = (satx0 - 12 - alt_pw) >= (mon_l + 8)
        if alt_place_left:
            apx0 = satx0 - 12 - alt_pw
        else:
            apx0 = min(mon_r - alt_pw - 8, satx1 + 12)
        apx1 = apx0 + alt_pw
        apy0 = max(mon_t + 8, min(mon_b - alt_pill_h - 8, alt_tab_cy - alt_pill_h // 2))
        apy1 = apy0 + alt_pill_h
        if avoid_rect is not None and alt_place_left and _rects_overlap((apx0, apy0, apx1, apy1), avoid_rect, pad=6):
            apy0 = min(mon_b - alt_pill_h - 8, int(avoid_rect[3]) + 8)
            apy1 = apy0 + alt_pill_h
        alt_spec = {
            "tab_sbox": (satx0, saty0, satx1, saty1),
            "pill_sbox": (apx0, apy0, apx1, apy1),
            "tab_cy": alt_tab_cy,
            "place_left": alt_place_left,
            "label": alt_lbl,
            "pill_h": alt_pill_h,
            "theme": alt_theme,
            "accent": alt_accent,
        }

    def _draw_alt_tab_callout(
        draw: ImageDraw.ImageDraw,
        spec: dict[str, Any],
        ov_x0: int,
        ov_y0: int,
    ) -> None:
        satx0, saty0, satx1, saty1 = spec["tab_sbox"]
        apx0, apy0, apx1, apy1 = spec["pill_sbox"]
        lat_box = (satx0 - ov_x0, saty0 - ov_y0, satx1 - ov_x0, saty1 - ov_y0)
        lapx0, lapy0 = apx0 - ov_x0, apy0 - ov_y0
        lapx1, lapy1 = apx1 - ov_x0, apy1 - ov_y0
        a_accent = spec["accent"]
        a_theme = spec["theme"]
        _draw_glow_rect(draw, lat_box, a_accent, radius=8, width=3)
        pill_cy = (lapy0 + lapy1) // 2
        tab_cy_l = max(lat_box[1] + 6, min(lat_box[3] - 6, spec["tab_cy"] - ov_y0))
        if abs(pill_cy - tab_cy_l) > 14 and spec["place_left"]:
            elbow_x = lapx1 + max(4, (lat_box[0] - lapx1) // 2)
            draw.line((lapx1 - 1, pill_cy, elbow_x, pill_cy), fill=a_accent, width=2)
            draw.line((elbow_x, pill_cy, elbow_x, tab_cy_l), fill=a_accent, width=2)
            tri = [(elbow_x - 1, tab_cy_l - 5), (elbow_x - 1, tab_cy_l + 5), (lat_box[0] - 2, tab_cy_l)]
            draw.polygon(tri, fill=a_accent)
        else:
            ptr_y = max(lapy0 + 6, min(lapy1 - 6, spec["tab_cy"] - ov_y0))
            if spec["place_left"]:
                tri = [(lapx1 - 1, ptr_y - 6), (lapx1 - 1, ptr_y + 6), (lat_box[0] - 4, ptr_y)]
            else:
                tri = [(lapx0 + 1, ptr_y - 6), (lapx0 + 1, ptr_y + 6), (lat_box[2] + 4, ptr_y)]
            draw.polygon(tri, fill=a_accent)
        _draw_optically_centered_pill(
            draw,
            lapx0,
            lapy0,
            spec["label"],
            font=f_badge,
            bg=a_theme["bg"],
            border=a_accent,
            fg=a_theme["text"],
            pad_x=8,
            height=spec["pill_h"],
            radius=5,
            layout_records=pills_layout,
            pill_id="shop_alt_tab",
        )

    # --- Mode B: Exact Item Card Reticle(s) ---
    if plan.mode == "items" and primary.item_id in plan.item_boxes:
        items_to_draw: list[tuple[RecommendedItem, int, bool, tuple[int, int, int, int]]] = []
        pb = plan.item_boxes[primary.item_id]
        items_to_draw.append((primary, plan.primary_rank, True, (mon_l + pb[0], mon_t + pb[1], mon_l + pb[2], mon_t + pb[3])))
        if secondary is not None and secondary.item_id in plan.item_boxes:
            sb = plan.item_boxes[secondary.item_id]
            items_to_draw.append((secondary, plan.secondary_rank, False, (mon_l + sb[0], mon_t + sb[1], mon_l + sb[2], mon_t + sb[3])))

        pad_x = 18
        pad_top = 18
        pad_bot = 18
        ov_x0 = max(mon_l, min(b[0] for _, _, _, b in items_to_draw) - pad_x)
        ov_y0 = max(mon_t, min(b[1] for _, _, _, b in items_to_draw) - pad_top)
        ov_x1 = min(mon_r, max(b[2] for _, _, _, b in items_to_draw) + pad_x)
        ov_y1 = min(mon_b, max(b[3] for _, _, _, b in items_to_draw) + pad_bot)
        if alt_spec is not None:
            t_b = alt_spec["tab_sbox"]
            p_b = alt_spec["pill_sbox"]
            ov_x0 = max(mon_l, min(ov_x0, t_b[0] - 10, p_b[0] - 8))
            ov_y0 = max(mon_t, min(ov_y0, t_b[1] - 10, p_b[1] - 8))
            ov_x1 = min(mon_r, max(ov_x1, t_b[2] + 10, p_b[2] + 8))
            ov_y1 = min(mon_b, max(ov_y1, t_b[3] + 10, p_b[3] + 8))
        ow, oh = max(1, ov_x1 - ov_x0), max(1, ov_y1 - ov_y0)

        canvas = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas, "RGBA")

        local_boxes = [
            (sbox[0] - ov_x0, sbox[1] - ov_y0, sbox[2] - ov_x0, sbox[3] - ov_y0)
            for _, _, _, sbox in items_to_draw
        ]
        item_accents: list[tuple[int, int, int, int]] = []
        for (item, _rank_num, is_prim, _sbox), lb in zip(items_to_draw, local_boxes):
            if is_prim:
                i_accent = _INK_TEAL if item.affordable_now else accent
            else:
                i_accent = _INK_TEAL if item.affordable_now else (242, 166, 90, 255)
            item_accents.append(i_accent)
            _draw_glow_rect(draw, lb, i_accent, radius=7, width=(3 if is_prim else 2))

        for (item, rank_num, is_prim, _sbox), lb, i_accent in zip(
            items_to_draw, local_boxes, item_accents
        ):
            # Simplified badge tucked neatly inside top-left of the item card (never blocks neighboring item names)
            verb = "BUY" if item.affordable_now else "SAVE"
            lbl = f"{verb} #{rank_num}"
            font_use = f_badge_sm
            pill_h = 18
            pad_x_pill = 5
            pw_est = int(math.ceil(measure_text(draw, lbl, font_use)[0])) + pad_x_pill * 2
            px = max(2, min(ow - pw_est - 2, lb[0] + 4))
            py = max(2, min(oh - pill_h - 2, lb[1] + 4))
            _draw_optically_centered_pill(
                draw,
                px,
                py,
                lbl,
                font=font_use,
                bg=(16, 18, 18, 248),
                border=i_accent,
                fg=i_accent,
                pad_x=pad_x_pill,
                height=pill_h,
                radius=4,
                layout_records=pills_layout,
                pill_id=("shop_item_primary" if is_prim else "shop_item_secondary"),
            )

        if alt_spec is not None:
            _draw_alt_tab_callout(draw, alt_spec, ov_x0, ov_y0)

        if out_layout is not None:
            out_layout["mode"] = "items"
            out_layout["overlay_rect"] = (ov_x0, ov_y0, ow, oh)
            out_layout["pills"] = pills_layout
        return (canvas, ov_x0, ov_y0)

    # --- Mode C: Tier Quadrant Hint (already on right tab, icon occluded/scrolled) ---
    if plan.mode == "tier_hint" and plan.tier_box is not None:
        qx0, qy0, qx1, qy1 = plan.tier_box
        sqx0, sqy0, sqx1, sqy1 = mon_l + qx0, mon_t + qy0, mon_l + qx1, mon_t + qy1
        ov_x0 = max(mon_l, sqx0 - 12)
        ov_y0 = max(mon_t, sqy0 - 36)
        ov_x1 = min(mon_r, sqx1 + 12)
        ov_y1 = min(mon_b, sqy1 + 12)
        if alt_spec is not None:
            t_b = alt_spec["tab_sbox"]
            p_b = alt_spec["pill_sbox"]
            ov_x0 = max(mon_l, min(ov_x0, t_b[0] - 10, p_b[0] - 8))
            ov_y0 = max(mon_t, min(ov_y0, t_b[1] - 10, p_b[1] - 8))
            ov_x1 = min(mon_r, max(ov_x1, t_b[2] + 10, p_b[2] + 8))
            ov_y1 = min(mon_b, max(ov_y1, t_b[3] + 10, p_b[3] + 8))
        ow, oh = max(1, ov_x1 - ov_x0), max(1, ov_y1 - ov_y0)

        canvas = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas, "RGBA")
        lq = (sqx0 - ov_x0, sqy0 - ov_y0, sqx1 - ov_x0, sqy1 - ov_y0)

        # Clean corner-bracket frame so items inside remain 100% unobstructed
        arm = 24
        r_a, g_a, b_a, _ = accent
        draw.rounded_rectangle(lq, radius=10, outline=(r_a, g_a, b_a, 115), width=2)
        for cx, cy, dx, dy in (
            (lq[0], lq[1], arm, arm),
            (lq[2], lq[1], -arm, arm),
            (lq[0], lq[3], arm, -arm),
            (lq[2], lq[3], -arm, -arm),
        ):
            draw.line((cx, cy, cx + dx, cy), fill=accent, width=3)
            draw.line((cx, cy, cx, cy + dy), fill=accent, width=3)

        prob_part = f" · {int(round(primary.buy_prob_pct))}%" if primary.buy_prob_pct > 0.0 else ""
        rank_part = f"#{plan.primary_rank} " if plan.primary_rank > 1 else ""
        raw_banner_txt = f"TIER {primary.tier} ({primary.effective_cost:,}) · {rank_part}{primary.name}{prob_part}"
        banner_txt = truncate_text(
            draw,
            raw_banner_txt,
            f_badge,
            max(80.0, float((lq[2] - lq[0]) - 36)),
        )
        _draw_optically_centered_pill(
            draw,
            lq[0] + 8,
            max(2, lq[1] - 28),
            banner_txt,
            font=f_badge,
            bg=(20, 22, 21, 248),
            border=accent,
            fg=accent,
            pad_x=9,
            height=22,
            radius=5,
            layout_records=pills_layout,
            pill_id="shop_tier_badge",
        )

        if alt_spec is not None:
            _draw_alt_tab_callout(draw, alt_spec, ov_x0, ov_y0)

        if out_layout is not None:
            out_layout["mode"] = "tier_hint"
            out_layout["overlay_rect"] = (ov_x0, ov_y0, ow, oh)
            out_layout["pills"] = pills_layout
        return (canvas, ov_x0, ov_y0)

    return None


class ShopGuideOverlay:
    """Strictly click-through, arbitrary-position Win32 layered overlay for in-shop callouts & reticles."""

    _WINDOW_CLASS_PREFIX = "DeadlockShopGuideOverlay"
    _WINDOW_TITLE = "Deadlock Coach Shop Guide"
    _WS_POPUP = 0x80000000
    _WS_EX_LAYERED = 0x00080000
    _WS_EX_TRANSPARENT = 0x00000020
    _WS_EX_TOPMOST = 0x00000008
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_NOACTIVATE = 0x08000000
    _SW_SHOWNOACTIVATE = 4
    _SW_HIDE = 0
    _ULW_ALPHA = 0x00000002
    _AC_SRC_OVER = 0x00
    _AC_SRC_ALPHA = 0x01
    _BI_RGB = 0
    _DIB_RGB_COLORS = 0

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError(f"{type(self).__name__} is only supported on Windows.")
        import win32api  # type: ignore[import-untyped]
        import win32gui  # type: ignore[import-untyped]

        enable_per_monitor_dpi_awareness()
        self._user32, self._gdi32 = _get_win32_apis()
        self._win32gui = win32gui
        self._visible = False
        self._hdc_mem: Any = None
        self._hbitmap: Any = None
        self._old_bmp: Any = None
        self._bits_ptr = ctypes.c_void_p()
        self._dib_size: tuple[int, int] = (0, 0)
        self._last_sig: tuple[Any, ...] | None = None

        hinst = win32api.GetModuleHandle(None)
        self._hinst = hinst
        wc = win32gui.WNDCLASS()
        wc.hInstance = hinst
        wc.lpszClassName = f"{self._WINDOW_CLASS_PREFIX}_{id(self)}"
        self._cls_atom = win32gui.RegisterClass(wc)

        ex_style = (
            self._WS_EX_LAYERED
            | self._WS_EX_TRANSPARENT
            | self._WS_EX_TOPMOST
            | self._WS_EX_TOOLWINDOW
            | self._WS_EX_NOACTIVATE
        )
        self.hwnd = win32gui.CreateWindowEx(
            ex_style,
            self._cls_atom,
            self._WINDOW_TITLE,
            self._WS_POPUP,
            0,
            0,
            64,
            64,
            0,
            0,
            hinst,
            None,
        )
        try:
            self._user32.SetWindowDisplayAffinity(self.hwnd, _WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass

    @property
    def visible(self) -> bool:
        return self._visible

    def _free_dib(self) -> None:
        if self._hdc_mem and self._old_bmp:
            self._gdi32.SelectObject(self._hdc_mem, self._old_bmp)
            self._old_bmp = None
        if self._hbitmap:
            self._gdi32.DeleteObject(self._hbitmap)
            self._hbitmap = None
        if self._hdc_mem:
            self._gdi32.DeleteDC(self._hdc_mem)
            self._hdc_mem = None
        self._bits_ptr = ctypes.c_void_p()
        self._dib_size = (0, 0)

    def _ensure_dib(self, w: int, h: int) -> bool:
        if self._dib_size == (w, h) and self._hdc_mem and self._hbitmap and self._bits_ptr.value:
            return True
        self._free_dib()
        hdc_scr = self._user32.GetDC(0)
        if not hdc_scr:
            return False
        try:
            hdc_mem = self._gdi32.CreateCompatibleDC(hdc_scr)
        finally:
            self._user32.ReleaseDC(0, hdc_scr)
        if not hdc_mem:
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = self._BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = self._gdi32.CreateDIBSection(
            hdc_mem, ctypes.byref(bmi), self._DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        if not hbmp or not bits_ptr.value:
            self._gdi32.DeleteDC(hdc_mem)
            return False
        self._old_bmp = self._gdi32.SelectObject(hdc_mem, hbmp)
        self._hdc_mem = hdc_mem
        self._hbitmap = hbmp
        self._bits_ptr = bits_ptr
        self._dib_size = (w, h)
        return True

    def show_at(
        self,
        img: Image.Image,
        screen_x: int,
        screen_y: int,
        *,
        signature: tuple[Any, ...] | None = None,
    ) -> None:
        if signature is not None and self._visible and signature == self._last_sig:
            return
        w, h = img.size
        if w <= 0 or h <= 0 or not self._ensure_dib(w, h) or not self._bits_ptr.value:
            return
        bgra = _pil_to_premultiplied_bgra(img)
        ctypes.memmove(self._bits_ptr, bgra, len(bgra))
        dst_pt = _POINT(int(screen_x), int(screen_y))
        src_pt = _POINT(0, 0)
        sz = _SIZE(w, h)
        blend = _BLENDFUNCTION(self._AC_SRC_OVER, 0, 255, self._AC_SRC_ALPHA)
        self._user32.UpdateLayeredWindow(
            self.hwnd,
            0,
            ctypes.byref(dst_pt),
            ctypes.byref(sz),
            self._hdc_mem,
            ctypes.byref(src_pt),
            0,
            ctypes.byref(blend),
            self._ULW_ALPHA,
        )
        if not self._visible:
            self._user32.ShowWindow(self.hwnd, self._SW_SHOWNOACTIVATE)
            self._visible = True
        self._last_sig = signature

    def hide(self) -> None:
        self._last_sig = None
        if self._visible:
            self._user32.ShowWindow(self.hwnd, self._SW_HIDE)
            self._visible = False

    def close(self) -> None:
        self.hide()
        self._free_dib()
        try:
            self._win32gui.DestroyWindow(self.hwnd)
        except Exception:
            pass
        try:
            self._win32gui.UnregisterClass(self._cls_atom, self._hinst)
        except Exception:
            pass


class CombatPillOverlay(ShopGuideOverlay):
    """Dedicated strictly click-through Win32 overlay for the top-left always-on combat mini-pill."""

    _WINDOW_CLASS_PREFIX = "DeadlockCombatPillOverlay"
    _WINDOW_TITLE = "Deadlock Coach Mini Pill"


_DEFAULT_COMBAT_PILL_OVERLAY_CLS = CombatPillOverlay


def hit_test_picker_tile(layout: dict[str, Any] | None, lx: int, ly: int) -> dict[str, Any] | None:
    """Return the hero tile dict under local overlay coordinate `(lx, ly)`, or None."""
    if not layout:
        return None
    for tile in layout.get("tiles") or []:
        x0, y0, x1, y1 = tile["box"]
        if x0 <= lx <= x1 and y0 <= ly <= y1:
            return tile
    return None


def _draw_picker_tile(
    card: Image.Image,
    draw: ImageDraw.ImageDraw,
    *,
    section: str,
    hero_id: int,
    hero_name: str,
    tx: int,
    ty: int,
    tile_w: int,
    tile_h: int,
    assets: dict[str, Any],
    f_tile: Any,
    is_hovered: bool,
    is_current: bool,
) -> dict[str, Any]:
    """Draw a single Hero Picker tile onto `card` and return its hit-test/layout record."""
    tile_key = f"{section}:{hero_id}"
    if is_hovered:
        bg = (48, 50, 46, 255)
        border = (114, 224, 196, 255)
        fg = _INK_WHITE
    elif is_current:
        bg = (25, 42, 38, 255)
        border = (68, 146, 126, 255)
        fg = _INK_PRIMARY
    else:
        bg = (33, 33, 31, 255)
        border = (54, 54, 51, 255)
        fg = _INK_PRIMARY

    box = (float(tx), float(ty), float(tx + tile_w), float(ty + tile_h))
    draw.rounded_rectangle(box, radius=6, fill=bg, outline=border, width=1)

    icon_sz = 22
    icon_img = _load_hero_icon(hero_id, assets, icon_sz, hero_name)
    card.alpha_composite(icon_img, (tx + 5, ty + (tile_h - icon_sz) // 2))

    label = truncate_text(draw, hero_name, f_tile, float(tile_w - 39))
    ink_box = _draw_vertically_centered_left_text(
        draw,
        tx + 33,
        ty,
        ty + tile_h,
        label,
        f_tile,
        fg,
    )
    return {
        "key": tile_key,
        "hero_id": hero_id,
        "hero_name": hero_name,
        "section": section,
        "box": box,
        "ink_box": ink_box,
    }


def patch_hero_picker_hover(
    base_img: Image.Image,
    working_img: Image.Image,
    layout: dict[str, Any],
    old_hover_key: str | None,
    new_hover_key: str | None,
    assets: dict[str, Any],
    *,
    current_hero_id: int | None = None,
    out_dirty_boxes: list[tuple[int, int, int, int]] | None = None,
) -> Image.Image:
    """Update only the 1-2 changed hero tiles on hover in < 0.3 ms (pixel-identical to full render)."""
    if old_hover_key == new_hover_key:
        return working_img
    tiles_by_key = layout.get("tiles_by_key")
    if not isinstance(tiles_by_key, dict):
        tiles_by_key = {t["key"]: t for t in (layout.get("tiles") or []) if "key" in t}

    bw, bh = base_img.size
    if old_hover_key and old_hover_key in tiles_by_key:
        x0, y0, x1, y1 = tiles_by_key[old_hover_key]["box"]
        # PIL rounded_rectangle draws inclusive of x1/y1, so include +1 px to clear border cleanly
        crop_box = (
            max(0, int(x0)),
            max(0, int(y0)),
            min(bw, int(x1) + 1),
            min(bh, int(y1) + 1),
        )
        working_img.paste(base_img.crop(crop_box), (crop_box[0], crop_box[1]))
        if out_dirty_boxes is not None:
            out_dirty_boxes.append(crop_box)

    if new_hover_key and new_hover_key in tiles_by_key:
        tile = tiles_by_key[new_hover_key]
        x0, y0, x1, y1 = tile["box"]
        crop_box = (
            max(0, int(x0)),
            max(0, int(y0)),
            min(bw, int(x1) + 1),
            min(bh, int(y1) + 1),
        )
        # Restore crisp unhovered background under rounded corners before compositing hover state
        working_img.paste(base_img.crop(crop_box), (crop_box[0], crop_box[1]))
        draw = ImageDraw.Draw(working_img, "RGBA")
        hid = int(tile["hero_id"])
        _draw_picker_tile(
            working_img,
            draw,
            section=str(tile["section"]),
            hero_id=hid,
            hero_name=str(tile["hero_name"]),
            tx=int(x0),
            ty=int(y0),
            tile_w=int(x1 - x0),
            tile_h=int(y1 - y0),
            assets=assets,
            f_tile=load_font("bold", 12),
            is_hovered=True,
            is_current=(current_hero_id is not None and hid == int(current_hero_id)),
        )
        if out_dirty_boxes is not None:
            out_dirty_boxes.append(crop_box)
    return working_img


def render_hero_picker_card(
    heroes: list[dict[str, Any]],
    assets: dict[str, Any],
    *,
    recent_hero_ids: list[int] | None = None,
    hovered_tile_key: str | None = None,
    current_hero_id: int | None = None,
    out_layout: dict[str, Any] | None = None,
) -> Image.Image:
    """Render the interactive warm-obsidian Hero Picker panel at 1:1 physical pixels."""
    pad = 14
    cols = 3 if len(heroes) <= 51 else 4
    tile_w = 158
    tile_h = 32
    col_gap = 8
    row_gap = 6
    card_w = pad * 2 + cols * tile_w + (cols - 1) * col_gap

    heroes_by_id = {int(h["id"]): h for h in heroes if h.get("id") is not None}
    recent_heroes: list[dict[str, Any]] = []
    seen_recent: set[int] = set()
    for rid in (recent_hero_ids or []):
        try:
            rid_int = int(rid)
        except (TypeError, ValueError):
            continue
        if rid_int in heroes_by_id and rid_int not in seen_recent:
            seen_recent.add(rid_int)
            recent_heroes.append(heroes_by_id[rid_int])
            if len(recent_heroes) >= cols:
                break

    all_rows = max(1, int(math.ceil(len(heroes) / float(cols)))) if heroes else 0

    # Compute exact dynamic height cleanly before allocating canvas
    y_cursor = 12 + 22 + 8 + 1 + 9  # header + divider + gap
    if recent_heroes:
        y_cursor += 15 + tile_h + 9 + 1 + 9  # RECENT label + row + divider + gap
    y_cursor += 15  # ALL HEROES label
    if all_rows > 0:
        y_cursor += all_rows * tile_h + (all_rows - 1) * row_gap
    card_h = y_cursor + pad

    card = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    fill_layer = Image.new("RGBA", (card_w, card_h), _BG_CARD)
    card.paste(fill_layer, (0, 0), _rounded_mask((card_w, card_h), radius=10))

    draw = ImageDraw.Draw(card, "RGBA")
    draw.rounded_rectangle((0, 0, card_w - 1, card_h - 1), radius=10, outline=_BORDER_OUTER, width=1)

    pills_layout: list[dict[str, Any]] = []
    tiles_layout: list[dict[str, Any]] = []
    tiles_by_key: dict[str, dict[str, Any]] = {}

    f_badge = load_font("mono_bold", 11)
    f_mono = load_font("mono", 11)
    f_body = load_font("regular", 12)
    f_tile = load_font("bold", 12)

    # 1. Header bar
    y = 12
    pw_hdr = _draw_optically_centered_pill(
        draw,
        pad,
        y,
        "PICK HERO",
        font=f_badge,
        bg=(22, 42, 38, 255),
        border=(64, 138, 120, 255),
        fg=_INK_TEAL,
        pad_x=8,
        height=22,
        layout_records=pills_layout,
        pill_id="picker_header",
    )
    _draw_vertically_centered_left_text(
        draw,
        pad + pw_hdr + 10,
        y,
        y + 22,
        "Hero not detected — click yours",
        f_body,
        _INK_SECONDARY,
    )
    right_hint = "F9 hide"
    rhw, _, _ = measure_text(draw, right_hint, f_mono)
    _draw_vertically_centered_left_text(
        draw,
        card_w - pad - int(math.ceil(rhw)),
        y,
        y + 22,
        right_hint,
        f_mono,
        _INK_MUTED,
    )

    y = 12 + 22 + 8
    draw.line((pad, y, card_w - pad, y), fill=_BORDER_DIVIDER, width=1)
    y += 10

    def _draw_tile(section: str, hero: dict[str, Any], tx: int, ty: int) -> None:
        hid = int(hero["id"])
        hname = str(hero.get("name") or f"Hero {hid}").strip()
        tile_key = f"{section}:{hid}"
        rec = _draw_picker_tile(
            card,
            draw,
            section=section,
            hero_id=hid,
            hero_name=hname,
            tx=tx,
            ty=ty,
            tile_w=tile_w,
            tile_h=tile_h,
            assets=assets,
            f_tile=f_tile,
            is_hovered=(tile_key == hovered_tile_key),
            is_current=(current_hero_id is not None and hid == int(current_hero_id)),
        )
        tiles_layout.append(rec)
        tiles_by_key[tile_key] = rec

    # 2. Optional RECENT quick-pick row
    if recent_heroes:
        draw.text((pad, y), "RECENT", font=f_badge, fill=_INK_MUTED)
        y += 15
        for col_idx, hero in enumerate(recent_heroes):
            tx = pad + col_idx * (tile_w + col_gap)
            _draw_tile("recent", hero, tx, y)
        y += tile_h + 9
        draw.line((pad, y, card_w - pad, y), fill=_BORDER_DIVIDER, width=1)
        y += 10

    # 3. ALL HEROES (A-Z) grid
    draw.text((pad, y), f"ALL HEROES ({len(heroes)})", font=f_badge, fill=_INK_MUTED)
    y += 15
    for idx, hero in enumerate(heroes):
        row = idx // cols
        col = idx % cols
        tx = pad + col * (tile_w + col_gap)
        ty = y + row * (tile_h + row_gap)
        _draw_tile("all", hero, tx, ty)

    if out_layout is not None:
        out_layout["card_size"] = (card_w, card_h)
        out_layout["pills"] = pills_layout
        out_layout["tiles"] = tiles_layout
        out_layout["tiles_by_key"] = tiles_by_key

    return card


# ---------------------------------------------------------------------------
# Pure Win32 Per-Pixel-Alpha Click-Through Topmost Overlay (`UpdateLayeredWindow`)
# ---------------------------------------------------------------------------

class _SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", _POINT),
    ]


_CURSOR_SHOWING = 0x00000001


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _UPDATELAYEREDWINDOWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hdcDst", wintypes.HDC),
        ("pptDst", ctypes.POINTER(_POINT)),
        ("psize", ctypes.POINTER(_SIZE)),
        ("hdcSrc", wintypes.HDC),
        ("pptSrc", ctypes.POINTER(_POINT)),
        ("crKey", wintypes.COLORREF),
        ("pblend", ctypes.POINTER(_BLENDFUNCTION)),
        ("dwFlags", wintypes.DWORD),
        ("prcDirty", ctypes.POINTER(_RECT)),
    ]


_MONITOR_DEFAULTTONEAREST = 2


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


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


_WIN32_APIS: tuple[Any, Any] | None = None
_WIN32_APIS_LOCK = threading.Lock()


def _get_win32_apis() -> tuple[Any, Any]:
    """Return isolated `(user32, gdi32)` WinDLL handles with strict 64-bit pointer signatures."""
    global _WIN32_APIS
    if _WIN32_APIS is not None:
        return _WIN32_APIS
    with _WIN32_APIS_LOCK:
        if _WIN32_APIS is not None:
            return _WIN32_APIS
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        g32 = ctypes.WinDLL("gdi32", use_last_error=True)

        u32.GetDC.argtypes = [wintypes.HWND]
        u32.GetDC.restype = wintypes.HDC
        u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.MonitorFromWindow.restype = wintypes.HMONITOR
        u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        u32.GetMonitorInfoW.restype = wintypes.BOOL
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        u32.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
        u32.GetCursorInfo.restype = wintypes.BOOL
        u32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND,
            wintypes.HDC,
            ctypes.POINTER(_POINT),
            ctypes.POINTER(_SIZE),
            wintypes.HDC,
            ctypes.POINTER(_POINT),
            wintypes.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION),
            wintypes.DWORD,
        ]
        u32.UpdateLayeredWindow.restype = wintypes.BOOL
        if hasattr(u32, "UpdateLayeredWindowIndirect"):
            u32.UpdateLayeredWindowIndirect.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(_UPDATELAYEREDWINDOWINFO),
            ]
            u32.UpdateLayeredWindowIndirect.restype = wintypes.BOOL

        g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g32.CreateCompatibleDC.restype = wintypes.HDC
        g32.DeleteDC.argtypes = [wintypes.HDC]
        g32.DeleteDC.restype = wintypes.BOOL
        g32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.c_void_p,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        g32.CreateDIBSection.restype = wintypes.HBITMAP
        g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g32.SelectObject.restype = wintypes.HGDIOBJ
        g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g32.DeleteObject.restype = wintypes.BOOL
        g32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        g32.BitBlt.restype = wintypes.BOOL

        _WIN32_APIS = (u32, g32)
        return _WIN32_APIS


def _is_os_cursor_visible() -> tuple[bool, int, int]:
    """Return `(is_cursor_showing, screen_x, screen_y)` via Win32 `GetCursorInfo`."""
    if sys.platform != "win32":
        return (False, 0, 0)
    try:
        u32, _ = _get_win32_apis()
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(_CURSORINFO)
        ok = u32.GetCursorInfo(ctypes.byref(ci))
        if not ok:
            return (False, 0, 0)
        return (bool(ci.flags & _CURSOR_SHOWING), int(ci.ptScreenPos.x), int(ci.ptScreenPos.y))
    except Exception:
        return (False, 0, 0)


def _pil_to_premultiplied_bgra(img: Image.Image) -> bytes:
    """Convert RGBA Pillow image to top-down premultiplied BGRA bytes via Pillow's C backend."""
    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    return rgba.convert("RGBa").tobytes("raw", "BGRa")


class FastScreenGrabber:
    """Reusable Win32 GDI BitBlt screen capture (avoids per-grab 8MB DIB allocation)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hdc_mem: Any = None
        self._hbitmap: Any = None
        self._old_bmp: Any = None
        self._bits_ptr = ctypes.c_void_p()
        self._buf_type: Any = None
        self._size: tuple[int, int] = (0, 0)
        self._closed = False

    def _free_locked(self) -> None:
        if sys.platform != "win32":
            return
        try:
            _, g32 = _get_win32_apis()
            if self._hdc_mem and self._old_bmp:
                g32.SelectObject(self._hdc_mem, self._old_bmp)
                self._old_bmp = None
            if self._hbitmap:
                g32.DeleteObject(self._hbitmap)
                self._hbitmap = None
            if self._hdc_mem:
                g32.DeleteDC(self._hdc_mem)
                self._hdc_mem = None
        except Exception:
            pass
        self._bits_ptr = ctypes.c_void_p()
        self._buf_type = None
        self._size = (0, 0)

    def _ensure_dib_locked(self, w: int, h: int, hdc_scr: Any) -> bool:
        if self._size == (w, h) and self._hdc_mem and self._hbitmap and self._bits_ptr.value:
            return True
        self._free_locked()
        _, g32 = _get_win32_apis()
        hdc_mem = g32.CreateCompatibleDC(hdc_scr)
        if not hdc_mem:
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down 32-bit DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bits = ctypes.c_void_p()
        hbmp = g32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            g32.DeleteDC(hdc_mem)
            return False
        old_bmp = g32.SelectObject(hdc_mem, hbmp)
        self._hdc_mem = hdc_mem
        self._hbitmap = hbmp
        self._old_bmp = old_bmp
        self._bits_ptr = bits
        self._buf_type = ctypes.c_ubyte * (w * h * 4)
        self._size = (w, h)
        return True

    def grab(self, *, region: tuple[int, int, int, int] | None = None) -> Image.Image:
        """Capture one monitor frame into an owned RGB Pillow Image (single BitBlt, zero double-copy)."""
        def _fallback() -> Image.Image:
            if region is not None:
                rx, ry, rw, rh = region
                if rw > 0 and rh > 0:
                    return ImageGrab.grab(bbox=(rx, ry, rx + rw, ry + rh), all_screens=True)
            return ImageGrab.grab()

        if sys.platform != "win32":
            return _fallback()
        with self._lock:
            if self._closed:
                return _fallback()
            try:
                u32, g32 = _get_win32_apis()
                if region is not None:
                    left, top, w, h = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
                else:
                    left, top = 0, 0
                    w = int(u32.GetSystemMetrics(0))
                    h = int(u32.GetSystemMetrics(1))
                if w <= 0 or h <= 0:
                    return _fallback()
                hdc_scr = u32.GetDC(0)
                if not hdc_scr:
                    return _fallback()
                try:
                    if not self._ensure_dib_locked(w, h, hdc_scr):
                        return _fallback()
                    ok = g32.BitBlt(self._hdc_mem, 0, 0, w, h, hdc_scr, left, top, _SRCCOPY)
                finally:
                    u32.ReleaseDC(0, hdc_scr)
                if not ok:
                    return _fallback()
                raw_buf = self._buf_type.from_address(self._bits_ptr.value)
                # `frombuffer` with BGRX -> RGB unpacks into a fresh owned Pillow RGB buffer directly.
                return Image.frombuffer("RGB", (w, h), raw_buf, "raw", "BGRX", 0, 1)
            except Exception:
                return _fallback()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._free_locked()


class LayeredCardOverlay:
    """Click-through, focus-safe, per-pixel-alpha Win32 topmost overlay window.

    Uses a persistent GDI memory DC + DIBSection (zero per-frame GDI churn),
    `WDA_EXCLUDEFROMCAPTURE` (zero self-capture feedback on Tab scans), and a
    non-blocking ease-out animation state machine that settles cleanly to 0% idle work.
    """

    _WS_POPUP = 0x80000000
    _WS_EX_LAYERED = 0x00080000
    _WS_EX_TRANSPARENT = 0x00000020
    _WS_EX_TOPMOST = 0x00000008
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_NOACTIVATE = 0x08000000
    _SW_SHOWNOACTIVATE = 4
    _SW_HIDE = 0
    _ULW_ALPHA = 0x00000002
    _AC_SRC_OVER = 0x00
    _AC_SRC_ALPHA = 0x01
    _BI_RGB = 0
    _DIB_RGB_COLORS = 0

    def __init__(self, *, margin_right: int = 24, margin_top: int = 72) -> None:
        if sys.platform != "win32":
            raise RuntimeError("LayeredCardOverlay is only supported on Windows.")
        import win32api  # type: ignore[import-untyped]
        import win32con  # type: ignore[import-untyped]
        import win32gui  # type: ignore[import-untyped]

        enable_per_monitor_dpi_awareness()
        self._user32, self._gdi32 = _get_win32_apis()
        self._win32gui = win32gui
        self._win32con = win32con
        self.margin_right = int(margin_right)
        self.margin_top = int(margin_top)
        self._anchor: str = "shop_left"
        self._visible = False
        self._interactive = False
        self._cur_w, self._cur_h = CARD_SIZE
        self._has_content = False
        self._pending_clicks: list[tuple[int, int]] = []

        # Persistent GDI DIB state (reallocated only when overlay dimensions change)
        self._hdc_mem: Any = None
        self._hbitmap: Any = None
        self._old_bmp: Any = None
        self._bits_ptr = ctypes.c_void_p()
        self._dib_view: np.ndarray | None = None
        self._dib_size: tuple[int, int] = (0, 0)
        self._dib_dirty: bool = False
        self._presented_once: bool = False

        # Non-blocking transition state machine (settles to 0% idle CPU)
        self._anim_mode: str = "idle"  # "idle" | "in" | "out"
        self._anim_start: float = 0.0
        self._anim_duration: float = 0.14
        self._anim_from_alpha: int = 0
        self._anim_from_y: int = -6
        self._cur_alpha: int = 0
        self._cur_y_offset: int = 0
        self._cur_dst: tuple[int, int] = (-1, -1)

        def _on_mouse_activate(_hwnd: int, _msg: int, _wparam: int, _lparam: int) -> int:
            # Never steal foreground focus from Deadlock when clicking a hero tile
            return int(win32con.MA_NOACTIVATE)

        def _on_lbutton_down(_hwnd: int, _msg: int, _wparam: int, lparam: int) -> int:
            lx = int(ctypes.c_short(lparam & 0xFFFF).value)
            ly = int(ctypes.c_short((lparam >> 16) & 0xFFFF).value)
            self._pending_clicks.append((lx, ly))
            return 0

        hinst = win32api.GetModuleHandle(None)
        self._hinst = hinst
        cls_name = f"DeadlockLiveHudOverlay_{id(self)}"
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = {
            win32con.WM_MOUSEACTIVATE: _on_mouse_activate,
            win32con.WM_LBUTTONDOWN: _on_lbutton_down,
        }
        wc.hInstance = hinst
        wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_HAND)
        wc.lpszClassName = cls_name
        self._cls_atom = win32gui.RegisterClass(wc)

        ex_style = (
            self._WS_EX_LAYERED
            | self._WS_EX_TRANSPARENT
            | self._WS_EX_TOPMOST
            | self._WS_EX_TOOLWINDOW
            | self._WS_EX_NOACTIVATE
        )
        screen_w = max(1, int(self._user32.GetSystemMetrics(0)))
        screen_h = max(1, int(self._user32.GetSystemMetrics(1)))
        self._monitor_left = 0
        self._monitor_top = 0
        self._monitor_w = screen_w
        self._monitor_h = screen_h
        x, y = self._compute_base_xy(CARD_SIZE[0], CARD_SIZE[1])
        self.hwnd = win32gui.CreateWindowEx(
            ex_style,
            self._cls_atom,
            "Deadlock Coach HUD",
            self._WS_POPUP,
            x,
            y,
            CARD_SIZE[0],
            CARD_SIZE[1],
            0,
            0,
            hinst,
            None,
        )
        self._base_x = x
        self._base_y = y

        # Exclude overlay from Win32 screen capture so re-scans while lingering never read our own card
        try:
            self._user32.SetWindowDisplayAffinity(self.hwnd, _WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def is_animating(self) -> bool:
        return self._anim_mode != "idle"

    @property
    def is_fading_out(self) -> bool:
        return self._anim_mode == "out"

    @property
    def anchor(self) -> str:
        return self._anchor

    def _compute_base_xy(self, w: int, h: int) -> tuple[int, int]:
        if self._anchor == "top_left":
            s = max(0.5, float(self._monitor_h) / 1080.0)
            return (
                self._monitor_left + int(round(TOP_LEFT_CARD_OFFSET_1080P[0] * s)),
                self._monitor_top + int(round(TOP_LEFT_CARD_OFFSET_1080P[1] * s)),
            )
        if self._anchor == "shop_left":
            s = max(0.5, float(self._monitor_h) / 1080.0)
            return (
                self._monitor_left + int(round(SHOP_LEFT_CARD_OFFSET_1080P[0] * s)),
                self._monitor_top + int(round(SHOP_LEFT_CARD_OFFSET_1080P[1] * s)),
            )
        return (
            self._monitor_left + max(0, self._monitor_w - int(w) - self.margin_right),
            self._monitor_top + self.margin_top,
        )

    def set_anchor(self, anchor: str) -> None:
        """Switch card dock anchor between `'top_left'` (TAB), `'shop_left'` (Shop open), and `'top_right'` (Picker)."""
        target = anchor if anchor in ("top_left", "shop_left", "top_right") else "top_right"
        if target == self._anchor:
            return
        self._anchor = target
        self._base_x, self._base_y = self._compute_base_xy(self._cur_w, self._cur_h)
        if self._visible and self._has_content:
            self._present(alpha=self._cur_alpha, y_offset=self._cur_y_offset)

    def set_monitor_rect(self, left: int, top: int, width: int, height: int) -> None:
        """Anchor overlay placement to the monitor hosting Deadlock (supports multi-monitor)."""
        if width <= 0 or height <= 0:
            return
        self._monitor_left = int(left)
        self._monitor_top = int(top)
        self._monitor_w = int(width)
        self._monitor_h = int(height)
        self._base_x, self._base_y = self._compute_base_xy(self._cur_w, self._cur_h)

    def _free_dib(self) -> None:
        if self._hdc_mem and self._old_bmp:
            self._gdi32.SelectObject(self._hdc_mem, self._old_bmp)
            self._old_bmp = None
        if self._hbitmap:
            self._gdi32.DeleteObject(self._hbitmap)
            self._hbitmap = None
        if self._hdc_mem:
            self._gdi32.DeleteDC(self._hdc_mem)
            self._hdc_mem = None
        self._bits_ptr = ctypes.c_void_p()
        self._dib_view = None
        self._dib_size = (0, 0)
        self._has_content = False
        self._dib_dirty = False
        self._presented_once = False

    def _ensure_dib(self, w: int, h: int) -> bool:
        if self._dib_size == (w, h) and self._hdc_mem and self._hbitmap and self._bits_ptr.value:
            return True
        self._free_dib()
        hdc_screen = self._user32.GetDC(0)
        if not hdc_screen:
            return False
        try:
            hdc_mem = self._gdi32.CreateCompatibleDC(hdc_screen)
        finally:
            self._user32.ReleaseDC(0, hdc_screen)
        if not hdc_mem:
            return False

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = self._BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbmp = self._gdi32.CreateDIBSection(
            hdc_mem,
            ctypes.byref(bmi),
            self._DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbmp or not bits_ptr.value:
            self._gdi32.DeleteDC(hdc_mem)
            return False
        old_bmp = self._gdi32.SelectObject(hdc_mem, hbmp)
        self._hdc_mem = hdc_mem
        self._hbitmap = hbmp
        self._old_bmp = old_bmp
        self._bits_ptr = bits_ptr
        self._dib_view = np.ctypeslib.as_array(
            (ctypes.c_ubyte * (w * h * 4)).from_address(bits_ptr.value)
        ).reshape((h, w, 4))
        self._dib_size = (w, h)
        self._presented_once = False
        return True

    def _upload_image(self, img: Image.Image) -> bool:
        w, h = img.size
        size_changed = (w, h) != (self._cur_w, self._cur_h)
        self._cur_w, self._cur_h = w, h
        self._base_x, self._base_y = self._compute_base_xy(w, h)
        if not self._ensure_dib(w, h) or not self._bits_ptr.value:
            return False
        bgra_bytes = _pil_to_premultiplied_bgra(img)
        ctypes.memmove(self._bits_ptr, bgra_bytes, len(bgra_bytes))
        self._has_content = True
        self._dib_dirty = True
        if size_changed:
            self._presented_once = False
        return True

    def _present(
        self,
        *,
        alpha: int,
        y_offset: int,
        dirty_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        if not self._has_content or not self._hdc_mem:
            return
        clamped_alpha = max(0, min(255, int(alpha)))
        y_off = int(y_offset)
        dst_xy = (self._base_x, self._base_y + y_off)
        if (
            not self._dib_dirty
            and dirty_rect is None
            and self._presented_once
            and clamped_alpha == self._cur_alpha
            and y_off == self._cur_y_offset
            and dst_xy == self._cur_dst
        ):
            return

        self._cur_alpha = clamped_alpha
        self._cur_y_offset = y_off
        self._cur_dst = dst_xy

        dst_pt = _POINT(dst_xy[0], dst_xy[1])
        blend = _BLENDFUNCTION(
            self._AC_SRC_OVER,
            0,
            clamped_alpha,
            self._AC_SRC_ALPHA,
        )

        # Fast path 1: Pure alpha/position fade tick (~0.014ms, zero GetDC, zero DWM surface upload)
        if not self._dib_dirty and dirty_rect is None and self._presented_once:
            ok = self._user32.UpdateLayeredWindow(
                self.hwnd,
                0,
                ctypes.byref(dst_pt),
                None,
                0,
                None,
                0,
                ctypes.byref(blend),
                self._ULW_ALPHA,
            )
            if ok:
                return

        src_pt = _POINT(0, 0)
        sz = _SIZE(self._cur_w, self._cur_h)

        # Fast path 2: Partial dirty-rect upload via UpdateLayeredWindowIndirect (~0.4ms hover)
        if (
            dirty_rect is not None
            and self._presented_once
            and not self._dib_dirty
            and hasattr(self._user32, "UpdateLayeredWindowIndirect")
        ):
            d_rect = _RECT(
                int(dirty_rect[0]),
                int(dirty_rect[1]),
                int(dirty_rect[2]),
                int(dirty_rect[3]),
            )
            info = _UPDATELAYEREDWINDOWINFO()
            info.cbSize = ctypes.sizeof(_UPDATELAYEREDWINDOWINFO)
            info.hdcDst = 0
            info.pptDst = ctypes.pointer(dst_pt)
            info.psize = ctypes.pointer(sz)
            info.hdcSrc = self._hdc_mem
            info.pptSrc = ctypes.pointer(src_pt)
            info.crKey = 0
            info.pblend = ctypes.pointer(blend)
            info.dwFlags = self._ULW_ALPHA
            info.prcDirty = ctypes.pointer(d_rect)
            if self._user32.UpdateLayeredWindowIndirect(self.hwnd, ctypes.byref(info)):
                return

        # Full surface upload (initial show or dimension change; hdcDst=0 avoids desktop DC lock)
        self._user32.UpdateLayeredWindow(
            self.hwnd,
            0,
            ctypes.byref(dst_pt),
            ctypes.byref(sz),
            self._hdc_mem,
            ctypes.byref(src_pt),
            0,
            ctypes.byref(blend),
            self._ULW_ALPHA,
        )
        self._dib_dirty = False
        self._presented_once = True

    def set_interactive(self, interactive: bool) -> None:
        """Toggle click-through (`WS_EX_TRANSPARENT`) without ever activating the window."""
        target = bool(interactive)
        if target == self._interactive:
            return
        cur_ex = self._win32gui.GetWindowLong(self.hwnd, self._win32con.GWL_EXSTYLE)
        if target:
            new_ex = cur_ex & ~self._WS_EX_TRANSPARENT
        else:
            new_ex = cur_ex | self._WS_EX_TRANSPARENT
        self._win32gui.SetWindowLong(self.hwnd, self._win32con.GWL_EXSTYLE, new_ex)
        # Ensure Windows immediately refreshes layered hit-testing on Windows 10/11
        self._win32gui.SetWindowPos(
            self.hwnd,
            self._win32con.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            self._win32con.SWP_NOMOVE
            | self._win32con.SWP_NOSIZE
            | self._win32con.SWP_NOACTIVATE
            | self._win32con.SWP_FRAMECHANGED,
        )
        self._interactive = target

    def pop_clicks(self) -> list[tuple[int, int]]:
        clicks = list(self._pending_clicks)
        self._pending_clicks.clear()
        return clicks

    def get_hovered_local_pos(self) -> tuple[int, int] | None:
        showing, sx, sy = _is_os_cursor_visible()
        if not showing:
            return None
        lx = sx - self._base_x
        ly = sy - (self._base_y + self._cur_y_offset)
        if 0 <= lx < self._cur_w and 0 <= ly < self._cur_h:
            return (lx, ly)
        return None

    def pump_messages(self) -> None:
        self._win32gui.PumpWaitingMessages()

    def update_content(self, img: Image.Image) -> None:
        """Upload updated pixels while preserving any in-flight fade animation."""
        if not self._upload_image(img):
            return
        if self._visible:
            alpha = self._cur_alpha if self._anim_mode != "idle" else 255
            y_off = self._cur_y_offset if self._anim_mode != "idle" else 0
            self._present(alpha=alpha, y_offset=y_off)

    def update_dirty_rects(
        self,
        img: Image.Image,
        dirty_boxes: list[tuple[int, int, int, int]],
    ) -> None:
        """Upload ONLY dirty tile rectangles into the persistent DIB (~0.4ms hover update)."""
        if (
            not dirty_boxes
            or not self._has_content
            or not self._presented_once
            or self._dib_dirty
            or self._dib_view is None
            or img.size != self._dib_size
        ):
            self.update_content(img)
            return

        w, h = self._dib_size
        clamped: list[tuple[int, int, int, int]] = []
        for x0, y0, x1, y1 in dirty_boxes:
            cx0 = max(0, min(w, int(x0)))
            cy0 = max(0, min(h, int(y0)))
            cx1 = max(0, min(w, int(x1)))
            cy1 = max(0, min(h, int(y1)))
            if cx1 <= cx0 or cy1 <= cy0:
                continue
            crop_bgra = _pil_to_premultiplied_bgra(img.crop((cx0, cy0, cx1, cy1)))
            self._dib_view[cy0:cy1, cx0:cx1, :] = np.frombuffer(
                crop_bgra, dtype=np.uint8
            ).reshape((cy1 - cy0, cx1 - cx0, 4))
            clamped.append((cx0, cy0, cx1, cy1))

        if not clamped:
            return
        if self._visible:
            union_rect = (
                min(b[0] for b in clamped),
                min(b[1] for b in clamped),
                max(b[2] for b in clamped),
                max(b[3] for b in clamped),
            )
            alpha = self._cur_alpha if self._anim_mode != "idle" else 255
            y_off = self._cur_y_offset if self._anim_mode != "idle" else 0
            self._present(alpha=alpha, y_offset=y_off, dirty_rect=union_rect)

    def show_card(
        self,
        img: Image.Image,
        *,
        interactive: bool = False,
        animate: bool = True,
        blocking: bool = False,
    ) -> None:
        """Show or update card with a non-blocking 140ms cubic ease-out fade & slide."""
        was_visible = self._visible
        was_fading_out = self._anim_mode == "out"
        if not self._upload_image(img):
            return
        self.set_interactive(interactive)

        if (not was_visible or was_fading_out) and animate:
            start_alpha = self._cur_alpha if was_fading_out else 0
            start_y = self._cur_y_offset if was_fading_out else -6
            self._anim_mode = "in"
            self._anim_start = time.monotonic()
            self._anim_duration = 0.075
            self._anim_from_alpha = start_alpha
            self._anim_from_y = start_y
            self._present(alpha=start_alpha, y_offset=start_y)
            if not was_visible:
                self._user32.ShowWindow(self.hwnd, self._SW_SHOWNOACTIVATE)
                self._visible = True
            if blocking:
                while self.tick_animation():
                    self.pump_messages()
                    time.sleep(0.012)
        else:
            self._anim_mode = "idle"
            self._present(alpha=255, y_offset=0)
            if not was_visible:
                self._user32.ShowWindow(self.hwnd, self._SW_SHOWNOACTIVATE)
                self._visible = True
        self.pump_messages()

    def hide_card(self, *, animate: bool = True, blocking: bool = False) -> None:
        """Make click-through immediately and fade out cleanly without stalling the event loop."""
        self.set_interactive(False)
        self._pending_clicks.clear()
        if not self._visible:
            self._anim_mode = "idle"
            return
        if animate and self._has_content and self._cur_alpha > 0:
            if self._anim_mode != "out":
                self._anim_mode = "out"
                self._anim_start = time.monotonic()
                self._anim_duration = 0.12
                self._anim_from_alpha = self._cur_alpha
                self._anim_from_y = self._cur_y_offset
            if blocking:
                while self.tick_animation():
                    self.pump_messages()
                    time.sleep(0.012)
        else:
            self._anim_mode = "idle"
            self._user32.ShowWindow(self.hwnd, self._SW_HIDE)
            self._visible = False
            self._cur_alpha = 0
            self._cur_y_offset = 0
        self.pump_messages()

    def tick_animation(self, now: float | None = None) -> bool:
        """Advance active fade/slide transition by one frame (~0.17ms). Returns True while active."""
        if self._anim_mode == "idle":
            return False
        ts = time.monotonic() if now is None else now
        t = min(1.0, max(0.0, (ts - self._anim_start) / max(0.01, self._anim_duration)))
        if self._anim_mode == "in":
            eased = 1.0 - (1.0 - t) ** 3
            alpha = int(round(self._anim_from_alpha + (255 - self._anim_from_alpha) * eased))
            y_off = int(round(self._anim_from_y * (1.0 - eased)))
            self._present(alpha=alpha, y_offset=y_off)
            if t >= 1.0:
                self._anim_mode = "idle"
                return False
            return True
        if self._anim_mode == "out":
            rem = (1.0 - t) ** 2
            alpha = int(round(self._anim_from_alpha * rem))
            y_off = int(round(self._anim_from_y + (-4 - self._anim_from_y) * t))
            if t >= 1.0:
                self._anim_mode = "idle"
                self._user32.ShowWindow(self.hwnd, self._SW_HIDE)
                self._visible = False
                self._cur_alpha = 0
                self._cur_y_offset = 0
                return False
            self._present(alpha=alpha, y_offset=y_off)
            return True
        self._anim_mode = "idle"
        return False

    def close(self) -> None:
        self._anim_mode = "idle"
        self._free_dib()
        try:
            self._win32gui.DestroyWindow(self.hwnd)
        except Exception:
            pass
        try:
            self._win32gui.UnregisterClass(self._cls_atom, self._hinst)
        except Exception:
            pass


_FG_BUF_LOCK = threading.Lock()
_FG_TITLE_BUF = ctypes.create_unicode_buffer(256)
_FG_CLASS_BUF = ctypes.create_unicode_buffer(128)
_DEADLOCK_EXACT_TITLES: frozenset[str] = frozenset({"deadlock", "project8", "citadel"})
_NON_GAME_WINDOW_CLASSES: frozenset[str] = frozenset({
    "chrome_widgetwin_1",
    "mozillawindowclass",
    "applicationframewindow",
    "cascadia_hosting_window_class",
    "consolewindowclass",
    "cabinetwclass",
    "mintty",
    "vguipopupwindow",
})


def _is_deadlock_foreground() -> bool:
    """Return True if Deadlock is foreground (~1.6us, zero OpenProcess, zero stale HWND cache)."""
    if sys.platform != "win32":
        return False
    try:
        u32, _ = _get_win32_apis()
        hwnd = int(u32.GetForegroundWindow() or 0)
        if not hwnd:
            return False
        with _FG_BUF_LOCK:
            _FG_TITLE_BUF[0] = "\0"
            n_title = int(u32.GetWindowTextW(hwnd, _FG_TITLE_BUF, len(_FG_TITLE_BUF)) or 0)
            if n_title <= 0:
                return False
            title = _FG_TITLE_BUF.value.strip().lower()
            cls_name = ""
            if hasattr(u32, "GetClassNameW"):
                try:
                    _FG_CLASS_BUF[0] = "\0"
                    n_cls = int(u32.GetClassNameW(hwnd, _FG_CLASS_BUF, len(_FG_CLASS_BUF)) or 0)
                    if n_cls > 0:
                        cls_name = _FG_CLASS_BUF.value.strip().lower()
                except Exception:
                    cls_name = ""
        if cls_name in _NON_GAME_WINDOW_CLASSES:
            return False
        if title in _DEADLOCK_EXACT_TITLES:
            return True
        if cls_name == "sdl_app" and any(tok in title for tok in _DEADLOCK_EXACT_TITLES):
            return True
        return False
    except Exception:
        return False


def _is_deadlock_window_open() -> bool:
    """Return True if a Deadlock game window exists anywhere (even minimized/alt-tabbed; <1us, zero OpenProcess)."""
    if sys.platform != "win32":
        return False
    try:
        u32, _ = _get_win32_apis()
        if not hasattr(u32, "FindWindowW"):
            return True
        for title in ("Deadlock", "Project8", "Citadel"):
            if int(u32.FindWindowW("SDL_app", title) or 0):
                return True
            if int(u32.FindWindowW(None, title) or 0):
                return True
        return False
    except Exception:
        return False


def _idle_sleep(seconds: float, controller: LiveHudController | None = None) -> None:
    """Sleep with 0% CPU while waking in 0ms on controller commands (preserves mocked `time.sleep` in tests)."""
    if time.sleep is not _REAL_TIME_SLEEP or controller is None:
        time.sleep(seconds)
        return
    if controller.wake_event.wait(timeout=max(0.01, float(seconds))):
        controller.wake_event.clear()


def _get_target_monitor_rect(*, use_foreground: bool = True) -> tuple[int, int, int, int]:
    """Return `(left, top, width, height)` for the monitor hosting Deadlock (or primary fallback)."""
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    try:
        u32, _ = _get_win32_apis()
        if use_foreground and hasattr(u32, "MonitorFromWindow") and hasattr(u32, "GetMonitorInfoW"):
            hwnd = int(u32.GetForegroundWindow() or 0)
            if hwnd:
                hmon = u32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
                if hmon:
                    mi = _MONITORINFO()
                    mi.cbSize = ctypes.sizeof(_MONITORINFO)
                    if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                        left = int(mi.rcMonitor.left)
                        top = int(mi.rcMonitor.top)
                        w = int(mi.rcMonitor.right - mi.rcMonitor.left)
                        h = int(mi.rcMonitor.bottom - mi.rcMonitor.top)
                        if w > 0 and h > 0:
                            return (left, top, w, h)
        w = max(1, int(u32.GetSystemMetrics(0)))
        h = max(1, int(u32.GetSystemMetrics(1)))
        return (0, 0, w, h)
    except Exception:
        return (0, 0, 1920, 1080)


class _PriorityDaemonWorker:
    """Single daemon-thread priority worker that NEVER hangs Python atexit on Ctrl+C."""

    def __init__(self, *, name: str) -> None:
        self._queue: queue.PriorityQueue[tuple[int, int, Callable[..., Any] | None, tuple[Any, ...], Future[Any] | None]] = (
            queue.PriorityQueue()
        )
        self._seq = itertools.count()
        self._closed = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def submit(self, fn: Callable[..., Any], *args: Any, priority: int = 1) -> Future[Any]:
        fut: Future[Any] = Future()
        with self._lock:
            if self._closed:
                fut.cancel()
                return fut
            self._queue.put((int(priority), next(self._seq), fn, args, fut))
        return fut

    def _run(self) -> None:
        while True:
            _prio, _seq, fn, args, fut = self._queue.get()
            if fn is None:
                return
            assert fut is not None
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                res = fn(*args)
            except BaseException as exc:
                fut.set_exception(exc)
            else:
                fut.set_result(res)

    def shutdown(self, *, wait_s: float = 0.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # Cancel any queued (not yet started) tasks so shutdown is instant
            while True:
                try:
                    _p, _s, _fn, _a, fut = self._queue.get_nowait()
                    if fut is not None:
                        fut.cancel()
                except queue.Empty:
                    break
            self._queue.put((-999, next(self._seq), None, (), None))
        if wait_s > 0.0:
            self._thread.join(timeout=float(wait_s))


def _is_key_down(vk_code: int) -> bool:
    if sys.platform != "win32":
        return False
    u32, _ = _get_win32_apis()
    return bool(u32.GetAsyncKeyState(int(vk_code)) & 0x8000)


def _resolve_explicit_hero_arg(
    hero_arg: str | int | None,
    assets: dict[str, Any],
) -> tuple[int | None, str | None]:
    """Resolve an explicitly provided `--hero` argument, or `(None, None)` if omitted."""
    if hero_arg is None or not str(hero_arg).strip():
        return (None, None)
    heroes_by_id = assets.get("heroes_by_id") or {}
    heroes_by_name = assets.get("heroes_by_name") or {}
    raw = str(hero_arg).strip()
    if raw.isdigit() and int(raw) in heroes_by_id:
        hid = int(raw)
        return (hid, str(heroes_by_id[hid].get("name") or f"Hero {hid}"))
    low = raw.lower()
    if low in heroes_by_name:
        h = heroes_by_name[low]
        return (int(h["id"]), str(h.get("name") or raw))
    for name_low, h in heroes_by_name.items():
        if low in name_low:
            return (int(h["id"]), str(h.get("name") or raw))
    return (None, None)


def _resolve_hero_arg(
    hero_arg: str | int | None,
    assets: dict[str, Any],
    api: DeadlockAPIClient,
    account_id: int | None,
) -> tuple[int | None, str]:
    hid, hname = _resolve_explicit_hero_arg(hero_arg, assets)
    if hid is not None and hname:
        return (hid, hname)

    heroes_by_id = assets.get("heroes_by_id") or {}
    if account_id is not None:
        try:
            hist = api.get_match_history(account_id=account_id)
            if hist:
                latest = max(hist, key=lambda r: int(r.get("start_time") or r.get("match_id") or 0))
                lh = int(latest.get("hero_id") or 0)
                if lh in heroes_by_id:
                    return (lh, str(heroes_by_id[lh].get("name") or f"Hero {lh}"))
        except Exception:
            pass
    return (77, str((heroes_by_id.get(77) or {}).get("name") or "Apollo"))


def _recent_hero_ids_from_history(
    hist: list[dict[str, Any]] | None,
    playable_ids: set[int],
    limit: int = 3,
) -> list[int]:
    ordered = sorted(
        (r for r in (hist or []) if isinstance(r, dict)),
        key=lambda r: int(r.get("start_time") or r.get("match_id") or 0),
        reverse=True,
    )
    out: list[int] = []
    for row in ordered:
        try:
            hid = int(row.get("hero_id") or 0)
        except (TypeError, ValueError):
            continue
        if hid in playable_ids and hid not in out:
            out.append(hid)
            if len(out) >= limit:
                break
    return out


def _persona_names_from_profiles(
    profiles: dict[int, dict[str, Any]] | None,
    account_id: int,
) -> set[str]:
    names: set[str] = set()
    prof = (profiles or {}).get(int(account_id))
    if isinstance(prof, dict):
        pname = str(prof.get("personaname") or "").strip()
        if len(pname) >= 3:
            names.add(pname.lower())
    return names


def _get_recent_hero_ids(
    api: DeadlockAPIClient,
    account_id: int,
    playable_ids: set[int],
    limit: int = 3,
    *,
    timeout_s: float | None = 5.0,
) -> list[int]:
    """Return up to `limit` distinct most-recently played playable hero IDs (non-fatal offline)."""
    try:
        try:
            hist = api.get_match_history(account_id=account_id, timeout_s=timeout_s)
        except TypeError:
            hist = api.get_match_history(account_id=account_id)
    except Exception:
        return []
    return _recent_hero_ids_from_history(hist, playable_ids, limit=limit)


def _get_self_persona_names(
    api: DeadlockAPIClient,
    account_id: int,
    *,
    timeout_s: float | None = 5.0,
) -> set[str]:
    """Resolve the local player's Steam persona name(s) for scoreboard self-hero matching."""
    try:
        try:
            profiles = api.get_steam_profiles([int(account_id)], timeout_s=timeout_s)
        except TypeError:
            profiles = api.get_steam_profiles([int(account_id)])
    except Exception:
        return set()
    return _persona_names_from_profiles(profiles, account_id)


def _warm_local_item_icons(
    api: DeadlockAPIClient,
    catalog_ids: list[int],
    *,
    timeout_s: float = 5.0,
) -> int:
    """Download any missing shop item PNG icons into `.cache/assets/item_icons/`. Returns downloaded count."""
    assets = api.get_assets()
    cached = assets.get("item_icon_paths") or {}
    missing = [iid for iid in catalog_ids if iid not in cached]
    if not missing:
        return 0
    if not callable(getattr(api, "get_item_icon_path", None)):
        return 0

    def _fetch_one(iid: int) -> bool:
        try:
            try:
                res = api.get_item_icon_path(iid, timeout_s=timeout_s)
            except TypeError:
                res = api.get_item_icon_path(iid)
            return res is not None
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        downloaded = sum(1 for ok in pool.map(_fetch_one, missing) if ok)
    if downloaded:
        api.get_assets()  # refresh mem-cache index
    return downloaded


def _warm_local_hero_icons(
    api: DeadlockAPIClient,
    hero_ids: list[int],
    *,
    timeout_s: float = 5.0,
) -> int:
    """Download any missing playable hero icons in parallel into `.cache/assets/hero_icons/`."""
    if not hero_ids:
        return 0
    try:
        assets = api.get_assets()
        cached = assets.get("hero_icon_paths") or {}
        missing = [int(hid) for hid in hero_ids if int(hid) not in cached]
        if not missing:
            return 0
        if callable(getattr(api, "get_hero_icon_path", None)):
            def _fetch_one(hid: int) -> bool:
                try:
                    try:
                        res = api.get_hero_icon_path(hid, timeout_s=timeout_s)
                    except TypeError:
                        res = api.get_hero_icon_path(hid)
                    return res is not None
                except Exception:
                    return False

            with ThreadPoolExecutor(max_workers=6) as pool:
                downloaded = sum(1 for ok in pool.map(_fetch_one, missing) if ok)
            if downloaded:
                api.get_assets()
            return downloaded
        if callable(getattr(api, "prefetch_hero_icons", None)):
            res = api.prefetch_hero_icons(missing)
            api.get_assets()
            return len(res or {})
    except Exception:
        pass
    return 0


def _warm_local_hero_cards(
    api: DeadlockAPIClient,
    hero_ids: list[int],
    *,
    timeout_s: float = 5.0,
) -> int:
    """Download any missing playable Top-Bar hero cards (`icon_hero_card`) into `.cache/assets/hero_cards/`."""
    if not hero_ids:
        return 0
    try:
        assets = api.get_assets()
        cached = assets.get("hero_card_paths") or {}
        missing = [int(hid) for hid in hero_ids if int(hid) not in cached]
        if not missing:
            return 0
        if callable(getattr(api, "get_hero_card_path", None)):
            def _fetch_one(hid: int) -> bool:
                try:
                    try:
                        res = api.get_hero_card_path(hid, timeout_s=timeout_s)
                    except TypeError:
                        res = api.get_hero_card_path(hid)
                    return res is not None
                except Exception:
                    return False

            with ThreadPoolExecutor(max_workers=8) as pool:
                downloaded = sum(1 for ok in pool.map(_fetch_one, missing) if ok)
            if downloaded:
                api.get_assets()
            return downloaded
        if callable(getattr(api, "prefetch_hero_cards", None)):
            res = api.prefetch_hero_cards(missing)
            api.get_assets()
            return len(res or {})
    except Exception:
        pass
    return 0


def _fetch_hero_analytics_lightweight(
    api: DeadlockAPIClient,
    hero_id: int,
    *,
    timeout_s: float = 8.0,
) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], dict[str, Any]]:
    """Fetch current-patch ML model (phase + pair synergy + WPA) plus legacy item-stats/WPA fallback."""
    patch_model: dict[str, Any] = {}
    if callable(getattr(api, "get_hero_patch_model_data", None)):
        try:
            try:
                patch_model = api.get_hero_patch_model_data(hero_id, timeout_s=timeout_s) or {}
            except TypeError:
                patch_model = api.get_hero_patch_model_data(hero_id) or {}
        except Exception:
            patch_model = {}

    if isinstance(patch_model, dict) and patch_model.get("items"):
        return ({}, {}, patch_model)

    item_stats: dict[int, dict[str, Any]] = {}
    wpa_by_id: dict[int, dict[str, Any]] = {}
    try:
        if callable(getattr(api, "get_hero_item_stats", None)):
            try:
                item_stats = api.get_hero_item_stats(hero_id, timeout_s=timeout_s) or {}
            except TypeError:
                item_stats = api.get_hero_item_stats(hero_id) or {}
    except Exception:
        item_stats = {}
    try:
        if callable(getattr(api, "get_hero_item_wpa", None)):
            try:
                wpa_by_id = api.get_hero_item_wpa(hero_id, timeout_s=timeout_s) or {}
            except TypeError:
                wpa_by_id = api.get_hero_item_wpa(hero_id) or {}
        elif callable(getattr(api, "get_patch_analytics", None)):
            patch_stats = api.get_patch_analytics(hero_id) or {}
            wpa_by_id = patch_stats.get("item_wpa_by_id") or {}
    except Exception:
        wpa_by_id = {}
    return (item_stats, wpa_by_id, patch_model)


def _safe_alpha_composite(canvas: Image.Image, overlay: Image.Image, x: int, y: int) -> None:
    """Alpha-composite `overlay` onto RGBA `canvas` at `(x, y)` with automatic viewport clipping."""
    ov = overlay if overlay.mode == "RGBA" else overlay.convert("RGBA")
    cw, ch = canvas.size
    ow, oh = ov.size
    if x >= cw or y >= ch or (x + ow) <= 0 or (y + oh) <= 0:
        return
    src_x0 = max(0, -x)
    src_y0 = max(0, -y)
    src_x1 = min(ow, cw - x)
    src_y1 = min(oh, ch - y)
    if src_x1 <= src_x0 or src_y1 <= src_y0:
        return
    dst_x = max(0, x)
    dst_y = max(0, y)
    if src_x0 == 0 and src_y0 == 0 and src_x1 == ow and src_y1 == oh:
        canvas.alpha_composite(ov, dest=(dst_x, dst_y))
    else:
        canvas.alpha_composite(ov.crop((src_x0, src_y0, src_x1, src_y1)), dest=(dst_x, dst_y))


def _md_escape(text: str) -> str:
    return str(text or "").replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def _format_match_clock(seconds: float) -> str:
    total = max(0, int(round(float(seconds or 0.0))))
    mm, ss = divmod(total, 60)
    return f"{mm:02d}:{ss:02d}"


def build_debug_session_audit_markdown(session_dir: Path | str) -> str:
    """Read `<session_dir>/events.jsonl`, write `<session_dir>/summary.md`, and return its Markdown."""
    root = Path(session_dir)
    root.mkdir(parents=True, exist_ok=True)
    events_path = root / "events.jsonl"
    summary_path = root / "summary.md"

    records: list[dict[str, Any]] = []
    if events_path.is_file():
        for raw_line in events_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    records.append(obj)
            except ValueError:
                continue

    lines: list[str] = [f"# Deadlock Live HUD Debug Session Audit (`{root.name}`)", ""]
    if not records:
        lines.append("_No debug snapshots recorded yet in `events.jsonl`._")
        md = "\n".join(lines) + "\n"
        summary_path.write_text(md, encoding="utf-8")
        return md

    event_counts: dict[str, int] = {}
    heroes_seen: list[str] = []
    models_seen: list[str] = []
    max_owned = 0
    for rec in records:
        ev = str(rec.get("event") or "unknown")
        event_counts[ev] = event_counts.get(ev, 0) + 1
        hname = str(rec.get("hero_name") or "Unknown")
        if hname not in heroes_seen:
            heroes_seen.append(hname)
        msrc = str(rec.get("model_source") or "").strip()
        if msrc and msrc not in models_seen:
            models_seen.append(msrc)
        max_owned = max(max_owned, len(rec.get("owned_item_ids") or []))

    ev_breakdown = ", ".join(f"`{k}`: {v}" for k, v in sorted(event_counts.items()))
    first_clock = str(records[0].get("clock") or "00:00")
    last_clock = str(records[-1].get("clock") or "00:00")

    lines.extend(
        [
            "## Session Overview",
            f"- **Snapshots**: {len(records)} ({ev_breakdown})",
            f"- **Heroes**: {', '.join(heroes_seen)}",
            f"- **Clock Span**: `{first_clock}` -> `{last_clock}`",
            f"- **Max Owned Items**: {max_owned}",
            f"- **Model Sources**: {', '.join(models_seen) if models_seen else '—'}",
            "",
            "## Chronological Audit",
            "| # | Clock | Event | Bank | Owned | #1 Rec (%) | #2 / #3 | Why / Notes | Composite Image |",
            "|---:|:---:|:---|---:|---:|:---|:---|:---|:---|",
        ]
    )

    flagged_rows: list[dict[str, Any]] = []
    unknown_hero_rows: list[dict[str, Any]] = []
    tier_hint_rows: list[dict[str, Any]] = []
    early_rush_rows: list[dict[str, Any]] = []
    hoarding_runs: list[tuple[int, int, int]] = []
    cur_hoard_start: int | None = None
    cur_hoard_len = 0
    cur_hoard_max = 0

    purchases: list[tuple[str, str, list[str], int, int]] = []
    prev_owned_by_hero: dict[int | None, set[int]] = {}
    prev_bank_by_hero: dict[int | None, int] = {}

    for idx, rec in enumerate(records):
        seq = int(rec.get("seq") or (idx + 1))
        clock = str(rec.get("clock") or _format_match_clock(float(rec.get("match_time_s") or 0.0)))
        ev = str(rec.get("event") or "tab")
        flagged = bool(rec.get("flagged"))
        ev_label = f"**FLAGGED** ({ev})" if flagged else ev
        if rec.get("shop_mode"):
            ev_label += f" [{rec['shop_mode']}]"
        if rec.get("shop_active_tab"):
            ev_label += f" ({rec['shop_active_tab']})"
        if rec.get("is_spectating"):
            ev_label += " [DEAD]"

        bank = int(rec.get("unspent_souls") or 0)
        owned_ids_list = [int(i) for i in (rec.get("owned_item_ids") or [])]
        owned_names_list = [str(n) for n in (rec.get("owned_item_names") or [])]
        owned_cell = f"{len(owned_ids_list)}"
        if owned_names_list:
            shown = ", ".join(owned_names_list[:3])
            if len(owned_names_list) > 3:
                shown += f" +{len(owned_names_list) - 3}"
            owned_cell = f"{len(owned_ids_list)} ({shown})"

        opts = rec.get("options") or []
        opt1_cell = "—"
        alts_cell = "—"
        why_bits: list[str] = []
        if opts:
            o1 = opts[0]
            o1_extra = ""
            if o1.get("upgrades_from_name"):
                o1_extra = f" [from {o1['upgrades_from_name']}]"
            elif o1.get("builds_into_name"):
                o1_extra = f" [-> {o1['builds_into_name']}]"
            opt1_cell = (
                f"**{o1.get('name', '?')}** T{o1.get('tier', '?')} "
                f"({int(o1.get('effective_cost', 0)):,}, {int(round(float(o1.get('buy_prob_pct', 0.0))))}%)"
                f"{o1_extra}"
            )
            if o1.get("why"):
                why_bits.append(str(o1["why"]))
            if len(opts) >= 2:
                alt_parts = []
                for o in opts[1:3]:
                    tag_s = f" -> {o['builds_into_name']}" if o.get("builds_into_name") else ""
                    alt_parts.append(
                        f"{o.get('name', '?')} ({int(o.get('effective_cost', 0)):,}, "
                        f"{int(round(float(o.get('buy_prob_pct', 0.0))))}%{tag_s})"
                    )
                alts_cell = " / ".join(alt_parts)

            mt_s = float(rec.get("match_time_s") or 0.0)
            if (
                mt_s < 660.0
                and len(owned_ids_list) < 4
                and int(o1.get("tier") or 0) >= 3
                and not o1.get("upgrades_from_name")
            ):
                early_rush_rows.append(rec)

        if rec.get("note"):
            why_bits.append(f"Note: {rec['note']}")
        why_cell = " ; ".join(why_bits) if why_bits else "—"

        img_name = str(rec.get("image") or "")
        img_cell = f"[{img_name}]({img_name})" if img_name else "—"

        lines.append(
            f"| {seq} | `{clock}` | {_md_escape(ev_label)} | {bank:,} | {_md_escape(owned_cell)} | "
            f"{_md_escape(opt1_cell)} | {_md_escape(alts_cell)} | {_md_escape(why_cell)} | {img_cell} |"
        )

        # Track purchase deltas per hero
        hid = rec.get("hero_id")
        cur_owned_set = set(owned_ids_list)
        if hid in prev_owned_by_hero:
            added = cur_owned_set - prev_owned_by_hero[hid]
            if added:
                id_to_name = dict(zip(owned_ids_list, owned_names_list))
                added_names = [id_to_name.get(aid, f"Item {aid}") for aid in sorted(added)]
                purchases.append((clock, ev, added_names, prev_bank_by_hero.get(hid, bank), bank))
        prev_owned_by_hero[hid] = cur_owned_set
        prev_bank_by_hero[hid] = bank

        # Collect automatic sanity flags
        if flagged:
            flagged_rows.append(rec)
        if rec.get("hero_id") is None or str(rec.get("hero_name") or "").lower() == "unknown":
            unknown_hero_rows.append(rec)
        if rec.get("shop_mode") == "tier_hint":
            tier_hint_rows.append(rec)
        if bank >= 3200:
            if cur_hoard_start is None:
                cur_hoard_start = seq
                cur_hoard_len = 1
                cur_hoard_max = bank
            else:
                cur_hoard_len += 1
                cur_hoard_max = max(cur_hoard_max, bank)
        else:
            if cur_hoard_start is not None and cur_hoard_len >= 3:
                hoarding_runs.append((cur_hoard_start, seq - 1, cur_hoard_max))
            cur_hoard_start = None
            cur_hoard_len = 0
            cur_hoard_max = 0

    if cur_hoard_start is not None and cur_hoard_len >= 3:
        hoarding_runs.append((cur_hoard_start, int(records[-1].get("seq") or len(records)), cur_hoard_max))

    lines.extend(["", "## Purchase Timeline"])
    if purchases:
        lines.append("| Clock | Event | Newly Detected Items | Bank Before -> After |")
        lines.append("|:---:|:---|:---|---:|")
        for p_clock, p_ev, p_names, b_before, b_after in purchases:
            lines.append(
                f"| `{p_clock}` | {_md_escape(p_ev)} | {_md_escape(', '.join(p_names))} | "
                f"{b_before:,} -> {b_after:,} |"
            )
    else:
        lines.append("_No new item purchases detected between snapshots._")

    lines.extend(["", "## Automatic Sanity Flags"])
    any_flag = False
    if flagged_rows:
        any_flag = True
        lines.append(f"- **F10 Bookmarks ({len(flagged_rows)})**:")
        for fr in flagged_rows:
            opts_f = fr.get("options") or []
            top_s = f"{opts_f[0]['name']} ({int(opts_f[0].get('effective_cost', 0)):,})" if opts_f else "—"
            lines.append(
                f"  - `#{int(fr.get('seq') or 0):04d}` at `{fr.get('clock', '00:00')}` "
                f"({fr.get('hero_name', 'Unknown')}, {int(fr.get('unspent_souls') or 0):,} bank, "
                f"#1: {top_s}) -> [{fr.get('image', '')}]({fr.get('image', '')})"
            )
    if unknown_hero_rows:
        any_flag = True
        seqs = ", ".join(f"#{int(r.get('seq') or 0):04d}" for r in unknown_hero_rows)
        lines.append(f"- **Unknown Hero Frames ({len(unknown_hero_rows)})**: {seqs}")
    if hoarding_runs:
        any_flag = True
        spans = ", ".join(f"#{s0:04d}..#{s1:04d} (peak {pk:,})" for s0, s1, pk in hoarding_runs)
        lines.append(f"- **Unspent Souls >= 3,200 across 3+ consecutive scans**: {spans}")
    if tier_hint_rows:
        any_flag = True
        details = ", ".join(
            f"#{int(r.get('seq') or 0):04d} ({r.get('shop_primary_name') or '?'} on {r.get('shop_active_tab') or '?'})"
            for r in tier_hint_rows
        )
        lines.append(f"- **Shop `tier_hint` Fallbacks ({len(tier_hint_rows)})**: {details}")
    if early_rush_rows:
        any_flag = True
        details = ", ".join(
            f"#{int(r.get('seq') or 0):04d} (`{r.get('clock', '00:00')}` -> {(r.get('options') or [{}])[0].get('name', '?')})"
            for r in early_rush_rows
        )
        lines.append(f"- **Early Expensive Unowned Tier-3+ Suggestions ({len(early_rush_rows)})**: {details}")
    if not any_flag:
        lines.append("- None — all recorded scans passed automatic sanity checks.")

    md = "\n".join(lines) + "\n"
    summary_path.write_text(md, encoding="utf-8")
    return md


class DebugSessionRecorder:
    """Thread-safe offline recorder that composites overlays onto captured frames for post-match audits.

    Solves Win32 `WDA_EXCLUDEFROMCAPTURE` invisibility by alpha-compositing the exact rendered
    `LayeredCardOverlay` and/or `ShopGuideOverlay` onto each captured TAB, Shop, or `F10`-flagged frame,
    emitting `<seq>_<clock>_<event>.jpg`, `events.jsonl`, and an auto-refreshed `summary.md`.
    """

    def __init__(self, session_dir: Path | str, *, max_auto_snapshots: int = 120) -> None:
        self.session_dir = Path(session_dir)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.session_dir / "events.jsonl"
        self.summary_path = self.session_dir / "summary.md"
        self.max_auto_snapshots = max(1, int(max_auto_snapshots))
        self._lock = threading.Lock()
        self._seq = 0
        self._auto_count = 0
        self._last_tab_key: tuple[int | None, frozenset[int], int | None] | None = None
        self._last_tab_souls: int | None = None
        self._last_tab_ts: float = 0.0
        self._last_shop_key: tuple[str, str | None, int | None, frozenset[int]] | None = None
        self._last_shop_ts: float = 0.0

    def should_record_tab(
        self,
        state: LiveHudState,
        rec: LiveRecommendation | None,
        now_mono: float,
    ) -> bool:
        """Throttle automatic TAB captures to meaningful state transitions or periodic 20s heartbeats."""
        with self._lock:
            if self._auto_count >= self.max_auto_snapshots:
                return False
            buy_id = rec.buy_now.item_id if rec is not None else None
            key = (state.hero_id, frozenset(int(i) for i in state.owned_item_ids), buy_id)
            souls = int(state.unspent_souls)
            first = self._last_tab_key is None
            changed = key != self._last_tab_key
            souls_jumped = self._last_tab_souls is not None and abs(souls - self._last_tab_souls) >= 400
            periodic = (float(now_mono) - self._last_tab_ts) >= 20.0
            if first or changed or souls_jumped or periodic:
                self._last_tab_key = key
                self._last_tab_souls = souls
                self._last_tab_ts = float(now_mono)
                return True
            return False

    def should_record_shop(
        self,
        plan: ShopGuidePlan,
        active_tab: str | None,
        owned_ids: set[int] | frozenset[int],
        now_mono: float,
    ) -> bool:
        """Record shop frames whenever guide mode, active tab, target item, or owned items change."""
        with self._lock:
            if plan.mode == "none" or self._auto_count >= self.max_auto_snapshots:
                return False
            primary_id = plan.primary_item.item_id if plan.primary_item is not None else None
            owned_f = frozenset(int(i) for i in owned_ids)
            key = (str(plan.mode), active_tab, primary_id, owned_f)
            if key == self._last_shop_key:
                return False
            prev_mode = self._last_shop_key[0] if self._last_shop_key is not None else None
            prev_owned = self._last_shop_key[3] if self._last_shop_key is not None else None
            major_change = (
                (self._last_shop_key is None)
                or (str(plan.mode) != prev_mode)
                or (owned_f != prev_owned)
            )
            if not major_change and (float(now_mono) - self._last_shop_ts) < 1.0:
                return False
            self._last_shop_key = key
            self._last_shop_ts = float(now_mono)
            return True

    def record_snapshot(
        self,
        *,
        event: str,
        frame: Image.Image,
        state: LiveHudState | None,
        rec: LiveRecommendation | None,
        catalog: dict[int, Any] | None = None,
        card_img: Image.Image | None = None,
        card_pos: tuple[int, int] | None = None,
        mini_pill_tuple: tuple[Image.Image, int, int] | None = None,
        shop_overlay_tuple: tuple[Image.Image, int, int] | None = None,
        monitor_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
        shop_plan: ShopGuidePlan | None = None,
        shop_active_tab: str | None = None,
        flagged: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        """Composite active overlay(s) onto `frame`, save JPEG, append JSONL, and refresh `summary.md`."""
        with self._lock:
            self._seq += 1
            if not flagged:
                self._auto_count += 1
            seq = self._seq

            match_time_s = float(state.match_time_s) if state is not None else 0.0
            total_s = max(0, int(round(match_time_s)))
            mm, ss = divmod(total_s, 60)
            clock_str = f"{mm:02d}:{ss:02d}"
            slug = "".join(ch for ch in str(event or "snap").lower() if ch.isalnum() or ch == "_") or "snap"
            img_name = f"{seq:04d}_{mm:02d}m{ss:02d}s_{slug}.jpg"
            img_path = self.session_dir / img_name

            canvas = frame.convert("RGBA")
            mon_l, mon_t = int(monitor_rect[0]), int(monitor_rect[1])

            if shop_overlay_tuple is not None:
                sg_img, sg_x, sg_y = shop_overlay_tuple
                _safe_alpha_composite(canvas, sg_img, int(sg_x) - mon_l, int(sg_y) - mon_t)

            if card_img is not None:
                card_w, card_h = card_img.size
                if card_pos is not None:
                    cx = max(0, min(max(0, canvas.width - card_w), int(card_pos[0]) - mon_l))
                    cy = max(0, min(max(0, canvas.height - card_h), int(card_pos[1]) - mon_t))
                    _safe_alpha_composite(canvas, card_img, cx, cy)
                elif card_img.size == CARD_SIZE:
                    lx0, ly0, _, _ = shop_left_card_screen_rect(monitor_rect, card_img.size)
                    cx = max(0, min(max(0, canvas.width - card_w), int(lx0) - mon_l))
                    cy = max(0, min(max(0, canvas.height - card_h), int(ly0) - mon_t))
                    _safe_alpha_composite(canvas, card_img, cx, cy)
                else:
                    _safe_alpha_composite(canvas, card_img, max(0, canvas.width - card_w - 22), 18)

            if mini_pill_tuple is not None:
                mp_img, mp_x, mp_y = mini_pill_tuple
                _safe_alpha_composite(canvas, mp_img, int(mp_x) - mon_l, int(mp_y) - mon_t)

            # Render compact top-left watermark pill on a separate RGBA layer for true alpha blending
            hero_lbl = (state.hero_name if (state is not None and state.hero_name) else "Unknown")
            bank_val = int(state.unspent_souls) if state is not None else 0
            ev_tag = "FLAGGED F10" if flagged else str(event or "SNAP").upper()
            raw_wm = f"DEBUG #{seq:04d} · {ev_tag} · {clock_str} · {hero_lbl} · {bank_val:,} bank"
            f_wm = load_font("mono_bold", 12)
            probe_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1), (0, 0, 0, 0)), "RGBA")
            max_wm_text_w = max(80.0, float(canvas.width) - 52.0)
            wm_txt = truncate_text(probe_draw, raw_wm, f_wm, max_wm_text_w)
            wm_ink_w, _, _ = measure_text(probe_draw, wm_txt, f_wm)
            wm_w = int(math.ceil(wm_ink_w)) + 20
            wm_h = 26
            wm_layer = Image.new("RGBA", (wm_w + 2, wm_h + 2), (0, 0, 0, 0))
            wm_bg = (48, 30, 16, 232) if flagged else (20, 22, 22, 224)
            wm_border = (242, 166, 90, 255) if flagged else (72, 152, 132, 240)
            wm_fg = (255, 226, 184, 255) if flagged else _INK_TEAL
            _draw_optically_centered_pill(
                ImageDraw.Draw(wm_layer, "RGBA"),
                0,
                0,
                wm_txt,
                font=f_wm,
                bg=wm_bg,
                border=wm_border,
                fg=wm_fg,
                pad_x=10,
                height=wm_h,
                radius=6,
            )
            _safe_alpha_composite(canvas, wm_layer, 14, 14)

            canvas.convert("RGB").save(img_path, format="JPEG", quality=88, optimize=True)

            owned_ids = sorted(int(i) for i in (state.owned_item_ids if state is not None else ()))
            cat = catalog or {}
            owned_names = [
                cat[iid].name if (iid in cat and hasattr(cat[iid], "name")) else f"Item {iid}"
                for iid in owned_ids
            ]

            opts_src = (
                list(rec.options[:3])
                if (rec is not None and rec.options)
                else ([rec.buy_now] if rec is not None else [])
            )
            opts_payload = [
                {
                    "rank": idx + 1,
                    "item_id": int(o.item_id),
                    "name": str(o.name),
                    "slot_type": str(o.slot_type),
                    "tier": int(o.tier),
                    "base_cost": int(o.base_cost),
                    "effective_cost": int(o.effective_cost),
                    "buy_prob_pct": float(o.buy_prob_pct),
                    "affordable_now": bool(o.affordable_now),
                    "option_tag": str(o.option_tag or ""),
                    "upgrades_from_name": o.upgrades_from_name,
                    "builds_into_name": o.builds_into_name,
                    "why": str(o.why),
                }
                for idx, o in enumerate(opts_src)
            ]

            record: dict[str, Any] = {
                "seq": seq,
                "ts_utc": datetime.now(timezone.utc).isoformat(),
                "event": str(event),
                "flagged": bool(flagged),
                "note": str(note or ""),
                "image": img_name,
                "hero_id": state.hero_id if state is not None else None,
                "hero_name": hero_lbl,
                "match_time_s": round(match_time_s, 1),
                "clock": clock_str,
                "clock_parsed": bool(state.clock_parsed) if state is not None else False,
                "is_spectating": bool(state.is_spectating) if state is not None else False,
                "unspent_souls": bank_val,
                "kills": int(state.kills) if state is not None else 0,
                "deaths": int(state.deaths) if state is not None else 0,
                "assists": int(state.assists) if state is not None else 0,
                "player_souls": state.player_souls if state is not None else None,
                "lobby_median_souls": state.lobby_median_souls if state is not None else None,
                "incoming_weapon_pct": float(state.incoming_weapon_pct) if state is not None else 50.0,
                "incoming_spirit_pct": float(state.incoming_spirit_pct) if state is not None else 50.0,
                "owned_item_ids": owned_ids,
                "owned_item_names": owned_names,
                "enemy_heroes": [e.hero_name for e in state.enemy_heroes] if state is not None else [],
                "model_source": rec.model_source if rec is not None else "",
                "options": opts_payload,
                "shop_mode": shop_plan.mode if shop_plan is not None else None,
                "shop_active_tab": shop_active_tab,
                "shop_primary_name": (
                    shop_plan.primary_item.name
                    if (shop_plan is not None and shop_plan.primary_item is not None)
                    else None
                ),
            }

            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

            if seq % 5 == 0:
                build_debug_session_audit_markdown(self.session_dir)

            out = dict(record)
            out["image_path"] = str(img_path)
            return out

    def finalize(self) -> Path:
        """Write the final `summary.md` audit digest and return its path."""
        with self._lock:
            build_debug_session_audit_markdown(self.session_dir)
            return self.summary_path


def run_live_hud_preview(
    *,
    screenshot_path: str | Path | None = None,
    preview_out: str | Path,
    hero_arg: str | int | None = None,
    account_id: int | None = None,
    api_client: DeadlockAPIClient | None = None,
    unspent_override: int | None = None,
    weapon_pct_override: float | None = None,
    preview_picker: bool = False,
    hovered_tile_key: str | None = None,
) -> dict[str, Any]:
    """Run one deterministic 100% local pass and save a 1:1 Card or Hero Picker PNG for preview / QA."""
    api = api_client if api_client is not None else DeadlockAPIClient()
    assets = api.get_assets()
    steam_ident = discover_local_steam_identity(account_id_override=account_id)
    eff_account_id = steam_ident.account_id
    shop_tab_meta = discover_shop_tab_meta(
        steam_path=steam_ident.steam_path,
        account_id=eff_account_id,
    )

    if preview_picker:
        playable = get_playable_heroes(assets)
        playable_ids = {int(h["id"]) for h in playable}
        _warm_local_hero_icons(api, sorted(playable_ids))
        assets = api.get_assets()
        recent_ids = (
            _get_recent_hero_ids(api, eff_account_id, playable_ids, limit=3)
            if eff_account_id is not None
            else []
        )
        current_hid, _ = _resolve_explicit_hero_arg(hero_arg, assets)
        layout: dict[str, Any] = {}
        picker_img = render_hero_picker_card(
            playable,
            assets,
            recent_hero_ids=recent_ids,
            hovered_tile_key=hovered_tile_key,
            current_hero_id=current_hid,
            out_layout=layout,
        )
        out_path = Path(preview_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        picker_img.save(out_path, format="PNG")
        return {
            "preview_path": out_path,
            "mode": "picker",
            "hero_count": len(playable),
            "recent_hero_ids": recent_ids,
            "layout": layout,
        }

    catalog = build_shop_catalog(assets)
    hero_id, hero_name = _resolve_hero_arg(hero_arg, assets, api, eff_account_id)

    if hero_id:
        hero_item_stats, item_wpa_by_id, patch_model = _fetch_hero_analytics_lightweight(api, hero_id)
    else:
        hero_item_stats, item_wpa_by_id, patch_model = {}, {}, {}

    t0 = time.perf_counter()
    if screenshot_path is not None:
        playable_ids_prev = [int(h["id"]) for h in get_playable_heroes(assets) if h.get("id") is not None]
        if playable_ids_prev:
            if _warm_local_hero_cards(api, sorted(playable_ids_prev), timeout_s=4.0):
                assets = api.get_assets()
        with Image.open(screenshot_path) as raw_shot:
            shot = raw_shot.convert("RGB")
        matcher = IconCatalogMatcher(
            item_icon_paths=assets.get("item_icon_paths"),
            hero_icon_paths=assets.get("hero_icon_paths"),
            hero_card_paths=assets.get("hero_card_paths"),
        )
        preview_personas: set[str] = set(steam_ident.persona_names)
        if eff_account_id is not None and callable(getattr(api, "peek_cached_steam_profiles", None)):
            try:
                profs_cached, _ = api.peek_cached_steam_profiles([int(eff_account_id)])
                preview_personas.update(_persona_names_from_profiles(profs_cached, eff_account_id))
            except Exception:
                pass
        preview_ocr: dict[str, OcrResult] = {}
        preview_meta: dict[str, Any] = {}
        state = extract_hud_state(
            shot,
            assets,
            fallback_hero_id=hero_id,
            fallback_hero_name=hero_name,
            matcher=matcher,
            include_self_panel=(hero_arg is None),
            out_ocr=preview_ocr,
            self_persona_names=preview_personas,
            out_meta=preview_meta,
        )
        if hero_arg is None:
            det_id, det_name = detect_self_hero(
                shot,
                assets,
                self_persona_names=preview_personas,
                precomputed_self_ocr=preview_ocr.get("self_panel"),
                precomputed_board_ocr=preview_ocr.get("board"),
                matcher=matcher,
                is_spectating=state.is_spectating,
                board_ocr_size=preview_meta.get("board_ocr_size"),
                self_column_x_norm=state.self_column_x_norm,
            )
            if det_id is not None and det_name:
                if det_id != hero_id:
                    hero_id = det_id
                    hero_name = det_name
                    hero_item_stats, item_wpa_by_id, patch_model = _fetch_hero_analytics_lightweight(api, hero_id)
                state.hero_id = det_id
                state.hero_name = det_name
    else:
        # Representative mid-game synthetic scenario for offline card preview (shows Save vs Spend Now + %)
        wp = float(weapon_pct_override) if weapon_pct_override is not None else 66.0
        state = LiveHudState(
            hero_id=hero_id,
            hero_name=hero_name,
            unspent_souls=int(unspent_override) if unspent_override is not None else 1650,
            match_time_s=1120.0,
            kills=5,
            deaths=3,
            assists=6,
            player_souls=22400,
            lobby_median_souls=21500,
            team_soul_diff=2800,
            incoming_weapon_pct=wp,
            incoming_spirit_pct=round(100.0 - wp, 1),
            owned_item_ids={1998374645, 2829638276},  # Mystic Burst, Extra Regen
            enemy_heroes=[
                EnemyHeroState(hero_id=80, hero_name="Silver", souls=26800, kills=9, deaths=2, is_fed=True),
                EnemyHeroState(hero_id=64, hero_name="Drifter", souls=23100, kills=6, deaths=4, is_fed=False),
                EnemyHeroState(hero_id=11, hero_name="Dynamo", souls=20500, kills=2, deaths=4, is_fed=False),
            ],
        )

    rec = recommend_items(
        state,
        assets,
        hero_item_stats=hero_item_stats,
        item_wpa_by_id=item_wpa_by_id,
        patch_model=patch_model or None,
        catalog=catalog,
    )
    rec.latency_ms = (time.perf_counter() - t0) * 1000.0

    # Ensure icons for all surfaced top options and active hero are cached locally before rendering
    need_icons = [o.item_id for o in (rec.options or [rec.buy_now])]
    if rec.next_up is not None and rec.next_up.item_id not in need_icons:
        need_icons.append(rec.next_up.item_id)
    api.prefetch_item_icons(need_icons)
    if hero_id is not None:
        _warm_local_hero_icons(api, [hero_id])
    assets = api.get_assets()

    layout = {}
    card_img = render_live_hud_card(rec, assets, out_layout=layout, shop_tab_meta=shop_tab_meta)
    out_path = Path(preview_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    card_img.save(out_path, format="PNG")
    return {
        "preview_path": out_path,
        "mode": "card",
        "recommendation": rec,
        "layout": layout,
    }


@dataclass
class LiveHudController:
    """Thread-safe runtime control & status bridge between the Desktop Studio/Tray UI and `run_live_hud`."""

    stop_event: threading.Event = field(default_factory=threading.Event)
    request_picker_event: threading.Event = field(default_factory=threading.Event)
    request_patch_sync_event: threading.Event = field(default_factory=threading.Event)
    wake_event: threading.Event = field(default_factory=threading.Event)
    paused: bool = False
    shop_guide_enabled: bool = True
    combat_pill_enabled: bool = True
    lock: threading.Lock = field(default_factory=threading.Lock)
    active_hero_name: str | None = None
    in_deadlock_fg: bool = False
    cached_item_icons: int = 0
    cached_hero_icons: int = 0
    playable_hero_count: int = 0
    shop_item_count: int = 0
    ocr_available: bool = False
    patch_label: str = "Current Patch"
    last_status_line: str = "Armed — hold TAB or open Shop in Deadlock"
    sync_in_progress: bool = False

    def wake(self) -> None:
        self.wake_event.set()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "paused": bool(self.paused),
                "shop_guide_enabled": bool(self.shop_guide_enabled),
                "combat_pill_enabled": bool(self.combat_pill_enabled),
                "active_hero_name": self.active_hero_name,
                "in_deadlock_fg": bool(self.in_deadlock_fg),
                "cached_item_icons": int(self.cached_item_icons),
                "cached_hero_icons": int(self.cached_hero_icons),
                "playable_hero_count": int(self.playable_hero_count),
                "shop_item_count": int(self.shop_item_count),
                "ocr_available": bool(self.ocr_available),
                "patch_label": str(self.patch_label),
                "last_status_line": str(self.last_status_line),
                "sync_in_progress": bool(self.sync_in_progress),
            }

    def update(self, **kwargs: Any) -> None:
        with self.lock:
            for k, v in kwargs.items():
                if hasattr(self, k):
                    setattr(self, k, v)


def run_live_hud(
    *,
    hero_arg: str | int | None = None,
    account_id: int | None = None,
    linger_s: float = 0.0,
    hold_ms: int = 40,
    cooldown_s: float = 0.35,
    any_window: bool = False,
    shop_guide: bool = True,
    combat_pill: bool = True,
    combat_poll_s: float = 2.0,
    debug_session_dir: Path | str | None = None,
    api_client: DeadlockAPIClient | None = None,
    controller: LiveHudController | None = None,
) -> None:
    """Run the 100% local Tab-triggered Deadlock HUD overlay + live in-shop visual highlighter.

    Engineered for instant responsiveness and zero in-game stutter:
    - Instant Tab pop-up (`hold_ms=40` default + immediate display of cached card with async refresh).
    - Current-patch ML model (phase distributions + pair synergy + WPA) cached compactly on disk.
    - Temporal `MatchStateTracker` + smooth logistic curves + hysteresis (zero 1s recommendation flip-flop).
    - Click-through in-shop visual guide ("CLICK GREEN [6]" + glowing item card reticle) active ONLY
      while the OS cursor is visible in Deadlock (0 captures & 0% CPU during FPS combat).
    """
    enable_per_monitor_dpi_awareness()
    _set_below_normal_priority()
    owns_api = api_client is None
    api = api_client if api_client is not None else DeadlockAPIClient()

    def _slim_assets_in_place_for_hud(assets_dict: dict[str, Any]) -> None:
        """Drop non-upgrade abilities (800+ raw ability blobs) from live HUD RAM (~20 MB savings)."""
        if not owns_api or not isinstance(assets_dict, dict):
            return
        raw_items = assets_dict.get("items_by_id")
        if isinstance(raw_items, dict):
            slim_items = {
                iid: item
                for iid, item in raw_items.items()
                if isinstance(item, dict) and item.get("type") == "upgrade"
            }
            if slim_items and len(slim_items) < len(raw_items):
                assets_dict["items_by_id"] = slim_items
                gc.collect()

    print("Deadlock Live HUD (100% Local · Patch ML · Instant Tab + In-Shop Visual Guide)")
    assets = api.get_assets()
    _slim_assets_in_place_for_hud(assets)
    catalog = build_shop_catalog(assets)
    playable_heroes = get_playable_heroes(assets)
    playable_ids = {int(h["id"]) for h in playable_heroes}
    playable_map = {
        int(h["id"]): str(h.get("name") or f"Hero {h['id']}")
        for h in playable_heroes
        if h.get("id") is not None
    }

    # Zero-config local Steam discovery: automatically resolves active account, display name & shop keybinds
    steam_ident = discover_local_steam_identity(account_id_override=account_id)
    eff_account_id = steam_ident.account_id
    shop_tab_meta = discover_shop_tab_meta(
        steam_path=steam_ident.steam_path,
        account_id=eff_account_id,
    )

    # Instant 0ms disk peek for recent heroes & Steam persona (stale caches refresh asynchronously)
    state_lock = threading.Lock()
    recent_hero_ids: list[int] = []
    history_fresh = eff_account_id is None
    if eff_account_id is not None and callable(getattr(api, "peek_cached_match_history", None)):
        try:
            hist_cached, history_fresh = api.peek_cached_match_history(eff_account_id)
            recent_hero_ids = _recent_hero_ids_from_history(hist_cached, playable_ids, limit=3)
        except Exception:
            recent_hero_ids = []
            history_fresh = False

    self_persona_names: set[str] = set(steam_ident.persona_names)
    persona_fresh = eff_account_id is None
    if eff_account_id is not None and callable(getattr(api, "peek_cached_steam_profiles", None)):
        try:
            profs_cached, persona_fresh = api.peek_cached_steam_profiles([int(eff_account_id)])
            self_persona_names.update(_persona_names_from_profiles(profs_cached, eff_account_id))
        except Exception:
            persona_fresh = False

    selected_hero_id, selected_hero_name = _resolve_explicit_hero_arg(hero_arg, assets)
    locked_cli_hero = selected_hero_id is not None
    mismatch_hero_candidate: int | None = None

    analytics_lock = threading.Lock()
    hero_analytics_cache: dict[
        int, tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], dict[str, Any]]
    ] = {}
    analytics_inflight: set[int] = set()
    analytics_updated_heroes: set[int] = set()

    assets_version = 0
    picker_cache_lock = threading.Lock()
    picker_cache_key: tuple[tuple[int, ...], int | None, int] | None = None
    picker_cache_img: Image.Image | None = None
    picker_cache_layout: dict[str, Any] = {}

    # One-time cold-cache warm of Top-Bar `icon_hero_card` PNGs so boldest-slot portrait detection
    # works on the very first TAB press (0.0 ms on all subsequent launches once cached on disk).
    if (
        len(assets.get("hero_card_paths") or {}) < max(1, len(playable_ids) // 2)
        and (
            callable(getattr(api, "get_hero_card_path", None))
            or callable(getattr(api, "prefetch_hero_cards", None))
        )
    ):
        if _warm_local_hero_cards(api, sorted(playable_ids), timeout_s=2.5):
            assets = api.get_assets()

    matcher = IconCatalogMatcher(
        item_icon_paths=assets.get("item_icon_paths"),
        hero_icon_paths=assets.get("hero_icon_paths"),
        hero_card_paths=assets.get("hero_card_paths"),
    )
    ocr_reader = LocalOcrReader()
    grabber = FastScreenGrabber()
    overlay = LayeredCardOverlay()
    shop_overlay: ShopGuideOverlay | None = None
    pill_overlay: CombatPillOverlay | None = None
    shop_was_open_prev_poll = False
    shop_card_active = False
    pill_muted_by_f9 = False
    scan_worker = _PriorityDaemonWorker(name="hud-scan")
    bg_worker = _PriorityDaemonWorker(name="hud-bg")
    tracker = MatchStateTracker()
    debug_recorder: DebugSessionRecorder | None = (
        DebugSessionRecorder(Path(debug_session_dir)) if debug_session_dir is not None else None
    )

    def _set_card_anchor(anchor: str) -> None:
        if hasattr(overlay, "set_anchor"):
            overlay.set_anchor(anchor)

    def _ensure_shop_overlay() -> ShopGuideOverlay | None:
        nonlocal shop_overlay
        if shop_overlay is not None:
            return shop_overlay
        try:
            shop_overlay = ShopGuideOverlay()
        except Exception:
            shop_overlay = None
        return shop_overlay

    def _ensure_pill_overlay() -> CombatPillOverlay | None:
        nonlocal pill_overlay
        if not combat_pill:
            return None
        if pill_overlay is not None:
            return pill_overlay
        if CombatPillOverlay is _DEFAULT_COMBAT_PILL_OVERLAY_CLS and type(overlay).__module__ != __name__:
            return None
        try:
            pill_overlay = CombatPillOverlay()
        except Exception:
            pill_overlay = None
        return pill_overlay

    def _hide_pill_overlay() -> None:
        nonlocal last_pill_img, last_pill_pos, pill_flashing_now
        if pill_overlay is not None:
            pill_overlay.hide()
        last_pill_img = None
        last_pill_pos = None
        pill_flashing_now = False

    def _deactivate_shop_card() -> None:
        nonlocal shop_card_active
        if shop_card_active:
            shop_card_active = False
            _set_card_anchor("top_left")
            overlay.hide_card(animate=False, blocking=False)

    def _hide_shop_overlay(*, reset_session: bool = True) -> None:
        nonlocal shop_was_open_prev_poll
        if reset_session:
            shop_was_open_prev_poll = False
            _deactivate_shop_card()
        if shop_overlay is not None:
            shop_overlay.hide()

    def _schedule_hero_analytics_refresh(hid: int, *, priority: int = 0) -> None:
        with analytics_lock:
            if hid in analytics_inflight:
                return
            analytics_inflight.add(hid)

        def _bg_fetch() -> None:
            try:
                stats, wpa, pmodel = _fetch_hero_analytics_lightweight(api, hid, timeout_s=8.0)
                with analytics_lock:
                    prev = hero_analytics_cache.get(hid, ({}, {}, {}))
                    merged = (
                        stats or prev[0],
                        wpa or prev[1],
                        pmodel or prev[2],
                    )
                    if merged[0] or merged[1] or merged[2] or hid not in hero_analytics_cache:
                        # Keep at most 1 active hero's 14 MB patch ML co-occurrence matrix in RAM
                        for old_hid in [k for k in hero_analytics_cache if k != hid]:
                            hero_analytics_cache.pop(old_hid, None)
                        hero_analytics_cache[hid] = merged
                    if stats or wpa or pmodel:
                        analytics_updated_heroes.add(hid)
            finally:
                with analytics_lock:
                    analytics_inflight.discard(hid)

        bg_worker.submit(_bg_fetch, priority=priority)

    def _get_hero_analytics_now(
        hid: int,
        *,
        refresh_priority: int = 0,
    ) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], dict[str, Any]]:
        """Return `(item_stats, item_wpa, patch_model)` immediately without EVER blocking on HTTP."""
        with analytics_lock:
            cached = hero_analytics_cache.get(hid)
            if cached is not None:
                return cached
        stats: dict[int, dict[str, Any]] = {}
        wpa: dict[int, dict[str, Any]] = {}
        pmodel: dict[str, Any] = {}
        stats_fresh = False
        model_fresh = False
        has_model_api = callable(getattr(api, "peek_cached_hero_patch_model_data", None))

        if has_model_api:
            try:
                pmodel, model_fresh = api.peek_cached_hero_patch_model_data(hid)
            except Exception:
                pmodel, model_fresh = {}, False
        if callable(getattr(api, "peek_cached_hero_analytics", None)):
            try:
                stats, wpa, stats_fresh = api.peek_cached_hero_analytics(hid)
            except Exception:
                stats, wpa, stats_fresh = {}, {}, False

        with analytics_lock:
            for old_hid in [k for k in hero_analytics_cache if k != hid]:
                hero_analytics_cache.pop(old_hid, None)
            hero_analytics_cache[hid] = (stats, wpa, pmodel)

        is_fresh = model_fresh if has_model_api else stats_fresh
        if not is_fresh:
            _schedule_hero_analytics_refresh(hid, priority=refresh_priority)
        return (stats, wpa, pmodel)

    def _get_or_render_picker(
        cur_recent: list[int],
        cur_hero_id: int | None,
    ) -> tuple[Image.Image, dict[str, Any]]:
        nonlocal picker_cache_key, picker_cache_img, picker_cache_layout
        with state_lock:
            cur_assets = assets
            ver = assets_version
        key = (tuple(cur_recent), cur_hero_id, ver)
        with picker_cache_lock:
            if picker_cache_key == key and picker_cache_img is not None:
                return (picker_cache_img, picker_cache_layout)
        new_layout: dict[str, Any] = {}
        rendered = render_hero_picker_card(
            playable_heroes,
            cur_assets,
            recent_hero_ids=cur_recent,
            hovered_tile_key=None,
            current_hero_id=cur_hero_id,
            out_layout=new_layout,
        )
        with picker_cache_lock:
            picker_cache_key = key
            picker_cache_img = rendered
            picker_cache_layout = new_layout
        return (rendered, new_layout)

    def _bg_warm_picker_and_icons() -> None:
        nonlocal assets, matcher, assets_version
        # 1. Pre-warm 22x22 hero icon surfaces and pre-render the Hero Picker for ~1ms first open
        for hero in playable_heroes:
            hid = hero.get("id")
            if hid is not None:
                _load_hero_icon(int(hid), assets, 22, str(hero.get("name") or f"Hero {hid}"))
        with state_lock:
            snap_recent = list(recent_hero_ids)
        _get_or_render_picker(snap_recent, selected_hero_id)

        # 2. Download any missing shop/hero PNGs off the startup critical path
        dl_items = _warm_local_item_icons(api, list(catalog.keys()), timeout_s=5.0)
        dl_heroes = _warm_local_hero_icons(api, sorted(playable_ids), timeout_s=5.0)
        dl_cards = _warm_local_hero_cards(api, sorted(playable_ids), timeout_s=5.0)
        if dl_items or dl_heroes or dl_cards:
            fresh_assets = api.get_assets()
            _slim_assets_in_place_for_hud(fresh_assets)
            fresh_matcher = IconCatalogMatcher(
                item_icon_paths=fresh_assets.get("item_icon_paths"),
                hero_icon_paths=fresh_assets.get("hero_icon_paths"),
                hero_card_paths=fresh_assets.get("hero_card_paths"),
            )
            with state_lock:
                assets = fresh_assets
                matcher = fresh_matcher
                assets_version += 1
                snap_recent = list(recent_hero_ids)
            _get_or_render_picker(snap_recent, selected_hero_id)
            if controller is not None:
                controller.update(
                    cached_item_icons=len(fresh_matcher.item_ids),
                    cached_hero_icons=len(fresh_matcher.hero_ids),
                )

    def _bg_sync_patch(force_check: bool = False) -> None:
        nonlocal assets, catalog, matcher, assets_version
        if not callable(getattr(api, "sync_with_latest_patch", None)):
            return
        if controller is not None:
            controller.update(sync_in_progress=True)
        try:
            info = api.sync_with_latest_patch(force_check=force_check, timeout_s=8.0)
            fresh_assets = api.get_assets()
            fresh_catalog = build_shop_catalog(fresh_assets)
            if info.get("patch_changed") or info.get("refreshed_icons") or force_check:
                _slim_assets_in_place_for_hud(fresh_assets)
                fresh_matcher = IconCatalogMatcher(
                    item_icon_paths=fresh_assets.get("item_icon_paths"),
                    hero_icon_paths=fresh_assets.get("hero_icon_paths"),
                    hero_card_paths=fresh_assets.get("hero_card_paths"),
                )
                with state_lock:
                    assets = fresh_assets
                    catalog = fresh_catalog
                    matcher = fresh_matcher
                    assets_version += 1
                if info.get("patch_changed") or info.get("pruned_models"):
                    with analytics_lock:
                        hero_analytics_cache.clear()
            if controller is not None:
                p_iso = str(info.get("patch_iso") or "Current Patch")
                controller.update(
                    patch_label=f"Patch {p_iso}" if p_iso != "Current Patch" else p_iso,
                    shop_item_count=len(fresh_catalog),
                    playable_hero_count=int(info.get("playable_hero_count") or len(playable_heroes)),
                    cached_item_icons=len(fresh_assets.get("item_icon_paths") or {}),
                    cached_hero_icons=len(fresh_assets.get("hero_card_paths") or {}),
                    last_status_line=(
                        f"Synced {p_iso} ({info.get('refreshed_icons', 0)} icons updated)"
                        if force_check or info.get("patch_changed")
                        else f"Up to date · Patch {p_iso}"
                    ),
                )
        except Exception:
            if controller is not None:
                controller.update(last_status_line="Offline cache mode (patch check skipped)")
        finally:
            if controller is not None:
                controller.update(sync_in_progress=False)

    def _bg_refresh_profile_and_history() -> None:
        if eff_account_id is None:
            return
        if not history_fresh:
            fresh_recent = _get_recent_hero_ids(api, eff_account_id, playable_ids, limit=3, timeout_s=5.0)
            if fresh_recent:
                with state_lock:
                    if not recent_hero_ids:
                        recent_hero_ids[:] = fresh_recent
        if not persona_fresh:
            fresh_names = _get_self_persona_names(api, eff_account_id, timeout_s=5.0)
            if fresh_names:
                with state_lock:
                    self_persona_names.update(fresh_names)

    # Pre-warm compact 2-engine WinRT OCR pool, picker surfaces, and icon assets (defer hero ML until locked)
    scan_worker.submit(ocr_reader.warmup, 2, priority=1)
    bg_worker.submit(_bg_warm_picker_and_icons, priority=1)
    if controller is not None:
        controller.update(
            active_hero_name=selected_hero_name,
            cached_item_icons=len(matcher.item_ids),
            cached_hero_icons=len(matcher.hero_ids),
            playable_hero_count=len(playable_heroes),
            shop_item_count=len(catalog),
            ocr_available=bool(ocr_reader.available),
        )
        bg_worker.submit(_bg_sync_patch, False, priority=2)
    if eff_account_id is not None and (not history_fresh or not persona_fresh):
        bg_worker.submit(_bg_refresh_profile_and_history, priority=2)

    if selected_hero_id is not None:
        _get_hero_analytics_now(selected_hero_id, refresh_priority=1)

    vk_lbutton = 0x01
    vk_tab = 0x09
    vk_f5 = 0x74
    vk_f6 = 0x75
    vk_f7 = 0x76
    vk_f8 = 0x77
    vk_f9 = 0x78
    vk_f10 = 0x79
    hold_s = max(0.0, float(hold_ms) / 1000.0)

    hero_banner = selected_hero_name or "Auto-detect on TAB (or click hero picker)"
    print(
        f"  Ready | Hero: {hero_banner} | Cached Icons: {len(matcher.item_ids)} items, "
        f"{len(matcher.hero_ids)} heroes | Local WinRT OCR: {'ON' if ocr_reader.available else 'OFF'}"
    )
    f10_hint = " | F10 flag moment" if debug_recorder is not None else ""
    print(
        f"  Controls: Hold TAB (>={hold_ms}ms) or open Shop -> click any row (#1-#3) to pin target | "
        f"F6 mark owned | F7 hero | F8 rescan | F9 hide{f10_hint}"
    )
    if debug_recorder is not None:
        print(
            f"  Debug Session: {debug_recorder.session_dir} "
            "(auto-recording composited TAB/Shop frames; press F10 to flag any weird suggestion)"
        )
    if combat_pill:
        print("  Privacy: 100% local vision (tiny 2s combat $SOULS strip only), 0 cloud uploads.")
    else:
        print("  Privacy: 0 captures during combat, 0 cloud uploads.")

    tab_down_since: float | None = None
    tab_triggered_this_hold = False
    last_scan_ts = 0.0
    hide_at_ts: float | None = None
    manual_show_until_ts: float | None = None
    last_card_img: Image.Image | None = None
    last_hud_state: LiveHudState | None = None
    last_recommendation: LiveRecommendation | None = None
    last_recommended_item_id: int | None = None
    pinned_option_index = 0
    hovered_card_row: int | None = None
    last_pill_img: Image.Image | None = None
    last_pill_pos: tuple[int, int] | None = None
    pill_affordable_key: tuple[int, int] | None = None
    pill_affordable_since_ts: float | None = None
    pill_flashing_now = False
    pill_frame_cache_key: tuple[Any, ...] | None = None
    pill_frame_cache: dict[int, Image.Image] = {}

    picker_open = False
    manual_picker = False
    picker_opened_ts = 0.0
    picker_layout: dict[str, Any] = {}
    picker_base_img: Image.Image | None = None
    picker_work_img: Image.Image | None = None
    hovered_tile_key: str | None = None

    scan_gen = 0
    pending_scan_gen = 0
    pending_scan_future: Future[Any] | None = None
    queued_scan_force: bool | None = None

    shop_gen = 0
    last_shop_poll_ts = 0.0
    pending_shop_future: Future[Any] | None = None
    last_shop_mon_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    last_shop_overlay_tuple: tuple[Image.Image, int, int] | None = None
    last_shop_plan: ShopGuidePlan | None = None
    last_shop_active_tab: str | None = None
    last_scan_mon_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    combat_poll_gen = 0
    last_combat_poll_ts = 0.0
    pending_combat_future: Future[Any] | None = None
    last_combat_sig: np.ndarray | None = None
    pending_debug_futures: list[Future[Any]] = []

    def _submit_debug_job(fn: Callable[..., Any], *, priority: int = 2) -> None:
        pending_debug_futures[:] = [f for f in pending_debug_futures if not f.done()]
        pending_debug_futures.append(bg_worker.submit(fn, priority=priority))

    prev_f5 = False
    prev_f6 = False
    prev_f7 = False
    prev_f8 = False
    prev_f9 = False
    prev_f10 = False
    prev_lbtn = False

    def _snapshot_state(st: LiveHudState | None) -> LiveHudState | None:
        if st is None:
            return None
        return replace(
            st,
            owned_item_ids=set(st.owned_item_ids),
            enemy_heroes=list(st.enemy_heroes),
        )

    def _clear_card_hover_if_needed() -> None:
        nonlocal hovered_card_row
        if hovered_card_row is not None:
            hovered_card_row = None
            overlay.set_interactive(False)
            if (
                not picker_open
                and overlay.visible
                and not getattr(overlay, "is_fading_out", False)
                and last_card_img is not None
                and hasattr(overlay, "update_content")
            ):
                overlay.update_content(last_card_img)

    def _sync_overlay_monitor() -> tuple[int, int, int, int]:
        rect = _get_target_monitor_rect(use_foreground=(not any_window))
        if hasattr(overlay, "set_monitor_rect"):
            overlay.set_monitor_rect(*rect)
        return rect

    def _refresh_pill_if_active(
        in_target_now: bool,
        tab_down_now: bool,
        now_ts: float | None = None,
    ) -> None:
        nonlocal last_pill_img, last_pill_pos
        nonlocal pill_affordable_key, pill_affordable_since_ts, pill_flashing_now
        nonlocal pill_frame_cache_key
        if pill_muted_by_f9 or selected_hero_id is None or last_recommendation is None:
            pill_affordable_key = None
            pill_affordable_since_ts = None
        if (
            not combat_pill
            or pill_muted_by_f9
            or not in_target_now
            or tab_down_now
            or picker_open
            or shop_card_active
            or shop_was_open_prev_poll
            or overlay.visible
            or selected_hero_id is None
            or last_recommendation is None
        ):
            _hide_pill_overlay()
            return
        p_ov = _ensure_pill_overlay()
        if p_ov is None:
            return
        ts = time.monotonic() if now_ts is None else float(now_ts)
        mon_rect = _get_target_monitor_rect(use_foreground=(not any_window))
        px, py = combat_mini_pill_screen_pos(mon_rect)
        opts = list(last_recommendation.options[:3]) if last_recommendation.options else [last_recommendation.buy_now]
        idx = pinned_option_index if 0 <= int(pinned_option_index) < len(opts) else 0
        tgt = opts[idx]
        deficit = 0 if tgt.affordable_now else max(1, int(tgt.effective_cost) - int(last_recommendation.state.unspent_souls))
        if tgt.affordable_now:
            akey = (int(tgt.item_id), int(idx))
            if pill_affordable_key != akey or pill_affordable_since_ts is None:
                pill_affordable_key = akey
                pill_affordable_since_ts = ts
            f_phase, is_flashing = compute_buy_now_flash_phase(max(0.0, ts - pill_affordable_since_ts))
            flash_bucket = int(round(f_phase * _BUY_FLASH_QUANT_STEPS))
            pill_flashing_now = bool(is_flashing)
        else:
            pill_affordable_key = None
            pill_affordable_since_ts = None
            flash_bucket = 0
            pill_flashing_now = False

        pill_sig = (
            int(tgt.item_id),
            bool(tgt.affordable_now),
            int(deficit),
            int(tgt.effective_cost),
            int(idx),
            int(px),
            int(py),
            int(assets_version),
            int(flash_bucket),
        )
        if p_ov.visible and getattr(p_ov, "_last_sig", None) == pill_sig and last_pill_img is not None:
            return
        base_cache_key = (
            int(tgt.item_id),
            bool(tgt.affordable_now),
            int(deficit),
            int(tgt.effective_cost),
            int(idx),
            int(assets_version),
        )
        if pill_frame_cache_key != base_cache_key:
            pill_frame_cache_key = base_cache_key
            pill_frame_cache.clear()
        pill_img = pill_frame_cache.get(flash_bucket)
        if pill_img is None:
            with state_lock:
                cur_assets = assets
            pill_img = render_combat_mini_pill(
                last_recommendation,
                cur_assets,
                shop_tab_meta=shop_tab_meta,
                pinned_option_index=pinned_option_index,
                flash_phase=(float(flash_bucket) / float(_BUY_FLASH_QUANT_STEPS)),
            )
            pill_frame_cache[flash_bucket] = pill_img
        last_pill_img = pill_img
        last_pill_pos = (px, py)
        p_ov.show_at(pill_img, px, py, signature=pill_sig)

    def _open_picker(*, manual: bool) -> None:
        nonlocal picker_open, manual_picker, picker_opened_ts, picker_layout
        nonlocal picker_base_img, picker_work_img, hovered_tile_key, hide_at_ts, shop_gen
        nonlocal pill_muted_by_f9, combat_poll_gen, hovered_card_row
        hovered_card_row = None
        pill_muted_by_f9 = False
        combat_poll_gen += 1
        _hide_pill_overlay()
        _hide_shop_overlay()
        _set_card_anchor("top_right")
        shop_gen += 1
        _sync_overlay_monitor()
        picker_open = True
        manual_picker = manual
        picker_opened_ts = time.monotonic()
        hide_at_ts = None
        hovered_tile_key = None
        with state_lock:
            snap_recent = list(recent_hero_ids)
        base_img, cached_layout = _get_or_render_picker(snap_recent, selected_hero_id)
        picker_layout = cached_layout
        picker_base_img = base_img
        picker_work_img = base_img.copy()
        overlay.pop_clicks()
        overlay.show_card(picker_work_img, interactive=True, animate=True, blocking=False)
        print(f"  [{time.strftime('%H:%M:%S')}] Hero not locked — click your hero in the top-right picker.")

    def _close_picker(*, animate: bool = True) -> None:
        nonlocal picker_open, manual_picker, hovered_tile_key, picker_base_img, picker_work_img
        picker_open = False
        manual_picker = False
        hovered_tile_key = None
        picker_base_img = None
        picker_work_img = None
        _set_card_anchor("top_left")
        overlay.hide_card(animate=animate, blocking=False)

    def _build_card_for_state(
        state: LiveHudState,
        latency_ms: float,
    ) -> tuple[Image.Image, LiveRecommendation]:
        nonlocal pinned_option_index
        assert state.hero_id is not None
        with state_lock:
            cur_assets = assets
        item_stats, wpa_by_id, pmodel = _get_hero_analytics_now(state.hero_id, refresh_priority=0)
        rec_kwargs: dict[str, Any] = {
            "hero_item_stats": item_stats,
            "item_wpa_by_id": wpa_by_id,
            "catalog": catalog,
        }
        if pmodel:
            rec_kwargs["patch_model"] = pmodel
        if tracker.previous_top_ids:
            rec_kwargs["previous_top_ids"] = list(tracker.previous_top_ids)
        try:
            rec = recommend_items(state, cur_assets, **rec_kwargs)
        except TypeError:
            # Backward-compatible with test stubs wrapping the legacy signature
            rec = recommend_items(
                state,
                cur_assets,
                hero_item_stats=item_stats,
                item_wpa_by_id=wpa_by_id,
                catalog=catalog,
            )
        rec.latency_ms = latency_ms
        tracker.record_recommendation(rec)
        n_opts = min(3, len(rec.options or [rec.buy_now]))
        if pinned_option_index >= n_opts:
            pinned_option_index = 0
        return (
            render_live_hud_card(
                rec,
                cur_assets,
                shop_tab_meta=shop_tab_meta,
                pinned_option_index=pinned_option_index,
            ),
            rec,
        )

    def _render_and_show_state(
        state: LiveHudState,
        latency_ms: float,
        *,
        show_now: bool = True,
        is_manual_force: bool = False,
        animate: bool = True,
        log_line: bool = True,
        in_place_if_visible: bool = False,
        update_scan_ts: bool = True,
    ) -> LiveRecommendation:
        nonlocal last_card_img, last_scan_ts, hide_at_ts, manual_show_until_ts
        nonlocal last_recommended_item_id, last_recommendation, pinned_option_index
        _sync_overlay_monitor()
        card_img, rec = _build_card_for_state(state, latency_ms)
        if pinned_option_index >= len(rec.options or [rec.buy_now]):
            pinned_option_index = 0
        last_card_img = card_img
        last_recommendation = rec
        last_recommended_item_id = rec.buy_now.item_id
        now_ts = time.monotonic()
        if update_scan_ts:
            last_scan_ts = now_ts
        if show_now:
            if in_place_if_visible and overlay.visible and hasattr(overlay, "update_content"):
                overlay.update_content(card_img)
            else:
                overlay.show_card(card_img, interactive=False, animate=animate, blocking=False)
            if is_manual_force and not _is_key_down(vk_tab):
                manual_show_until_ts = now_ts + max(linger_s, 4.0)
                hide_at_ts = None
            elif linger_s > 0.0:
                hide_at_ts = now_ts + linger_s
                manual_show_until_ts = None
            else:
                hide_at_ts = None
                manual_show_until_ts = None
        if log_line:
            spec_tag = " [DEAD/SPEC]" if state.is_spectating else ""
            opts_summary = " | ".join(
                f"#{i+1} {o.name} {int(round(o.buy_prob_pct))}%({o.effective_cost:,})"
                for i, o in enumerate((rec.options or [rec.buy_now])[:3])
            )
            print(
                f"  [{time.strftime('%H:%M:%S')}] [{state.hero_name}]{spec_tag} [{rec.model_source}] "
                f"{opts_summary} | Owned: {len(state.owned_item_ids)} | "
                f"Bank: {state.unspent_souls:,} | Dmg: {state.incoming_weapon_pct:.0f}%W/{state.incoming_spirit_pct:.0f}%S | "
                f"{rec.latency_ms:.0f}ms"
            )
        return rec

    def _select_hero_from_tile(tile: dict[str, Any]) -> None:
        nonlocal selected_hero_id, selected_hero_name, picker_open, manual_picker
        nonlocal hovered_tile_key, picker_base_img, picker_work_img, last_card_img
        nonlocal last_recommended_item_id, last_recommendation, pinned_option_index
        nonlocal mismatch_hero_candidate
        hid = int(tile["hero_id"])
        hname = str(tile["hero_name"])
        prev_hero_id = selected_hero_id
        was_manual_picker = manual_picker
        selected_hero_id = hid
        selected_hero_name = hname
        mismatch_hero_candidate = None
        if prev_hero_id is not None and prev_hero_id != hid:
            tracker.reset_match()
        with state_lock:
            if hid in recent_hero_ids:
                recent_hero_ids.remove(hid)
            recent_hero_ids.insert(0, hid)
            del recent_hero_ids[3:]

        picker_open = False
        manual_picker = False
        hovered_tile_key = None
        picker_base_img = None
        picker_work_img = None
        last_card_img = None
        last_recommended_item_id = None
        last_recommendation = None
        pinned_option_index = 0
        overlay.set_interactive(False)
        _set_card_anchor("top_left")

        cur_tab = _is_key_down(vk_tab)
        if last_hud_state is not None:
            t0 = time.perf_counter()
            last_hud_state.hero_id = hid
            last_hud_state.hero_name = hname
            last_hud_state.owned_item_ids = set(tracker.owned_item_ids)
            should_show = bool(cur_tab or linger_s > 0.0 or was_manual_picker)
            _render_and_show_state(
                last_hud_state,
                (time.perf_counter() - t0) * 1000.0,
                show_now=should_show,
                is_manual_force=bool(was_manual_picker and not cur_tab),
            )
            if not should_show:
                overlay.hide_card(animate=False, blocking=False)
        else:
            _get_hero_analytics_now(hid, refresh_priority=0)  # warm with highest priority
            overlay.hide_card(animate=False, blocking=False)
            print(f"  [{time.strftime('%H:%M:%S')}] Hero set to {hname} — hold TAB to scan.")

    def _scan_worker_fn(
        gen: int,
        force: bool,
        cur_hero_id: int | None,
        cur_hero_name: str | None,
        prev_parsed_clock: float | None,
        prev_clock_ts: float | None,
        prev_pending_reset: bool,
        region: tuple[int, int, int, int],
        cur_self_col_cx: float | None,
        prev_mismatch_id: int | None = None,
    ) -> tuple[int, bool, LiveHudState, int | None, str | None, bool, bool, int | None, float, Image.Image | None]:
        t0 = time.perf_counter()
        scan_now_mono = time.monotonic()
        with state_lock:
            cur_assets = assets
            cur_matcher = matcher
            cur_personas = set(self_persona_names)
        try:
            shot = grabber.grab(region=region)
        except TypeError:
            shot = grabber.grab()
        debug_shot: Image.Image | None = shot.copy() if debug_recorder is not None else None
        ocr_out: dict[str, OcrResult] = {}
        ocr_meta: dict[str, Any] = {}
        next_mismatch_id: int | None = None
        try:
            state = extract_hud_state(
                shot,
                cur_assets,
                fallback_hero_id=cur_hero_id,
                fallback_hero_name=cur_hero_name or "Unknown",
                matcher=cur_matcher,
                ocr_reader=ocr_reader,
                include_self_panel=(cur_hero_id is None),
                out_ocr=ocr_out,
                self_persona_names=cur_personas,
                known_self_col_cx=cur_self_col_cx,
                out_meta=ocr_meta,
            )

            eff_hero_id = cur_hero_id
            eff_hero_name = cur_hero_name
            auto_detected = False
            # Confirm genuine new-match clock reset (matches MatchStateTracker; immune to 1-frame OCR digit drops!)
            raw_backward = bool(
                state.clock_parsed
                and prev_parsed_clock is not None
                and (state.match_time_s + 180.0) < prev_parsed_clock
            )
            wall_elapsed = (scan_now_mono - prev_clock_ts) if prev_clock_ts is not None else 999.0
            late_souls_block = bool(
                state.lobby_median_souls is not None and state.lobby_median_souls >= 12000
            )
            huge_early_jump = bool(
                prev_parsed_clock is not None
                and state.match_time_s < 180.0
                and (prev_parsed_clock - state.match_time_s) >= 300.0
                and (state.lobby_median_souls is None or state.lobby_median_souls < 6000)
            )
            looks_early = (
                state.match_time_s < 240.0
                and len(state.owned_item_ids) <= 1
                and (state.lobby_median_souls is None or state.lobby_median_souls < 6000)
            )
            if not raw_backward or late_souls_block:
                clock_reset = False
            elif prev_pending_reset or huge_early_jump:
                clock_reset = True
            elif state.match_time_s >= 420.0:
                clock_reset = False
            else:
                clock_reset = bool(wall_elapsed >= 90.0 or looks_early)

            # Auto-reset hero when match clock genuinely jumps backwards > 3 min (new match started)
            if not locked_cli_hero and eff_hero_id is not None and clock_reset:
                eff_hero_id = None
                eff_hero_name = None
                state.hero_id = None
                state.hero_name = "Unknown"
            if clock_reset and cur_self_col_cx is not None and state.self_column_x_norm == cur_self_col_cx:
                state.self_column_x_norm = None
            if clock_reset and state.is_spectating and not state.shop_open_hud and cur_self_col_cx is not None:
                state.owned_item_ids = set()

            # Auto-switch hero + reset tracker if the live bold Top-Bar portrait clearly belongs to
            # a different hero (catches Street Brawl -> 6v6 transitions even when the prior match had no clock!),
            # while blocking mid-match level-up/ability VFX flashes over a teammate's portrait.
            if (
                not locked_cli_hero
                and eff_hero_id is not None
                and not state.is_spectating
                and cur_matcher is not None
                and callable(getattr(cur_matcher, "detect_local_topbar_hero", None))
            ):
                live_bold = cur_matcher.detect_local_topbar_hero(shot, playable_map)
                if live_bold is not None and live_bold[0] != eff_hero_id and live_bold[3] >= 0.86:
                    new_hid, new_hname, new_cx, _sim = live_bold
                    col_conflict = bool(
                        state.self_column_x_norm is not None
                        and abs(float(new_cx) - float(state.self_column_x_norm)) > 0.025
                    )
                    still_on_friendly_bar = bool(
                        callable(getattr(cur_matcher, "is_hero_on_friendly_topbar", None))
                        and cur_matcher.is_hero_on_friendly_topbar(shot, eff_hero_id, playable_map)
                    )
                    if col_conflict or (still_on_friendly_bar and prev_parsed_clock is not None):
                        next_mismatch_id = None
                    elif not still_on_friendly_bar and (
                        (prev_parsed_clock is None and state.match_time_s < 240.0)
                        or prev_mismatch_id == new_hid
                    ):
                        eff_hero_id = new_hid
                        eff_hero_name = new_hname
                        state.hero_id = new_hid
                        state.hero_name = new_hname
                        state.self_column_x_norm = new_cx
                        auto_detected = True
                        clock_reset = True
                        next_mismatch_id = None
                    elif not still_on_friendly_bar:
                        next_mismatch_id = new_hid
                    else:
                        next_mismatch_id = None

            if eff_hero_id is None:
                det_id, det_name = detect_self_hero(
                    shot,
                    cur_assets,
                    ocr_reader=ocr_reader,
                    self_persona_names=cur_personas,
                    precomputed_self_ocr=ocr_out.get("self_panel"),
                    precomputed_board_ocr=ocr_out.get("board"),
                    matcher=cur_matcher,
                    is_spectating=state.is_spectating,
                    board_ocr_size=ocr_meta.get("board_ocr_size"),
                    self_column_x_norm=state.self_column_x_norm,
                )
                if det_id is not None and det_name:
                    eff_hero_id = det_id
                    eff_hero_name = det_name
                    state.hero_id = det_id
                    state.hero_name = det_name
                    auto_detected = True
        finally:
            del shot  # Discard screenshot from RAM immediately

        return (
            gen,
            force,
            state,
            eff_hero_id,
            eff_hero_name,
            auto_detected,
            clock_reset,
            next_mismatch_id,
            (time.perf_counter() - t0) * 1000.0,
            debug_shot,
        )

    def _shop_poll_worker_fn(
        sgen: int,
        rec_snap: LiveRecommendation,
        pin_idx: int,
        region: tuple[int, int, int, int],
        is_dead: bool,
    ) -> tuple[int, ShopGuidePlan, set[int], str | None, int | None, Image.Image | None, int | None, bool]:
        _ = is_dead
        with state_lock:
            cur_matcher = matcher
        try:
            shot = grabber.grab(region=region)
        except TypeError:
            shot = grabber.grab()
        newly_bought: set[int] = set()
        ll_slot_info: dict[str, int] = {}
        live_shop_souls: int | None = None
        try:
            det = detect_shop_ui(shot)
            if not det.is_open:
                return (sgen, ShopGuidePlan(mode="none"), set(), None, None, None, None, False)
            shop_is_dead = bool(detect_spectating_or_dead(shot))
            # Deadlock's open Shop ALWAYS displays the local player's own `#LowerLeft` inventory
            # (even while dead with the top-left `.gShopOpen` `Respawn in:` banner). Only fall back
            # to legacy `(0.185..0.325, 0.675..0.885)` shop-owned scanning when the live `$SOULS`
            # flame HUD is absent (e.g. synthetic test layouts), because on real Curiosity Catalog
            # 1080p frames that box sits directly over the hero model's coat/hands (Wraith's cards).
            live_shop_souls = extract_unspent_souls_from_hud(shot, ocr_reader)
            if cur_matcher is not None:
                newly_bought |= cur_matcher.scan_lower_left_items(shot, out_slot_info=ll_slot_info)
                if live_shop_souls is None and not has_souls_flame_hud(shot):
                    newly_bought |= cur_matcher.scan_shop_owned_items(shot)
            plan = plan_shop_guide(
                det,
                rec_snap,
                cur_matcher,
                shot,
                pinned_option_index=pin_idx,
                shop_tab_meta=shop_tab_meta,
            )
            debug_shop_shot = shot.copy() if debug_recorder is not None else None
            return (
                sgen,
                plan,
                newly_bought,
                det.active_tab,
                live_shop_souls,
                debug_shop_shot,
                ll_slot_info.get("occupied_slots"),
                shop_is_dead,
            )
        finally:
            del shot

    def _combat_poll_worker_fn(
        cgen: int,
        mon_rect: tuple[int, int, int, int],
        prev_sig: np.ndarray | None,
        prev_souls: int | None,
    ) -> tuple[int, int | None, np.ndarray | None, bool]:
        cap_region = combat_souls_capture_region(mon_rect)
        try:
            strip = grabber.grab(region=cap_region)
        except TypeError:
            strip = grabber.grab()
        try:
            souls_val, new_sig, is_dead = extract_combat_souls_poll(
                strip,
                mon_rect,
                ocr_reader,
                prev_sig=prev_sig,
                prev_souls=prev_souls,
            )
            return (cgen, souls_val, new_sig, is_dead)
        finally:
            del strip

    def _submit_scan(force: bool = False) -> None:
        nonlocal hide_at_ts, manual_show_until_ts, scan_gen, pending_scan_gen
        nonlocal pending_scan_future, queued_scan_force, shop_gen
        nonlocal pill_muted_by_f9, combat_poll_gen, last_combat_sig, last_scan_mon_rect
        now = time.monotonic()
        pill_muted_by_f9 = False
        combat_poll_gen += 1
        last_combat_sig = None
        _hide_pill_overlay()
        _hide_shop_overlay()
        _set_card_anchor("top_left")
        shop_gen += 1

        # Instant pop-up: if we already have a rendered card for the locked hero, show it at 0ms!
        if not force and selected_hero_id is not None and last_card_img is not None:
            if not overlay.visible or getattr(overlay, "is_fading_out", False):
                _sync_overlay_monitor()
                overlay.show_card(last_card_img, interactive=False, animate=False, blocking=False)
            manual_show_until_ts = None
            hide_at_ts = (now + linger_s) if linger_s > 0.0 else None
            if (now - last_scan_ts) < cooldown_s:
                return

        if pending_scan_future is not None and not pending_scan_future.done():
            # Queue a fresh scan if the in-flight scan was invalidated (F7/F9/Alt-Tab) or user pressed F8
            if pending_scan_gen != scan_gen or force:
                queued_scan_force = True if force else (queued_scan_force or False)
            return

        scan_gen += 1
        pending_scan_gen = scan_gen
        queued_scan_force = None
        mon_rect = _sync_overlay_monitor()
        last_scan_mon_rect = mon_rect
        pending_scan_future = scan_worker.submit(
            _scan_worker_fn,
            scan_gen,
            force,
            selected_hero_id,
            selected_hero_name,
            tracker.last_parsed_clock_s,
            tracker.last_clock_ts,
            tracker._pending_reset_clock_s is not None,
            mon_rect,
            tracker.self_col_cx,
            mismatch_hero_candidate,
            priority=0,
        )

    was_idle_outside_game = False
    try:
        while not (controller is not None and controller.stop_event.is_set()):
            now = time.monotonic()

            if controller is not None:
                if controller.request_patch_sync_event.is_set():
                    controller.request_patch_sync_event.clear()
                    bg_worker.submit(_bg_sync_patch, True, priority=0)
                if controller.request_picker_event.is_set():
                    controller.request_picker_event.clear()
                    if not picker_open:
                        _open_picker(manual=True)
                shop_guide = bool(controller.shop_guide_enabled)
                combat_pill = bool(controller.combat_pill_enabled)
                if not shop_guide and (shop_was_open_prev_poll or shop_card_active):
                    _hide_shop_overlay(reset_session=True)
                if not combat_pill and (pill_overlay is not None and pill_overlay.visible):
                    _hide_pill_overlay()
                if controller.paused:
                    if not was_idle_outside_game:
                        hovered_card_row = None
                        _hide_pill_overlay()
                        _hide_shop_overlay(reset_session=True)
                        if picker_open:
                            _close_picker(animate=False)
                        elif overlay.visible or overlay.is_animating:
                            overlay.hide_card(animate=False, blocking=False)
                            hide_at_ts = None
                        overlay.pump_messages()
                        controller.update(active_hero_name=selected_hero_name, in_deadlock_fg=False)
                        was_idle_outside_game = True
                    _idle_sleep(2.0, controller)
                    continue

            in_target = any_window or _is_deadlock_foreground()
            if not in_target:
                if not was_idle_outside_game:
                    hovered_card_row = None
                    if pending_scan_future is not None:
                        scan_gen += 1
                        queued_scan_force = None
                        if pending_scan_future.done():
                            pending_scan_future = None
                    if pending_shop_future is not None:
                        shop_gen += 1
                        if pending_shop_future.done():
                            pending_shop_future = None
                    if pending_combat_future is not None:
                        combat_poll_gen += 1
                        if pending_combat_future.done():
                            pending_combat_future = None
                    _hide_pill_overlay()
                    _hide_shop_overlay()
                    manual_show_until_ts = None
                    if picker_open:
                        _close_picker(animate=False)
                    elif overlay.visible or overlay.is_animating:
                        overlay.hide_card(animate=False, blocking=False)
                        hide_at_ts = None
                    tab_down_since = None
                    tab_triggered_this_hold = False
                    overlay.pump_messages()
                    if controller is not None:
                        controller.update(active_hero_name=selected_hero_name, in_deadlock_fg=False)
                    was_idle_outside_game = True
                # Two-tier zero-wake idle backoff: 1.5s when Deadlock isn't open at all, 0.25s when alt-tabbed
                idle_wait_s = 0.25 if _is_deadlock_window_open() else 1.5
                _idle_sleep(idle_wait_s, controller)
                continue

            if was_idle_outside_game:
                was_idle_outside_game = False
                prev_f5 = _is_key_down(vk_f5)
                prev_f6 = _is_key_down(vk_f6)
                prev_f7 = _is_key_down(vk_f7)
                prev_f8 = _is_key_down(vk_f8)
                prev_f9 = _is_key_down(vk_f9)
                prev_f10 = _is_key_down(vk_f10)
                prev_lbtn = _is_key_down(vk_lbutton)
                if controller is not None:
                    controller.update(active_hero_name=selected_hero_name, in_deadlock_fg=True)
            elif controller is not None and not controller.in_deadlock_fg:
                controller.update(active_hero_name=selected_hero_name, in_deadlock_fg=True)

            overlay.pump_messages()

            f9 = _is_key_down(vk_f9)
            if f9 and not prev_f9:
                scan_gen += 1  # invalidate any in-flight scan
                shop_gen += 1
                combat_poll_gen += 1
                pill_muted_by_f9 = True
                queued_scan_force = None
                manual_show_until_ts = None
                _hide_pill_overlay()
                _hide_shop_overlay()
                hovered_card_row = None
                if picker_open:
                    _close_picker(animate=False)
                else:
                    overlay.hide_card(animate=False, blocking=False)
                hide_at_ts = None
            prev_f9 = f9

            tab_down = _is_key_down(vk_tab)

            # F5: Cycle pinned shop guide option (#1 -> #2 -> #3)
            f5 = _is_key_down(vk_f5)
            if f5 and not prev_f5:
                if not picker_open and last_recommendation is not None and last_hud_state is not None:
                    n_opts = min(3, len(last_recommendation.options or [last_recommendation.buy_now]))
                    if n_opts >= 2:
                        pinned_option_index = (pinned_option_index + 1) % n_opts
                        pinned_item = (last_recommendation.options or [last_recommendation.buy_now])[pinned_option_index]
                        with state_lock:
                            cur_assets = assets
                        last_card_img = render_live_hud_card(
                            last_recommendation,
                            cur_assets,
                            shop_tab_meta=shop_tab_meta,
                            pinned_option_index=pinned_option_index,
                        )
                        if overlay.visible and hasattr(overlay, "update_content"):
                            overlay.update_content(last_card_img)
                        _refresh_pill_if_active(in_target, tab_down)
                        shop_gen += 1
                        last_shop_poll_ts = 0.0
                        print(
                            f"  [{time.strftime('%H:%M:%S')}] Shop guide pinned to #{pinned_option_index + 1}: "
                            f"{pinned_item.name} ({pinned_item.effective_cost:,})"
                        )
            prev_f5 = f5

            f6 = _is_key_down(vk_f6)
            if f6 and not prev_f6:
                if (
                    not picker_open
                    and last_recommended_item_id is not None
                    and last_hud_state is not None
                    and selected_hero_id is not None
                ):
                    opts_cur = (
                        last_recommendation.options
                        if (last_recommendation is not None and last_recommendation.options)
                        else []
                    )
                    if opts_cur and pinned_option_index < len(opts_cur):
                        skipped_id = opts_cur[pinned_option_index].item_id
                    else:
                        skipped_id = last_recommended_item_id
                    skipped_name = catalog[skipped_id].name if skipped_id in catalog else f"Item {skipped_id}"
                    last_hud_state.owned_item_ids = tracker.mark_item_owned(skipped_id, catalog)
                    pinned_option_index = 0
                    last_card_img = None
                    next_rec = _render_and_show_state(
                        last_hud_state,
                        0.0,
                        show_now=bool(tab_down or overlay.visible),
                        is_manual_force=bool(not tab_down and overlay.visible and not shop_card_active),
                        animate=False,
                        log_line=False,
                        in_place_if_visible=bool(shop_card_active),
                        update_scan_ts=False,
                    )
                    _refresh_pill_if_active(in_target, tab_down)
                    shop_gen += 1
                    last_shop_poll_ts = 0.0
                    print(
                        f"  [{time.strftime('%H:%M:%S')}] Marked {skipped_name} owned -> "
                        f"BUY NOW: {next_rec.buy_now.name} ({next_rec.buy_now.effective_cost:,})"
                    )
            prev_f6 = f6

            f7 = _is_key_down(vk_f7)
            if f7 and not prev_f7:
                scan_gen += 1  # cancel in-flight scan when toggling picker manually
                shop_gen += 1
                queued_scan_force = None
                manual_show_until_ts = None
                _hide_shop_overlay()
                if picker_open:
                    _close_picker(animate=False)
                else:
                    _open_picker(manual=True)
            prev_f7 = f7

            f8 = _is_key_down(vk_f8)
            if f8 and not prev_f8:
                if picker_open:
                    _close_picker(animate=False)
                _submit_scan(force=True)
            prev_f8 = f8

            f10 = _is_key_down(vk_f10)
            if debug_recorder is not None and f10 and not prev_f10:
                flag_mon_rect = _get_target_monitor_rect(use_foreground=(not any_window))
                flag_state_snap = _snapshot_state(last_hud_state)
                flag_rec_snap = last_recommendation
                flag_card_snap = last_card_img.copy() if (overlay.visible and last_card_img is not None) else None
                flag_card_pos = (
                    shop_left_card_screen_rect(flag_mon_rect, flag_card_snap.size)[:2]
                    if (flag_card_snap is not None and flag_card_snap.size == CARD_SIZE)
                    else None
                )
                flag_pill_snap = (
                    (last_pill_img.copy(), last_pill_pos[0], last_pill_pos[1])
                    if (last_pill_img is not None and last_pill_pos is not None)
                    else None
                )
                flag_shop_ov = (
                    (last_shop_overlay_tuple[0].copy(), last_shop_overlay_tuple[1], last_shop_overlay_tuple[2])
                    if (shop_was_open_prev_poll and last_shop_overlay_tuple is not None)
                    else None
                )
                flag_shop_plan = last_shop_plan if shop_was_open_prev_poll else None
                flag_shop_tab = last_shop_active_tab if shop_was_open_prev_poll else None

                def _bg_flag_capture(
                    mrect: tuple[int, int, int, int] = flag_mon_rect,
                    st_snap: LiveHudState | None = flag_state_snap,
                    rc_snap: LiveRecommendation | None = flag_rec_snap,
                    cd_snap: Image.Image | None = flag_card_snap,
                    cd_pos: tuple[int, int] | None = flag_card_pos,
                    mp_snap: tuple[Image.Image, int, int] | None = flag_pill_snap,
                    sh_ov: tuple[Image.Image, int, int] | None = flag_shop_ov,
                    sh_plan: ShopGuidePlan | None = flag_shop_plan,
                    sh_tab: str | None = flag_shop_tab,
                ) -> None:
                    assert debug_recorder is not None
                    try:
                        try:
                            f_shot = grabber.grab(region=mrect)
                        except TypeError:
                            f_shot = grabber.grab()
                        rec_out = debug_recorder.record_snapshot(
                            event="flagged",
                            frame=f_shot,
                            state=st_snap,
                            rec=rc_snap,
                            catalog=catalog,
                            card_img=cd_snap,
                            card_pos=cd_pos,
                            mini_pill_tuple=mp_snap,
                            shop_overlay_tuple=sh_ov,
                            monitor_rect=mrect,
                            shop_plan=sh_plan,
                            shop_active_tab=sh_tab,
                            flagged=True,
                            note="Flagged via F10",
                        )
                        print(
                            f"  [{time.strftime('%H:%M:%S')}] [DEBUG F10] Flagged snapshot "
                            f"#{rec_out['seq']:04d} saved -> {rec_out['image']}"
                        )
                    except Exception as exc:
                        print(f"  [{time.strftime('%H:%M:%S')}] Debug F10 warning: {exc}")

                _submit_debug_job(_bg_flag_capture, priority=1)
            prev_f10 = f10

            # Pick up completed background Tab scan without blocking the message loop
            if pending_scan_future is not None and pending_scan_future.done():
                fut = pending_scan_future
                pending_scan_future = None
                try:
                    (
                        res_gen,
                        res_force,
                        state,
                        eff_hero_id,
                        eff_hero_name,
                        auto_detected,
                        _worker_clock_reset,
                        next_mismatch_id,
                        latency_ms,
                        debug_shot,
                    ) = fut.result()
                except Exception as exc:
                    print(f"  [{time.strftime('%H:%M:%S')}] Scan warning: {exc}")
                else:
                    if res_gen == scan_gen and not picker_open and queued_scan_force is None:
                        mismatch_hero_candidate = next_mismatch_id
                        hero_switched = bool(
                            selected_hero_id is not None
                            and eff_hero_id is not None
                            and selected_hero_id != eff_hero_id
                        )
                        if _worker_clock_reset or hero_switched:
                            tracker.reset_match()
                            pinned_option_index = 0
                            last_combat_sig = None
                        state, _reset = tracker.apply_scan(state, catalog, now_monotonic=now)
                        if _reset:
                            pinned_option_index = 0
                            last_combat_sig = None
                        if selected_hero_id != eff_hero_id:
                            last_card_img = None
                            last_recommendation = None
                        selected_hero_id = eff_hero_id
                        selected_hero_name = eff_hero_name
                        last_hud_state = state
                        if auto_detected and eff_hero_name:
                            print(
                                f"  [{time.strftime('%H:%M:%S')}] Auto-detected hero: {eff_hero_name} "
                                "(press F7 anytime to change)"
                            )
                        tab_now = _is_key_down(vk_tab)
                        tab_rec_for_debug: LiveRecommendation | None = None
                        if selected_hero_id is None:
                            if tab_now:
                                _open_picker(manual=False)
                            elif res_force:
                                cursor_ok = any_window or _is_os_cursor_visible()[0]
                                if cursor_ok:
                                    _open_picker(manual=True)
                        else:
                            tab_rec_for_debug = _render_and_show_state(
                                state,
                                latency_ms,
                                show_now=bool(tab_now or res_force or linger_s > 0.0),
                                is_manual_force=bool(res_force),
                                in_place_if_visible=bool(tab_now and not res_force),
                            )
                        if (
                            debug_recorder is not None
                            and debug_shot is not None
                            and debug_recorder.should_record_tab(state, tab_rec_for_debug, now)
                        ):
                            st_snap = _snapshot_state(state)
                            cd_snap = last_card_img.copy() if (tab_rec_for_debug is not None and last_card_img is not None) else None
                            cd_pos_tab = (
                                shop_left_card_screen_rect(last_scan_mon_rect, cd_snap.size)[:2]
                                if cd_snap is not None
                                else None
                            )
                            ev_name = "f8" if res_force else "tab"
                            _submit_debug_job(
                                lambda f=debug_shot, st=st_snap, rc=tab_rec_for_debug, cd=cd_snap, cpos=cd_pos_tab, mr=last_scan_mon_rect, ev=ev_name: debug_recorder.record_snapshot(
                                    event=ev,
                                    frame=f,
                                    state=st,
                                    rec=rc,
                                    catalog=catalog,
                                    card_img=cd,
                                    card_pos=cpos,
                                    monitor_rect=mr,
                                ),
                                priority=2,
                            )

                # Launch any fresh scan queued while the prior (cancelled/older) scan was winding down
                if queued_scan_force is not None and not picker_open:
                    next_force = queued_scan_force
                    queued_scan_force = None
                    _submit_scan(force=next_force)

            # Pick up completed background Shop Guide poll
            if pending_shop_future is not None and pending_shop_future.done():
                sfut = pending_shop_future
                pending_shop_future = None
                try:
                    (
                        s_gen,
                        s_plan,
                        newly_bought,
                        s_active_tab,
                        live_shop_souls,
                        debug_shop_shot,
                        ll_occ_slots,
                        shop_is_dead,
                    ) = sfut.result()
                except Exception:
                    _hide_shop_overlay()
                else:
                    if s_gen == shop_gen and not tab_down and not picker_open and last_hud_state is not None:
                        shop_is_open = s_plan.mode != "none"
                        was_open_prev = shop_was_open_prev_poll
                        shop_was_open_prev_poll = shop_is_open

                        # Sync both newly owned items and live on-screen `$SOULS` while the Shop is open:
                        # - When live `$SOULS` OCR succeeds (real Deadlock frames), trust the exact on-screen
                        #   bank instead of manual debits so buying/selling/passive income stays 100% synced.
                        # - When live `$SOULS` is unavailable (`None`), preserve exact net-cost debiting on
                        #   subsequent open-shop polls (`was_open_prev == True`).
                        plan_invalidated = False
                        if shop_is_open:
                            last_hud_state.is_spectating = bool(shop_is_dead)
                            prev_owned = set(tracker.owned_item_ids)
                            merged = (
                                tracker.reconcile_owned_items(
                                    newly_bought,
                                    catalog,
                                    authoritative_full_tray=True,
                                    max_misses=3,
                                    occupied_slots=ll_occ_slots,
                                )
                                if (newly_bought or ll_occ_slots == 0)
                                else prev_owned
                            )
                            owned_changed = merged != prev_owned
                            souls_changed = False
                            if live_shop_souls is not None:
                                prev_souls = int(last_hud_state.unspent_souls)
                                cur_opts_chk = (
                                    list(last_recommendation.options[:3])
                                    if (last_recommendation is not None and last_recommendation.options)
                                    else (
                                        [last_recommendation.buy_now]
                                        if last_recommendation is not None
                                        else []
                                    )
                                )
                                afford_flipped = any(
                                    (int(live_shop_souls) >= int(o.effective_cost)) != bool(o.affordable_now)
                                    for o in cur_opts_chk
                                )
                                if abs(int(live_shop_souls) - prev_souls) >= 100 or afford_flipped:
                                    souls_changed = True
                                last_hud_state.unspent_souls = int(live_shop_souls)
                                last_hud_state.souls_parsed = True
                                tracker.last_alive_unspent_souls = int(live_shop_souls)
                            elif owned_changed and was_open_prev:
                                added_ids = merged - prev_owned
                                spent_souls = 0
                                for aid in added_ids:
                                    ci = catalog.get(aid)
                                    if ci is not None:
                                        eff_c, _ = effective_purchase_cost(ci, prev_owned, catalog)
                                        spent_souls += eff_c
                                if spent_souls > 0:
                                    rem_souls = max(0, int(last_hud_state.unspent_souls) - spent_souls)
                                    last_hud_state.unspent_souls = rem_souls
                                    if not last_hud_state.is_spectating:
                                        tracker.last_alive_unspent_souls = rem_souls
                                    elif tracker.last_alive_unspent_souls is not None:
                                        tracker.last_alive_unspent_souls = max(
                                            0, tracker.last_alive_unspent_souls - spent_souls
                                        )
                            if owned_changed or souls_changed:
                                if owned_changed:
                                    tracker.owned_item_ids = merged
                                    last_hud_state.owned_item_ids = set(merged)
                                was_pinned = pinned_option_index > 0
                                if selected_hero_id is not None:
                                    if owned_changed:
                                        pinned_option_index = 0
                                    new_img, new_rec = _build_card_for_state(last_hud_state, 0.0)
                                    last_card_img = new_img
                                    last_recommendation = new_rec
                                    last_recommended_item_id = new_rec.buy_now.item_id
                                    if (
                                        overlay.visible
                                        and not picker_open
                                        and not getattr(overlay, "is_fading_out", False)
                                        and hasattr(overlay, "update_content")
                                    ):
                                        overlay.update_content(new_img)
                                new_opts = (
                                    list(last_recommendation.options[:3])
                                    if (last_recommendation is not None and last_recommendation.options)
                                    else (
                                        [last_recommendation.buy_now]
                                        if last_recommendation is not None
                                        else []
                                    )
                                )
                                new_by_id = {o.item_id: (idx + 1, o) for idx, o in enumerate(new_opts)}
                                if owned_changed and was_pinned:
                                    plan_invalidated = True
                                elif (
                                    s_plan.mode == "tab"
                                    and s_plan.primary_item is not None
                                    and new_opts
                                    and s_plan.primary_item.item_id != new_opts[0].item_id
                                ):
                                    plan_invalidated = True
                                elif (
                                    s_plan.alt_tab_item is not None
                                    and new_opts
                                    and s_plan.alt_tab_item.item_id != new_opts[0].item_id
                                ):
                                    plan_invalidated = True
                                else:
                                    for cand, old_rank in (
                                        (s_plan.primary_item, s_plan.primary_rank),
                                        (s_plan.secondary_item, s_plan.secondary_rank),
                                    ):
                                        if cand is None:
                                            continue
                                        cid = cand.item_id
                                        c_ci = catalog.get(cid)
                                        if cid in merged or (
                                            c_ci is not None and any(a in merged for a in c_ci.upgraded_by_ids)
                                        ):
                                            plan_invalidated = True
                                            break
                                        if new_by_id:
                                            matched = new_by_id.get(cid)
                                            if matched is None:
                                                plan_invalidated = True
                                                break
                                            new_rank, new_opt = matched
                                            if (
                                                new_rank != old_rank
                                                or bool(new_opt.affordable_now) != bool(cand.affordable_now)
                                                or int(new_opt.effective_cost) != int(cand.effective_cost)
                                                or int(round(new_opt.buy_prob_pct))
                                                != int(round(cand.buy_prob_pct))
                                            ):
                                                plan_invalidated = True
                                                break
                                if owned_changed or plan_invalidated:
                                    last_shop_poll_ts = 0.0
                        if not shop_is_open or not _is_os_cursor_visible()[0]:
                            last_shop_overlay_tuple = None
                            last_shop_plan = None
                            last_shop_active_tab = None
                            _hide_shop_overlay(reset_session=True)
                            _refresh_pill_if_active(in_target, tab_down)
                        else:
                            pill_muted_by_f9 = False
                            combat_poll_gen += 1
                            last_combat_sig = None
                            _hide_pill_overlay()
                            if (
                                last_card_img is None
                                and selected_hero_id is not None
                                and last_hud_state is not None
                            ):
                                built_img, built_rec = _build_card_for_state(last_hud_state, 0.0)
                                last_card_img = built_img
                                last_recommendation = built_rec
                                last_recommended_item_id = built_rec.buy_now.item_id
                            left_card_rect: tuple[int, int, int, int] | None = None
                            if last_card_img is not None:
                                _sync_overlay_monitor()
                                _set_card_anchor("shop_left")
                                if (
                                    not shop_card_active
                                    or not overlay.visible
                                    or getattr(overlay, "is_fading_out", False)
                                ):
                                    overlay.show_card(
                                        last_card_img,
                                        interactive=False,
                                        animate=False,
                                        blocking=False,
                                    )
                                    shop_card_active = True
                                left_card_rect = shop_left_card_screen_rect(
                                    last_shop_mon_rect, last_card_img.size
                                )
                            if plan_invalidated:
                                # Visual hide of shop guide only while immediately re-polling — keep left card!
                                last_shop_overlay_tuple = None
                                _hide_shop_overlay(reset_session=False)
                            else:
                                rendered_sg = render_shop_guide_overlay(
                                    s_plan,
                                    monitor_rect=last_shop_mon_rect,
                                    avoid_rect=left_card_rect,
                                )
                                if rendered_sg is not None:
                                    sg_img, sg_x, sg_y = rendered_sg
                                    last_shop_overlay_tuple = rendered_sg
                                    last_shop_plan = s_plan
                                    last_shop_active_tab = s_active_tab
                                    s_ov = _ensure_shop_overlay()
                                    if s_ov is not None:
                                        s_ov.show_at(sg_img, sg_x, sg_y, signature=s_plan.signature())
                                    if (
                                        debug_recorder is not None
                                        and debug_shop_shot is not None
                                        and debug_recorder.should_record_shop(
                                            s_plan, s_active_tab, tracker.owned_item_ids, now
                                        )
                                    ):
                                        st_snap = _snapshot_state(last_hud_state)
                                        rc_snap = last_recommendation
                                        sg_snap = (sg_img.copy(), sg_x, sg_y)
                                        cd_snap = (
                                            last_card_img.copy()
                                            if (shop_card_active and last_card_img is not None)
                                            else None
                                        )
                                        cd_pos = (
                                            (left_card_rect[0], left_card_rect[1])
                                            if (left_card_rect is not None and cd_snap is not None)
                                            else None
                                        )
                                        _submit_debug_job(
                                            lambda f=debug_shop_shot, st=st_snap, rc=rc_snap, cd=cd_snap, cpos=cd_pos, sg=sg_snap, mr=last_shop_mon_rect, sp=s_plan, atab=s_active_tab: debug_recorder.record_snapshot(
                                                event="shop",
                                                frame=f,
                                                state=st,
                                                rec=rc,
                                                catalog=catalog,
                                                card_img=cd,
                                                card_pos=cpos,
                                                shop_overlay_tuple=sg,
                                                monitor_rect=mr,
                                                shop_plan=sp,
                                                shop_active_tab=atab,
                                            ),
                                            priority=2,
                                        )
                                else:
                                    last_shop_overlay_tuple = None
                                    _hide_shop_overlay(reset_session=False)

            # Pick up completed background ultra-light combat `$SOULS` strip poll
            if pending_combat_future is not None and pending_combat_future.done():
                cfut = pending_combat_future
                pending_combat_future = None
                try:
                    c_gen, polled_souls, new_sig, is_dead = cfut.result()
                except Exception:
                    pass
                else:
                    if (
                        c_gen == combat_poll_gen
                        and not tab_down
                        and not picker_open
                        and not shop_card_active
                        and not shop_was_open_prev_poll
                        and last_hud_state is not None
                        and selected_hero_id is not None
                    ):
                        if not is_dead:
                            last_combat_sig = new_sig
                            if polled_souls is not None:
                                prev_souls_c = int(last_hud_state.unspent_souls)
                                cur_opts_c = (
                                    list(last_recommendation.options[:3])
                                    if (last_recommendation is not None and last_recommendation.options)
                                    else (
                                        [last_recommendation.buy_now]
                                        if last_recommendation is not None
                                        else []
                                    )
                                )
                                afford_flipped_c = any(
                                    (int(polled_souls) >= int(o.effective_cost)) != bool(o.affordable_now)
                                    for o in cur_opts_c
                                )
                                last_hud_state.unspent_souls = int(polled_souls)
                                last_hud_state.souls_parsed = True
                                tracker.last_alive_unspent_souls = int(polled_souls)
                                if afford_flipped_c or abs(int(polled_souls) - prev_souls_c) >= 100:
                                    new_img_c, new_rec_c = _build_card_for_state(last_hud_state, 0.0)
                                    last_card_img = new_img_c
                                    last_recommendation = new_rec_c
                                    last_recommended_item_id = new_rec_c.buy_now.item_id
                                    _refresh_pill_if_active(in_target, tab_down)

            # Silently refresh cached card & active Shop Guide when background analytics/Patch ML finishes
            if analytics_updated_heroes:
                with analytics_lock:
                    ready_ids = set(analytics_updated_heroes)
                    analytics_updated_heroes.clear()
                if selected_hero_id is not None and selected_hero_id in ready_ids:
                    last_card_img = None  # ensure cooldown never serves stale offline card
                    if (
                        not picker_open
                        and last_hud_state is not None
                        and last_hud_state.hero_id == selected_hero_id
                    ):
                        refreshed_img, refreshed_rec = _build_card_for_state(last_hud_state, 0.0)
                        last_card_img = refreshed_img
                        last_recommendation = refreshed_rec
                        last_recommended_item_id = refreshed_rec.buy_now.item_id
                        if shop_was_open_prev_poll or pending_shop_future is not None:
                            shop_gen += 1
                            last_shop_poll_ts = 0.0
                        if (
                            overlay.visible
                            and not getattr(overlay, "is_fading_out", False)
                            and (tab_down or linger_s > 0.0 or manual_show_until_ts is not None or shop_card_active)
                        ):
                            overlay.update_content(refreshed_img)
                        _refresh_pill_if_active(in_target, tab_down)

            if picker_open:
                cursor_showing, _, _ = _is_os_cursor_visible()
                # Combat safety: never leave a clickable window over aiming once Tab/cursor closes
                unsafe_for_clicks = (
                    (not any_window and not cursor_showing)
                    or (not manual_picker and not tab_down)
                    or (manual_picker and not tab_down and (now - picker_opened_ts) >= 15.0)
                )
                if unsafe_for_clicks:
                    _close_picker(animate=False)
                    prev_lbtn = _is_key_down(vk_lbutton)
                    overlay.tick_animation()
                    time.sleep(0.012)
                    continue

                hover_pos = overlay.get_hovered_local_pos()
                hovered_tile = (
                    hit_test_picker_tile(picker_layout, hover_pos[0], hover_pos[1])
                    if hover_pos is not None
                    else None
                )
                new_hover_key = hovered_tile["key"] if hovered_tile is not None else None
                if new_hover_key != hovered_tile_key and picker_base_img is not None and picker_work_img is not None:
                    dirty_boxes: list[tuple[int, int, int, int]] = []
                    with state_lock:
                        cur_assets = assets
                    patch_hero_picker_hover(
                        picker_base_img,
                        picker_work_img,
                        picker_layout,
                        hovered_tile_key,
                        new_hover_key,
                        cur_assets,
                        current_hero_id=selected_hero_id,
                        out_dirty_boxes=dirty_boxes,
                    )
                    hovered_tile_key = new_hover_key
                    if hasattr(overlay, "update_dirty_rects") and dirty_boxes:
                        overlay.update_dirty_rects(picker_work_img, dirty_boxes)
                    else:
                        overlay.update_content(picker_work_img)

                clicked_tile: dict[str, Any] | None = None
                for cx, cy in overlay.pop_clicks():
                    hit = hit_test_picker_tile(picker_layout, cx, cy)
                    if hit is not None:
                        clicked_tile = hit
                        break

                lbtn_now = _is_key_down(vk_lbutton)
                if clicked_tile is None and lbtn_now and not prev_lbtn and hovered_tile is not None:
                    clicked_tile = hovered_tile
                prev_lbtn = lbtn_now

                if clicked_tile is not None:
                    _select_hero_from_tile(clicked_tile)

                if not tab_down:
                    tab_down_since = None
                    tab_triggered_this_hold = False

                overlay.tick_animation()
                time.sleep(0.012)
                continue

            # Direct hover & click row pinning on the Unified-Left Tactical Card (TAB or Shop open).
            # Strictly scoped to `overlay.set_interactive(True)` ONLY while the visible OS mouse cursor
            # hovers directly over Row #1, #2, or #3; click-through `WS_EX_TRANSPARENT` everywhere else
            # and whenever FPS crosshair aiming hides the cursor.
            card_can_interact = bool(
                overlay.visible
                and not getattr(overlay, "is_fading_out", False)
                and last_recommendation is not None
                and last_hud_state is not None
                and selected_hero_id is not None
                and (tab_down or shop_card_active)
            )
            if card_can_interact and last_recommendation is not None:
                c_hover = overlay.get_hovered_local_pos()
                cur_opts_ui = list(last_recommendation.options or [last_recommendation.buy_now])[:3]
                n_ui_opts = len(cur_opts_ui)
                new_row = (
                    hit_test_tactical_card_row(c_hover[0], c_hover[1], n_ui_opts)
                    if (c_hover is not None and n_ui_opts >= 1)
                    else None
                )
                overlay.set_interactive(new_row is not None)
                raw_clicks = overlay.pop_clicks()
                clicked_row: int | None = None
                for cx, cy in raw_clicks:
                    hr = hit_test_tactical_card_row(cx, cy, n_ui_opts)
                    if hr is not None:
                        clicked_row = hr
                        break
                lbtn_now = _is_key_down(vk_lbutton)
                if clicked_row is None and lbtn_now and not prev_lbtn and new_row is not None:
                    clicked_row = new_row
                prev_lbtn = lbtn_now

                if clicked_row is not None and clicked_row != pinned_option_index:
                    pinned_option_index = clicked_row
                    hovered_card_row = new_row
                    with state_lock:
                        cur_assets = assets
                    last_card_img = render_live_hud_card(
                        last_recommendation,
                        cur_assets,
                        shop_tab_meta=shop_tab_meta,
                        pinned_option_index=pinned_option_index,
                        hovered_option_index=None,
                    )
                    disp_img = (
                        render_live_hud_card(
                            last_recommendation,
                            cur_assets,
                            shop_tab_meta=shop_tab_meta,
                            pinned_option_index=pinned_option_index,
                            hovered_option_index=hovered_card_row,
                        )
                        if hovered_card_row is not None
                        else last_card_img
                    )
                    if hasattr(overlay, "update_content"):
                        overlay.update_content(disp_img)
                    _refresh_pill_if_active(in_target, tab_down)
                    shop_gen += 1
                    last_shop_poll_ts = 0.0
                    pinned_it = cur_opts_ui[pinned_option_index]
                    print(
                        f"  [{time.strftime('%H:%M:%S')}] Pinned target to #{pinned_option_index + 1}: "
                        f"{pinned_it.name} ({pinned_it.effective_cost:,})"
                    )
                elif new_row != hovered_card_row:
                    hovered_card_row = new_row
                    with state_lock:
                        cur_assets = assets
                    disp_img = (
                        render_live_hud_card(
                            last_recommendation,
                            cur_assets,
                            shop_tab_meta=shop_tab_meta,
                            pinned_option_index=pinned_option_index,
                            hovered_option_index=hovered_card_row,
                        )
                        if hovered_card_row is not None
                        else last_card_img
                    )
                    if disp_img is not None and hasattr(overlay, "update_content"):
                        overlay.update_content(disp_img)
            else:
                _clear_card_hover_if_needed()
                overlay.set_interactive(False)
                overlay.pop_clicks()
                prev_lbtn = _is_key_down(vk_lbutton)

            if tab_down:
                pill_muted_by_f9 = False
                combat_poll_gen += 1
                _hide_pill_overlay()
                _hide_shop_overlay()
                _set_card_anchor("top_left")
                if pending_shop_future is not None:
                    shop_gen += 1
                manual_show_until_ts = None
                if tab_down_since is None:
                    tab_down_since = now
                    tab_triggered_this_hold = False
                    # True 0ms instant pop-up on subsequent TAB holds — NEVER waits for `hold_ms`!
                    if (
                        selected_hero_id is not None
                        and last_card_img is not None
                        and (not overlay.visible or getattr(overlay, "is_fading_out", False))
                    ):
                        _sync_overlay_monitor()
                        overlay.show_card(last_card_img, interactive=False, animate=False, blocking=False)
                        hide_at_ts = (now + linger_s) if linger_s > 0.0 else None
                    if hold_s <= 0.0:
                        tab_triggered_this_hold = True
                        _submit_scan(force=False)
                elif not tab_triggered_this_hold and (now - tab_down_since) >= hold_s:
                    tab_triggered_this_hold = True
                    _submit_scan(force=False)
                if linger_s > 0.0 and hide_at_ts is not None:
                    hide_at_ts = now + linger_s
            else:
                tab_down_since = None
                tab_triggered_this_hold = False
                if not shop_card_active:
                    if manual_show_until_ts is not None:
                        if now >= manual_show_until_ts:
                            manual_show_until_ts = None
                            overlay.hide_card(animate=False, blocking=False)
                    elif linger_s <= 0.0:
                        if overlay.visible or overlay.is_animating:
                            overlay.hide_card(animate=False, blocking=False)
                            hide_at_ts = None
                    elif hide_at_ts is not None and now >= hide_at_ts:
                        overlay.hide_card(animate=True, blocking=False)
                        hide_at_ts = None

                # In-Shop Smart Dock + Visual Highlighter (cursor visible) vs Combat Mini-Pill (cursor hidden)
                cursor_showing, _, _ = _is_os_cursor_visible()
                if shop_guide and selected_hero_id is not None and last_recommendation is not None:
                    if not cursor_showing:
                        _hide_shop_overlay()
                        if pending_shop_future is not None:
                            shop_gen += 1
                    elif (
                        pending_scan_future is None
                        and pending_shop_future is None
                        and (now - last_scan_ts) >= 0.25
                        and (now - last_shop_poll_ts) >= 0.20
                    ):
                        last_shop_poll_ts = now
                        shop_gen += 1
                        last_shop_mon_rect = _get_target_monitor_rect(use_foreground=(not any_window))
                        pending_shop_future = scan_worker.submit(
                            _shop_poll_worker_fn,
                            shop_gen,
                            last_recommendation,
                            pinned_option_index,
                            last_shop_mon_rect,
                            bool(last_hud_state.is_spectating) if last_hud_state is not None else False,
                            priority=1,
                        )
                else:
                    _hide_shop_overlay()

                if not cursor_showing and not shop_card_active:
                    _refresh_pill_if_active(in_target, tab_down, now)
                    eff_poll_s = max(0.05, float(combat_poll_s))
                    if (
                        combat_pill
                        and not pill_muted_by_f9
                        and _ensure_pill_overlay() is not None
                        and selected_hero_id is not None
                        and last_hud_state is not None
                        and last_recommendation is not None
                        and not overlay.visible
                        and pending_scan_future is None
                        and pending_shop_future is None
                        and pending_combat_future is None
                        and (now - last_scan_ts) >= min(0.40, eff_poll_s)
                        and (now - last_combat_poll_ts) >= eff_poll_s
                    ):
                        last_combat_poll_ts = now
                        combat_poll_gen += 1
                        c_mon_rect = _get_target_monitor_rect(use_foreground=(not any_window))
                        pending_combat_future = scan_worker.submit(
                            _combat_poll_worker_fn,
                            combat_poll_gen,
                            c_mon_rect,
                            last_combat_sig,
                            int(last_hud_state.unspent_souls),
                            priority=2,
                        )

            animating = overlay.tick_animation()
            scan_busy = (
                (pending_scan_future is not None)
                or (pending_shop_future is not None)
                or (pending_combat_future is not None)
            )
            tab_arming = tab_down and not tab_triggered_this_hold
            time.sleep(0.010 if (animating or pill_flashing_now or scan_busy or tab_arming) else 0.016)
    except KeyboardInterrupt:
        print("\nStopping Deadlock Live HUD.")
    finally:
        # Drain any queued debug snapshot writes before stopping daemon workers & finalizing audit
        if debug_recorder is not None and pending_debug_futures:
            deadline = time.monotonic() + 1.5
            for dfut in list(pending_debug_futures):
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    break
                try:
                    dfut.result(timeout=rem)
                except Exception:
                    pass
        bg_worker.shutdown(wait_s=0.25 if debug_recorder is not None else 0.0)
        scan_worker.shutdown(wait_s=0.25)
        if debug_recorder is not None:
            try:
                summary_path = debug_recorder.finalize()
                print(f"  Debug session audit saved: {summary_path}")
            except Exception as exc:
                print(f"  Debug session finalize warning: {exc}")
        grabber.close()
        ocr_reader.close()
        if pill_overlay is not None:
            pill_overlay.hide()
            pill_overlay.close()
        if shop_overlay is not None:
            shop_overlay.hide()
            shop_overlay.close()
        overlay.hide_card(animate=False, blocking=False)
        overlay.close()
        if owns_api:
            api.close()
