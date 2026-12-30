"""Low-token tactical contact-sheet and match-overview renderers for Deadlock coaching."""

from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
from typing import Any, Callable, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFont, ImageOps

from deadlock.contracts import (
    DEMO_TICK_RATE,
    FightWindowTelemetry,
    KeyMoment,
    MIDTOWN_MAP_RADIUS,
    MatchForensicsReport,
    PlayerActorSnapshot,
    minimap_uv,
)

# Canvas dimensions (engineered for low vision-token footprint & crisp readability)
FIGHT_SHEET_SIZE: tuple[int, int] = (1440, 1160)
OVERVIEW_SHEET_SIZE: tuple[int, int] = (1440, 900)

_RESAMPLE_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS

# Windows TrueType font candidates with graceful fallback
_FONT_PATHS: dict[str, tuple[str, ...]] = {
    "regular": (r"C:\Windows\Fonts\segoeui.ttf",),
    "bold": (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
    "mono": (r"C:\Windows\Fonts\consola.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
    "mono_bold": (r"C:\Windows\Fonts\consolab.ttf", r"C:\Windows\Fonts\consola.ttf"),
}

# Dark tactical HUD palette
BG_CANVAS = (11, 15, 23)
BG_HEADER = (17, 24, 39)
BG_PANEL = (15, 22, 36)
BG_CARD = (20, 29, 46)
BG_CELL = (13, 19, 32)
BORDER_SUBTLE = (36, 48, 68)
BORDER_STRONG = (55, 72, 100)

TEXT_PRIMARY = (248, 250, 252)
TEXT_SECONDARY = (148, 163, 184)
TEXT_MUTED = (100, 116, 139)

COLOR_TARGET = (250, 204, 21)     # Gold
COLOR_ALLY = (34, 211, 238)       # Cyan / teal
COLOR_ENEMY = (244, 63, 94)       # Crimson / rose
COLOR_VIS = (56, 189, 248)        # Sky blue vision ring
COLOR_GREEN = (34, 197, 94)       # Victory / positive
COLOR_AMBER = (245, 158, 11)      # Warning / weapon damage
COLOR_SPIRIT = (168, 85, 247)     # Spirit damage
COLOR_OTHER = (100, 116, 139)     # Other damage
COLOR_RED = (239, 68, 68)         # Danger / death

# Default relative timestamps for 3x3 tactical progression
DEFAULT_OFFSETS_S: tuple[float, ...] = (-15.0, -12.0, -9.0, -6.0, -4.0, -2.0, -1.0, -0.3, 0.0)


@lru_cache(maxsize=64)
def load_font(role: str = "regular", size: int = 14) -> ImageFont.ImageFont:
    """Load a crisp Windows TrueType font with graceful fallback to default bitmap font."""
    candidates = _FONT_PATHS.get(role, _FONT_PATHS["regular"])
    for path_str in candidates:
        p = Path(path_str)
        if p.is_file():
            try:
                return ImageFont.truetype(str(p), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def measure_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
) -> tuple[float, float, tuple[int, int, int, int]]:
    """Return (ink_width, ink_height, bbox) from real glyph ink bounds."""
    bbox = draw.textbbox((0, 0), text, font=font)
    x0, y0, x1, y1 = bbox
    return (float(x1 - x0), float(y1 - y0), bbox)


def truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: float,
) -> str:
    """Truncate `text` with an ellipsis so its ink width fits within `max_width`."""
    if not text:
        return ""
    w, _, _ = measure_text(draw, text, font)
    if w <= max_width:
        return text
    ellipsis = "..."
    ew, _, _ = measure_text(draw, ellipsis, font)
    if ew >= max_width:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cw, _, _ = measure_text(draw, text[:mid].rstrip() + ellipsis, font)
        if cw <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ellipsis


def draw_centered_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[float, float, float, float],
    text: str,
    font: ImageFont.ImageFont,
    fill: tuple[int, ...] | str,
) -> tuple[float, float, float, float]:
    """Draw `text` optically centered inside `box` using real glyph ink bounds (`textbbox`).

    Returns the rendered ink bounding box `(ink_x0, ink_y0, ink_x1, ink_y1)`.
    """
    x0, y0, x1, y1 = draw.textbbox((0, 0), text, font=font)
    box_cx = (float(box[0]) + float(box[2])) / 2.0
    box_cy = (float(box[1]) + float(box[3])) / 2.0
    tx = box_cx - (x0 + x1) / 2.0
    ty = box_cy - (y0 + y1) / 2.0
    rx = int(round(tx))
    ry = int(round(ty))
    draw.text((rx, ry), text, font=font, fill=fill)
    return (float(rx + x0), float(ry + y0), float(rx + x1), float(ry + y1))


def draw_pill(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: ImageFont.ImageFont,
    *,
    bg: tuple[int, ...] | str,
    fg: tuple[int, ...] | str,
    border: tuple[int, ...] | str | None = None,
    height: int = 30,
    pad_x: int = 12,
    radius: int | None = None,
    min_width: int = 0,
    max_width: int | None = None,
    right_aligned: bool = False,
    border_width: int = 1,
) -> tuple[int, int, int, int]:
    """Draw a rounded pill badge with optically centered text and return its `(x0, y0, x1, y1)` box."""
    display_text = text
    if max_width is not None:
        inner_max = max(8.0, float(max_width) - 2.0 * pad_x)
        display_text = truncate_text(draw, text, font, inner_max)
    tw, _, _ = measure_text(draw, display_text, font)
    pill_w = max(int(min_width), int(math.ceil(tw + 2.0 * pad_x)))
    if max_width is not None:
        pill_w = min(pill_w, int(max_width))
    if right_aligned:
        x1 = int(round(x))
        x0 = x1 - pill_w
    else:
        x0 = int(round(x))
        x1 = x0 + pill_w
    y0 = int(round(y))
    y1 = y0 + int(height)
    box = (x0, y0, x1, y1)
    r = (height // 2) if radius is None else int(radius)
    draw.rounded_rectangle(
        box,
        radius=r,
        fill=bg,
        outline=border,
        width=border_width if border is not None else 0,
    )
    draw_centered_text(draw, box, display_text, font, fg)
    return box


def make_circular_portrait(image: Image.Image, size: int) -> Image.Image:
    """Normalize any hero portrait into an exact `size x size` antialiased circular RGBA badge."""
    fitted = ImageOps.fit(
        image.convert("RGBA"),
        (size, size),
        method=_RESAMPLE_LANCZOS,
        centering=(0.5, 0.5),
    )
    ss = 4
    mask_hi = Image.new("L", (size * ss, size * ss), 0)
    mdraw = ImageDraw.Draw(mask_hi)
    mdraw.ellipse((0, 0, size * ss - 1, size * ss - 1), fill=255)
    circle_mask = mask_hi.resize((size, size), resample=_RESAMPLE_LANCZOS)
    existing_alpha = fitted.getchannel("A")
    combined_alpha = ImageChops.darker(existing_alpha, circle_mask)
    fitted.putalpha(combined_alpha)
    return fitted


def hero_monogram(hero_name: str, hero_id: int = 0) -> str:
    """Create a crisp 2-letter uppercase hero monogram (e.g. 'Grey Talon' -> 'GT', 'Shiv' -> 'SH')."""
    cleaned = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in (hero_name or ""))
    words = [w for w in cleaned.split() if w]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    if len(words) == 1:
        return words[0][:2].upper()
    return f"H{hero_id % 10}" if hero_id else "??"


def format_match_time(seconds: float) -> str:
    """Format match elapsed seconds as `MM:SS`."""
    total = max(0, int(round(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def format_souls(amount: float) -> str:
    """Compact human-readable souls formatting (`42.3k`, `2,450`, `-4.2k`)."""
    val = float(amount)
    abs_val = abs(val)
    if abs_val >= 10000.0:
        return f"{val / 1000.0:.1f}k"
    if abs_val >= 1000.0:
        return f"{val / 1000.0:.1f}k"
    return f"{int(round(val))}"


def _resolve_minimap_path(assets: dict[str, Any] | None) -> Path | None:
    if not assets:
        return None
    candidates: list[Any] = [
        assets.get("minimap_path"),
        (assets.get("map_info") or {}).get("minimap_path") if isinstance(assets.get("map_info"), dict) else None,
        (assets.get("map_info") or {}).get("local_minimap_path") if isinstance(assets.get("map_info"), dict) else None,
    ]
    for cand in candidates:
        if cand:
            p = Path(cand)
            if p.is_file():
                return p
    return None


def _resolve_map_radius(assets: dict[str, Any] | None) -> float:
    if not assets:
        return MIDTOWN_MAP_RADIUS
    map_info = assets.get("map_info")
    if isinstance(map_info, dict):
        r = map_info.get("radius")
        if r is not None:
            try:
                rf = float(r)
                if rf > 100.0:
                    return rf
            except (TypeError, ValueError):
                pass
    r_top = assets.get("map_radius")
    if r_top is not None:
        try:
            rf = float(r_top)
            if rf > 100.0:
                return rf
        except (TypeError, ValueError):
            pass
    return MIDTOWN_MAP_RADIUS


def _resolve_hero_icon_path(hero_id: int, assets: dict[str, Any] | None) -> Path | None:
    if not assets:
        return None
    for key in ("hero_icon_paths", "hero_icons"):
        mapping = assets.get(key)
        if isinstance(mapping, dict):
            cand = mapping.get(hero_id) or mapping.get(str(hero_id))
            if cand:
                p = Path(cand)
                if p.is_file():
                    return p
    getter = assets.get("get_hero_icon_path")
    if callable(getter):
        try:
            cand = getter(hero_id)
            if cand:
                p = Path(cand)
                if p.is_file():
                    return p
        except Exception:
            pass
    heroes_by_id = assets.get("heroes_by_id")
    if isinstance(heroes_by_id, dict):
        hero_meta = heroes_by_id.get(hero_id) or heroes_by_id.get(str(hero_id))
        if isinstance(hero_meta, dict):
            for k in ("local_icon_path", "icon_path", "minimap_icon_path", "portrait_path"):
                cand = hero_meta.get(k)
                if cand:
                    p = Path(cand)
                    if p.is_file():
                        return p
    return None


def _load_minimap_image(assets: dict[str, Any] | None) -> Image.Image | None:
    path = _resolve_minimap_path(assets)
    if path is None:
        return None
    try:
        with Image.open(path) as img:
            return img.convert("RGB")
    except Exception:
        return None


def _load_hero_portrait_cached(
    hero_id: int,
    size: int,
    assets: dict[str, Any] | None,
    cache: dict[tuple[int, int], Image.Image | None],
) -> Image.Image | None:
    key = (int(hero_id), int(size))
    if key in cache:
        return cache[key]
    path = _resolve_hero_icon_path(hero_id, assets)
    if path is None:
        cache[key] = None
        return None
    try:
        with Image.open(path) as img:
            badge = make_circular_portrait(img, size)
            cache[key] = badge
            return badge
    except Exception:
        cache[key] = None
        return None


def _build_sorted_frames(
    telemetry: FightWindowTelemetry | None,
) -> list[tuple[float, int, list[PlayerActorSnapshot]]]:
    """Extract sorted `(match_time_s, tick, snapshots)` frames from `FightWindowTelemetry`."""
    if telemetry is None:
        return []
    grouped: dict[int, list[PlayerActorSnapshot]] = {}
    if telemetry.frames_by_tick:
        for tick, snaps in telemetry.frames_by_tick.items():
            if snaps:
                grouped[int(tick)] = list(snaps)
    elif telemetry.snapshots:
        for snap in telemetry.snapshots:
            grouped.setdefault(int(snap.tick), []).append(snap)
    frames: list[tuple[float, int, list[PlayerActorSnapshot]]] = []
    for tick in sorted(grouped.keys()):
        snaps = grouped[tick]
        t_s = float(snaps[0].match_time_s)
        frames.append((t_s, tick, snaps))
    frames.sort(key=lambda item: (item[0], item[1]))
    return frames


def _select_9_target_times(
    moment: KeyMoment,
    frames: list[tuple[float, int, list[PlayerActorSnapshot]]],
) -> list[tuple[float, tuple[float, int, list[PlayerActorSnapshot]] | None]]:
    """Select 9 timestamps across the fight window paired with the nearest telemetry frame."""
    t_event = float(moment.match_time_s)
    if frames:
        min_t = frames[0][0]
        max_t = frames[-1][0]
    else:
        min_t = float(moment.start_time_s)
        max_t = float(moment.end_time_s)

    window_start = max(min_t, float(moment.start_time_s)) if frames else float(moment.start_time_s)
    if window_start > t_event - 0.5:
        window_start = min(min_t, t_event - 15.0)
    span_pre = t_event - window_start

    if span_pre >= 13.5 or not frames:
        target_times = [t_event + dt for dt in DEFAULT_OFFSETS_S]
    elif span_pre > 0.5:
        # Preserve higher temporal density right before the event even for shorter windows (e.g. Street Brawl)
        weights = (0.0, 0.20, 0.40, 0.60, 0.73, 0.87, 0.93, 0.98, 1.0)
        target_times = [window_start + w * span_pre for w in weights]
    else:
        # Degenerate/post-event window: space evenly across [min_t, max_t]
        total_span = max(0.0, max_t - min_t)
        if total_span > 0.1:
            target_times = [min_t + (i / 8.0) * total_span for i in range(9)]
        else:
            target_times = [t_event + dt for dt in DEFAULT_OFFSETS_S]

    results: list[tuple[float, tuple[float, int, list[PlayerActorSnapshot]] | None]] = []
    if not frames:
        return [(t, None) for t in target_times]

    for target_t in target_times:
        nearest = min(frames, key=lambda f: abs(f[0] - target_t))
        results.append((target_t, nearest))
    return results


def _compute_fight_centroid_and_halfspan(
    moment: KeyMoment,
    frames: list[tuple[float, int, list[PlayerActorSnapshot]]],
    cell_w: int,
    cell_h: int,
) -> tuple[float, float, float, float]:
    """Compute `(cx, cy, half_x, half_y)` in world units with isotropic aspect scaling."""
    px, py = float(moment.pos_xyz[0]), float(moment.pos_xyz[1])
    if abs(px) > 1.0 or abs(py) > 1.0:
        cx, cy = px, py
    else:
        target_pts: list[tuple[float, float]] = []
        all_pts: list[tuple[float, float]] = []
        for _, _, snaps in frames:
            for s in snaps:
                all_pts.append((float(s.x), float(s.y)))
                if s.is_target:
                    target_pts.append((float(s.x), float(s.y)))
        if target_pts:
            # Prefer position near the event end
            cx, cy = target_pts[-1]
        elif all_pts:
            cx = sum(p[0] for p in all_pts) / len(all_pts)
            cy = sum(p[1] for p in all_pts) / len(all_pts)
        else:
            cx, cy = 0.0, 0.0

    # Default ±2600 world units average across cell axes while preserving exact 1:1 world aspect ratio
    aspect = float(cell_w) / float(cell_h)
    half_y = 2200.0
    half_x = half_y * aspect  # ~3075 world units horizontally for 464x332 cell

    # Expand slightly (capped at ±3200 vertical) if nearby combat snapshots right before death sit outside crop
    t_event = float(moment.match_time_s)
    near_dx = 0.0
    near_dy = 0.0
    for f_t, _, snaps in frames:
        if t_event - 5.0 <= f_t <= t_event + 0.5:
            for s in snaps:
                dx = abs(float(s.x) - cx)
                dy = abs(float(s.y) - cy)
                if dx < 4200.0 and dy < 4200.0:
                    near_dx = max(near_dx, dx)
                    near_dy = max(near_dy, dy)
    needed_y = max(half_y, near_dy * 1.18, (near_dx * 1.18) / aspect)
    half_y = min(3100.0, max(2000.0, needed_y))
    half_x = half_y * aspect
    return (cx, cy, half_x, half_y)


def _draw_tactical_grid(
    canvas: Image.Image,
    cx: float,
    cy: float,
    half_x: float,
    half_y: float,
    *,
    major_step: float = 1000.0,
    minor_step: float = 500.0,
    with_labels: bool = True,
) -> None:
    """Draw a crisp dark tactical coordinate grid fallback (or subtle overlay)."""
    w, h = canvas.size
    draw = ImageDraw.Draw(canvas)
    x_min, x_max = cx - half_x, cx + half_x
    y_min, y_max = cy - half_y, cy + half_y

    def to_px(wx: float, wy: float) -> tuple[float, float]:
        px = (wx - x_min) / (2.0 * half_x) * w
        py = (y_max - wy) / (2.0 * half_y) * h
        return (px, py)

    # Minor gridlines
    gx = math.floor(x_min / minor_step) * minor_step
    while gx <= x_max:
        px, _ = to_px(gx, cy)
        is_major = abs(gx % major_step) < 1e-3
        color = (30, 42, 62) if is_major else (20, 29, 44)
        draw.line([(px, 0), (px, h)], fill=color, width=1)
        gx += minor_step

    gy = math.floor(y_min / minor_step) * minor_step
    while gy <= y_max:
        _, py = to_px(cx, gy)
        is_major = abs(gy % major_step) < 1e-3
        color = (30, 42, 62) if is_major else (20, 29, 44)
        draw.line([(0, py), (w, py)], fill=color, width=1)
        gy += minor_step

    # Subtle crosshair at fight centroid
    cpx, cpy = to_px(cx, cy)
    draw.line([(cpx - 10, cpy), (cpx + 10, cpy)], fill=(48, 66, 94), width=1)
    draw.line([(cpx, cpy - 10), (cpx, cpy + 10)], fill=(48, 66, 94), width=1)

    if with_labels:
        f_tiny = load_font("mono", 10)
        label = f"({int(round(cx))}, {int(round(cy))})"
        draw.text((8, h - 16), label, font=f_tiny, fill=(71, 85, 105))


def _render_cell_map_backdrop(
    minimap_img: Image.Image | None,
    radius: float,
    cx: float,
    cy: float,
    half_x: float,
    half_y: float,
    cell_w: int,
    cell_h: int,
) -> Image.Image:
    """Create the cell background: zoomed official Midtown minimap crop or tactical coordinate grid."""
    cell_bg = Image.new("RGB", (cell_w, cell_h), BG_CELL)

    coords_in_bounds = abs(cx) <= radius * 1.15 and abs(cy) <= radius * 1.15
    if minimap_img is not None and coords_in_bounds:
        mw, mh = minimap_img.size
        span = 2.0 * radius
        # Unclamped UV corners matching contracts.minimap_uv linear projection
        u0 = (cx - half_x + radius) / span
        u1 = (cx + half_x + radius) / span
        v0 = 0.5 - (cy + half_y) / span
        v1 = 0.5 - (cy - half_y) / span

        # Overlap between viewport UV box and valid minimap [0, 1] x [0, 1]
        cu0 = max(0.0, min(1.0, u0))
        cu1 = max(0.0, min(1.0, u1))
        cv0 = max(0.0, min(1.0, v0))
        cv1 = max(0.0, min(1.0, v1))

        if cu1 > cu0 + 1e-4 and cv1 > cv0 + 1e-4:
            src_box = (
                int(round(cu0 * mw)),
                int(round(cv0 * mh)),
                max(int(round(cu0 * mw)) + 1, int(round(cu1 * mw))),
                max(int(round(cv0 * mh)) + 1, int(round(cv1 * mh))),
            )
            dst_x0 = int(round((cu0 - u0) / (u1 - u0) * cell_w))
            dst_x1 = int(round((cu1 - u0) / (u1 - u0) * cell_w))
            dst_y0 = int(round((cv0 - v0) / (v1 - v0) * cell_h))
            dst_y1 = int(round((cv1 - v0) / (v1 - v0) * cell_h))
            dst_w = max(1, dst_x1 - dst_x0)
            dst_h = max(1, dst_y1 - dst_y0)

            cropped = minimap_img.crop(src_box).resize((dst_w, dst_h), resample=_RESAMPLE_LANCZOS)
            # Darken & subtly desaturate so gold/cyan/crimson tactical icons pop at high contrast
            cropped = ImageEnhance.Color(cropped).enhance(0.70)
            cropped = ImageEnhance.Brightness(cropped).enhance(0.55)
            cell_bg.paste(cropped, (dst_x0, dst_y0))

            # Subtle tactical grid overlay on top of darkened minimap
            overlay = Image.new("RGBA", (cell_w, cell_h), (0, 0, 0, 0))
            odraw = ImageDraw.Draw(overlay)
            step = 1000.0
            x_min, x_max = cx - half_x, cx + half_x
            y_min, y_max = cy - half_y, cy + half_y
            gx = math.floor(x_min / step) * step
            while gx <= x_max:
                px = (gx - x_min) / (2.0 * half_x) * cell_w
                odraw.line([(px, 0), (px, cell_h)], fill=(148, 163, 184, 22), width=1)
                gx += step
            gy = math.floor(y_min / step) * step
            while gy <= y_max:
                py = (y_max - gy) / (2.0 * half_y) * cell_h
                odraw.line([(0, py), (cell_w, py)], fill=(148, 163, 184, 22), width=1)
                gy += step
            cell_bg = Image.alpha_composite(cell_bg.convert("RGBA"), overlay).convert("RGB")
            return cell_bg

    # Fallback: crisp dark tactical coordinate grid
    _draw_tactical_grid(cell_bg, cx, cy, half_x, half_y, major_step=1000.0, minor_step=500.0, with_labels=True)
    return cell_bg


def _render_single_fight_cell(
    cell_bg: Image.Image,
    cell_index: int,
    target_t: float,
    moment: KeyMoment,
    frame_entry: tuple[float, int, list[PlayerActorSnapshot]] | None,
    all_frames: list[tuple[float, int, list[PlayerActorSnapshot]]],
    telemetry: FightWindowTelemetry | None,
    assets: dict[str, Any] | None,
    portrait_cache: dict[tuple[int, int], Image.Image | None],
    cx: float,
    cy: float,
    half_x: float,
    half_y: float,
) -> Image.Image:
    """Render one tactical cell of the 3x3 fight contact sheet."""
    cell_w, cell_h = cell_bg.size
    cell_rgba = cell_bg.convert("RGBA")
    overlay = Image.new("RGBA", (cell_w, cell_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    x_min, x_max = cx - half_x, cx + half_x
    y_min, y_max = cy - half_y, cy + half_y

    def world_to_px(wx: float, wy: float) -> tuple[float, float]:
        px = (float(wx) - x_min) / (2.0 * half_x) * cell_w
        py = (y_max - float(wy)) / (2.0 * half_y) * cell_h
        return (px, py)

    def in_view(px: float, py: float, margin: float = 28.0) -> bool:
        return -margin <= px <= cell_w + margin and -margin <= py <= cell_h + margin

    frame_t = frame_entry[0] if frame_entry is not None else target_t
    snaps = frame_entry[2] if frame_entry is not None else []
    target_snap = next((s for s in snaps if s.is_target), None)
    target_team = target_snap.team if target_snap is not None else None
    if target_team is None:
        for _, _, f_snaps in all_frames:
            ts = next((s for s in f_snaps if s.is_target), None)
            if ts is not None:
                target_team = ts.team
                break

    def actor_color(snap: PlayerActorSnapshot) -> tuple[int, int, int]:
        if snap.is_target:
            return COLOR_TARGET
        if target_team is not None and snap.team == target_team:
            return COLOR_ALLY
        return COLOR_ENEMY

    # 1. 3-second movement breadcrumb trails for all nearby actors
    trails: dict[int, list[tuple[float, PlayerActorSnapshot]]] = {}
    trail_start = frame_t - 3.0
    for f_t, _, f_snaps in all_frames:
        if trail_start - 0.05 <= f_t <= frame_t + 0.05:
            for s in f_snaps:
                trails.setdefault(s.entity_index, []).append((f_t, s))

    for _, pts in trails.items():
        if len(pts) < 2:
            continue
        pts.sort(key=lambda item: item[0])
        base_col = actor_color(pts[-1][1])
        n_seg = len(pts) - 1
        for i in range(n_seg):
            _, s0 = pts[i]
            _, s1 = pts[i + 1]
            p0 = world_to_px(s0.x, s0.y)
            p1 = world_to_px(s1.x, s1.y)
            if not (in_view(*p0, margin=48.0) or in_view(*p1, margin=48.0)):
                continue
            frac = (i + 1) / float(n_seg)
            alpha = int(72 + 165 * frac)
            width = 2 if frac < 0.45 else (3 if frac < 0.80 else 4)
            odraw.line([p0, p1], fill=(base_col[0], base_col[1], base_col[2], alpha), width=width)

    # 2. Target player directional view-angle FOV wedge (m_angEyeAngles__y, ±32° cone)
    if target_snap is not None:
        tpx, tpy = world_to_px(target_snap.x, target_snap.y)
        if in_view(tpx, tpy, margin=60.0):
            cone_r = 66.0
            # Source 2 yaw: 0° = +X (East), +90° = +Y (North = Up).
            # Pillow pieslice: 0° = +X (East), angles increase clockwise (+90° = Down).
            # Therefore PIL angle = -yaw_deg!
            pil_deg = -float(target_snap.yaw_deg)
            cone_box = (tpx - cone_r, tpy - cone_r, tpx + cone_r, tpy + cone_r)
            odraw.pieslice(
                cone_box,
                start=pil_deg - 32.0,
                end=pil_deg + 32.0,
                fill=(250, 204, 21, 56),
                outline=(250, 204, 21, 145),
                width=1,
            )
            # Crisp centerline sightline ray
            rad = math.radians(float(target_snap.yaw_deg))
            ray_x = tpx + math.cos(rad) * (cone_r + 8.0)
            ray_y = tpy - math.sin(rad) * (cone_r + 8.0)
            odraw.line([(tpx, tpy), (ray_x, ray_y)], fill=(250, 204, 21, 195), width=2)

    # 3. Recent damage burst beams & hit rings in [frame_t - 0.55s, frame_t + 0.15s]
    snap_by_ent = {s.entity_index: s for s in snaps}
    if telemetry is not None and telemetry.damage_events:
        for dmg in telemetry.damage_events:
            if frame_t - 0.55 <= float(dmg.match_time_s) <= frame_t + 0.15:
                att = snap_by_ent.get(dmg.attacker_entindex)
                vic = snap_by_ent.get(dmg.victim_entindex)
                if att is not None and vic is not None and att.entity_index != vic.entity_index:
                    ap = world_to_px(att.x, att.y)
                    vp = world_to_px(vic.x, vic.y)
                    if in_view(*ap, margin=40.0) and in_view(*vp, margin=40.0):
                        is_incoming = vic.is_target
                        beam_col = (244, 63, 94, 155) if is_incoming else (250, 204, 21, 140)
                        odraw.line([ap, vp], fill=beam_col, width=2)
                        if float(dmg.damage) >= 80.0:
                            br = 23.0 if vic.is_target else 19.0
                            odraw.ellipse(
                                (vp[0] - br, vp[1] - br, vp[0] + br, vp[1] + br),
                                outline=(251, 113, 133, 195) if is_incoming else (253, 224, 71, 180),
                                width=2,
                            )

    cell_rgba = Image.alpha_composite(cell_rgba, overlay)
    draw = ImageDraw.Draw(cell_rgba)

    # 4. Hero badges (enemies & allies first, target player last on top)
    ordered_snaps = sorted(snaps, key=lambda s: (1 if s.is_target else 0, s.entity_index))
    f_mono_token = load_font("bold", 12)
    f_vis = load_font("mono_bold", 8)

    for snap in ordered_snaps:
        px, py = world_to_px(snap.x, snap.y)
        if not in_view(px, py, margin=20.0):
            continue
        is_enemy = (target_team is not None and snap.team != target_team) and not snap.is_target
        r = 16 if snap.is_target else 14
        ring_col = actor_color(snap)

        # Minimap vision indicator for enemies currently revealed to target team
        if is_enemy and snap.revealed_to_target_team:
            vr = r + 4
            draw.ellipse(
                (px - vr, py - vr, px + vr, py + vr),
                outline=COLOR_VIS,
                width=2,
            )

        # Dark outer halo for clean separation from minimap background
        halo_r = r + 2
        draw.ellipse(
            (px - halo_r, py - halo_r, px + halo_r, py + halo_r),
            fill=(10, 14, 22, 235),
        )

        # Portrait or optically centered 2-letter monogram
        inner_diam = (r - 2) * 2
        portrait = _load_hero_portrait_cached(snap.hero_id, inner_diam, assets, portrait_cache)
        if portrait is not None:
            paste_x = int(round(px - inner_diam / 2.0))
            paste_y = int(round(py - inner_diam / 2.0))
            cell_rgba.paste(portrait, (paste_x, paste_y), portrait)
            draw = ImageDraw.Draw(cell_rgba)
        else:
            fill_inner = (26, 33, 48, 255) if not snap.is_target else (42, 36, 16, 255)
            draw.ellipse((px - r + 1, py - r + 1, px + r - 1, py + r - 1), fill=fill_inner)
            mono = hero_monogram(snap.hero_name, snap.hero_id)
            draw_centered_text(
                draw,
                (px - r, py - r, px + r, py + r),
                mono,
                f_mono_token,
                COLOR_TARGET if snap.is_target else TEXT_PRIMARY,
            )

        # Crisp team border ring
        ring_w = 3 if snap.is_target else 2
        draw.ellipse((px - r, py - r, px + r, py + r), outline=ring_col, width=ring_w)

        # Small [VIS] indicator dot on revealed enemies (top-right rim of badge)
        if is_enemy and snap.revealed_to_target_team:
            vx = px + r - 1
            vy = py - r + 1
            draw.ellipse((vx - 5, vy - 5, vx + 5, vy + 5), fill=(8, 47, 73, 255), outline=COLOR_VIS, width=1)
            draw_centered_text(draw, (vx - 5, vy - 5, vx + 5, vy + 5), "V", f_vis, (224, 242, 254))

        # Compact HP bar underneath token
        hp_frac = max(0.0, min(1.0, float(snap.health) / float(max(1, snap.max_health))))
        bw = 34 if snap.is_target else 28
        bh = 5
        bx0 = int(round(px - bw / 2.0))
        by0 = int(round(py + r + 3))
        bx1 = bx0 + bw
        by1 = by0 + bh
        draw.rectangle((bx0 - 1, by0 - 1, bx1 + 1, by1 + 1), fill=(9, 13, 22, 235))
        draw.rectangle((bx0, by0, bx1, by1), fill=(30, 41, 59, 255))
        fill_w = int(round(bw * hp_frac))
        if fill_w > 0:
            hp_col = COLOR_TARGET if snap.is_target else (COLOR_ALLY if not is_enemy else COLOR_ENEMY)
            draw.rectangle((bx0, by0, bx0 + fill_w, by1), fill=hp_col)

    # 5. Death 'X' marker on the final cell (for death moments)
    is_final = cell_index == 8
    is_death = "death" in (moment.kind or "").lower()
    if is_final and is_death:
        if target_snap is not None:
            dx, dy = world_to_px(target_snap.x, target_snap.y)
        else:
            dx, dy = world_to_px(cx, cy)
        if in_view(dx, dy, margin=24.0):
            s = 13
            draw.line([(dx - s, dy - s), (dx + s, dy + s)], fill=(127, 29, 29, 255), width=6)
            draw.line([(dx - s, dy + s), (dx + s, dy - s)], fill=(127, 29, 29, 255), width=6)
            draw.line([(dx - s, dy - s), (dx + s, dy + s)], fill=(254, 202, 202, 255), width=2)
            draw.line([(dx - s, dy + s), (dx + s, dy - s)], fill=(254, 202, 202, 255), width=2)

    # 6. Top-left timestamp pill + Top-right target HP status pill (optically centered, zero overlap)
    f_pill = load_font("mono_bold", 12)
    dt = frame_t - float(moment.match_time_s)
    if abs(dt) < 0.05:
        dt = 0.0
    if is_final and abs(dt) <= 0.25:
        ts_label = "0.0s DEATH" if is_death else "0.0s EVENT"
    else:
        ts_label = "0.0s" if dt == 0.0 else f"{dt:+.1f}s"

    ts_bg = (127, 29, 29, 235) if (is_final and is_death) else (15, 23, 42, 225)
    ts_border = COLOR_RED if (is_final and is_death) else BORDER_STRONG
    ts_fg = (254, 226, 226) if (is_final and is_death) else TEXT_PRIMARY

    draw_pill(
        draw,
        8,
        8,
        ts_label,
        f_pill,
        bg=ts_bg,
        fg=ts_fg,
        border=ts_border,
        height=24,
        pad_x=9,
        radius=6,
    )

    # Top-right compact target HP / status pill
    if target_snap is not None:
        hp = max(0, int(target_snap.health))
        mhp = max(1, int(target_snap.max_health))
        hp_pct = int(round(100.0 * hp / mhp))
        if hp <= 0 or (is_final and is_death):
            hp_label = f"DEAD 0/{mhp}"
            hp_bg = (69, 10, 10, 230)
            hp_border = COLOR_RED
            hp_fg = (252, 165, 165)
        else:
            hp_label = f"HP {hp}/{mhp} ({hp_pct}%)"
            if hp_pct <= 30:
                hp_bg, hp_border, hp_fg = (69, 10, 10, 225), COLOR_RED, (252, 165, 165)
            elif hp_pct <= 60:
                hp_bg, hp_border, hp_fg = (69, 26, 3, 225), COLOR_AMBER, (253, 230, 138)
            else:
                hp_bg, hp_border, hp_fg = (15, 23, 42, 225), (34, 211, 238), (224, 242, 254)
        draw_pill(
            draw,
            cell_w - 8,
            8,
            hp_label,
            f_pill,
            bg=hp_bg,
            fg=hp_fg,
            border=hp_border,
            height=24,
            pad_x=9,
            radius=6,
            right_aligned=True,
        )

    # Crisp cell border
    border_col = COLOR_ENEMY if (is_final and is_death) else BORDER_SUBTLE
    border_w = 2 if (is_final and is_death) else 1
    draw.rectangle((0, 0, cell_w - 1, cell_h - 1), outline=border_col, width=border_w)
    return cell_rgba.convert("RGB")


def _extract_mode_pill_style(game_mode: int | None, game_mode_label: str | None) -> tuple[str, tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    if game_mode == 4 or (game_mode_label and "brawl" in game_mode_label.lower()):
        return ("4v4 STREET BRAWL", (46, 16, 101), (168, 85, 247), (233, 213, 255))
    if game_mode == 1 or (game_mode_label and "standard" in game_mode_label.lower()):
        return ("6v6 STANDARD", (30, 41, 59), (99, 102, 241), (199, 210, 254))
    label = (game_mode_label or "MATCH").upper()
    return (label, (30, 41, 59), (99, 102, 241), (199, 210, 254))


def render_fight_contact_sheet(
    moment: KeyMoment,
    telemetry: FightWindowTelemetry,
    assets: dict[str, Any],
    out_path: Path,
    report_meta: dict[str, Any] | None = None,
) -> Path:
    """Render a 1440x1160 3x3 tactical fight contact-sheet PNG (~1,290 LLM vision tokens)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    meta = report_meta or {}

    width, height = FIGHT_SHEET_SIZE
    header_h = 124
    img = Image.new("RGB", (width, height), BG_CANVAS)
    draw = ImageDraw.Draw(img)

    # Header surface
    draw.rectangle((0, 0, width - 1, header_h - 1), fill=BG_HEADER)
    draw.line([(0, header_h - 1), (width - 1, header_h - 1)], fill=BORDER_STRONG, width=1)

    # --- Header Row 1 (y = 14..48) ---
    f_badge = load_font("bold", 12)
    f_title = load_font("bold", 19)
    f_legend = load_font("regular", 12)

    cursor_x = 18
    row1_y = 16
    row1_h = 30

    mode_text, mode_bg, mode_border, mode_fg = _extract_mode_pill_style(
        meta.get("game_mode"),
        meta.get("game_mode_label"),
    )
    box_mode = draw_pill(
        draw,
        cursor_x,
        row1_y,
        mode_text,
        f_badge,
        bg=mode_bg,
        fg=mode_fg,
        border=mode_border,
        height=row1_h,
        pad_x=11,
        radius=7,
    )
    cursor_x = box_mode[2] + 10

    match_id = meta.get("match_id")
    if match_id is not None:
        box_mid = draw_pill(
            draw,
            cursor_x,
            row1_y,
            f"MATCH #{match_id}",
            load_font("mono_bold", 12),
            bg=(20, 29, 46),
            fg=TEXT_SECONDARY,
            border=BORDER_STRONG,
            height=row1_h,
            pad_x=10,
            radius=7,
        )
        cursor_x = box_mid[2] + 14

    # Compact color legend anchored cleanly on right of Row 1
    legend_items = [
        (COLOR_TARGET, "Target+FOV"),
        (COLOR_ALLY, "Ally"),
        (COLOR_ENEMY, "Enemy"),
        (COLOR_VIS, "Vis"),
    ]
    legend_total_w = 0
    for _, lbl in legend_items:
        lw, _, _ = measure_text(draw, lbl, f_legend)
        legend_total_w += 14 + int(math.ceil(lw)) + 14
    legend_x = width - 18 - legend_total_w + 14
    ly_mid = row1_y + row1_h // 2
    lx = legend_x
    for col, lbl in legend_items:
        draw.ellipse((lx, ly_mid - 5, lx + 10, ly_mid + 5), fill=col)
        lw, _, _ = measure_text(draw, lbl, f_legend)
        draw_centered_text(draw, (lx + 14, row1_y, lx + 14 + lw, row1_y + row1_h), lbl, f_legend, TEXT_SECONDARY)
        lx += 14 + int(math.ceil(lw)) + 14

    # Moment headline centered vertically between Match ID pill and Legend
    headline = moment.headline.strip() if moment.headline else ""
    if not headline:
        kind_lbl = (moment.kind or "EVENT").upper()
        killer_part = f" — Killed by {moment.killer_hero}" if moment.killer_hero else ""
        ttk_part = f" (TTK {moment.ttk_s:.1f}s)" if moment.ttk_s is not None else ""
        headline = f"{kind_lbl} {moment.moment_id.upper()} @ {format_match_time(moment.match_time_s)}{killer_part}{ttk_part}"
    headline_max_w = max(120.0, float(legend_x - cursor_x - 20))
    headline_fit = truncate_text(draw, headline, f_title, headline_max_w)
    hw, _, _ = measure_text(draw, headline_fit, f_title)
    draw_centered_text(
        draw,
        (cursor_x, row1_y, cursor_x + hw, row1_y + row1_h),
        headline_fit,
        f_title,
        TEXT_PRIMARY,
    )

    # --- Header Row 2 (y = 66..102): Optically centered Forensic Status Pills ---
    row2_y = 68
    row2_h = 34
    f_pill = load_font("bold", 12)

    is_brawl = (
        meta.get("game_mode") == 4
        or (isinstance(meta.get("game_mode_label"), str) and "brawl" in meta["game_mode_label"].lower())
    )

    # Pill 1: Mode-aware (Standard 6v6 -> Unspent Souls; Street Brawl 4v4 -> Brawl Draft / TTK)
    if is_brawl:
        if moment.ttk_s is not None and float(moment.ttk_s) > 0.0:
            ttk_val = float(moment.ttk_s)
            s_text = f"BRAWL DRAFT · TTK {ttk_val:.1f}s"
            if ttk_val <= 3.5:
                s_bg, s_border, s_fg = (69, 26, 3), COLOR_AMBER, (253, 230, 138)
            else:
                s_bg, s_border, s_fg = (46, 16, 101), COLOR_SPIRIT, (233, 213, 255)
        elif moment.damage_dealt_total and float(moment.damage_dealt_total) > 0.0:
            s_bg, s_border, s_fg = (46, 16, 101), COLOR_SPIRIT, (233, 213, 255)
            s_text = f"BRAWL DEALT: {format_souls(float(moment.damage_dealt_total))}"
        else:
            s_bg, s_border, s_fg = (46, 16, 101), COLOR_SPIRIT, (233, 213, 255)
            s_text = "BRAWL DRAFT"
    else:
        souls = int(moment.unspent_souls or 0)
        if souls >= 3200:
            s_bg, s_border, s_fg = (69, 10, 10), COLOR_RED, (254, 202, 202)
            s_text = f"UNSPENT SOULS: {souls:,}"
        elif souls >= 1600:
            s_bg, s_border, s_fg = (69, 26, 3), COLOR_AMBER, (253, 230, 138)
            s_text = f"UNSPENT SOULS: {souls:,}"
        else:
            s_bg, s_border, s_fg = (24, 34, 52), BORDER_STRONG, (203, 213, 225)
            s_text = f"UNSPENT SOULS: {souls:,}"

    # Pill 2: Unused Off-CD Actives / Abilities
    unused_all = list(moment.unused_actives or []) + list(moment.unused_abilities or [])
    if unused_all:
        u_bg, u_border, u_fg = (76, 5, 25), COLOR_ENEMY, (253, 164, 175)
        shown = unused_all[:2]
        extra = len(unused_all) - len(shown)
        names_str = ", ".join(shown) + (f" +{extra}" if extra > 0 else "")
        u_text = f"OFF-CD UNUSED ({len(unused_all)}): {names_str}"
    else:
        u_bg, u_border, u_fg = (5, 46, 22), COLOR_GREEN, (134, 239, 172)
        u_text = "OFF-CD UNUSED: NONE"

    # Pill 3: Minimap Warning
    warn = moment.minimap_warning_s
    if warn is not None and float(warn) >= 4.0:
        m_bg, m_border, m_fg = (69, 26, 3), COLOR_AMBER, (253, 230, 138)
        m_text = f"MINIMAP WARN {float(warn):.1f}s"
    elif warn is not None and float(warn) > 0.0:
        m_bg, m_border, m_fg = (8, 51, 68), COLOR_ALLY, (165, 243, 252)
        m_text = f"MINIMAP WARN {float(warn):.1f}s"
    else:
        m_bg, m_border, m_fg = (30, 27, 75), (129, 140, 248), (199, 210, 254)
        m_text = "BLIND FLANK"

    # Pill 4: Damage Mix + Crit %
    w_dmg = max(0.0, float(moment.damage_taken_weapon or 0.0))
    sp_dmg = max(0.0, float(moment.damage_taken_spirit or 0.0))
    oth_dmg = max(0.0, float(moment.damage_taken_other or 0.0))
    tot_dmg = w_dmg + sp_dmg + oth_dmg
    if tot_dmg > 0.0:
        wp_pct = int(round(100.0 * w_dmg / tot_dmg))
        sp_pct = int(round(100.0 * sp_dmg / tot_dmg))
        dmg_core = f"DMG {wp_pct}% WPN / {sp_pct}% SPI"
    else:
        dmg_core = "DMG MIX N/A"
    if moment.headshot_crit_rate is not None:
        crit_val = float(moment.headshot_crit_rate)
        crit_pct = crit_val * 100.0 if crit_val <= 1.0 else crit_val
        d_text = f"{dmg_core} | {crit_pct:.0f}% CRIT"
    else:
        d_text = dmg_core
    d_bg, d_border, d_fg = (23, 32, 51), (56, 189, 248), (224, 242, 254)

    pill_specs = [
        (s_text, s_bg, s_fg, s_border, 240),
        (u_text, u_bg, u_fg, u_border, 470),
        (m_text, m_bg, m_fg, m_border, 230),
        (d_text, d_bg, d_fg, d_border, 380),
    ]
    px = 18
    for text_val, pbg, pfg, pborder, cap_w in pill_specs:
        avail_w = min(cap_w, width - 18 - px)
        if avail_w < 60:
            break
        box_p = draw_pill(
            draw,
            px,
            row2_y,
            text_val,
            f_pill,
            bg=pbg,
            fg=pfg,
            border=pborder,
            height=row2_h,
            pad_x=13,
            radius=8,
            max_width=avail_w,
        )
        px = box_p[2] + 12

    # --- 3x3 Tactical Grid (exact 464 x 332 cells, 12px horizontal gutters, 10px vertical gutters) ---
    pad_x = 12
    gap_x = 12
    pad_y = 10
    gap_y = 10
    cell_w = (width - 2 * pad_x - 2 * gap_x) // 3   # 464
    cell_h = (height - header_h - 2 * pad_y - 2 * gap_y) // 3  # 332

    all_frames = _build_sorted_frames(telemetry)
    selected = _select_9_target_times(moment, all_frames)
    cx, cy, half_x, half_y = _compute_fight_centroid_and_halfspan(moment, all_frames, cell_w, cell_h)

    minimap_img = _load_minimap_image(assets)
    map_radius = _resolve_map_radius(assets)
    cell_backdrop = _render_cell_map_backdrop(minimap_img, map_radius, cx, cy, half_x, half_y, cell_w, cell_h)
    portrait_cache: dict[tuple[int, int], Image.Image | None] = {}

    for idx in range(9):
        row = idx // 3
        col = idx % 3
        x0 = pad_x + col * (cell_w + gap_x)
        y0 = header_h + pad_y + row * (cell_h + gap_y)
        target_t, frame_entry = selected[idx]
        cell_img = _render_single_fight_cell(
            cell_backdrop.copy(),
            idx,
            target_t,
            moment,
            frame_entry,
            all_frames,
            telemetry,
            assets,
            portrait_cache,
            cx,
            cy,
            half_x,
            half_y,
        )
        img.paste(cell_img, (x0, y0))

    img.save(out_path, format="PNG", optimize=True)
    return out_path


# ---------------------------------------------------------------------------
# Match Overview Sheet (1440 x 900)
# ---------------------------------------------------------------------------

def _extract_kda_and_nw(report: MatchForensicsReport) -> tuple[str, str]:
    tp = report.meta.target_player if (report.meta and isinstance(report.meta.target_player, dict)) else {}
    k = tp.get("kills")
    d = tp.get("deaths")
    a = tp.get("assists")
    if k is not None and d is not None and a is not None:
        kda_str = f"K/D/A {int(k)}/{int(d)}/{int(a)}"
    else:
        deaths_count = len([m for m in (report.demo.moments if report.demo else []) if "death" in m.kind.lower()])
        kda_str = f"DEATHS {deaths_count}"

    nw = tp.get("net_worth") or tp.get("total_souls") or tp.get("gold_net_worth")
    if nw is None and report.meta and report.meta.economy_snapshots:
        last_snap = report.meta.economy_snapshots[-1]
        if isinstance(last_snap, dict):
            nw = last_snap.get("net_worth") or last_snap.get("souls")
    nw_str = f"NET WORTH {format_souls(float(nw))}" if nw is not None else "NET WORTH N/A"
    return (kda_str, nw_str)


def _extract_net_worth_series(report: MatchForensicsReport) -> list[tuple[float, float]]:
    """Extract sorted `(match_time_s, team_lead_souls)` points from demo or meta economy snapshots."""
    raw_rows: list[dict[str, Any]] = []
    if report.demo and report.demo.net_worth_timeline:
        raw_rows = list(report.demo.net_worth_timeline)
    elif report.meta and report.meta.economy_snapshots:
        raw_rows = list(report.meta.economy_snapshots)

    points: list[tuple[float, float]] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        t_val = row.get("match_time_s")
        if t_val is None:
            t_val = row.get("time_s", row.get("game_time_s", row.get("timestamp_s")))
        if t_val is None and row.get("tick") is not None:
            t_val = float(row["tick"]) / DEMO_TICK_RATE
        if t_val is None:
            continue

        lead: float | None = None
        for key in ("lead", "net_worth_lead", "team_lead", "gold_diff", "advantage", "diff", "target_team_lead"):
            if row.get(key) is not None:
                lead = float(row[key])
                break
        if lead is None:
            ally_nw = (
                row.get("target_team_net_worth")
                or row.get("ally_net_worth")
                or row.get("ally_team_net_worth")
                or row.get("team_net_worth")
            )
            enemy_nw = row.get("enemy_team_net_worth") or row.get("enemy_net_worth")
            if ally_nw is not None and enemy_nw is not None:
                lead = float(ally_nw) - float(enemy_nw)
        if lead is None and row.get("net_worth") is not None:
            # Fallback if only single-player net worth snapshots exist
            lead = float(row["net_worth"])
        if lead is not None:
            points.append((float(t_val), float(lead)))

    points.sort(key=lambda item: item[0])
    return points


def _extract_damage_mix(report: MatchForensicsReport) -> tuple[float, float, float, float | None]:
    """Return `(weapon_dmg, spirit_dmg, other_dmg, crit_pct_or_none)`."""
    w = sp = oth = 0.0
    crit_pct: float | None = None

    if report.demo and isinstance(report.demo.combat_micro_summary, dict):
        cm = report.demo.combat_micro_summary
        w = float(cm.get("damage_taken_weapon", cm.get("weapon_damage_taken", 0.0)) or 0.0)
        sp = float(cm.get("damage_taken_spirit", cm.get("spirit_damage_taken", 0.0)) or 0.0)
        oth = float(cm.get("damage_taken_other", cm.get("other_damage_taken", 0.0)) or 0.0)
        c_raw = cm.get("headshot_crit_rate", cm.get("crit_rate"))
        if c_raw is not None:
            cv = float(c_raw)
            crit_pct = cv * 100.0 if cv <= 1.0 else cv

    if (w + sp + oth) <= 0.0 and report.demo and report.demo.moments:
        for m in report.demo.moments:
            w += max(0.0, float(m.damage_taken_weapon or 0.0))
            sp += max(0.0, float(m.damage_taken_spirit or 0.0))
            oth += max(0.0, float(m.damage_taken_other or 0.0))
        crits = [float(m.headshot_crit_rate) for m in report.demo.moments if m.headshot_crit_rate is not None]
        if crits and crit_pct is None:
            avg_c = sum(crits) / len(crits)
            crit_pct = avg_c * 100.0 if avg_c <= 1.0 else avg_c

    if (w + sp + oth) <= 0.0 and report.meta and isinstance(report.meta.enemy_damage_profile, dict):
        edp = report.meta.enemy_damage_profile
        w = float(edp.get("weapon_damage", edp.get("weapon", edp.get("weapon_pct", 0.0))) or 0.0)
        sp = float(edp.get("spirit_damage", edp.get("spirit", edp.get("spirit_pct", 0.0))) or 0.0)
        oth = float(edp.get("other_damage", edp.get("other", edp.get("other_pct", 0.0))) or 0.0)

    return (w, sp, oth, crit_pct)


def _draw_dashed_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    fill: tuple[int, ...] | str,
    *,
    dash: int = 5,
    gap: int = 4,
    width: int = 1,
) -> None:
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    dist = math.hypot(dx, dy)
    if dist < 1e-3:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        end = min(dist, pos + dash)
        draw.line(
            [(p0[0] + ux * pos, p0[1] + uy * pos), (p0[0] + ux * end, p0[1] + uy * end)],
            fill=fill,
            width=width,
        )
        pos += dash + gap


def _deoverlap_markers(
    points: list[tuple[float, float]],
    min_dist: float,
    bounds: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    """Gently separate overlapping map markers while keeping them anchored near true coords."""
    adjusted = [[p[0], p[1]] for p in points]
    bx0, by0, bx1, by1 = bounds
    n = len(adjusted)
    for _ in range(18):
        moved = False
        for i in range(n):
            for j in range(i + 1, n):
                dx = adjusted[j][0] - adjusted[i][0]
                dy = adjusted[j][1] - adjusted[i][1]
                dist = math.hypot(dx, dy)
                if dist < min_dist:
                    if dist < 1e-3:
                        angle = (i * 1.7 + j * 0.9)
                        ux, uy = math.cos(angle), math.sin(angle)
                    else:
                        ux, uy = dx / dist, dy / dist
                    push = (min_dist - dist) * 0.52
                    adjusted[i][0] -= ux * push
                    adjusted[i][1] -= uy * push
                    adjusted[j][0] += ux * push
                    adjusted[j][1] += uy * push
                    moved = True
        for i in range(n):
            adjusted[i][0] = max(bx0, min(bx1, adjusted[i][0]))
            adjusted[i][1] = max(by0, min(by1, adjusted[i][1]))
        if not moved:
            break
    return [(p[0], p[1]) for p in adjusted]


def render_match_overview_sheet(
    report: MatchForensicsReport,
    assets: dict[str, Any],
    out_path: Path,
) -> Path:
    """Render a 1440x900 1-page Match Overview PNG (minimap markers, NW curve, forensic bars)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    width, height = OVERVIEW_SHEET_SIZE
    header_h = 92
    img = Image.new("RGB", (width, height), BG_CANVAS)
    draw = ImageDraw.Draw(img)

    # --- Header Bar (0..92) ---
    draw.rectangle((0, 0, width - 1, header_h - 1), fill=BG_HEADER)
    draw.line([(0, header_h - 1), (width - 1, header_h - 1)], fill=BORDER_STRONG, width=1)

    f_badge = load_font("bold", 12)
    f_title = load_font("bold", 21)
    f_sub = load_font("regular", 13)
    f_stat = load_font("mono_bold", 13)
    f_sec = load_font("bold", 13)
    f_body = load_font("regular", 12)
    f_small = load_font("mono", 11)

    # Left: Outcome + Mode pills
    out_bg, out_border, out_fg = ((5, 46, 22), COLOR_GREEN, (134, 239, 172)) if report.won else ((69, 10, 10), COLOR_RED, (254, 202, 202))
    out_lbl = "VICTORY" if report.won else "DEFEAT"
    b_out = draw_pill(draw, 18, 16, out_lbl, f_badge, bg=out_bg, fg=out_fg, border=out_border, height=28, pad_x=12, radius=7)

    mode_text, mode_bg, mode_border, mode_fg = _extract_mode_pill_style(report.game_mode, report.game_mode_label)
    b_mode = draw_pill(
        draw,
        b_out[2] + 10,
        16,
        mode_text,
        f_badge,
        bg=mode_bg,
        fg=mode_fg,
        border=mode_border,
        height=28,
        pad_x=11,
        radius=7,
    )

    # Right stat pills first so we know exact max width for the main title
    kda_str, nw_str = _extract_kda_and_nw(report)
    moments = list(report.demo.moments) if report.demo else []
    dur_str = f"TIME {format_match_time(report.duration_s)}"

    rx = width - 18
    stat_pills = [
        (dur_str, (20, 29, 46), TEXT_PRIMARY, BORDER_STRONG),
        (nw_str, (36, 29, 14), (253, 230, 138), COLOR_AMBER),
        (kda_str, (14, 34, 48), (165, 243, 252), COLOR_ALLY),
    ]
    for st_txt, st_bg, st_fg, st_bd in stat_pills:
        bp = draw_pill(
            draw,
            rx,
            28,
            st_txt,
            f_stat,
            bg=st_bg,
            fg=st_fg,
            border=st_bd,
            height=36,
            pad_x=13,
            radius=8,
            right_aligned=True,
        )
        rx = bp[0] - 10

    # Title + subtitle in remaining left-middle space
    title_x = b_mode[2] + 16
    title_max_w = max(160.0, float(rx - title_x - 12))
    hero_str = report.target_hero or "Unknown Hero"
    player_str = report.target_name or f"Account {report.account_id}"
    main_title = truncate_text(draw, f"{hero_str} — {player_str}", f_title, title_max_w)
    tw, _, _ = measure_text(draw, main_title, f_title)
    draw_centered_text(draw, (title_x, 14, title_x + tw, 44), main_title, f_title, TEXT_PRIMARY)

    sub_text = f"Match #{report.match_id}  ·  {len(moments)} Key Moments Flagged"
    if report.meta and getattr(report.meta, "lobby_benchmarks", None):
        lb = report.meta.lobby_benchmarks
        lb_m = lb.get("metrics") or {}
        rank_bits: list[str] = []
        if lb.get("median_rank_name") and lb.get("ranked_peers_count"):
            rank_bits.append(f"Peers ~{lb['median_rank_name']}")
        if "souls_per_min" in lb_m:
            s_m = lb_m["souls_per_min"]
            rank_bits.append(f"Souls #{s_m['rank']}/{s_m['lobby_size']}")
        if "hero_damage_per_min" in lb_m:
            d_m = lb_m["hero_damage_per_min"]
            rank_bits.append(f"Dmg #{d_m['rank']}/{d_m['lobby_size']}")
        if "deaths_per_10m" in lb_m:
            k_m = lb_m["deaths_per_10m"]
            rank_bits.append(f"Surv #{k_m['rank']}/{k_m['lobby_size']}")
        if rank_bits:
            sub_text += "  ·  " + "  ·  ".join(rank_bits)
    elif report.demo and report.demo.cost_units:
        sub_text += f"  ·  Demo Forensics ({report.demo.cost_units}u)"
    elif report.demo is None:
        sub_text += "  ·  Meta-Only Summary"
    sub_fit = truncate_text(draw, sub_text, f_sub, float(rx - 18 - 12))
    sw, _, _ = measure_text(draw, sub_fit, f_sub)
    draw_centered_text(draw, (18, 54, 18 + sw, 78), sub_fit, f_sub, TEXT_SECONDARY)

    # --- Panel Coordinates ---
    pad = 16
    gap = 16
    body_y0 = header_h + pad
    body_y1 = height - pad
    left_box = (pad, body_y0, 712, body_y1)           # 696 x 776
    rtop_box = (712 + gap, body_y0, width - pad, 486) # 696 x 378
    rbot_box = (712 + gap, 486 + gap, width - pad, body_y1)  # 696 x 382

    for pbox in (left_box, rtop_box, rbot_box):
        draw.rounded_rectangle(pbox, radius=10, fill=BG_PANEL, outline=BORDER_SUBTLE, width=1)

    # =========================================================================
    # LEFT PANEL: Full Midtown Minimap + Numbered Key Moment Markers (#1..#N)
    # =========================================================================
    lx0, ly0, lx1, ly1 = left_box
    map_header = "MIDTOWN TACTICAL MAP — KEY MOMENTS" if report.game_mode != 4 else "ARENA MAP — KEY MOMENTS"
    draw.text((lx0 + 18, ly0 + 14), map_header, font=f_sec, fill=TEXT_PRIMARY)

    map_size = 640
    map_x0 = lx0 + ((lx1 - lx0) - map_size) // 2
    map_y0 = ly0 + 42
    map_x1 = map_x0 + map_size
    map_y1 = map_y0 + map_size

    minimap_img = _load_minimap_image(assets)
    map_radius = _resolve_map_radius(assets)

    all_in_midtown = all(
        abs(float(m.pos_xyz[0])) <= map_radius * 1.15 and abs(float(m.pos_xyz[1])) <= map_radius * 1.15
        for m in moments
    ) if moments else True

    map_surface = Image.new("RGB", (map_size, map_size), BG_CELL)
    if minimap_img is not None and all_in_midtown:
        scaled = minimap_img.resize((map_size, map_size), resample=_RESAMPLE_LANCZOS)
        scaled = ImageEnhance.Color(scaled).enhance(0.75)
        scaled = ImageEnhance.Brightness(scaled).enhance(0.65)
        map_surface.paste(scaled, (0, 0))
        project_fn: Callable[[float, float], tuple[float, float]] = lambda wx, wy: (
            minimap_uv(wx, wy, map_radius)[0] * map_size,
            minimap_uv(wx, wy, map_radius)[1] * map_size,
        )
    else:
        # Clean tactical grid covering either Midtown radius or custom bounds
        if moments and not all_in_midtown:
            xs = [float(m.pos_xyz[0]) for m in moments]
            ys = [float(m.pos_xyz[1]) for m in moments]
            mcx = (min(xs) + max(xs)) / 2.0
            mcy = (min(ys) + max(ys)) / 2.0
            mspan = max(3500.0, max(max(xs) - min(xs), max(ys) - min(ys)) * 0.72)
        else:
            mcx, mcy, mspan = 0.0, 0.0, map_radius
        _draw_tactical_grid(map_surface, mcx, mcy, mspan, mspan, major_step=2000.0, minor_step=1000.0, with_labels=False)
        project_fn = lambda wx, wy: (
            max(0.0, min(1.0, (wx - (mcx - mspan)) / (2.0 * mspan))) * map_size,
            max(0.0, min(1.0, ((mcy + mspan) - wy) / (2.0 * mspan))) * map_size,
        )

    img.paste(map_surface, (map_x0, map_y0))
    draw.rectangle((map_x0, map_y0, map_x1 - 1, map_y1 - 1), outline=BORDER_STRONG, width=1)

    # Project & plot numbered moment markers
    raw_pts: list[tuple[float, float]] = []
    for m in moments:
        mx, my = project_fn(float(m.pos_xyz[0]), float(m.pos_xyz[1]))
        raw_pts.append((map_x0 + mx, map_y0 + my))

    badge_r = 14
    placed_pts = _deoverlap_markers(
        raw_pts,
        min_dist=float(badge_r * 2 + 4),
        bounds=(map_x0 + badge_r + 4, map_y0 + badge_r + 4, map_x1 - badge_r - 4, map_y1 - badge_r - 4),
    )

    f_marker = load_font("bold", 13)
    for idx, (m, orig_pt, badge_pt) in enumerate(zip(moments, raw_pts, placed_pts), start=1):
        is_death = "death" in (m.kind or "").lower()
        ring_col = COLOR_ENEMY if is_death else COLOR_TARGET
        fill_col = (69, 10, 10) if is_death else (52, 40, 8)

        # Leader line if badge was nudged to prevent stacking
        if math.hypot(badge_pt[0] - orig_pt[0], badge_pt[1] - orig_pt[1]) > 4.0:
            draw.line([orig_pt, badge_pt], fill=ring_col, width=2)
            draw.ellipse((orig_pt[0] - 3, orig_pt[1] - 3, orig_pt[0] + 3, orig_pt[1] + 3), fill=ring_col)

        bx, by = badge_pt
        draw.ellipse((bx - badge_r - 2, by - badge_r - 2, bx + badge_r + 2, by + badge_r + 2), fill=(9, 13, 22))
        draw.ellipse((bx - badge_r, by - badge_r, bx + badge_r, by + badge_r), fill=fill_col, outline=ring_col, width=2)
        draw_centered_text(
            draw,
            (bx - badge_r, by - badge_r, bx + badge_r, by + badge_r),
            str(idx),
            f_marker,
            TEXT_PRIMARY,
        )

    # Bottom Legend inside Left Panel (y = map_y1 + 10 .. ly1 - 10)
    leg_y = map_y1 + 12
    if moments:
        cols = 3
        col_w = (lx1 - lx0 - 36) // cols
        for idx, m in enumerate(moments[:6]):
            r_idx = idx // cols
            c_idx = idx % cols
            ix = lx0 + 18 + c_idx * col_w
            iy = leg_y + r_idx * 34
            is_death = "death" in (m.kind or "").lower()
            dot_col = COLOR_ENEMY if is_death else COLOR_TARGET
            # Mini numbered pill + short label
            num_box = (ix, iy + 2, ix + 22, iy + 24)
            draw.ellipse(num_box, fill=(69, 10, 10) if is_death else (52, 40, 8), outline=dot_col, width=2)
            draw_centered_text(draw, num_box, str(idx + 1), load_font("bold", 11), TEXT_PRIMARY)

            short_who = m.killer_hero if m.killer_hero else (m.kind or "Event").replace("_", " ").title()
            desc = f"{format_match_time(m.match_time_s)} {short_who}"
            desc_fit = truncate_text(draw, desc, f_body, float(col_w - 32))
            dw, _, _ = measure_text(draw, desc_fit, f_body)
            draw_centered_text(draw, (ix + 28, iy + 2, ix + 28 + dw, iy + 24), desc_fit, f_body, TEXT_SECONDARY)
    else:
        draw_centered_text(
            draw,
            (lx0 + 18, leg_y, lx1 - 18, ly1 - 12),
            "No tick-level moments flagged in this match",
            f_body,
            TEXT_MUTED,
        )

    # =========================================================================
    # RIGHT-TOP PANEL: Team Net-Worth Advantage Curve + KeyMoment Vertical Lines
    # =========================================================================
    rx0, ry0, rx1, ry1 = rtop_box
    draw.text((rx0 + 18, ry0 + 14), "TEAM NET-WORTH ADVANTAGE", font=f_sec, fill=TEXT_PRIMARY)

    nw_series = _extract_net_worth_series(report)
    if nw_series:
        final_lead = nw_series[-1][1]
        lead_sign = "+" if final_lead >= 0 else ""
        lead_lbl = f"FINAL {lead_sign}{format_souls(final_lead)}"
        l_bg, l_bd, l_fg = ((5, 46, 22), COLOR_GREEN, (134, 239, 172)) if final_lead >= 0 else ((69, 10, 10), COLOR_RED, (254, 202, 202))
        draw_pill(draw, rx1 - 16, ry0 + 10, lead_lbl, f_badge, bg=l_bg, fg=l_fg, border=l_bd, height=24, pad_x=10, radius=6, right_aligned=True)

    chart_x0 = rx0 + 64
    chart_y0 = ry0 + 54
    chart_x1 = rx1 - 22
    chart_y1 = ry1 - 38
    chart_w = chart_x1 - chart_x0
    chart_h = chart_y1 - chart_y0

    draw.rectangle((chart_x0, chart_y0, chart_x1, chart_y1), fill=BG_CELL, outline=BORDER_SUBTLE, width=1)

    max_t = max(
        float(report.duration_s or 0.0),
        max((p[0] for p in nw_series), default=0.0),
        max((float(m.match_time_s) for m in moments), default=0.0),
        60.0,
    )

    if nw_series:
        max_abs_v = max(max(abs(p[1]) for p in nw_series), 2000.0)
        # Round nicely to nearest 2000 / 5000
        step_unit = 5000.0 if max_abs_v >= 10000.0 else 2000.0
        y_lim = math.ceil((max_abs_v * 1.15) / step_unit) * step_unit

        def t_to_x(t_s: float) -> float:
            return chart_x0 + max(0.0, min(1.0, t_s / max_t)) * chart_w

        def v_to_y(val: float) -> float:
            frac = (val + y_lim) / (2.0 * y_lim)
            return chart_y1 - max(0.0, min(1.0, frac)) * chart_h

        zero_y = v_to_y(0.0)

        # Y gridlines & labels
        for tick_v in (-y_lim, -y_lim / 2.0, 0.0, y_lim / 2.0, y_lim):
            ty = v_to_y(tick_v)
            col = BORDER_STRONG if tick_v == 0.0 else (26, 36, 54)
            draw.line([(chart_x0 + 1, ty), (chart_x1 - 1, ty)], fill=col, width=1)
            lbl = "0" if abs(tick_v) < 1.0 else f"{'+' if tick_v > 0 else ''}{format_souls(tick_v)}"
            lw, _, _ = measure_text(draw, lbl, f_small)
            draw_centered_text(draw, (rx0 + 8, ty - 7, chart_x0 - 8, ty + 7), lbl, f_small, TEXT_MUTED)

        # X time gridlines & labels
        min_step = 10 if max_t > 2400 else (5 if max_t > 900 else 2)
        t_tick = 0.0
        while t_tick <= max_t + 1.0:
            tx = t_to_x(t_tick)
            draw.line([(tx, chart_y0 + 1), (tx, chart_y1 - 1)], fill=(22, 31, 46), width=1)
            xlbl = f"{int(round(t_tick / 60.0))}m"
            draw_centered_text(draw, (tx - 18, chart_y1 + 6, tx + 18, chart_y1 + 24), xlbl, f_small, TEXT_MUTED)
            t_tick += min_step * 60.0

        # Translucent green/red area fill under curve on RGBA overlay
        chart_ov = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        cdraw = ImageDraw.Draw(chart_ov)
        screen_pts = [(t_to_x(t_s), v_to_y(val), val) for t_s, val in nw_series]
        for i in range(len(screen_pts) - 1):
            x_a, y_a, v_a = screen_pts[i]
            x_b, y_b, v_b = screen_pts[i + 1]
            if (v_a >= 0 and v_b >= 0) or (v_a <= 0 and v_b <= 0):
                fill_a = (34, 197, 94, 48) if (v_a + v_b) >= 0 else (244, 63, 94, 52)
                cdraw.polygon([(x_a, zero_y), (x_a, y_a), (x_b, y_b), (x_b, zero_y)], fill=fill_a)
            else:
                # Split at zero crossing
                frac = abs(v_a) / (abs(v_a) + abs(v_b))
                x_mid = x_a + frac * (x_b - x_a)
                fa = (34, 197, 94, 48) if v_a >= 0 else (244, 63, 94, 52)
                fb = (34, 197, 94, 48) if v_b >= 0 else (244, 63, 94, 52)
                cdraw.polygon([(x_a, zero_y), (x_a, y_a), (x_mid, zero_y)], fill=fa)
                cdraw.polygon([(x_mid, zero_y), (x_b, y_b), (x_b, zero_y)], fill=fb)

        img = Image.alpha_composite(img.convert("RGBA"), chart_ov).convert("RGB")
        draw = ImageDraw.Draw(img)

        # Crisp curve stroke
        for i in range(len(screen_pts) - 1):
            x_a, y_a, v_a = screen_pts[i]
            x_b, y_b, v_b = screen_pts[i + 1]
            line_col = COLOR_GREEN if (v_a + v_b) >= 0 else COLOR_ENEMY
            draw.line([(x_a, y_a), (x_b, y_b)], fill=line_col, width=3)

        # Vertical moment markers with anti-overlap badge staggering
        prev_badge_x = -999.0
        tier = 0
        f_mchip = load_font("bold", 10)
        for idx, m in enumerate(moments, start=1):
            mx = t_to_x(float(m.match_time_s))
            is_death = "death" in (m.kind or "").lower()
            mcol = COLOR_ENEMY if is_death else COLOR_TARGET
            _draw_dashed_line(draw, (mx, chart_y0 + 2), (mx, chart_y1 - 2), mcol, dash=4, gap=4, width=1)

            if mx - prev_badge_x < 26.0:
                tier = (tier + 1) % 2
            else:
                tier = 0
            prev_badge_x = mx
            by = chart_y0 + 6 + tier * 20
            chip_x0 = max(chart_x0 + 2, min(chart_x1 - 24, int(round(mx - 11))))
            chip_box = (chip_x0, by, chip_x0 + 22, by + 17)
            draw.rounded_rectangle(
                chip_box,
                radius=4,
                fill=(69, 10, 10) if is_death else (52, 40, 8),
                outline=mcol,
                width=1,
            )
            draw_centered_text(draw, chip_box, f"#{idx}", f_mchip, TEXT_PRIMARY)
    else:
        draw_centered_text(
            draw,
            (chart_x0, chart_y0, chart_x1, chart_y1),
            "No net-worth timeline captured for this match",
            f_body,
            TEXT_MUTED,
        )

    # =========================================================================
    # RIGHT-BOTTOM PANEL: Forensic Summary Bars & Execution Scorecard
    # =========================================================================
    bx0, by0, bx1, by1 = rbot_box
    draw.text((bx0 + 18, by0 + 14), "FORENSIC SUMMARY & EXECUTION SCORECARD", font=f_sec, fill=TEXT_PRIMARY)

    inner_x0 = bx0 + 18
    inner_x1 = bx1 - 18
    inner_w = inner_x1 - inner_x0

    # --- Block 1: Damage Taken Mix Stacked Bar (y = by0 + 44 .. by0 + 108) ---
    w_dmg, sp_dmg, oth_dmg, crit_pct = _extract_damage_mix(report)
    tot_dmg = w_dmg + sp_dmg + oth_dmg

    dmg_y = by0 + 44
    draw.text((inner_x0, dmg_y), "DAMAGE TAKEN PROFILE (WEAPON / SPIRIT / OTHER)", font=load_font("bold", 11), fill=TEXT_SECONDARY)
    if crit_pct is not None:
        draw_pill(
            draw,
            inner_x1,
            dmg_y - 4,
            f"CRIT / HS {crit_pct:.0f}%",
            load_font("mono_bold", 11),
            bg=(36, 29, 14),
            fg=(253, 230, 138),
            border=COLOR_AMBER,
            height=20,
            pad_x=8,
            radius=5,
            right_aligned=True,
        )

    bar_y0 = dmg_y + 20
    bar_h = 20
    draw.rounded_rectangle((inner_x0, bar_y0, inner_x1, bar_y0 + bar_h), radius=5, fill=BG_CELL, outline=BORDER_SUBTLE, width=1)
    if tot_dmg > 0.0:
        w_w = int(round((inner_w - 2) * (w_dmg / tot_dmg)))
        sp_w = int(round((inner_w - 2) * (sp_dmg / tot_dmg)))
        oth_w = max(0, (inner_w - 2) - w_w - sp_w)
        cx_bar = inner_x0 + 1
        if w_w > 0:
            draw.rectangle((cx_bar, bar_y0 + 1, cx_bar + w_w, bar_y0 + bar_h - 1), fill=COLOR_AMBER)
            cx_bar += w_w
        if sp_w > 0:
            draw.rectangle((cx_bar, bar_y0 + 1, cx_bar + sp_w, bar_y0 + bar_h - 1), fill=COLOR_SPIRIT)
            cx_bar += sp_w
        if oth_w > 0:
            draw.rectangle((cx_bar, bar_y0 + 1, inner_x1 - 1, bar_y0 + bar_h - 1), fill=COLOR_OTHER)

        wp_p = 100.0 * w_dmg / tot_dmg
        sp_p = 100.0 * sp_dmg / tot_dmg
        ot_p = max(0.0, 100.0 - wp_p - sp_p)
        leg_parts = [
            (COLOR_AMBER, f"Weapon {wp_p:.0f}% ({format_souls(w_dmg)})"),
            (COLOR_SPIRIT, f"Spirit {sp_p:.0f}% ({format_souls(sp_dmg)})"),
            (COLOR_OTHER, f"Other {ot_p:.0f}% ({format_souls(oth_dmg)})"),
        ]
        lx = inner_x0
        ly = bar_y0 + bar_h + 6
        for col, txt in leg_parts:
            draw.rectangle((lx, ly + 3, lx + 9, ly + 12), fill=col)
            tw, _, _ = measure_text(draw, txt, f_small)
            draw.text((lx + 14, ly), txt, font=f_small, fill=TEXT_SECONDARY)
            lx += int(math.ceil(tw)) + 30
    else:
        draw_centered_text(draw, (inner_x0, bar_y0, inner_x1, bar_y0 + bar_h), "No damage split data", f_small, TEXT_MUTED)

    # --- Block 2: Mode-Aware Middle Chart (y = by0 + 114 .. by0 + 242) ---
    # Standard 6v6 -> Unspent Souls at ALL Deaths; Street Brawl 4v4 -> Brawl Rounds (Outcome & Target Deaths)
    souls_y0 = by0 + 114
    s_chart_y0 = souls_y0 + 18
    s_chart_y1 = by0 + 242

    is_brawl_overview = (
        report.game_mode == 4
        or (isinstance(report.game_mode_label, str) and "brawl" in report.game_mode_label.lower())
    )
    brawl_rounds = (
        list(report.meta.brawl_rounds)
        if (report.meta and isinstance(report.meta.brawl_rounds, list))
        else []
    )
    unspent_rows = (
        list(report.demo.unspent_souls_at_deaths)
        if (report.demo and isinstance(report.demo.unspent_souls_at_deaths, list))
        else []
    )
    show_brawl_rounds_chart = is_brawl_overview and (not unspent_rows or bool(brawl_rounds))

    if show_brawl_rounds_chart:
        draw.text(
            (inner_x0, souls_y0),
            "STREET BRAWL ROUNDS (OUTCOME & TARGET DEATHS)",
            font=load_font("bold", 11),
            fill=TEXT_SECONDARY,
        )
        if brawl_rounds:
            wins_n = sum(1 for r in brawl_rounds if isinstance(r, dict) and r.get("won_round"))
            losses_n = len(brawl_rounds) - wins_n
            draw_pill(
                draw,
                inner_x1,
                souls_y0 - 3,
                f"ROUNDS {wins_n}W - {losses_n}L",
                load_font("mono_bold", 10),
                bg=(5, 46, 22) if wins_n >= losses_n else (69, 10, 10),
                fg=(134, 239, 172) if wins_n >= losses_n else (254, 202, 202),
                border=COLOR_GREEN if wins_n >= losses_n else COLOR_RED,
                height=18,
                pad_x=7,
                radius=4,
                right_aligned=True,
            )

        draw.rounded_rectangle(
            (inner_x0, s_chart_y0, inner_x1, s_chart_y1),
            radius=6,
            fill=BG_CELL,
            outline=BORDER_SUBTLE,
            width=1,
        )

        if brawl_rounds:
            rounds_to_plot = [r for r in brawl_rounds if isinstance(r, dict)][:12]
            plot_top = s_chart_y0 + 22
            plot_bot = s_chart_y1 - 22
            plot_h = max(24, plot_bot - plot_top)
            max_dur = max((float(r.get("round_duration_s") or 60.0) for r in rounds_to_plot), default=120.0)
            max_dur = max(max_dur, 60.0)

            n_rounds = len(rounds_to_plot)
            usable_w = inner_w - 24
            slot_w = usable_w / float(n_rounds)
            bar_w = min(78, max(28, int(slot_w * 0.62)))
            f_rtop = load_font("mono_bold", 10 if n_rounds <= 6 else 9)
            f_rwl = load_font("bold", 12 if n_rounds <= 7 else 10)
            f_rlbl = load_font("mono", 10 if n_rounds <= 8 else 9)

            for i, rnd in enumerate(rounds_to_plot):
                r_idx = int(rnd.get("round_index") or (i + 1))
                won_r = bool(rnd.get("won_round"))
                dur_s = float(rnd.get("round_duration_s") or 0.0)
                deaths_r = int(rnd.get("target_deaths_count", len(rnd.get("target_deaths") or [])) or 0)

                cx_b = inner_x0 + 12 + (i + 0.5) * slot_w
                bh = max(22, int(round((max(dur_s, 15.0) / max_dur) * plot_h)))
                bx_a = int(round(cx_b - bar_w / 2.0))
                bx_b = bx_a + bar_w
                by_top = plot_bot - bh

                fill_col = (21, 128, 61) if won_r else (159, 18, 57)
                edge_col = COLOR_GREEN if won_r else COLOR_ENEMY
                draw.rounded_rectangle((bx_a, by_top, bx_b, plot_bot), radius=4, fill=fill_col, outline=edge_col, width=1)
                draw_centered_text(draw, (bx_a, by_top, bx_b, plot_bot), "W" if won_r else "L", f_rwl, TEXT_PRIMARY)

                top_txt = f"{deaths_r}D · {format_match_time(dur_s)}" if n_rounds <= 7 else f"{deaths_r}D/{int(round(dur_s))}s"
                top_col = (253, 230, 138) if deaths_r >= 2 else TEXT_PRIMARY
                draw_centered_text(draw, (bx_a - 14, by_top - 16, bx_b + 14, by_top - 2), top_txt, f_rtop, top_col)
                draw_centered_text(draw, (bx_a - 10, plot_bot + 3, bx_b + 10, s_chart_y1 - 3), f"R{r_idx}", f_rlbl, TEXT_SECONDARY)
        else:
            draw_centered_text(
                draw,
                (inner_x0, s_chart_y0, inner_x1, s_chart_y1),
                "No Street Brawl round summary available",
                f_body,
                TEXT_MUTED,
            )
    else:
        draw.text(
            (inner_x0, souls_y0),
            "UNSPENT SOULS AT DEATHS (1.6k SHOP THRESHOLD)",
            font=load_font("bold", 11),
            fill=TEXT_SECONDARY,
        )

        death_bars: list[tuple[str, int]] = []
        if unspent_rows:
            for idx, entry in enumerate(unspent_rows[:24], start=1):
                if isinstance(entry, dict):
                    val = int(entry.get("unspent_souls", entry.get("souls", entry.get("gold", 0))) or 0)
                    d_idx = entry.get("death_index")
                    lbl = str(entry.get("label") or (f"D{d_idx}" if d_idx is not None else f"D{idx}"))
                    death_bars.append((lbl, val))
        elif moments:
            for idx, m in enumerate(moments[:12], start=1):
                if "death" in (m.kind or "").lower() or m.unspent_souls > 0:
                    death_bars.append((f"#{idx}", int(m.unspent_souls or 0)))

        draw.rounded_rectangle(
            (inner_x0, s_chart_y0, inner_x1, s_chart_y1),
            radius=6,
            fill=BG_CELL,
            outline=BORDER_SUBTLE,
            width=1,
        )

        if death_bars:
            plot_top = s_chart_y0 + 22
            plot_bot = s_chart_y1 - 22
            plot_h = max(12, plot_bot - plot_top)
            max_s = max(max(v for _, v in death_bars), 2000)
            y_top_val = max(3200, int(math.ceil(max_s / 800.0) * 800))

            # 1,600 souls warning line
            thresh_y = plot_bot - int(round((1600.0 / y_top_val) * plot_h))
            _draw_dashed_line(draw, (inner_x0 + 8, thresh_y), (inner_x1 - 52, thresh_y), COLOR_AMBER, dash=5, gap=4, width=1)
            draw_centered_text(
                draw,
                (inner_x1 - 50, thresh_y - 7, inner_x1 - 4, thresh_y + 7),
                "1.6k",
                load_font("mono_bold", 10),
                COLOR_AMBER,
            )

            n_bars = len(death_bars)
            usable_w = inner_w - 64
            slot_w = usable_w / float(n_bars)
            bar_w = min(46, max(12, int(slot_w * 0.58)))

            if n_bars <= 10:
                f_val = load_font("mono_bold", 10)
                f_lbl = load_font("mono", 11)
            elif n_bars <= 15:
                f_val = load_font("mono_bold", 9)
                f_lbl = load_font("mono", 10)
            else:
                f_val = load_font("mono_bold", 8)
                f_lbl = load_font("mono", 9)

            for i, (lbl, val) in enumerate(death_bars):
                cx_b = inner_x0 + 10 + (i + 0.5) * slot_w
                bh = max(4, int(round((val / float(y_top_val)) * plot_h)))
                bx_a = int(round(cx_b - bar_w / 2.0))
                bx_b = bx_a + bar_w
                by_top = plot_bot - bh
                bcol = COLOR_RED if val >= 3200 else (COLOR_AMBER if val >= 1600 else (71, 85, 105))
                bar_r = min(3, (bh - 2) // 2, (bar_w - 2) // 2)
                if bar_r >= 1:
                    draw.rounded_rectangle((bx_a, by_top, bx_b, plot_bot), radius=bar_r, fill=bcol)
                else:
                    draw.rectangle((bx_a, by_top, bx_b, plot_bot), fill=bcol)

                # Compact value formatting when bars are dense so adjacent value labels never touch
                if n_bars >= 17 and val >= 10000:
                    val_txt = f"{int(round(val / 1000.0))}k"
                else:
                    val_txt = format_souls(val)
                vw, _, _ = measure_text(draw, val_txt, f_val)
                lbl_x0 = int(round(cx_b - vw / 2.0)) - 2
                lbl_x1 = int(round(cx_b + vw / 2.0)) + 2
                lbl_y0 = by_top - 15
                lbl_y1 = by_top - 2
                draw.rectangle((lbl_x0, lbl_y0, lbl_x1, lbl_y1), fill=BG_CELL)
                draw_centered_text(draw, (cx_b - slot_w / 2.0, lbl_y0, cx_b + slot_w / 2.0, lbl_y1), val_txt, f_val, TEXT_PRIMARY)
                draw_centered_text(draw, (cx_b - slot_w / 2.0, plot_bot + 3, cx_b + slot_w / 2.0, s_chart_y1 - 3), lbl, f_lbl, TEXT_SECONDARY)
        else:
            draw_centered_text(
                draw,
                (inner_x0, s_chart_y0, inner_x1, s_chart_y1),
                "No death unspent-souls records",
                f_body,
                TEXT_MUTED,
            )

    # --- Block 3: 3 Scorecard KPI Cards (y = by0 + 256 .. by1 - 14) ---
    kpi_y0 = by0 + 256
    kpi_y1 = by1 - 14
    kpi_gap = 12
    kpi_w = (inner_w - 2 * kpi_gap) // 3

    # Compute KPI 1: Unused Off-CD Actives & Hero Abilities
    unused_count = 0
    unused_act_count: int | None = None
    unused_abil_count: int | None = None
    top_unused_label = "All off-CD used"
    if report.demo and isinstance(report.demo.unused_actives_summary, dict) and report.demo.unused_actives_summary:
        uas = report.demo.unused_actives_summary
        unused_count = int(
            uas.get("total_unused_instances", uas.get("unused_count", uas.get("deaths_with_unused", 0))) or 0
        )
        if uas.get("total_unused_active_instances") is not None or uas.get("total_unused_ability_instances") is not None:
            unused_act_count = int(uas.get("total_unused_active_instances") or 0)
            unused_abil_count = int(uas.get("total_unused_ability_instances") or 0)
        top_items = uas.get("top_unused") or uas.get("items") or uas.get("by_item")
        top_name: str | None = None
        if isinstance(top_items, list) and top_items:
            first = top_items[0]
            top_name = str(first.get("name", first) if isinstance(first, dict) else first)
        elif isinstance(top_items, dict) and top_items:
            top_name = str(max(top_items.items(), key=lambda kv: kv[1])[0])
        if unused_act_count is not None and unused_abil_count is not None:
            top_unused_label = f"{unused_act_count} Act · {unused_abil_count} Abil"
        elif top_name:
            top_unused_label = f"Top: {top_name}"
    if unused_count == 0 and moments:
        act_list: list[str] = []
        abil_list: list[str] = []
        for m in moments:
            act_list.extend(m.unused_actives or [])
            abil_list.extend(m.unused_abilities or [])
        unused_count = len(act_list) + len(abil_list)
        if unused_count > 0:
            top_unused_label = f"{len(act_list)} Act · {len(abil_list)} Abil"
    kpi1_val = f"{unused_count} UNUSED" if unused_count > 0 else "0 UNUSED"
    kpi1_col = COLOR_ENEMY if unused_count > 0 else COLOR_GREEN

    # Compute KPI 2: Minimap Awareness
    warned = 0
    total_checked = 0
    avg_warn: float | None = None
    if report.demo and isinstance(report.demo.minimap_awareness_summary, dict) and report.demo.minimap_awareness_summary:
        mas = report.demo.minimap_awareness_summary
        warned = int(mas.get("warned_deaths", mas.get("deaths_with_warning", 0)) or 0)
        total_checked = int(mas.get("total_deaths", mas.get("deaths_analyzed", 0)) or 0)
        if mas.get("avg_warning_s") is not None:
            avg_warn = float(mas["avg_warning_s"])
    if total_checked == 0 and moments:
        death_ms = [m for m in moments if "death" in (m.kind or "").lower()]
        total_checked = len(death_ms)
        w_vals = [float(m.minimap_warning_s) for m in death_ms if m.minimap_warning_s is not None and float(m.minimap_warning_s) >= 4.0]
        warned = len(w_vals)
        if w_vals:
            avg_warn = sum(w_vals) / len(w_vals)
    if total_checked > 0:
        kpi2_val = f"{warned}/{total_checked} WARNED"
        kpi2_sub = f"Avg {avg_warn:.1f}s reveal" if avg_warn is not None else f"{total_checked - warned} blind flanks"
        kpi2_col = COLOR_AMBER if warned > 0 else COLOR_ALLY
    else:
        kpi2_val = "N/A"
        kpi2_sub = "No gank deaths"
        kpi2_col = TEXT_MUTED

    # Compute KPI 3: Melee / Parry & Pings
    parries = 0
    heavies = 0
    pings = 0
    if report.demo:
        mp = report.demo.melee_parry_summary if isinstance(report.demo.melee_parry_summary, dict) else {}
        ps = report.demo.ping_summary if isinstance(report.demo.ping_summary, dict) else {}
        parries = int(mp.get("parries", mp.get("parry_casts", mp.get("target_parries", 0))) or 0)
        heavies = int(mp.get("heavy_melees", mp.get("heavy_melee_casts", mp.get("target_heavy_melees", 0))) or 0)
        pings = int(ps.get("total_pings", ps.get("ally_pings", 0)) or 0)
        if pings == 0 and moments:
            pings = sum(int(m.ally_pings_pre_window or 0) for m in moments)
    if parries > 0 or heavies > 0:
        kpi3_val = f"{heavies}H / {parries}P"
        kpi3_sub = f"Melee/Parry · {pings} pings"
        kpi3_col = COLOR_ALLY
    elif pings > 0:
        kpi3_val = f"{pings} PINGS"
        kpi3_sub = "Pre-fight ally comms"
        kpi3_col = COLOR_ALLY
    else:
        kpi3_val = "0 TRADES"
        kpi3_sub = "Melee/Parry & Pings"
        kpi3_col = TEXT_MUTED

    kpis = [
        ("OFF-CD UNUSED", kpi1_val, top_unused_label, kpi1_col),
        ("MINIMAP AWARENESS", kpi2_val, kpi2_sub, kpi2_col),
        ("MELEE / PARRY", kpi3_val, kpi3_sub, kpi3_col),
    ]
    f_kpi_hdr = load_font("bold", 10)
    f_kpi_val = load_font("bold", 20)
    f_kpi_sub = load_font("regular", 11)

    for idx, (hdr, val_txt, sub_txt, accent) in enumerate(kpis):
        kx0 = inner_x0 + idx * (kpi_w + kpi_gap)
        kx1 = kx0 + kpi_w
        kbox = (kx0, kpi_y0, kx1, kpi_y1)
        draw.rounded_rectangle(kbox, radius=8, fill=BG_CARD, outline=BORDER_SUBTLE, width=1)
        # Top accent stripe
        draw.rectangle((kx0 + 10, kpi_y0 + 1, kx1 - 10, kpi_y0 + 3), fill=accent)
        draw_centered_text(draw, (kx0 + 8, kpi_y0 + 12, kx1 - 8, kpi_y0 + 28), hdr, f_kpi_hdr, TEXT_SECONDARY)
        val_fit = truncate_text(draw, val_txt, f_kpi_val, float(kpi_w - 16))
        draw_centered_text(draw, (kx0 + 8, kpi_y0 + 34, kx1 - 8, kpi_y0 + 68), val_fit, f_kpi_val, accent)
        sub_fit = truncate_text(draw, sub_txt, f_kpi_sub, float(kpi_w - 16))
        draw_centered_text(draw, (kx0 + 8, kpi_y0 + 74, kx1 - 8, kpi_y1 - 8), sub_fit, f_kpi_sub, TEXT_MUTED)

    img.save(out_path, format="PNG", optimize=True)
    return out_path
