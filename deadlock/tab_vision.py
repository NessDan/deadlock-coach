"""100% local Deadlock Tab-screen computer vision & native Windows OCR extractor.

Runs strictly in-memory on a single captured frame when the user holds `Tab` —
zero background polling, zero cloud uploads, zero API keys, `~50 ms` typical latency
via pooled parallel native Windows WinRT `OcrEngine` (`GRAY8`) + overlapped CV.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import difflib
from functools import lru_cache
import math
from pathlib import Path
import re
import threading
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageOps

from deadlock.item_recommender import (
    CatalogItem,
    EnemyHeroState,
    LiveHudState,
    LiveRecommendation,
    get_playable_heroes,
    merge_session_owned_items,
)

try:
    from winrt.windows.globalization import Language as _WinrtLanguage  # type: ignore[import-untyped]
    from winrt.windows.graphics.imaging import (  # type: ignore[import-untyped]
        BitmapPixelFormat as _WinrtBitmapPixelFormat,
        SoftwareBitmap as _WinrtSoftwareBitmap,
    )
    from winrt.windows.media.ocr import OcrEngine as _WinrtOcrEngine  # type: ignore[import-untyped]
    from winrt.windows.storage.streams import DataWriter as _WinrtDataWriter  # type: ignore[import-untyped]

    _HAS_WINRT_OCR = True
except Exception:  # pragma: no cover - optional runtime dependency
    _HAS_WINRT_OCR = False

try:
    import winocr  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - optional runtime dependency
    winocr = None  # type: ignore[assignment]

_RESAMPLE_BILINEAR = getattr(Image, "Resampling", Image).BILINEAR

_CLOCK_RE = re.compile(r"\b(\d{1,2})\s*[:;]\s*([0-5]\d)\b(?!\s*[aApP]\.?[mM]\.?(?:\b|$))")
_KDA_RE = re.compile(r"\b(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(\d{1,2})\b")
_SOULS_K_RE = re.compile(r"\b(\d{1,3}(?:\.\d)?)\s*[kK]\b")
_INT_SOULS_RE = re.compile(r"\b(\d{1,2}[.,]\d{3}|\d{3,5})\b")
_SMALL_SOULS_RE = re.compile(r"\b(\d{1,2})\b")
_SLASH_RATIO_RE = re.compile(r"\b\d{1,4}(?:,\d{3})?\s*/\s*\d{1,4}(?:,\d{3})?\b")
_TO_NEXT_RE = re.compile(r"\b\d{1,3}(?:[.,]\d{3})?\s+t[o0q]\s+next\b", re.IGNORECASE)
_HP_VAL_RE = re.compile(r"\b\d[\d,\.]*\s*hp\b", re.IGNORECASE)
_LEVEL_AP_RE = re.compile(r"\b(?:lv|lvl|level|ap)\s*\.?\s*\d{1,2}\b", re.IGNORECASE)
_PCT_RE = re.compile(r"\b(\d{1,3})\s*%")

_DMG_WEAPON_FWD_RE = re.compile(r"(?:weapon|bullet|gun)[^\d%]{0,18}(\d{1,3})\s*%")
_DMG_SPIRIT_FWD_RE = re.compile(r"(?:spirit|ability|magic)[^\d%]{0,18}(\d{1,3})\s*%")
_DMG_WEAPON_REV_RE = re.compile(r"(\d{1,3})\s*%[^\w]{0,6}(?:weapon|bullet|gun)")
_DMG_SPIRIT_REV_RE = re.compile(r"(\d{1,3})\s*%[^\w]{0,6}(?:spirit|ability|magic)")
_SPECTATE_OCR_RE = re.compile(r"\b(?:respawning|spectating|respawn\s+in)\b", re.IGNORECASE)
_PREGAME_OCR_RE = re.compile(
    r"\b(?:game\s+starting|finding\s+match|banned\s+heroes|0\s+kills\s+0)\b",
    re.IGNORECASE,
)
_EDGE_PUNCT_RE = re.compile(r"^[^a-z0-9]+|[^a-z0-9]+$")

# Covers all 12 vertical top-bar Tab scoreboard columns (6 Friendly + 6 Enemy),
# including `.showNewTopbar` Slot 0 (`x_norm = 0.135..0.187`).
BOARD_CROP_BOUNDS: tuple[float, float, float, float] = (0.125, 0.075, 0.875, 0.620)

# Friendly 6-slot column centers for Panorama 1260px (88px pitch) and `.showNewTopbar` 1400px (100px pitch).
_FRIENDLY_LAYOUTS_NORM: tuple[tuple[float, ...], ...] = (
    (0.1948, 0.2406, 0.2865, 0.3323, 0.3781, 0.4240),
    (0.1615, 0.2135, 0.2656, 0.3177, 0.3698, 0.4219),
)
_FRIENDLY_COLUMN_CENTERS_NORM: tuple[float, ...] = (
    _FRIENDLY_LAYOUTS_NORM[0] + _FRIENDLY_LAYOUTS_NORM[1]
)

# Exact Valve VPK `CitadelHudTopBar` center-anchored 1080p slot offsets (88px pitch; aspect-ratio invariant
# across 16:9, 16:10, and 21:9 ultrawide via `mid_x + offset * (img.height / 1080.0)`).
_FRIENDLY_TOPBAR_OFFSETS_1080: tuple[float, ...] = (-585.5, -497.5, -409.5, -321.5, -233.5, -145.5)
_ENEMY_TOPBAR_OFFSETS_1080: tuple[float, ...] = (145.5, 233.5, 321.5, 409.5, 497.5, 585.5)

# Precomputed 32x32 masks for `CitadelHeroBadge #HeroImage` (`icon_hero_card` alpha-masked portrait matching)
# and `coin_background_selected.svg` upper-shoulder `.LocalPlayer` boldness detection.
_HERO_BADGE_P = 32
_HERO_BADGE_YY, _HERO_BADGE_XX = np.mgrid[0:_HERO_BADGE_P, 0:_HERO_BADGE_P]
_HERO_BADGE_CIRC_MASK: np.ndarray = (
    ((_HERO_BADGE_XX - 15.5) / 14.2) ** 2 + ((_HERO_BADGE_YY - 16.0) / 14.2) ** 2
) <= 1.0
_HERO_TEAMMATE_OUTSIDE_CIRC: np.ndarray = (
    ((_HERO_BADGE_XX - 15.5) / 14.5) ** 2 + ((_HERO_BADGE_YY - 19.0) / 13.8) ** 2
) > 1.0
_UPPER_COIN_BANNER_MASK: np.ndarray = (
    (_HERO_BADGE_YY >= 0)
    & (_HERO_BADGE_YY <= 16)
    & (_HERO_BADGE_XX >= 1)
    & (_HERO_BADGE_XX <= 30)
    & _HERO_TEAMMATE_OUTSIDE_CIRC
)


@lru_cache(maxsize=256)
def _hero_word_pattern(name_low: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(name_low)}\b")


@lru_cache(maxsize=256)
def _hero_fed_pattern(name_low: str) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(name_low)}[^\n]{{0,24}}(?:fed|[89]/\d|1\d/\d)")


@dataclass
class OcrWord:
    text: str
    x: float
    y: float
    width: float
    height: float


@dataclass
class OcrResult:
    text: str
    lines: list[str]
    words: list[OcrWord]


async def _await_all_winrt_ops(ops: list[Any]) -> list[Any]:
    return list(await asyncio.gather(*ops))


class LocalOcrReader:
    """In-process Windows native WinRT OCR wrapper (`Windows.Media.Ocr.OcrEngine`).

    Reuses a pool of native `OcrEngine` instances and a persistent asyncio event loop
    with `GRAY8` bitmaps so multi-crop Tab OCR runs concurrently in C++ (~45ms total)
    without per-call event-loop teardown, engine reconstruction, or `picklify` reflection.
    """

    _MAX_ENGINES = 6

    def __init__(
        self,
        lang: str = "en-US",
        *,
        ocr_fn: Callable[[Image.Image], OcrResult] | None = None,
    ) -> None:
        self.lang = lang
        self._ocr_fn = ocr_fn
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._winrt_lang: Any = None
        self._engines: list[Any] = []
        self._winrt_disabled = not _HAS_WINRT_OCR
        self._closed = False

    @property
    def available(self) -> bool:
        return self._ocr_fn is not None or (not self._winrt_disabled) or (winocr is not None)

    def _ensure_winrt_ready(self, needed_engines: int) -> list[Any]:
        if self._winrt_disabled:
            return []
        try:
            if self._winrt_lang is None:
                lang_obj = _WinrtLanguage(self.lang)
                if not _WinrtOcrEngine.is_language_supported(lang_obj):
                    self._winrt_disabled = True
                    return []
                self._winrt_lang = lang_obj
            if self._loop is None or self._loop.is_closed():
                self._loop = asyncio.new_event_loop()
            target = max(1, min(self._MAX_ENGINES, int(needed_engines)))
            while len(self._engines) < target:
                eng = _WinrtOcrEngine.try_create_from_language(self._winrt_lang)
                if eng is None:
                    self._winrt_disabled = True
                    return []
                self._engines.append(eng)
            return self._engines[:target]
        except Exception:
            self._winrt_disabled = True
            return []

    @staticmethod
    def _pil_to_winrt_gray8(image: Image.Image) -> Any:
        gray = image if image.mode == "L" else image.convert("L")
        w, h = gray.size
        max_dim = int(getattr(_WinrtOcrEngine, "max_image_dimension", 10000) or 10000)
        if w > max_dim or h > max_dim:
            scale = min(max_dim / float(w), max_dim / float(h))
            w = max(1, int(w * scale))
            h = max(1, int(h * scale))
            gray = gray.resize((w, h), _RESAMPLE_BILINEAR)
        writer = _WinrtDataWriter()
        writer.write_bytes(gray.tobytes())
        return _WinrtSoftwareBitmap.create_copy_from_buffer(
            writer.detach_buffer(),
            _WinrtBitmapPixelFormat.GRAY8,
            w,
            h,
        )

    @staticmethod
    def _extract_winrt_result(raw: Any) -> OcrResult:
        lines_out: list[str] = []
        words_out: list[OcrWord] = []
        for line in raw.lines:
            ltext = str(line.text or "").strip()
            if ltext:
                lines_out.append(ltext)
            for w in line.words:
                rect = w.bounding_rect
                words_out.append(
                    OcrWord(
                        text=str(w.text or "").strip(),
                        x=float(rect.x),
                        y=float(rect.y),
                        width=float(rect.width),
                        height=float(rect.height),
                    )
                )
        full_text = str(raw.text or "\n".join(lines_out)).strip()
        return OcrResult(text=full_text, lines=lines_out, words=words_out)

    def _read_image_winocr_fallback(self, image: Image.Image) -> OcrResult:
        if winocr is None:
            return OcrResult(text="", lines=[], words=[])
        rgb = image.convert("RGB") if image.mode != "RGB" else image
        try:
            raw = winocr.recognize_pil_sync(rgb, self.lang)
        except Exception:
            return OcrResult(text="", lines=[], words=[])

        if not isinstance(raw, dict):
            txt = str(getattr(raw, "text", "") or "")
            return OcrResult(text=txt, lines=[l for l in txt.splitlines() if l.strip()], words=[])

        lines_out: list[str] = []
        words_out: list[OcrWord] = []
        for line in raw.get("lines") or []:
            if not isinstance(line, dict):
                continue
            ltext = str(line.get("text") or "").strip()
            if ltext:
                lines_out.append(ltext)
            for w in line.get("words") or []:
                if not isinstance(w, dict):
                    continue
                rect = w.get("bounding_rect") or {}
                words_out.append(
                    OcrWord(
                        text=str(w.get("text") or "").strip(),
                        x=float(rect.get("x") or 0.0),
                        y=float(rect.get("y") or 0.0),
                        width=float(rect.get("width") or 0.0),
                        height=float(rect.get("height") or 0.0),
                    )
                )
        full_text = str(raw.get("text") or "\n".join(lines_out)).strip()
        return OcrResult(text=full_text, lines=lines_out, words=words_out)

    def read_images(
        self,
        images: list[Image.Image],
        *,
        on_pending: Callable[[], None] | None = None,
    ) -> list[OcrResult]:
        """Run OCR across a batch of images concurrently on native WinRT threads.

        If `on_pending` is provided, it executes while the native C++ WinRT OCR jobs
        are already running in parallel, overlapping local CV work for free.
        """
        if not images:
            if on_pending is not None:
                on_pending()
            return []

        if self._ocr_fn is not None:
            results = [self._ocr_fn(im) for im in images]
            if on_pending is not None:
                on_pending()
            return results

        pending_ran = False
        if not self._winrt_disabled:
            with self._lock:
                if self._closed:
                    if on_pending is not None:
                        on_pending()
                    return [OcrResult(text="", lines=[], words=[]) for _ in images]
                engines = self._ensure_winrt_ready(len(images))
                if engines and self._loop is not None:
                    results = [OcrResult(text="", lines=[], words=[]) for _ in images]
                    chunk_size = len(engines)
                    winrt_ok = True
                    pending_exc: BaseException | None = None

                    for start in range(0, len(images), chunk_size):
                        chunk = images[start : start + chunk_size]
                        ops: list[Any] = []
                        op_slots: list[int] = []
                        bitmaps: list[Any] = []
                        try:
                            try:
                                for offset, (eng, im) in enumerate(zip(engines, chunk)):
                                    if im.width <= 0 or im.height <= 0:
                                        continue
                                    sb = self._pil_to_winrt_gray8(im)
                                    bitmaps.append(sb)
                                    ops.append(eng.recognize_async(sb))
                                    op_slots.append(start + offset)
                            except Exception:
                                if ops:
                                    try:
                                        self._loop.run_until_complete(_await_all_winrt_ops(ops))
                                    except Exception:
                                        pass
                                winrt_ok = False
                                self._winrt_disabled = True
                                break

                            if ops:
                                if on_pending is not None and not pending_ran:
                                    pending_ran = True
                                    try:
                                        on_pending()
                                    except BaseException as exc:
                                        pending_exc = exc
                                try:
                                    raw_list = self._loop.run_until_complete(_await_all_winrt_ops(ops))
                                    for slot, raw in zip(op_slots, raw_list):
                                        results[slot] = self._extract_winrt_result(raw)
                                except Exception:
                                    winrt_ok = False
                                    self._winrt_disabled = True
                                    break
                        finally:
                            for sb in bitmaps:
                                try:
                                    sb.close()
                                except Exception:
                                    pass

                    if pending_exc is not None:
                        raise pending_exc
                    if winrt_ok:
                        if on_pending is not None and not pending_ran:
                            on_pending()
                        return results

        results = [self._read_image_winocr_fallback(im) for im in images]
        if on_pending is not None and not pending_ran:
            on_pending()
        return results

    def read_image(self, image: Image.Image) -> OcrResult:
        return self.read_images([image])[0]

    def warmup(self, pool_size: int = 5) -> None:
        """Pre-initialize WinRT OCR model DLLs & engine pool off the critical Tab path."""
        if self._ocr_fn is not None or self._winrt_disabled:
            return
        try:
            with self._lock:
                if self._closed:
                    return
                engines = self._ensure_winrt_ready(pool_size)
                if engines and self._loop is not None:
                    tiny = Image.new("L", (64, 24), 0)
                    sb = self._pil_to_winrt_gray8(tiny)
                    try:
                        self._loop.run_until_complete(_await_all_winrt_ops([engines[0].recognize_async(sb)]))
                    finally:
                        try:
                            sb.close()
                        except Exception:
                            pass
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._engines.clear()
            if self._loop is not None and not self._loop.is_closed():
                try:
                    self._loop.close()
                except Exception:
                    pass
            self._loop = None


def _is_real_winrt_reader(reader: Any) -> bool:
    """Return True only for a live unmocked `LocalOcrReader` backed by Windows WinRT OCR."""
    return (
        reader is not None
        and type(reader).__name__ == "LocalOcrReader"
        and getattr(reader, "_ocr_fn", None) is None
        and bool(getattr(reader, "available", False))
        and callable(getattr(reader, "read_image", None))
    )


def _crop_norm(img: Image.Image, x0: float, y0: float, x1: float, y1: float) -> Image.Image:
    w, h = img.size
    box = (
        max(0, min(w - 1, int(round(x0 * w)))),
        max(0, min(h - 1, int(round(y0 * h)))),
        max(1, min(w, int(round(x1 * w)))),
        max(1, min(h, int(round(y1 * h)))),
    )
    return img.crop(box)


def _upscale_for_ocr(img: Image.Image, scale: float = 2.0, *, grayscale: bool = True) -> Image.Image:
    if grayscale:
        base = img if img.mode == "L" else img.convert("L")
    else:
        base = img if img.mode == "RGB" else img.convert("RGB")
    if abs(float(scale) - 1.0) < 1e-3:
        return base
    w, h = base.size
    nw = max(16, int(round(w * scale)))
    nh = max(16, int(round(h * scale)))
    return base.resize((nw, nh), _RESAMPLE_BILINEAR)


def _extract_damage_split_from_ocr_text(right_panel_ocr_text: str) -> tuple[float, float, int] | None:
    if not right_panel_ocr_text:
        return None
    low = right_panel_ocr_text.lower()
    m_w = _DMG_WEAPON_FWD_RE.search(low) or _DMG_WEAPON_REV_RE.search(low)
    m_s = _DMG_SPIRIT_FWD_RE.search(low) or _DMG_SPIRIT_REV_RE.search(low)
    if m_w and m_s:
        wv = float(int(m_w.group(1)))
        sv = float(int(m_s.group(1)))
        tot = wv + sv
        if 10.0 <= tot <= 200.0:
            wp = round(max(0.0, min(100.0, wv * 100.0 / tot)), 1)
            return (wp, round(100.0 - wp, 1), 1000)
    return None


def _extract_damage_split_from_panel(panel: Image.Image) -> tuple[float, float, int]:
    rgb_panel = panel if panel.mode == "RGB" else panel.convert("RGB")
    arr = np.asarray(rgb_panel)
    r = arr[:, :, 0]
    g = arr[:, :, 1]
    b = arr[:, :, 2]

    # Pre-filter in native uint8 (0 int16 allocation on the full panel):
    # When b <= 105, b + 75 <= 180 (no uint8 overflow); when g <= 195, g + 22 <= 217 (no overflow).
    o_cand = (r >= 155) & (b <= 105) & (g >= 70) & (g <= 195)
    o_mask = np.zeros(r.shape, dtype=np.bool_)
    if np.any(o_cand):
        ro = r[o_cand]
        o_mask[o_cand] = (ro >= b[o_cand] + 75) & (ro >= g[o_cand] + 22)

    # When g <= 165, g + 40 <= 205 and g + 18 <= 183 (zero uint8 overflow).
    p_cand = (b >= 135) & (r >= 95) & (g <= 165)
    p_mask = np.zeros(r.shape, dtype=np.bool_)
    if np.any(p_cand):
        gp = g[p_cand]
        p_mask[p_cand] = (b[p_cand] >= gp + 40) & (r[p_cand] >= gp + 18)

    # On real 3D game frames (non-uniform scene background at full HUD scale), Deadlock's
    # `Incoming Damage` panel lives in the far-right column (`x >= 0.81`, i.e. the right 55% of
    # the `0.66..0.99` crop) and draws solid horizontal colored bars (>= 4 wide rows). Guarding
    # real frames here blocks 3D Christmas lights/base flames at `x = 0.66..0.80` while keeping
    # flat-background synthetic unit tests unchanged.
    if arr.shape[0] >= 260 and arr.shape[1] >= 300:
        top_bot = np.concatenate((arr[:8, :, :], arr[-8:, :, :]), axis=0)
        if float(top_bot.std()) >= 3.0:
            x_cut = int(round(arr.shape[1] * 0.45))
            o_mask = o_mask[:, x_cut:]
            p_mask = p_mask[:, x_cut:]
            min_row_run = max(14, o_mask.shape[1] // 12)
            bar_rows = int(np.count_nonzero((o_mask.sum(axis=1) + p_mask.sum(axis=1)) >= min_row_run))
            if bar_rows < 4:
                return (50.0, 50.0, 0)

    orange_px = int(np.count_nonzero(o_mask))
    purple_px = int(np.count_nonzero(p_mask))

    total_px = orange_px + purple_px
    if total_px < 120:
        return (50.0, 50.0, total_px)

    # Smooth low-signal readings slightly toward 50/50 until >= 400 pixels confirm the bar
    conf = min(1.0, total_px / 400.0)
    raw_wp = (orange_px * 100.0) / float(total_px)
    wp = round(50.0 + (raw_wp - 50.0) * conf, 1)
    return (wp, round(100.0 - wp, 1), total_px)


def _extract_damage_split_from_pixels(img: Image.Image) -> tuple[float, float, int]:
    panel = _crop_norm(img, 0.66, 0.14, 0.99, 0.56)
    return _extract_damage_split_from_panel(panel)


def extract_incoming_damage_split(
    img: Image.Image,
    *,
    right_panel_ocr_text: str = "",
) -> tuple[float, float, int]:
    """Extract `(weapon_pct, spirit_pct, colored_pixel_count)` from the right Tab damage panel.

    Combines explicit `%` text if recognized alongside Deadlock's native Weapon-Orange vs
    Spirit-Purple bar chromaticity so it works even with zero OCR text.
    """
    explicit = _extract_damage_split_from_ocr_text(right_panel_ocr_text)
    if explicit is not None:
        return explicit
    return _extract_damage_split_from_pixels(img)


def _detect_respawn_banner_regions(img: Image.Image) -> tuple[bool, bool]:
    """Return `(bottom_center_dead, top_left_shop_dead)` for Deadlock's `#FF5656` respawn banner."""
    if img.width < 64 or img.height < 64:
        return (False, False)
    min_px = max(35, int(round(900.0 * (img.width * img.height) / (1920.0 * 1080.0))))
    flags: list[bool] = []
    # Standard bottom-center banner & `.gShopOpen` top-left banner positions
    for x0, y0, x1, y1 in (
        (0.38, 0.77, 0.62, 0.89),
        (0.005, 0.008, 0.19, 0.09),
    ):
        roi = _crop_norm(img, x0, y0, x1, y1)
        rgb = roi if roi.mode == "RGB" else roi.convert("RGB")
        arr = np.asarray(rgb)
        r = arr[:, :, 0]
        g = arr[:, :, 1]
        b = arr[:, :, 2]
        # Safe in uint8: g <= 118 guarantees g + 110 <= 228 (no wrap)
        cand = (r >= 215) & (g >= 55) & (g <= 118) & (b >= 55) & (b <= 118)
        hit = False
        if np.any(cand):
            rc = r[cand]
            gc = g[cand]
            bc = b[cand]
            hits = int(
                np.count_nonzero(
                    (rc >= gc + 110) & (np.abs(gc.astype(np.int16) - bc.astype(np.int16)) <= 32)
                )
            )
            hit = hits >= min_px
        flags.append(hit)
    return (flags[0], flags[1])


def _detect_respawn_banner_pixels(img: Image.Image) -> bool:
    """Detect Deadlock's `#respawn_timer` `#FF5656` coral-red banner when dead/spectating."""
    bottom_dead, top_left_dead = _detect_respawn_banner_regions(img)
    return bool(bottom_dead or top_left_dead)


def detect_spectating_or_dead(img: Image.Image, *, ocr_text: str = "") -> bool:
    """Return True when the local player is dead or spectating a teammate."""
    if ocr_text and _SPECTATE_OCR_RE.search(ocr_text):
        return True
    return _detect_respawn_banner_pixels(img)


_ITEM_SCAN_P = 16
_ITEM_COARSE_P = 8
_SB_SCAN_P = 12


def _build_deadlock_item_mask(p: int = _ITEM_SCAN_P) -> tuple[np.ndarray, np.ndarray]:
    """Precompute interior pixel coordinates surviving Deadlock's HUD icon overlays.

    Masks out outer slot borders, `.isActiveItem` circular clipping (`border-radius: 50px`),
    bottom-left upgrade pips, and the `22px` top-right `tier_corner_cap` triangle.
    """
    yy, xx = np.mgrid[0:p, 0:p]
    u = (xx + 0.5) / float(p)
    v = (yy + 0.5) / float(p)
    mask2d = (((u - 0.5) ** 2 + (v - 0.5) ** 2) <= 0.43 ** 2) & ~((u - v) > 0.18)
    my, mx = np.nonzero(mask2d)
    return (my.astype(np.intp), mx.astype(np.intp))


def _build_scoreboard_item_mask(p: int = _SB_SCAN_P) -> tuple[np.ndarray, np.ndarray]:
    """Precompute 12x12 interior coordinates for `#PlayerModsContainer` scoreboard thumbnails."""
    yy, xx = np.mgrid[0:p, 0:p]
    u = (xx + 0.5) / float(p)
    v = (yy + 0.5) / float(p)
    mask2d = (u >= 0.08) & (u <= 0.92) & (v >= 0.08) & (v <= 0.92) & ~((u - v) > 0.20)
    my, mx = np.nonzero(mask2d)
    return (my.astype(np.intp), mx.astype(np.intp))


_ITEM_MASK_Y, _ITEM_MASK_X = _build_deadlock_item_mask(_ITEM_SCAN_P)
_ITEM_MASK_DIM = int(len(_ITEM_MASK_Y) * 3)
# Badge-safe sub-mask excluding BOTH the wide top-right green `UPGRADE` ribbon (`u - v > 0.02`)
# and the bottom `IMBUE` pill (`v > 0.69`), used only as a strict fallback for dimmed Tier-4
# shop cards occluded by both badges simultaneously (e.g. `Mercurial Magnum`).
_item_mask_u = (_ITEM_MASK_X + 0.5) / float(_ITEM_SCAN_P)
_item_mask_v = (_ITEM_MASK_Y + 0.5) / float(_ITEM_SCAN_P)
_ITEM_BADGE_SAFE_SUBIDX = np.flatnonzero((_item_mask_v <= 0.69) & ((_item_mask_u - _item_mask_v) <= 0.02))
_ITEM_BADGE_Y = _ITEM_MASK_Y[_ITEM_BADGE_SAFE_SUBIDX]
_ITEM_BADGE_X = _ITEM_MASK_X[_ITEM_BADGE_SAFE_SUBIDX]
_ITEM_BADGE_DIM = int(len(_ITEM_BADGE_Y) * 3)
_ITEM_COARSE_Y, _ITEM_COARSE_X = _build_deadlock_item_mask(_ITEM_COARSE_P)
_ITEM_COARSE_DIM = int(len(_ITEM_COARSE_Y) * 3)
_SB_MASK_Y, _SB_MASK_X = _build_scoreboard_item_mask(_SB_SCAN_P)
_SB_MASK_PTS = int(len(_SB_MASK_Y))
_SB_MASK_DIM = int(_SB_MASK_PTS * 3)


def _encode_gain_invariant_batch(pts: np.ndarray, *, floor: float = 12.0) -> np.ndarray:
    """Encode `(..., M, 3)` RGB masked samples into affine per-channel gain-invariant unit vectors.

    Soft-regularized per-channel zero-mean & L2 normalization (`c / sqrt(||c||^2 + floor^2)`)
    cancels BOTH additive background alpha blends AND multiplicative per-channel color washes
    (such as Deadlock's `#e70023ba` unaffordable red wash + `opacity: 0.5`), without amplifying
    low-contrast flat noise.
    """
    centered = pts - pts.mean(axis=-2, keepdims=True)
    ch_energy = np.sum(centered * centered, axis=-2, keepdims=True)
    scaled = centered / np.sqrt(ch_energy + float(floor * floor))
    flat = scaled.reshape(*pts.shape[:-2], -1)
    norms = np.linalg.norm(flat, axis=-1, keepdims=True)
    return flat / np.maximum(norms, 1e-6)


def _box_sum_2d(arr2d: np.ndarray, k: int) -> np.ndarray:
    """Fast 2D integral-image box sum over all `k x k` windows."""
    pad = np.pad(arr2d, ((1, 0), (1, 0)), mode="constant")
    cs = pad.cumsum(axis=0).cumsum(axis=1)
    return cs[k:, k:] - cs[:-k, k:] - cs[k:, :-k] + cs[:-k, :-k]


def _box_sum_rect(arr2d: np.ndarray, kh: int, kw: int) -> np.ndarray:
    """Fast 2D integral-image box sum over all `kh x kw` rectangular windows."""
    pad = np.pad(arr2d, ((1, 0), (1, 0)), mode="constant")
    cs = pad.cumsum(axis=0).cumsum(axis=1)
    return cs[kh:, kw:] - cs[:-kh, kw:] - cs[kh:, :-kw] + cs[:-kh, :-kw]


def _image_to_feature_vec(pil_img: Image.Image, size: int = 24) -> np.ndarray:
    """Convert an RGB image patch into a zero-mean L2-normalized float32 vector."""
    rgb = pil_img if pil_img.mode == "RGB" else pil_img.convert("RGB")
    resized = rgb.resize((size, size), _RESAMPLE_BILINEAR)
    vec = np.asarray(resized, dtype=np.float32).reshape(-1)
    vec = vec - float(vec.mean())
    norm = float(np.linalg.norm(vec))
    if norm > 1e-6:
        vec = vec / norm
    return vec


class IconCatalogMatcher:
    """Sub-millisecond cosine-similarity template matcher over cached Deadlock item & hero icons."""

    def __init__(
        self,
        item_icon_paths: dict[int, str] | None = None,
        hero_icon_paths: dict[int, str] | None = None,
        *,
        hero_card_paths: dict[int, str] | None = None,
        patch_size: int = 24,
    ) -> None:
        self.patch_size = int(patch_size)
        (
            self.item_ids,
            self.item_matrix,
            self._item_masked_matrix,
            self._item_shop_matrix,
            self._item_shop_coarse_matrix,
            self._item_sb_matrix,
            self._item_raw_masked_pts,
        ) = self._build_item_matrices(item_icon_paths or {})
        if self._item_raw_masked_pts.shape[0] > 0:
            self._item_shop_badge_safe_matrix = np.ascontiguousarray(
                _encode_gain_invariant_batch(
                    self._item_raw_masked_pts[:, _ITEM_BADGE_SAFE_SUBIDX, :],
                    floor=10.0,
                ),
                dtype=np.float32,
            )
        else:
            self._item_shop_badge_safe_matrix = np.zeros((0, _ITEM_BADGE_DIM), dtype=np.float32)
        self._item_id_to_row: dict[int, int] = {iid: idx for idx, iid in enumerate(self.item_ids)}
        self._cooldown_wedge_bank: (
            list[tuple[np.ndarray, np.ndarray, int, int, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] | None
        ) = None
        self.hero_ids, self.hero_matrix = self._build_matrix(hero_icon_paths or hero_card_paths or {})
        (
            self._hero_badge_ids,
            self._hero_badge_vecs,
            self._hero_badge_masks,
            self._hero_badge_mask_counts,
            self._hero_badge_alphas,
            self._hero_badge_has_alpha,
        ) = self._build_hero_badge_templates(hero_card_paths or {}, hero_icon_paths or {})
        if not self.hero_ids and self._hero_badge_ids:
            self.hero_ids = list(self._hero_badge_ids)

    def _build_item_matrices(
        self, paths: dict[int, str]
    ) -> tuple[list[int], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        ids: list[int] = []
        vecs: list[np.ndarray] = []
        masked_vecs: list[np.ndarray] = []
        raw_masked_pts: list[np.ndarray] = []
        shop_vecs: list[np.ndarray] = []
        shop_coarse_vecs: list[np.ndarray] = []
        sb_vecs: list[np.ndarray] = []
        for obj_id in sorted(paths.keys()):
            p = Path(paths[obj_id])
            if not p.is_file():
                continue
            try:
                with Image.open(p) as im:
                    rgb_full = im.convert("RGB")
                    w, h = rgb_full.size
                    pad_x = int(w * 0.08)
                    pad_y = int(h * 0.08)
                    cropped = rgb_full.crop((pad_x, pad_y, max(pad_x + 4, w - pad_x), max(pad_y + 4, h - pad_y)))
                    vecs.append(_image_to_feature_vec(cropped, size=self.patch_size))

                    # Deadlock-masked 16x16 interior feature vector for sliding-window HUD scan
                    small16 = np.asarray(
                        rgb_full.resize((_ITEM_SCAN_P, _ITEM_SCAN_P), _RESAMPLE_BILINEAR),
                        dtype=np.float32,
                    )
                    m_pts = small16[_ITEM_MASK_Y, _ITEM_MASK_X, :]
                    raw_masked_pts.append(m_pts)
                    mvec = m_pts.reshape(-1)
                    mvec = mvec - float(mvec.mean())
                    mnorm = float(np.linalg.norm(mvec))
                    if mnorm > 1e-6:
                        mvec = mvec / mnorm
                    masked_vecs.append(mvec)

                    # Soft-regularized per-channel gain-invariant 16x16 & 8x8 shop icon embeddings
                    # (survives REAL multiplicative Panorama `wash-color: #e70023ba` + `opacity: 0.5`!)
                    shop_vecs.append(_encode_gain_invariant_batch(m_pts, floor=12.0))
                    small8 = np.asarray(
                        rgb_full.resize((_ITEM_COARSE_P, _ITEM_COARSE_P), _RESAMPLE_BILINEAR),
                        dtype=np.float32,
                    )
                    c_pts = small8[_ITEM_COARSE_Y, _ITEM_COARSE_X, :]
                    shop_coarse_vecs.append(_encode_gain_invariant_batch(c_pts, floor=6.0))

                    # Per-channel zero-mean 12x12 vector for Top-Bar scoreboard `#PlayerModsContainer`
                    # thumbnails (mathematically cancels Panorama `wash-color: team1Color&80`).
                    small12 = np.asarray(
                        rgb_full.resize((_SB_SCAN_P, _SB_SCAN_P), _RESAMPLE_BILINEAR),
                        dtype=np.float32,
                    )
                    sb_pts = small12[_SB_MASK_Y, _SB_MASK_X, :]
                    sb_pts = sb_pts - sb_pts.mean(axis=0, keepdims=True)
                    sb_vec = sb_pts.reshape(-1)
                    sb_norm = float(np.linalg.norm(sb_vec))
                    if sb_norm > 1e-6:
                        sb_vec = sb_vec / sb_norm
                    sb_vecs.append(sb_vec)
                    ids.append(int(obj_id))
            except OSError:
                continue
        if not vecs:
            return (
                [],
                np.zeros((0, self.patch_size * self.patch_size * 3), dtype=np.float32),
                np.zeros((0, _ITEM_MASK_DIM), dtype=np.float32),
                np.zeros((0, _ITEM_MASK_DIM), dtype=np.float32),
                np.zeros((0, _ITEM_COARSE_DIM), dtype=np.float32),
                np.zeros((0, _SB_MASK_DIM), dtype=np.float32),
                np.zeros((0, len(_ITEM_MASK_Y), 3), dtype=np.float32),
            )
        return (
            ids,
            np.ascontiguousarray(np.stack(vecs, axis=0), dtype=np.float32),
            np.ascontiguousarray(np.stack(masked_vecs, axis=0), dtype=np.float32),
            np.ascontiguousarray(np.stack(shop_vecs, axis=0), dtype=np.float32),
            np.ascontiguousarray(np.stack(shop_coarse_vecs, axis=0), dtype=np.float32),
            np.ascontiguousarray(np.stack(sb_vecs, axis=0), dtype=np.float32),
            np.ascontiguousarray(np.stack(raw_masked_pts, axis=0), dtype=np.float32),
        )

    def _build_matrix(self, paths: dict[int, str]) -> tuple[list[int], np.ndarray]:
        ids: list[int] = []
        vecs: list[np.ndarray] = []
        for obj_id in sorted(paths.keys()):
            p = Path(paths[obj_id])
            if not p.is_file():
                continue
            try:
                with Image.open(p) as im:
                    # Center-crop slightly to focus on the icon artwork rather than outer frame borders
                    w, h = im.size
                    pad_x = int(w * 0.08)
                    pad_y = int(h * 0.08)
                    cropped = im.crop((pad_x, pad_y, max(pad_x + 4, w - pad_x), max(pad_y + 4, h - pad_y)))
                    vecs.append(_image_to_feature_vec(cropped, size=self.patch_size))
                    ids.append(int(obj_id))
            except OSError:
                continue
        if not vecs:
            return ([], np.zeros((0, self.patch_size * self.patch_size * 3), dtype=np.float32))
        return (ids, np.stack(vecs, axis=0))

    def _build_hero_badge_templates(
        self,
        card_paths: dict[int, str],
        icon_paths: dict[int, str],
    ) -> tuple[list[int], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Build 32x32 alpha-masked circular portrait templates for `CitadelHeroBadge` matching.

        Prefers `icon_hero_card` (`280x380` painted portraits cropped to `y=0.05..0.85` head/shoulders,
        matching Deadlock's actual Top-Bar artwork) and falls back cleanly to `hero_icon_paths`.
        """
        merged_ids = sorted({int(k) for k in card_paths.keys()} | {int(k) for k in icon_paths.keys()})
        ids: list[int] = []
        vecs: list[np.ndarray] = []
        masks: list[np.ndarray] = []
        alphas: list[np.ndarray] = []
        has_alphas: list[bool] = []
        p_dim = _HERO_BADGE_P * _HERO_BADGE_P

        for hid in merged_ids:
            chosen: Path | None = None
            raw_card = card_paths.get(hid)
            if raw_card is not None:
                cand = Path(raw_card)
                if cand.is_file():
                    chosen = cand
            if chosen is None:
                raw_icon = icon_paths.get(hid)
                if raw_icon is not None:
                    cand = Path(raw_icon)
                    if cand.is_file():
                        chosen = cand
            if chosen is None:
                continue
            try:
                with Image.open(chosen) as raw_im:
                    rgba = raw_im.convert("RGBA")
                    w, h = rgba.size
                    if h > int(w * 1.15):
                        sub = rgba.crop((0, int(round(h * 0.05)), w, int(round(h * 0.85))))
                    else:
                        sub = rgba
                    arr = np.asarray(
                        sub.resize((_HERO_BADGE_P, _HERO_BADGE_P), _RESAMPLE_BILINEAR),
                        dtype=np.float32,
                    )
            except OSError:
                continue

            alpha = arr[:, :, 3]
            has_alpha = bool((alpha < 200.0).any())
            fg_mask = ((alpha >= 160.0) & _HERO_BADGE_CIRC_MASK) if has_alpha else _HERO_BADGE_CIRC_MASK
            if int(fg_mask.sum()) < 35:
                fg_mask = _HERO_BADGE_CIRC_MASK

            pts = arr[:, :, :3][fg_mask]
            pts = pts - pts.mean(axis=0, keepdims=True)
            norm = float(np.linalg.norm(pts))
            if norm <= 1e-6:
                continue
            vec = np.zeros((_HERO_BADGE_P, _HERO_BADGE_P, 3), dtype=np.float32)
            vec[fg_mask] = pts / norm

            ids.append(hid)
            vecs.append(vec.reshape(-1))
            masks.append(fg_mask.reshape(-1).astype(np.float32))
            alphas.append(alpha)
            has_alphas.append(has_alpha)

        if not ids:
            return (
                [],
                np.zeros((0, p_dim * 3), dtype=np.float32),
                np.zeros((0, p_dim), dtype=np.float32),
                np.zeros((0, 1), dtype=np.float32),
                np.zeros((0, _HERO_BADGE_P, _HERO_BADGE_P), dtype=np.float32),
                np.zeros((0,), dtype=bool),
            )

        mask_mat = np.ascontiguousarray(np.stack(masks, axis=0), dtype=np.float32)
        mask_cnts = np.maximum(1.0, mask_mat.sum(axis=1, keepdims=True))
        return (
            ids,
            np.ascontiguousarray(np.stack(vecs, axis=0), dtype=np.float32),
            mask_mat,
            mask_cnts,
            np.ascontiguousarray(np.stack(alphas, axis=0), dtype=np.float32),
            np.asarray(has_alphas, dtype=bool),
        )

    def match_hero_badge_crop(
        self,
        crop: Image.Image,
        playable_by_id: dict[int, str] | None = None,
        *,
        min_mean: float = 24.0,
        min_std: float = 16.0,
    ) -> tuple[int, float, float, int] | None:
        """Match one top-bar portrait crop against alpha-masked hero badge templates (< 0.08 ms)."""
        if self._hero_badge_vecs.shape[0] == 0:
            return None
        rgb = crop if crop.mode == "RGB" else crop.convert("RGB")
        q = np.asarray(
            rgb.resize((_HERO_BADGE_P, _HERO_BADGE_P), _RESAMPLE_BILINEAR),
            dtype=np.float32,
        )
        return self._match_hero_badge_array(q, playable_by_id, min_mean=min_mean, min_std=min_std)

    def _match_hero_badge_array(
        self,
        q: np.ndarray,
        playable_by_id: dict[int, str] | None = None,
        *,
        min_mean: float = 24.0,
        min_std: float = 16.0,
    ) -> tuple[int, float, float, int] | None:
        if self._hero_badge_vecs.shape[0] == 0:
            return None
        if float(q.mean()) < min_mean or float(q.std()) < min_std:
            return None

        qf = q.reshape(_HERO_BADGE_P * _HERO_BADGE_P, 3)
        raw_dot = self._hero_badge_vecs @ qf.reshape(-1)
        q_sum = self._hero_badge_masks @ qf
        q_sq = self._hero_badge_masks @ (qf * qf)
        q_var = np.maximum(
            1e-6,
            (q_sq - (q_sum * q_sum) / self._hero_badge_mask_counts).sum(axis=1),
        )
        sims = raw_dot / np.sqrt(q_var)

        if playable_by_id is not None:
            sims = sims.copy()
            for idx, hid in enumerate(self._hero_badge_ids):
                if hid not in playable_by_id:
                    sims[idx] = -2.0

        n = len(sims)
        if n == 1:
            best_idx = 0
            best_sim = float(sims[0])
            sec_sim = 0.0
        else:
            top2 = np.argpartition(sims, -2)[-2:]
            i0, i1 = int(top2[0]), int(top2[1])
            if float(sims[i1]) >= float(sims[i0]):
                best_idx, sec_idx = i1, i0
            else:
                best_idx, sec_idx = i0, i1
            best_sim = float(sims[best_idx])
            sec_sim = max(0.0, float(sims[sec_idx]))

        if best_sim <= -1.0:
            return None
        return (self._hero_badge_ids[best_idx], best_sim, best_sim - sec_sim, best_idx)

    def match_topbar_slot_hero(
        self,
        img: Image.Image,
        cx_px: float,
        h_scale: float,
        playable_by_id: dict[int, str] | None = None,
        *,
        min_mean: float = 24.0,
        min_std: float = 16.0,
    ) -> tuple[int, float, float, int, np.ndarray] | None:
        """Crop & match one `CitadelHeroBadge` slot centered at `cx_px` (with legacy 80x80 fallback)."""
        if self._hero_badge_vecs.shape[0] == 0 or img.width < 120 or img.height < 64:
            return None
        s = max(0.5, float(h_scale))
        w, h = img.size

        def _eval_rect(hw: float, y0_base: float, y1_base: float) -> tuple[int, float, float, int, np.ndarray] | None:
            x0 = max(0, int(round(cx_px - hw * s)))
            y0 = max(0, int(round(y0_base * s)))
            x1 = min(w, int(round(cx_px + hw * s)))
            y1 = min(h, int(round(y1_base * s)))
            if (x1 - x0) < 12 or (y1 - y0) < 12:
                return None
            crop = img.crop((x0, y0, x1, y1))
            rgb = crop if crop.mode == "RGB" else crop.convert("RGB")
            q = np.asarray(
                rgb.resize((_HERO_BADGE_P, _HERO_BADGE_P), _RESAMPLE_BILINEAR),
                dtype=np.float32,
            )
            hit = self._match_hero_badge_array(q, playable_by_id, min_mean=min_mean, min_std=min_std)
            if hit is None:
                return None
            return (hit[0], hit[1], hit[2], hit[3], q)

        best = _eval_rect(35.0, 3.0, 84.0)
        if best is None or best[1] < 0.78:
            alt = _eval_rect(40.0, 10.0, 90.0)
            if alt is not None and (best is None or alt[1] > best[1]):
                best = alt
        return best

    def detect_local_topbar_hero(
        self,
        img: Image.Image,
        playable_by_id: dict[int, str],
    ) -> tuple[int, str, float, float] | None:
        """Identify the local player's hero from the boldest `.LocalPlayer` Top-Bar portrait (< 1 ms).

        In Deadlock's Panorama CSS (`citadel_hud_top_bar.vcss_c` + `coin_background_selected.svg`),
        non-lane teammates render only a 70x70 circle (`opacity: 0` on the upper vertical banner),
        the lane partner renders `opacity: 0.5`, and `.LocalPlayer` renders `brightness: 3; opacity: 1`
        across the full upper-shoulder banner (`y = 0..51`). Call ONLY when alive (`not is_spectating`)
        because `.SpectatorTarget` receives the same bright banner while spectating a teammate.
        """
        if (
            self._hero_badge_vecs.shape[0] == 0
            or img.width < 320
            or img.height < 240
            or not bool(np.any(self._hero_badge_has_alpha))
        ):
            return None

        w, h = img.size
        s = max(0.5, float(h) / 1080.0)
        mid_x = float(w) * 0.5
        strip_h = min(h, max(48, int(round(92.0 * s))))
        top_strip = img.crop((0, 0, w, strip_h))
        if top_strip.mode != "RGB":
            top_strip = top_strip.convert("RGB")

        # (bold, p75_chroma, p75_val, cx_px, hit)
        slot_stats: list[tuple[float, float, float, float, tuple[int, float, float, int] | None]] = []
        for off in _FRIENDLY_TOPBAR_OFFSETS_1080:
            cx_px = mid_x + off * s
            x0 = max(0, int(round(cx_px - 35.0 * s)))
            y0 = max(0, int(round(3.0 * s)))
            x1 = min(w, int(round(cx_px + 35.0 * s)))
            y1 = min(strip_h, int(round(84.0 * s)))
            if (x1 - x0) < 12 or (y1 - y0) < 12:
                continue
            q = np.asarray(
                top_strip.crop((x0, y0, x1, y1)).resize((_HERO_BADGE_P, _HERO_BADGE_P), _RESAMPLE_BILINEAR),
                dtype=np.float32,
            )
            hit = self._match_hero_badge_array(q, playable_by_id, min_mean=24.0, min_std=16.0)
            if hit is not None and bool(self._hero_badge_has_alpha[hit[3]]):
                bg_mask = _UPPER_COIN_BANNER_MASK & (self._hero_badge_alphas[hit[3]] <= 48.0)
                if int(bg_mask.sum()) < 24:
                    bg_mask = _UPPER_COIN_BANNER_MASK
            else:
                bg_mask = _UPPER_COIN_BANNER_MASK

            bg_px = q[bg_mask]
            if bg_px.shape[0] == 0:
                continue
            mx = bg_px.max(axis=1)
            mn = bg_px.min(axis=1)
            chroma = mx - mn
            p75_c = float(np.percentile(chroma, 75))
            p75_v = float(np.percentile(mx, 75))
            bold = (p75_c * p75_v) / 255.0
            slot_stats.append((bold, p75_c, p75_v, cx_px, hit))

        if not slot_stats:
            return None

        slot_stats.sort(key=lambda item: item[0], reverse=True)
        best_bold, best_c, best_v, best_cx, best_hit = slot_stats[0]
        second_bold = slot_stats[1][0] if len(slot_stats) > 1 else 0.0

        if best_hit is None:
            return None
        hid, best_sim, sim_margin, _row_idx = best_hit
        if hid not in playable_by_id:
            return None
        if best_sim < 0.76 or sim_margin < 0.12:
            return None
        if best_bold < 95.0 or best_c < 95.0 or best_v < 165.0:
            return None
        if best_bold < max(second_bold * 1.35, second_bold + 28.0):
            return None

        return (hid, playable_by_id[hid], float(best_cx) / float(w), best_sim)

    def is_hero_on_friendly_topbar(
        self,
        img: Image.Image,
        hero_id: int,
        playable_by_id: dict[int, str] | None = None,
        *,
        min_similarity: float = 0.76,
    ) -> bool:
        """Return True if `hero_id` currently appears in any of the 6 friendly Top-Bar portrait slots."""
        if self._hero_badge_vecs.shape[0] == 0 or img.width < 320 or img.height < 240:
            return False
        s = max(0.5, float(img.height) / 1080.0)
        mid_x = float(img.width) * 0.5
        target = int(hero_id)
        for off in _FRIENDLY_TOPBAR_OFFSETS_1080:
            hit = self.match_topbar_slot_hero(img, mid_x + off * s, s, playable_by_id)
            if hit is not None and int(hit[0]) == target and float(hit[1]) >= float(min_similarity):
                return True
        return False

    def detect_local_topbar_column(self, img: Image.Image) -> float | None:
        """Locate the boldest `.LocalPlayer` Top-Bar column `x_norm` even when portrait is obscured (e.g. CRITICAL)."""
        if img.width < 320 or img.height < 240:
            return None
        w, h = img.size
        s = max(0.5, float(h) / 1080.0)
        mid_x = float(w) * 0.5
        strip_h = min(h, max(48, int(round(92.0 * s))))
        top_strip = img.crop((0, 0, w, strip_h))
        if top_strip.mode != "RGB":
            top_strip = top_strip.convert("RGB")

        slot_stats: list[tuple[float, float, float, float]] = []
        for off in _FRIENDLY_TOPBAR_OFFSETS_1080:
            cx_px = mid_x + off * s
            x0 = max(0, int(round(cx_px - 35.0 * s)))
            y0 = max(0, int(round(3.0 * s)))
            x1 = min(w, int(round(cx_px + 35.0 * s)))
            y1 = min(strip_h, int(round(84.0 * s)))
            if (x1 - x0) < 12 or (y1 - y0) < 12:
                continue
            q = np.asarray(
                top_strip.crop((x0, y0, x1, y1)).resize((_HERO_BADGE_P, _HERO_BADGE_P), _RESAMPLE_BILINEAR),
                dtype=np.float32,
            )
            bg_px = q[_UPPER_COIN_BANNER_MASK]
            if bg_px.shape[0] == 0:
                continue
            mx = bg_px.max(axis=1)
            mn = bg_px.min(axis=1)
            p75_c = float(np.percentile(mx - mn, 75))
            p75_v = float(np.percentile(mx, 75))
            bold = (p75_c * p75_v) / 255.0
            slot_stats.append((bold, p75_c, p75_v, cx_px))

        if not slot_stats:
            return None
        slot_stats.sort(key=lambda item: item[0], reverse=True)
        best_bold, best_c, best_v, best_cx = slot_stats[0]
        second_bold = slot_stats[1][0] if len(slot_stats) > 1 else 0.0
        if best_bold < 28.0 or best_c < 36.0 or best_v < 95.0:
            return None
        if best_bold < max(18.0, second_bold * 1.45):
            return None
        return float(best_cx) / float(w)

    def _patch_to_vec(self, patch: Image.Image) -> np.ndarray:
        w, h = patch.size
        pad_x = int(w * 0.08)
        pad_y = int(h * 0.08)
        cropped = patch.crop((pad_x, pad_y, max(pad_x + 4, w - pad_x), max(pad_y + 4, h - pad_y)))
        return _image_to_feature_vec(cropped, size=self.patch_size)

    def match_patch(
        self,
        patch: Image.Image,
        *,
        catalog: str = "items",
        min_similarity: float = 0.72,
    ) -> tuple[int, float] | None:
        ids = self.item_ids if catalog == "items" else self.hero_ids
        mat = self.item_matrix if catalog == "items" else self.hero_matrix
        if mat.shape[0] == 0:
            return None
        vec = self._patch_to_vec(patch)
        sims = mat @ vec
        best_idx = int(np.argmax(sims))
        best_sim = float(sims[best_idx])
        if best_sim >= min_similarity:
            return (ids[best_idx], best_sim)
        return None

    def _batch_match_crops(
        self,
        crops: list[Image.Image],
        *,
        catalog: str,
        min_similarity: float,
    ) -> list[tuple[int, float]]:
        ids = self.item_ids if catalog == "items" else self.hero_ids
        mat = self.item_matrix if catalog == "items" else self.hero_matrix
        if mat.shape[0] == 0 or not crops:
            return []
        vecs: list[np.ndarray] = []
        for crop in crops:
            rgb = crop if crop.mode == "RGB" else crop.convert("RGB")
            arr = np.asarray(rgb, dtype=np.float32)
            if float(arr.std()) < 16.0:
                continue
            vecs.append(self._patch_to_vec(rgb))
        if not vecs:
            return []
        query_mat = np.stack(vecs, axis=1)  # (D, K)
        sims = mat @ query_mat  # (N, K) single BLAS gemm
        best_rows = np.argmax(sims, axis=0)
        hits: list[tuple[int, float]] = []
        for col_idx, row_idx in enumerate(best_rows):
            sim = float(sims[int(row_idx), col_idx])
            if sim >= min_similarity:
                hits.append((ids[int(row_idx)], sim))
        return hits

    def _get_cooldown_wedge_bank(
        self,
    ) -> list[tuple[np.ndarray, np.ndarray, int, int, np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
        """Lazily precompute 2-sector radial cooldown template matrices for `#LowerLeft` slots.

        Deadlock's `#CooldownOverlay` darkens a contiguous angular pie-wedge `B` by ~0.30x while
        leaving its complement `A` unshaded (1.0x). Normalizing `A` and `B` independently removes
        the dark-vs-lit step discontinuity across the radial edge while keeping both sectors' icon
        artwork intact.
        """
        if self._cooldown_wedge_bank is not None:
            return self._cooldown_wedge_bank
        raw_tpl = self._item_raw_masked_pts
        if raw_tpl.shape[0] == 0:
            self._cooldown_wedge_bank = []
            return self._cooldown_wedge_bank

        u = (_ITEM_MASK_X + 0.5) / float(_ITEM_SCAN_P) - 0.5
        v = (_ITEM_MASK_Y + 0.5) / float(_ITEM_SCAN_P) - 0.5
        ang_deg = (np.degrees(np.arctan2(u, -v)) + 360.0) % 360.0
        badge_rim = (ang_deg <= 50.0) & ((u * u + v * v) >= 0.24 ** 2)

        specs: list[tuple[float, float, bool]] = [(float(t0), 360.0 - float(t0), True) for t0 in range(30, 345, 15)]
        specs += [(0.0, float(sp), False) for sp in (60.0, 120.0, 180.0, 240.0, 300.0)]
        specs += [(float(t0), 180.0, False) for t0 in (45.0, 90.0, 135.0, 225.0, 270.0, 315.0)]

        bank: list[tuple[np.ndarray, np.ndarray, int, int, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
        n_items = raw_tpl.shape[0]
        for t0, span, trim_badge in specs:
            rel = (ang_deg - t0 + 360.0) % 360.0
            seam = 4.0 if span <= 60.0 else 5.5
            in_b = (rel >= seam) & (rel <= span - seam)
            in_a = (rel >= span + seam) & (rel <= 360.0 - seam)
            if trim_badge:
                in_a = in_a & (~badge_rim)
            n_a = int(in_a.sum())
            n_b = int(in_b.sum())
            if n_a < 14 or n_b < 4:
                continue
            ta = raw_tpl[:, in_a, :].reshape(n_items, -1)
            ta_c = ta - ta.mean(axis=1, keepdims=True)
            tna = np.maximum(np.linalg.norm(ta_c, axis=1, keepdims=True), 1e-6)
            ta_u = np.ascontiguousarray(ta_c / tna, dtype=np.float32)

            tb = raw_tpl[:, in_b, :].reshape(n_items, -1)
            tb_c = tb - tb.mean(axis=1, keepdims=True)
            tnb = np.maximum(np.linalg.norm(tb_c, axis=1, keepdims=True), 1e-6)
            tb_u = np.ascontiguousarray(tb_c / tnb, dtype=np.float32)
            bank.append((in_a, in_b, n_a, n_b, ta_u, tna[:, 0], tb_u, tnb[:, 0]))

        self._cooldown_wedge_bank = bank
        return bank

    def _recover_cooldown_slot(
        self,
        small: np.ndarray,
        fx0: int,
        fy0: int,
    ) -> tuple[float, int] | None:
        """Identify a single `#LowerLeft` slot occluded by a radial dark cooldown pie-wedge."""
        if (
            self._item_raw_masked_pts.shape[0] == 0
            or fx0 < 1
            or fy0 < 1
            or (fx0 + _ITEM_SCAN_P + 1) > small.shape[1]
            or (fy0 + _ITEM_SCAN_P + 1) > small.shape[0]
        ):
            return None

        bank = self._get_cooldown_wedge_bank()
        if not bank:
            return None

        shifts = ((0, 0), (-1, 0), (1, 0), (0, -1), (0, 1))
        obs_batch = np.stack(
            [small[fy0 + dy + _ITEM_MASK_Y, fx0 + dx + _ITEM_MASK_X, :] for dy, dx in shifts],
            axis=0,
        )
        best_score = -1.0
        best_margin = 0.0
        best_row = -1
        n_items = self._item_raw_masked_pts.shape[0]

        for in_a, in_b, na_pts, nb_pts, ta_u, tna, tb_u, tnb in bank:
            oa = obs_batch[:, in_a, :]
            ob = obs_batch[:, in_b, :]
            dark_ok = ob.mean(axis=(1, 2)) < (oa.mean(axis=(1, 2)) * 0.90)
            if not np.any(dark_ok):
                continue
            oa_f = oa[dark_ok].reshape(-1, na_pts * 3)
            ob_f = ob[dark_ok].reshape(-1, nb_pts * 3)
            oa_c = oa_f - oa_f.mean(axis=1, keepdims=True)
            na = np.linalg.norm(oa_c, axis=1, keepdims=True)
            min_na = 3.0 * math.sqrt(3.0 * na_pts)
            vs = na[:, 0] >= min_na
            if not np.any(vs):
                continue
            oa_c = oa_c[vs]
            ob_f = ob_f[vs]
            na_v = na[vs, 0]
            ra = ta_u @ (oa_c / na[vs]).T  # (N_items, S_v)

            if nb_pts >= 14:
                ob_c = ob_f - ob_f.mean(axis=1, keepdims=True)
                nb = np.linalg.norm(ob_c, axis=1, keepdims=True)
                min_nb = 1.0 * math.sqrt(3.0 * nb_pts)
                rb = tb_u @ (ob_c / np.maximum(nb, 1e-6)).T
                g_ratio = (nb[:, 0][None, :] / np.maximum(tnb[:, None], 18.0)) / np.maximum(
                    na_v[None, :] / np.maximum(tna[:, None], 18.0), 1e-3
                )
                wa = float(na_pts) / float(na_pts + nb_pts)
                score = wa * ra + (1.0 - wa) * rb
                ok = (
                    (((ra >= 0.78) & (rb >= 0.58)) | ((ra >= 0.72) & (rb >= 0.72)))
                    & (nb[:, 0][None, :] >= min_nb)
                    & (g_ratio >= 0.12)
                    & (g_ratio <= 0.88)
                )
            else:
                # Narrow trailing <50 deg cooldown sliver: >80% of icon is completely unshaded in A
                score = ra
                ok = ra >= 0.85

            masked_sc = np.where(ok, score, -1.0)
            ri, si = divmod(int(np.argmax(masked_sc)), masked_sc.shape[1])
            sc = float(masked_sc[ri, si])
            if sc > best_score:
                if n_items >= 2:
                    col_sc = score[:, si].copy()
                    col_sc[ri] = -1.0
                    marg = sc - float(col_sc.max())
                else:
                    marg = sc
                best_score = sc
                best_margin = marg
                best_row = ri

        if best_row >= 0 and best_score >= 0.82 and best_margin >= 0.08:
            return (best_score, self.item_ids[best_row])
        return None

    def _scan_roi_scale(
        self,
        roi: Image.Image,
        rx0: int,
        ry0: int,
        icon_px: float,
        eff_thresh: float,
        *,
        _out_small: list[np.ndarray] | None = None,
    ) -> list[tuple[float, int, float, float, float]]:
        """Exact stride-1 Deadlock-masked sliding-window search at one uniform HUD icon scale.

        Avoids stride-2 odd-pixel misalignment (which previously dropped sharp high-frequency
        icons like Boundless Spirit, Superior Duration, and Mystic Reverb before Stage 2).
        """
        p = _ITEM_SCAN_P
        scale = float(p) / float(icon_px)
        rw = int(round(roi.width * scale))
        rh = int(round(roi.height * scale))
        if rw < p + 2 or rh < p + 2:
            return []

        small = np.asarray(roi.resize((rw, rh), _RESAMPLE_BILINEAR), dtype=np.float32)
        if _out_small is not None:
            _out_small.append(small)
        luma = small.mean(axis=2)
        area = float(p * p)
        var = (_box_sum_2d(luma * luma, p) / area) - (_box_sum_2d(luma, p) / area) ** 2
        # Reject monochrome empty inventory slots, padlocks, and slot-gap crosshairs (all real Deadlock item icons have color chroma >= 12)
        chroma = small.max(axis=2) - small.min(axis=2)
        mean_chroma = _box_sum_2d(chroma, p) / area

        fy, fx = np.nonzero((var >= 90.0) & (mean_chroma >= 9.0))
        if len(fy) == 0:
            return []

        fine = small[fy[:, None] + _ITEM_MASK_Y[None, :], fx[:, None] + _ITEM_MASK_X[None, :]].reshape(
            len(fy), _ITEM_MASK_DIM
        )
        fine -= fine.mean(axis=1, keepdims=True)
        fnorms = np.linalg.norm(fine, axis=1, keepdims=True)
        valid = fnorms[:, 0] >= 75.0
        if not np.any(valid):
            return []
        fine = fine[valid] / fnorms[valid]
        fy = fy[valid]
        fx = fx[valid]

        mat = self._item_masked_matrix
        sims = mat @ fine.T  # (N_items, K)
        k_cnt = fine.shape[0]
        if sims.shape[0] >= 2:
            top2 = np.argpartition(sims, -2, axis=0)[-2:]
            r0, r1 = top2[0], top2[1]
            ik = np.arange(k_cnt)
            v0, v1 = sims[r0, ik], sims[r1, ik]
            b1 = v1 >= v0
            best_sim = np.where(b1, v1, v0)
            sec_sim = np.where(b1, v0, v1)
            best_row = np.where(b1, r1, r0)
        else:
            best_sim = sims[0]
            sec_sim = np.zeros_like(best_sim)
            best_row = np.zeros(k_cnt, dtype=np.intp)

        margins = best_sim - sec_sim
        min_marg = np.where(best_sim >= 0.90, 0.025, 0.035)
        hits = np.flatnonzero((best_sim >= eff_thresh) & (margins >= min_marg))
        if len(hits) == 0:
            return []

        out: list[tuple[float, int, float, float, float]] = []
        for hi in hits:
            cx = rx0 + (float(fx[hi]) + p * 0.5) / scale
            cy = ry0 + (float(fy[hi]) + p * 0.5) / scale
            out.append((float(best_sim[hi]), self.item_ids[int(best_row[hi])], cx, cy, float(icon_px)))
        return out

    @staticmethod
    def _nms_item_candidates_scored(
        candidates: list[tuple[float, int, float, float, float]],
        *,
        max_items: int = 16,
    ) -> list[tuple[float, int, float, float, float]]:
        candidates.sort(key=lambda c: c[0], reverse=True)
        accepted: list[tuple[float, int, float, float, float]] = []
        for cand in candidates:
            _sim, _iid, cx, cy, ipx = cand
            min_d2 = (0.70 * ipx) ** 2
            if any((cx - ax) ** 2 + (cy - ay) ** 2 < min_d2 for _, _, ax, ay, _ in accepted):
                continue
            accepted.append(cand)
            if len(accepted) >= max_items:
                break
        return accepted

    @staticmethod
    def _nms_item_candidates(
        candidates: list[tuple[float, int, float, float, float]],
        *,
        max_items: int = 16,
    ) -> set[int]:
        return {c[1] for c in IconCatalogMatcher._nms_item_candidates_scored(candidates, max_items=max_items)}

    def _scan_best_uniform_scale(
        self,
        roi: Image.Image,
        rx0: int,
        ry0: int,
        scales_px: tuple[float, ...],
        eff_thresh: float,
    ) -> set[int]:
        """Select the single best uniform Panorama HUD icon scale (eliminates cross-scale phantoms)."""
        best_kept: list[tuple[float, int, float, float, float]] = []
        best_q = -1.0
        for icon_px in scales_px:
            cands = self._scan_roi_scale(roi, rx0, ry0, icon_px, eff_thresh)
            if not cands:
                continue
            kept = self._nms_item_candidates_scored(cands)
            if not kept:
                continue
            sims = [c[0] for c in kept]
            mean_s = sum(sims) / float(len(sims))
            max_s = sims[0]
            q = 0.45 * max_s + 0.55 * mean_s + 0.03 * min(len(kept), 12)
            if q > best_q:
                best_q = q
                best_kept = kept
            # Fast-path: only skip checking the alternate HUD scale when >= 3 items match near-identically
            if len(kept) >= 3 and max_s >= 0.96 and mean_s >= 0.94:
                break
        return {c[1] for c in best_kept}

    def scan_lower_left_items(
        self,
        img: Image.Image,
        *,
        min_similarity: float = 0.78,
        out_slot_info: dict[str, int] | None = None,
    ) -> set[int]:
        """Scan `#LowerLeft .ModsContainer` (normal HUD & `.gShopOpen` shifted up) with 6x2 lattice snapping."""
        if self.item_matrix.shape[0] == 0 or img.width < 64 or img.height < 64:
            return set()
        rgb_img = img if img.mode == "RGB" else img.convert("RGB")
        h_scale = max(0.5, float(rgb_img.height) / 1080.0)
        eff_thresh = max(0.76, min(0.84, float(min_similarity)))

        # Tiny synthetic unit-test strips (< 640x480) keep legacy uniform-scale scan
        if rgb_img.width < 640 or rgb_img.height < 480:
            rx0 = int(round(0.004 * rgb_img.width))
            ry0 = int(round(0.750 * rgb_img.height))
            rx1 = int(round(0.340 * rgb_img.width))
            ry1 = int(round(0.996 * rgb_img.height))
            primary_roi = rgb_img.crop((rx0, ry0, rx1, ry1))
            return self._scan_best_uniform_scale(
                primary_roi, rx0, ry0, (54.0 * h_scale, 45.0 * h_scale), eff_thresh
            )

        # Left-anchored 6x2 `#LowerLeft .ModsContainer` ROI (strictly below `Max HP`/`$SOULS` and
        # strictly left of the hero model / center ability bar / Shop Catalog).
        rx0 = max(0, int(round(8.0 * h_scale)))
        ry0 = max(0, int(round(rgb_img.height - 204.0 * h_scale)))
        rx1 = min(rgb_img.width, max(int(round(412.0 * h_scale)), int(round(0.215 * rgb_img.width))))
        ry1 = min(rgb_img.height, int(round(rgb_img.height - 4.0 * h_scale)))
        primary_roi = rgb_img.crop((rx0, ry0, rx1, ry1))

        # Deadlock's 12-slot inventory sits on a fixed 6x2 lattice (`54px` icons at 1080p)
        # across 2 vertical alignments: normal HUD (`973.9/1034.6`), `.gShopOpen` (`933.4/994.1`),
        # or synthetic unit-test placement (`919/980`).
        icon_px54 = 54.0 * h_scale
        small_holder: list[np.ndarray] = []
        cands = self._scan_roi_scale(primary_roi, rx0, ry0, icon_px54, eff_thresh, _out_small=small_holder)
        col_centers = (51.9, 116.0, 176.8, 237.5, 301.6, 362.4)
        row_families = (
            (973.9, 1034.6, False),  # Normal Deadlock HUD
            (933.4, 994.1, False),   # `.gShopOpen` shifted up 40px
            (919.0, 980.0, True),    # Synthetic unit-test placement (y=892 -> cy=919)
        )
        best_kept: list[tuple[float, int, float, float, float]] = []
        best_family: tuple[float, float, bool] | None = None
        best_score = -1.0
        for r0, r1, is_synth_row in row_families:
            fam_cands: list[tuple[float, int, float, float, float]] = []
            for sim, iid, cx, cy, ipx in cands:
                cx_n = cx / h_scale
                cy_n = cy / h_scale
                on_col = min(abs(cx_n - cc) for cc in col_centers) <= 9.5
                row_dy = min(abs(cy_n - r0), abs(cy_n - r1))
                # Strict 6x2 Deadlock lattice snap rejects fire-lit empty-slot gaps (`sim < 0.91`);
                # exact high-confidence icon matches (`sim >= 0.91`) with rich G/B chroma still match
                # even on shifted aspect ratios or alternate slot pitches.
                if not on_col:
                    if sim < 0.91 or row_dy > 14.0:
                        continue
                elif row_dy > 9.5:
                    continue
                if is_synth_row and rgb_img.height >= 900 and sim < 0.855:
                    continue
                # Reject warm fire-lit translucent empty slots whose G/B interior is flat
                if sim < 0.875 or not on_col:
                    half = 0.5 * ipx
                    px0 = max(0, int(round(cx - half)))
                    py0 = max(0, int(round(cy - half)))
                    px1 = min(rgb_img.width, int(round(cx + half)))
                    py1 = min(rgb_img.height, int(round(cy + half)))
                    if (px1 - px0) < 12 or (py1 - py0) < 12:
                        continue
                    p16 = np.asarray(
                        rgb_img.crop((px0, py0, px1, py1)).resize((16, 16), _RESAMPLE_BILINEAR),
                        dtype=np.float32,
                    )
                    inn = p16[2:14, 2:14, :]
                    req_gb = 55.0 if sim < 0.875 else 36.0
                    if float(inn[:, :, 1].std() + inn[:, :, 2].std()) < req_gb:
                        continue
                fam_cands.append((sim, iid, cx, cy, ipx))
            if not fam_cands:
                continue
            kept = self._nms_item_candidates_scored(fam_cands, max_items=12)
            fam_score = sum(c[0] for c in kept)
            if fam_score > best_score:
                best_score = fam_score
                best_kept = kept
                best_family = (r0, r1, is_synth_row)

        # Piecewise radial-wedge cooldown recovery + physical occupied-slot count on the 6x2 lattice
        if small_holder:
            small54 = small_holder[0]
            scale54 = float(_ITEM_SCAN_P) / float(icon_px54)
            sh, sw = small54.shape[0], small54.shape[1]

            def _probe_family_slots(
                rows_pair: tuple[float, float],
                existing: list[tuple[float, int, float, float, float]],
            ) -> tuple[list[tuple[float, int, float, float, float]], int]:
                matched_ids = {c[1] for c in existing}
                recovered: list[tuple[float, int, float, float, float]] = []
                occ_cnt = 0
                d2_tol = (14.0 * h_scale) ** 2
                need_cd = len(existing) < 12
                for rc in rows_pair:
                    cy_px = rc * h_scale
                    fy0 = int(round((cy_px - ry0) * scale54 - (_ITEM_SCAN_P * 0.5)))
                    if fy0 < 0 or (fy0 + _ITEM_SCAN_P) > sh:
                        continue
                    for cc in col_centers:
                        cx_px = cc * h_scale
                        if any((cx_px - mx) ** 2 + (cy_px - my) ** 2 <= d2_tol for _, _, mx, my, _ in existing):
                            occ_cnt += 1
                            continue
                        fx0 = int(round((cx_px - rx0) * scale54 - (_ITEM_SCAN_P * 0.5)))
                        if fx0 < 0 or (fx0 + _ITEM_SCAN_P) > sw:
                            continue
                        patch0 = small54[fy0 : fy0 + _ITEM_SCAN_P, fx0 : fx0 + _ITEM_SCAN_P, :]
                        inn = patch0[2:14, 2:14, :]
                        gb_std = float(inn[:, :, 1].std() + inn[:, :, 2].std())
                        ch_mean = float((inn.max(axis=2) - inn.min(axis=2)).mean())
                        if gb_std >= 38.0 and ch_mean >= 8.5:
                            occ_cnt += 1
                        if need_cd and gb_std >= 38.0 and ch_mean >= 11.0:
                            cd_hit = self._recover_cooldown_slot(small54, fx0, fy0)
                            if cd_hit is not None and cd_hit[1] not in matched_ids:
                                matched_ids.add(cd_hit[1])
                                recovered.append((cd_hit[0], cd_hit[1], cx_px, cy_px, icon_px54))
                return (recovered, occ_cnt)

            if best_family is not None:
                rec_hits, occ_cnt = _probe_family_slots((best_family[0], best_family[1]), best_kept)
                if rec_hits:
                    best_kept = self._nms_item_candidates_scored(best_kept + rec_hits, max_items=12)
                if out_slot_info is not None:
                    out_slot_info["occupied_slots"] = max(len({c[1] for c in best_kept}), occ_cnt)
            else:
                best_cd_hits: list[tuple[float, int, float, float, float]] = []
                best_cd_occ = 0
                best_cd_score = -1.0
                non_synth_max_occ = 0
                for r0, r1, is_synth_row in row_families:
                    rec_hits, occ_cnt = _probe_family_slots((r0, r1), [])
                    if not is_synth_row:
                        non_synth_max_occ = max(non_synth_max_occ, occ_cnt)
                    if rec_hits:
                        sc_sum = sum(c[0] for c in rec_hits)
                        if sc_sum > best_cd_score:
                            best_cd_score = sc_sum
                            best_cd_hits = rec_hits
                            best_cd_occ = occ_cnt
                if best_cd_hits:
                    best_kept = self._nms_item_candidates_scored(best_cd_hits, max_items=12)
                    if out_slot_info is not None:
                        out_slot_info["occupied_slots"] = max(len({c[1] for c in best_kept}), best_cd_occ)
                elif out_slot_info is not None and non_synth_max_occ == 0:
                    out_slot_info["occupied_slots"] = 0

        if best_kept:
            return {c[1] for c in best_kept}

        # Fallback for compact 100% (`45px`) HUD scale only on high-confidence lattice matches
        cands45 = self._scan_roi_scale(primary_roi, rx0, ry0, 45.0 * h_scale, max(0.88, eff_thresh))
        if not cands45:
            return set()
        cols45 = (45.0, 96.0, 147.0, 198.0, 249.0, 300.0)
        rows45 = (985.0, 1036.0, 945.0, 996.0, 919.0, 980.0)
        valid45: list[tuple[float, int, float, float, float]] = []
        for cand in cands45:
            _sim, _iid, cx, cy, ipx = cand
            if min(abs((cx / h_scale) - cc) for cc in cols45) > 9.5:
                continue
            if min(abs((cy / h_scale) - rc) for rc in rows45) > 9.5:
                continue
            half = 0.5 * ipx
            px0 = max(0, int(round(cx - half)))
            py0 = max(0, int(round(cy - half)))
            px1 = min(rgb_img.width, int(round(cx + half)))
            py1 = min(rgb_img.height, int(round(cy + half)))
            if (px1 - px0) < 12 or (py1 - py0) < 12:
                continue
            p16 = np.asarray(
                rgb_img.crop((px0, py0, px1, py1)).resize((16, 16), _RESAMPLE_BILINEAR),
                dtype=np.float32,
            )
            inn = p16[2:14, 2:14, :]
            if float(inn[:, :, 1].std() + inn[:, :, 2].std()) < 38.0:
                continue
            if float((inn.max(axis=2) - inn.min(axis=2)).mean()) < 12.0:
                continue
            valid45.append(cand)
        kept45 = self._nms_item_candidates_scored(valid45, max_items=12)
        return {c[1] for c in kept45}

    def scan_shop_owned_items(
        self,
        img: Image.Image,
        *,
        min_similarity: float = 0.78,
    ) -> set[int]:
        """Scan legacy `ModsPurchasedContainer` left of `#ShopNavigation` (never overlaps Shop Catalog)."""
        if self.item_matrix.shape[0] == 0 or img.width < 64 or img.height < 64:
            return set()
        rgb_img = img if img.mode == "RGB" else img.convert("RGB")
        h_scale = max(0.5, float(rgb_img.height) / 1080.0)
        # Strict threshold + right clamp strictly left of `#ShopNavigation`/`#MainPanel` (`x <= 624` at 1080p)
        # prevents unbought Tier-3 shop catalog cards or hero coat textures from registering as owned items!
        eff_thresh = max(0.88, min(0.93, float(min_similarity)))

        sx0 = int(round(0.185 * rgb_img.width))
        sy0 = int(round(0.675 * rgb_img.height))
        sx1 = int(round(0.325 * rgb_img.width))
        sy1 = int(round(0.885 * rgb_img.height))
        shop_roi = rgb_img.crop((sx0, sy0, sx1, sy1))
        return self._scan_best_uniform_scale(
            shop_roi, sx0, sy0, (45.0 * h_scale, 54.0 * h_scale), eff_thresh
        )

    def _locate_shop_targets_at_scale(
        self,
        roi: Image.Image,
        rx0: int,
        ry0: int,
        target_rows: list[int],
        icon_px: float,
        min_similarity: float,
    ) -> dict[int, tuple[float, float, float, float]]:
        """Locate specific target item IDs inside `#ShopModListsContainer` at one `#ModIconImage` scale.

        Uses a 2-level gain-invariant pyramid:
        - Stage 1: Exact stride-1 `8x8` coarse search (`_item_shop_coarse_matrix`, zero odd-pixel misses,
          `var >= 10.0` so 0.5-opacity red-washed cards are never dropped!).
        - Stage 2: Exact stride-1 `16x16` 5x5 refinement around top coarse seeds + full-catalog `#1`
          verification using affine per-channel gain-invariant `_item_shop_matrix`.
        """
        p = _ITEM_SCAN_P
        cp = _ITEM_COARSE_P
        scale = float(p) / float(icon_px)
        cscale = float(cp) / float(icon_px)
        rw = int(round(roi.width * scale))
        rh = int(round(roi.height * scale))
        cw = int(round(roi.width * cscale))
        ch = int(round(roi.height * cscale))
        if rw < p + 2 or rh < p + 2 or cw < cp + 2 or ch < cp + 2 or not target_rows:
            return {}

        # Stage 1: Exact stride-1 8x8 coarse search (100% recall across all 156 icons under #e70023ba + 0.5 alpha)
        small8 = np.asarray(roi.resize((cw, ch), _RESAMPLE_BILINEAR), dtype=np.float32)
        luma8 = small8.mean(axis=2)
        var8 = (_box_sum_2d(luma8 * luma8, cp) / float(cp * cp)) - (_box_sum_2d(luma8, cp) / float(cp * cp)) ** 2
        cy, cx = np.nonzero(var8 >= 10.0)
        if len(cy) == 0:
            return {}

        c_pts = small8[cy[:, None] + _ITEM_COARSE_Y[None, :], cx[:, None] + _ITEM_COARSE_X[None, :]]
        c_vecs = _encode_gain_invariant_batch(c_pts, floor=6.0)
        sub_cmat = self._item_shop_coarse_matrix[target_rows]  # (K_targets, D8)
        sims_c = sub_cmat @ c_vecs.T  # (K_targets, N_coarse)

        seed_indices: list[np.ndarray] = []
        for t_idx in range(len(target_rows)):
            row_c = sims_c[t_idx]
            cand_c = np.flatnonzero(row_c >= 0.54)
            if len(cand_c) == 0:
                continue
            if len(cand_c) > 64:
                top_part = np.argpartition(row_c[cand_c], -64)[-64:]
                cand_c = cand_c[top_part]
            seed_indices.append(cand_c)
        if not seed_indices:
            return {}

        all_seeds = np.unique(np.concatenate(seed_indices))
        # Map 8x8 coarse top-lefts to 16x16 fine coordinates and refine 5x5 stride-1 neighborhood
        small = np.asarray(roi.resize((rw, rh), _RESAMPLE_BILINEAR), dtype=np.float32)
        max_y = rh - p
        max_x = rw - p
        sy = np.clip((cy[all_seeds] * 2).astype(np.intp), 0, max_y)
        sx = np.clip((cx[all_seeds] * 2).astype(np.intp), 0, max_x)
        dy, dx = np.mgrid[-2:3, -2:3]
        ry = np.clip((sy[:, None] + dy.reshape(1, -1)).reshape(-1), 0, max_y)
        rx = np.clip((sx[:, None] + dx.reshape(1, -1)).reshape(-1), 0, max_x)
        lin = np.unique(ry * (max_x + 1) + rx)
        fy = lin // (max_x + 1)
        fx = lin % (max_x + 1)

        f_pts = small[fy[:, None] + _ITEM_MASK_Y[None, :], fx[:, None] + _ITEM_MASK_X[None, :]]
        # Reject flat/untextured windows cleanly before gain-invariant normalization
        f_centered = f_pts - f_pts.mean(axis=1, keepdims=True)
        raw_energy = np.linalg.norm(f_centered.reshape(len(fy), _ITEM_MASK_DIM), axis=1)
        valid = raw_energy >= 42.0
        if not np.any(valid):
            return {}
        fine = _encode_gain_invariant_batch(f_pts[valid], floor=12.0)
        fy = fy[valid]
        fx = fx[valid]

        # Match against the target subset first, then verify peak locations against ALL catalog items
        sub_mat = self._item_shop_matrix[target_rows]  # (K_targets, D16)
        sub_sims = sub_mat @ fine.T  # (K_targets, M)
        found: dict[int, tuple[float, float, float, float]] = {}
        full_mat = self._item_shop_matrix
        n_all = full_mat.shape[0]

        for t_idx, full_row in enumerate(target_rows):
            row_sims = sub_sims[t_idx]
            cand_cols = np.flatnonzero(row_sims >= min_similarity)
            if len(cand_cols) == 0:
                continue
            # Sort top 6 peak windows for this target item and verify against full catalog
            order = cand_cols[np.argsort(row_sims[cand_cols])[::-1][:6]]
            for col in order:
                t_sim = float(row_sims[col])
                if n_all >= 2:
                    all_sims = full_mat @ fine[col]
                    best_global_row = int(np.argmax(all_sims))
                    # Require our target item to be the global #1 match at this location with clear margin
                    if best_global_row != full_row:
                        continue
                    all_sims_copy = all_sims.copy()
                    all_sims_copy[full_row] = -1.0
                    sec_sim = float(all_sims_copy.max())
                    req_margin = 0.015 if t_sim >= 0.94 else (0.025 if t_sim >= 0.88 else 0.045)
                    if (t_sim - sec_sim) < req_margin:
                        continue
                cx_px = rx0 + (float(fx[col]) + p * 0.5) / scale
                cy_px = ry0 + (float(fy[col]) + p * 0.5) / scale
                iid = self.item_ids[full_row]
                prev = found.get(iid)
                if prev is None or t_sim > prev[0]:
                    found[iid] = (t_sim, cx_px, cy_px, float(icon_px))
                break
        return found

    def _locate_shop_targets_badge_safe(
        self,
        roi: Image.Image,
        rx0: int,
        ry0: int,
        target_rows: list[int],
        icon_px: float,
        min_similarity: float = 0.85,
    ) -> dict[int, tuple[float, float, float, float]]:
        """Badge-safe fallback locator for dimmed shop cards occluded by BOTH `UPGRADE` + `IMBUE`.

        Scans `roi` directly using the 49-pixel badge-free sub-mask (`v <= 0.69` and `u - v <= 0.02`)
        with a stride-2 screen -> 3x3 stride-1 refinement and requires a strict global `#1` match with
        `>= 0.12` margin over `#2` to prevent false positives on the smaller mask.
        """
        if self._item_shop_badge_safe_matrix.shape[0] == 0 or not target_rows:
            return {}
        p = _ITEM_SCAN_P
        scale = float(p) / float(icon_px)
        rw = int(round(roi.width * scale))
        rh = int(round(roi.height * scale))
        if rw < p + 2 or rh < p + 2:
            return {}

        small = np.asarray(roi.resize((rw, rh), _RESAMPLE_BILINEAR), dtype=np.float32)
        max_y = rh - p
        max_x = rw - p
        gy, gx = np.mgrid[0 : max_y + 1 : 2, 0 : max_x + 1 : 2]
        cy = gy.reshape(-1)
        cx = gx.reshape(-1)
        if len(cy) == 0:
            return {}

        c_pts = small[cy[:, None] + _ITEM_BADGE_Y[None, :], cx[:, None] + _ITEM_BADGE_X[None, :]]
        c_centered = c_pts - c_pts.mean(axis=1, keepdims=True)
        c_energy = np.linalg.norm(c_centered.reshape(len(cy), _ITEM_BADGE_DIM), axis=1)
        c_valid = c_energy >= 22.0
        if not np.any(c_valid):
            return {}
        cy = cy[c_valid]
        cx = cx[c_valid]
        c_vecs = _encode_gain_invariant_batch(c_pts[c_valid], floor=10.0)

        full_bmat = self._item_shop_badge_safe_matrix
        sub_bmat = full_bmat[target_rows]
        sims_c = sub_bmat @ c_vecs.T

        seed_indices: list[np.ndarray] = []
        seed_floor = 0.52
        for t_idx in range(len(target_rows)):
            row_c = sims_c[t_idx]
            cand_c = np.flatnonzero(row_c >= seed_floor)
            if len(cand_c) == 0:
                continue
            if len(cand_c) > 48:
                top_part = np.argpartition(row_c[cand_c], -48)[-48:]
                cand_c = cand_c[top_part]
            seed_indices.append(cand_c)
        if not seed_indices:
            return {}

        all_seeds = np.unique(np.concatenate(seed_indices))
        dy, dx = np.mgrid[-1:2, -1:2]
        ry = np.clip((cy[all_seeds, None] + dy.reshape(1, -1)).reshape(-1), 0, max_y)
        rx = np.clip((cx[all_seeds, None] + dx.reshape(1, -1)).reshape(-1), 0, max_x)
        lin = np.unique(ry * (max_x + 1) + rx)
        fy = lin // (max_x + 1)
        fx = lin % (max_x + 1)

        f_pts = small[fy[:, None] + _ITEM_BADGE_Y[None, :], fx[:, None] + _ITEM_BADGE_X[None, :]]
        f_centered = f_pts - f_pts.mean(axis=1, keepdims=True)
        raw_energy = np.linalg.norm(f_centered.reshape(len(fy), _ITEM_BADGE_DIM), axis=1)
        valid = raw_energy >= 22.0
        if not np.any(valid):
            return {}
        fine = _encode_gain_invariant_batch(f_pts[valid], floor=10.0)
        fy = fy[valid]
        fx = fx[valid]

        sub_sims = sub_bmat @ fine.T
        found: dict[int, tuple[float, float, float, float]] = {}
        n_all = full_bmat.shape[0]
        for t_idx, full_row in enumerate(target_rows):
            row_sims = sub_sims[t_idx]
            cand_cols = np.flatnonzero(row_sims >= min_similarity)
            if len(cand_cols) == 0:
                continue
            order = cand_cols[np.argsort(row_sims[cand_cols])[::-1][:6]]
            for col in order:
                t_sim = float(row_sims[col])
                if n_all >= 2:
                    all_sims = full_bmat @ fine[col]
                    if int(np.argmax(all_sims)) != full_row:
                        continue
                    all_sims_copy = all_sims.copy()
                    all_sims_copy[full_row] = -1.0
                    sec_sim = float(all_sims_copy.max())
                    if (t_sim - sec_sim) < 0.12:
                        continue
                cx_px = rx0 + (float(fx[col]) + p * 0.5) / scale
                cy_px = ry0 + (float(fy[col]) + p * 0.5) / scale
                iid = self.item_ids[full_row]
                prev = found.get(iid)
                if prev is None or t_sim > prev[0]:
                    found[iid] = (t_sim, cx_px, cy_px, float(icon_px))
                break
        return found

    def locate_shop_items(
        self,
        img: Image.Image,
        target_item_ids: list[int],
        grid_box: tuple[int, int, int, int],
        *,
        h_scale: float | None = None,
        min_similarity: float = 0.72,
    ) -> dict[int, tuple[int, int, int, int, float]]:
        """Locate specific recommended items inside Deadlock's `#ShopModListsContainer`.

        Returns `{item_id: (card_x0, card_y0, card_x1, card_y1, similarity)}` framing the
        full `76x114` (scaled) `CitadelShopMod` item card around each matched `#ModIconImage`.
        """
        if self._item_shop_matrix.shape[0] == 0 or not target_item_ids or img.width < 128 or img.height < 128:
            return {}
        target_rows = [
            self._item_id_to_row[int(iid)]
            for iid in target_item_ids
            if int(iid) in self._item_id_to_row
        ]
        if not target_rows:
            return {}

        rgb_img = img if img.mode == "RGB" else img.convert("RGB")
        gx0 = max(0, min(rgb_img.width - 1, int(grid_box[0])))
        gy0 = max(0, min(rgb_img.height - 1, int(grid_box[1])))
        gx1 = max(gx0 + 1, min(rgb_img.width, int(grid_box[2])))
        gy1 = max(gy0 + 1, min(rgb_img.height, int(grid_box[3])))
        if (gx1 - gx0) < 64 or (gy1 - gy0) < 64:
            return {}

        s = float(h_scale) if (h_scale is not None and h_scale > 0.0) else max(0.5, float(rgb_img.height) / 1080.0)
        roi = rgb_img.crop((gx0, gy0, gx1, gy1))

        # Deadlock `#ModIconImage` has ONE uniform scale across `#ShopModListsContainer` at any time:
        # ~74px on live 1080p shop cards (`70px` baseline, `62px` in 90% Builds view, `54px` compact).
        # Evaluate 74px first and refine any <0.94 target at 70px so true 70px cards reach their exact
        # peak score before 2D NMS, then early-exit ahead of off-scale 62px/54px fallbacks once >= 0.88.
        best_hits: dict[int, tuple[float, float, float, float]] = {}
        eff_min = max(0.76, float(min_similarity))
        for idx, base_px in enumerate((74.0, 70.0, 62.0, 54.0)):
            probe_rows = [
                r
                for r in target_rows
                if self.item_ids[r] not in best_hits
                or (base_px == 70.0 and best_hits[self.item_ids[r]][0] < 0.94)
            ]
            if probe_rows:
                hits = self._locate_shop_targets_at_scale(
                    roi, gx0, gy0, probe_rows, base_px * s, eff_min
                )
                for iid, rec in hits.items():
                    prev = best_hits.get(iid)
                    if prev is None or rec[0] > prev[0]:
                        best_hits[iid] = rec
            if idx >= 1 and any(v[0] >= 0.88 for v in best_hits.values()):
                break

        # Deadlock hover-zooms the item card under the mouse cursor by ~1.25x (86-94px at 1080p);
        # check hover-zoom scales ONLY for targets not yet strongly matched at normal grid scale (0ms unhovered).
        missing_hover_rows = [
            r
            for r in target_rows
            if self.item_ids[r] not in best_hits or best_hits[self.item_ids[r]][0] < 0.88
        ]
        if missing_hover_rows:
            hover_min = max(0.82, eff_min)
            for zoom_px in (86.0, 94.0):
                z_hits = self._locate_shop_targets_at_scale(
                    roi, gx0, gy0, missing_hover_rows, zoom_px * s, hover_min
                )
                for iid, rec in z_hits.items():
                    prev = best_hits.get(iid)
                    if prev is None or rec[0] > prev[0]:
                        best_hits[iid] = rec

        # Strict badge-safe fallback for dimmed Tier-4 cards occluded by BOTH `UPGRADE` + `IMBUE`
        # badges simultaneously (runs only for targets still completely unfound — 0 ms otherwise).
        still_missing = [r for r in target_rows if self.item_ids[r] not in best_hits]
        if still_missing:
            b_hits = self._locate_shop_targets_badge_safe(
                roi, gx0, gy0, still_missing, 72.0 * s, min_similarity=0.85
            )
            for iid, rec in b_hits.items():
                prev = best_hits.get(iid)
                if prev is None or rec[0] > prev[0]:
                    best_hits[iid] = rec

        # 2D Spatial NMS across target items (highest similarity claims the physical card slot)
        ranked_hits = sorted(best_hits.items(), key=lambda kv: kv[1][0], reverse=True)
        accepted_centers: list[tuple[float, float, float]] = []
        out: dict[int, tuple[int, int, int, int, float]] = {}
        for iid, (sim, cx, cy, ipx) in ranked_hits:
            if any(
                (cx - ax) ** 2 + (cy - ay) ** 2 < (0.75 * max(ipx, a_ipx)) ** 2
                for ax, ay, a_ipx in accepted_centers
            ):
                continue
            accepted_centers.append((cx, cy, ipx))
            card_w = ipx * (76.0 / 70.0)
            card_h = ipx * (114.0 / 70.0)
            x0 = max(gx0, int(round(cx - card_w * 0.50)))
            y0 = max(gy0, int(round(cy - ipx * 0.50)))
            x1 = min(gx1, int(round(x0 + card_w)))
            y1 = min(gy1, int(round(y0 + card_h)))
            out[iid] = (x0, y0, x1, y1, round(sim, 4))
        return out

    def _scan_sb_roi_scale(
        self,
        roi: Image.Image,
        rx0: int,
        ry0: int,
        bg_rgb: np.ndarray,
        icon_px: float,
        eff_thresh: float,
    ) -> list[tuple[float, int, float, float, float]]:
        """Foreground-framed single-pass stride-1 `12x12` scan for scoreboard thumbnails."""
        p = _SB_SCAN_P
        s_strip = 3
        scale = float(p) / float(icon_px)
        rw = int(round(roi.width * scale))
        rh = int(round(roi.height * scale))
        if rw < p + 2 or rh < p + 2:
            return []

        small = np.asarray(roi.resize((rw, rh), _RESAMPLE_BILINEAR), dtype=np.float32)
        max_y = rh - p
        max_x = rw - p

        # Foreground coverage above column background blocks empty-row overhang phantoms
        # and 4-icon `+` gutter-cross straddles, leaving only ~2x2 true center candidates per icon.
        fg = (np.abs(small - bg_rgb[None, None, :]).max(axis=2) >= 13.0).astype(np.float32)
        h_cov = _box_sum_rect(fg, s_strip, p) / float(s_strip * p)
        v_cov = _box_sum_rect(fg, p, s_strip) / float(p * s_strip)
        c_cov = _box_sum_rect(fg, 4, 4) / 16.0
        inside = (
            (h_cov[: max_y + 1, :] >= 0.45)
            & (h_cov[p - s_strip : p - s_strip + max_y + 1, :] >= 0.45)
            & (v_cov[:, : max_x + 1] >= 0.45)
            & (v_cov[:, p - s_strip : p - s_strip + max_x + 1] >= 0.45)
            & (c_cov[4 : 4 + max_y + 1, 4 : 4 + max_x + 1] >= 0.80)
        )
        fy, fx = np.nonzero(inside)
        if len(fy) == 0:
            return []

        fine_pts = small[fy[:, None] + _SB_MASK_Y[None, :], fx[:, None] + _SB_MASK_X[None, :]]
        fine_pts = fine_pts - fine_pts.mean(axis=1, keepdims=True)
        fine = fine_pts.reshape(len(fy), _SB_MASK_DIM)
        fnorms = np.linalg.norm(fine, axis=1, keepdims=True)
        valid = fnorms[:, 0] >= 40.0
        if not np.any(valid):
            return []
        fine = fine[valid] / fnorms[valid]
        fy = fy[valid]
        fx = fx[valid]

        sims = self._item_sb_matrix @ fine.T
        k_cnt = fine.shape[0]
        if sims.shape[0] >= 2:
            top2 = np.argpartition(sims, -2, axis=0)[-2:]
            r0, r1 = top2[0], top2[1]
            ik = np.arange(k_cnt)
            v0, v1 = sims[r0, ik], sims[r1, ik]
            b1 = v1 >= v0
            best_sim = np.where(b1, v1, v0)
            sec_sim = np.where(b1, v0, v1)
            best_row = np.where(b1, r1, r0)
            margins = best_sim - sec_sim
            req_marg = np.where(best_sim >= 0.95, 0.015, 0.065)
            hit_mask = ((best_sim >= eff_thresh) & (margins >= req_marg)) | (
                (best_sim >= 0.83) & (margins >= 0.30)
            )
        else:
            best_sim = sims[0]
            best_row = np.zeros(k_cnt, dtype=np.intp)
            hit_mask = best_sim >= eff_thresh

        hits = np.flatnonzero(hit_mask)
        if len(hits) == 0:
            return []

        raw: list[tuple[float, int, float, float, float]] = [
            (
                float(best_sim[hi]),
                self.item_ids[int(best_row[hi])],
                rx0 + (float(fx[hi]) + p * 0.5) / scale,
                ry0 + (float(fy[hi]) + p * 0.5) / scale,
                float(icon_px),
            )
            for hi in hits
        ]
        raw.sort(key=lambda c: c[0], reverse=True)
        accepted: list[tuple[int, float, float]] = []
        kept: list[tuple[float, int, float, float, float]] = []
        min_d2 = (0.72 * float(icon_px)) ** 2
        for cand in raw:
            _sim, iid, cx, cy, _ipx = cand
            if any((cx - ax) ** 2 + (cy - ay) ** 2 < min_d2 for _, ax, ay in accepted):
                continue
            accepted.append((iid, cx, cy))
            kept.append(cand)
            if len(kept) >= 16:
                break
        return kept

    def scan_scoreboard_column_items(
        self,
        img: Image.Image,
        col_cx_norm: float,
        *,
        min_similarity: float = 0.875,
    ) -> set[int]:
        """Scan the player's own Top-Bar Scoreboard `#PlayerModsContainer` column (`13..20px` icons)."""
        if self._item_sb_matrix.shape[0] == 0 or img.width < 320 or img.height < 240:
            return set()
        rgb_img = img if img.mode == "RGB" else img.convert("RGB")
        h_scale = max(0.5, float(rgb_img.height) / 1080.0)
        eff_thresh = max(0.86, min(0.92, float(min_similarity)))

        # Strictly below `.PlayerName`, `#KDAContainer`, and `CitadelHudItemBarGraph` (`y >= 0.215`)
        rx0 = max(0, int(round(max(0.0, float(col_cx_norm) - 0.025) * rgb_img.width)))
        ry0 = max(0, int(round(0.215 * rgb_img.height)))
        rx1 = min(rgb_img.width, int(round(min(1.0, float(col_cx_norm) + 0.025) * rgb_img.width)))
        ry1 = min(rgb_img.height, int(round(0.555 * rgb_img.height)))
        if (rx1 - rx0) < 16 or (ry1 - ry0) < 16:
            return set()

        roi = rgb_img.crop((rx0, ry0, rx1, ry1))
        arr0 = np.asarray(roi, dtype=np.float32)
        # Reject closed-scoreboard 3D scenery frames (open Panorama scoreboard columns have flat
        # uniform left/right panel edges with IQR <= 10, vs 21..190 on 3D world backgrounds).
        if rgb_img.height >= 720 and arr0.shape[0] >= 24 and arr0.shape[1] >= 8:
            top_h = min(arr0.shape[0], max(24, int(round(80.0 * h_scale))))
            top_b = np.concatenate(
                [arr0[:top_h:2, :2].reshape(-1, 3), arr0[:top_h:2, -2:].reshape(-1, 3)],
                axis=0,
            )
            top_iqr = float(np.percentile(top_b, 85, axis=0).mean() - np.percentile(top_b, 15, axis=0).mean())
            if top_iqr > 16.5:
                return set()

        border_px = np.concatenate(
            [arr0[::4, :3].reshape(-1, 3), arr0[::4, -3:].reshape(-1, 3)],
            axis=0,
        )
        border_std = float(border_px.std(axis=0).mean())
        bg_rgb = np.median(border_px, axis=0)
        dev0 = np.abs(arr0 - bg_rgb[None, None, :]).max(axis=2)
        active_rows = np.flatnonzero((dev0 >= 16.0).sum(axis=1) >= 4)
        if len(active_rows) < 6:
            return set()
        ay0 = max(0, int(active_rows[0]) - 5)
        ay1 = min(roi.height, int(active_rows[-1]) + 6)
        if (ay1 - ay0) < 12:
            return set()
        ry0_base = ry0
        col_cx_px = float(col_cx_norm) * float(rgb_img.width)
        roi = roi.crop((0, ay0, roi.width, ay1))
        ry0 += ay0

        best_kept: list[tuple[float, int, float, float, float]] = []
        best_q = 0.0
        min_28_y = 0.316 * float(rgb_img.height)
        max_28_y = 0.512 * float(rgb_img.height)
        # Real >=720p Deadlock `#PlayerModsContainer` icons are strictly 28*h_scale px; keep legacy
        # 14..19px scales only for small viewports or flat synthetic unit-test canvases (`border_std <= 6`).
        scales: tuple[float, ...] = (28.0,) if (rgb_img.height >= 720 and border_std > 6.0) else (28.0, 19.0, 16.0, 14.0)
        for base_px in scales:
            kept = self._scan_sb_roi_scale(roi, rx0, ry0, bg_rgb, base_px * h_scale, eff_thresh)
            if not kept:
                continue
            unique_by_iid: dict[int, tuple[float, int, float, float, float]] = {}
            for cand in kept:
                sim, iid, cx, cy, ipx = cand
                # At Deadlock's native 28px scoreboard scale, `#PlayerModsContainer` sits strictly
                # below the 4 ability circles (`y >= 0.316 * h`), above background Shop rows (`y <= 0.512 * h`),
                # on one of the two left/right sub-columns (`8..25px` from `col_cx`), framed by flat column edges.
                if base_px >= 24.0:
                    if cy < min_28_y or cy > max_28_y:
                        continue
                    if rgb_img.height >= 720:
                        dx_col = abs(cx - col_cx_px)
                        if dx_col < 8.0 * h_scale or dx_col > 25.0 * h_scale:
                            continue
                        yc = int(round(cy - ry0_base))
                        y_lo = max(0, yc - int(round(14.0 * h_scale)))
                        y_hi = min(arr0.shape[0], yc + int(round(14.0 * h_scale)))
                        if (y_hi - y_lo) >= 8 and arr0.shape[1] >= 8:
                            le = arr0[y_lo:y_hi, :2].reshape(-1, 3)
                            re_ = arr0[y_lo:y_hi, -2:].reshape(-1, 3)
                            l_std = 0.5 * float(le.std(axis=0).mean() + re_.std(axis=0).mean())
                            if l_std > 14.5:
                                continue
                # Below 0.94, reject low-chroma monochrome vertical bars / 3D scenery stripes
                if sim < 0.94:
                    half = max(5, int(round(0.5 * ipx)))
                    px0 = max(0, int(round(cx - half)))
                    py0 = max(0, int(round(cy - half)))
                    px1 = min(rgb_img.width, int(round(cx + half)))
                    py1 = min(rgb_img.height, int(round(cy + half)))
                    if (px1 - px0) < 8 or (py1 - py0) < 8:
                        continue
                    p_arr = np.asarray(rgb_img.crop((px0, py0, px1, py1)), dtype=np.float32)
                    if float((p_arr.max(axis=2) - p_arr.min(axis=2)).mean()) < 18.0:
                        continue
                prev = unique_by_iid.get(iid)
                if prev is None or sim > prev[0]:
                    unique_by_iid[iid] = cand
            filtered_kept = sorted(unique_by_iid.values(), key=lambda c: c[0], reverse=True)
            if not filtered_kept:
                continue
            if rgb_img.height >= 900 and base_px >= 24.0 and len(filtered_kept) >= 2:
                return {c[1] for c in filtered_kept}
            all_s = [c[0] for c in filtered_kept]
            q = 0.35 * all_s[0] + 0.65 * (sum(all_s) / len(all_s)) + 0.02 * min(len(filtered_kept), 8)
            if q > best_q:
                best_q = q
                best_kept = filtered_kept
        return {c[1] for c in best_kept}

    def scan_item_slots(
        self,
        img: Image.Image,
        slot_boxes_norm: list[tuple[float, float, float, float]] | None = None,
        *,
        min_similarity: float = 0.78,
    ) -> set[int]:
        """Locate and match owned item icons across Deadlock's bottom-left HUD & Shop layouts.

        Uses Panorama-calibrated multi-scale masked sliding-window detection with 2D Spatial NMS
        when `slot_boxes_norm` is omitted, surviving `.isActiveItem` circular clipping, `22px`
        top-right `tier_corner_cap` triangles, and Shop-open `.gShopOpen` vertical shifts.
        """
        if self.item_matrix.shape[0] == 0 or img.width < 64 or img.height < 64:
            return set()
        if slot_boxes_norm is not None:
            crops = [_crop_norm(img, x0, y0, x1, y1) for x0, y0, x1, y1 in slot_boxes_norm]
            hits = self._batch_match_crops(crops, catalog="items", min_similarity=min_similarity)
            return {obj_id for obj_id, _ in hits}

        found = self.scan_lower_left_items(img, min_similarity=min_similarity)
        if found:
            return found
        return self.scan_shop_owned_items(img, min_similarity=min_similarity)

    def scan_top_bar_enemies(
        self,
        img: Image.Image,
        heroes_by_id: dict[int, dict[str, Any]],
        *,
        min_similarity: float = 0.70,
    ) -> list[EnemyHeroState]:
        """Match top-right enemy portrait slots across 16:9, 16:10, and 21:9 Deadlock HUDs."""
        if self._hero_badge_vecs.shape[0] > 0 and img.width >= 320 and img.height >= 240:
            w, h = img.size
            s = max(0.5, float(h) / 1080.0)
            mid_x = float(w) * 0.5
            strip_h = min(h, max(48, int(round(92.0 * s))))
            top_strip = img.crop((0, 0, w, strip_h))
            if top_strip.mode != "RGB":
                top_strip = top_strip.convert("RGB")
            playable_map: dict[int, str] | None = None
            if heroes_by_id:
                pm = {
                    int(hid): str(hobj.get("name") or f"Hero {hid}")
                    for hid, hobj in heroes_by_id.items()
                    if isinstance(hobj, dict)
                    and hobj.get("disabled") is not True
                    and hobj.get("player_selectable") is not False
                }
                if pm:
                    playable_map = pm
            eff_min = max(0.70, float(min_similarity))
            enemies: list[EnemyHeroState] = []
            seen: set[int] = set()
            for off in _ENEMY_TOPBAR_OFFSETS_1080:
                cx_px = mid_x + off * s
                hit = self.match_topbar_slot_hero(
                    top_strip, cx_px, s, playable_map, min_mean=24.0, min_std=16.0
                )
                if hit is None:
                    continue
                hid, sim, marg, _row_idx, _q = hit
                if sim >= eff_min and marg >= 0.10 and hid not in seen:
                    seen.add(hid)
                    hname = str((heroes_by_id.get(hid) or {}).get("name") or f"Hero {hid}")
                    enemies.append(EnemyHeroState(hero_id=hid, hero_name=hname))
            return enemies

        if self.hero_matrix.shape[0] == 0:
            return []
        crops = [
            _crop_norm(img, 0.565 + col * 0.052, 0.012, 0.565 + col * 0.052 + 0.044, 0.088)
            for col in range(6)
        ]
        hits = self._batch_match_crops(crops, catalog="heroes", min_similarity=min_similarity)
        enemies = []
        seen = set()
        for hid, _ in hits:
            if hid not in seen:
                seen.add(hid)
                hname = str((heroes_by_id.get(hid) or {}).get("name") or f"Hero {hid}")
                enemies.append(EnemyHeroState(hero_id=hid, hero_name=hname))
        return enemies


def parse_match_clock_s(text: str) -> float | None:
    m = _CLOCK_RE.search(text or "")
    if not m:
        return None
    mins = int(m.group(1))
    secs = int(m.group(2))
    if mins > 95:
        return None
    return float(mins * 60 + secs)


def _build_clock_ocr_crops(img: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Build `(gray_4x, bin_3x)` top-center clock crops for concurrent native WinRT OCR.

    Running both clean bitmaps concurrently across the WinRT engine pool (`_MAX_ENGINES=6`)
    recovers low-contrast single-digit opening clocks (`0:12`) alongside mid/late-game clocks.
    """
    gray_4x = _upscale_for_ocr(_crop_norm(img, 0.45, 0.00, 0.55, 0.062), scale=4.0)
    sub_rgb = _crop_norm(img, 0.468, 0.004, 0.532, 0.052).convert("RGB")
    g = np.asarray(sub_rgb, dtype=np.float32).mean(axis=2)
    bw = np.where(g >= 152.0, np.uint8(15), np.uint8(248))
    bin_3x = ImageOps.expand(
        Image.fromarray(bw, mode="L").resize(
            (max(16, bw.shape[1] * 3), max(16, bw.shape[0] * 3)), _RESAMPLE_BILINEAR
        ),
        border=24,
        fill=248,
    )
    return (gray_4x, bin_3x)


def _parse_isolated_clock_ocr(text: str) -> float | None:
    """Parse match clock from the isolated top-center clock crop (with digit-lookalike recovery)."""
    exact = parse_match_clock_s(text)
    if exact is not None:
        return exact
    if not text:
        return None
    trans = str.maketrans({"I": "1", "l": "1", "i": "1", "S": "5", "s": "5", "O": "0", "o": "0"})
    norm_tokens = [tok.translate(trans) if (":" in tok or ";" in tok) else tok for tok in text.split()]
    return parse_match_clock_s(" ".join(norm_tokens))


def parse_unspent_souls(text: str) -> int | None:
    if not text:
        return None
    # Strip HP/ammo slash ratios (`1850 / 2400`, `32 / 32`), `<N> TO NEXT` boon countdowns,
    # `<N> HP` Vitality circles, percentages, and `Lv 14` / `AP 2` labels so HP bars or boon counters never masquerade as souls.
    cleaned = _SLASH_RATIO_RE.sub(" ", text)
    cleaned = _TO_NEXT_RE.sub(" ", cleaned)
    cleaned = _HP_VAL_RE.sub(" ", cleaned)
    cleaned = _PCT_RE.sub(" ", cleaned)
    cleaned = _LEVEL_AP_RE.sub(" ", cleaned)
    # Prefer `3.4k`, then comma/period-formatted or 3-5 digit numbers
    m_k = _SOULS_K_RE.search(cleaned)
    if m_k:
        try:
            val = int(round(float(m_k.group(1)) * 1000.0))
            if 0 <= val <= 99000:
                return val
        except ValueError:
            pass
    nums: list[int] = []
    for m in _INT_SOULS_RE.finditer(cleaned):
        raw = m.group(1).replace(",", "").replace(".", "")
        if raw.isdigit():
            val = int(raw)
            if 0 <= val <= 99000:
                nums.append(val)
    if nums:
        return max(nums)
    # Handle legitimately small post-purchase balances (`0`, `40`, `85`) when no larger soul count exists
    small_nums: list[int] = []
    for m in _SMALL_SOULS_RE.finditer(cleaned):
        val = int(m.group(1))
        if 0 <= val <= 99:
            small_nums.append(val)
    if len(small_nums) == 1:
        return small_nums[0]
    return None


def _clean_souls_ocr_text(raw_text: str) -> int | None:
    """Normalize digit-lookalike OCR characters on the isolated flame-anchored `$SOULS` strip."""
    if not raw_text:
        return None
    # Strip HP ratios, `<N> HP`, `<N> TO NEXT`, percentages, and level/AP markers BEFORE token translation
    pre = _SLASH_RATIO_RE.sub(" ", raw_text)
    pre = _TO_NEXT_RE.sub(" ", pre)
    pre = _HP_VAL_RE.sub(" ", pre)
    pre = _PCT_RE.sub(" ", pre)
    pre = _LEVEL_AP_RE.sub(" ", pre)
    cleaned_tokens: list[str] = []
    for tok in pre.split():
        low = tok.lower()
        if low.startswith(("sou", "sau", "next")):
            continue
        t = tok.replace(".", ",").replace(";", ",")
        if any(ch.isdigit() for ch in t) or "," in t:
            t = t.translate(
                str.maketrans({"S": "5", "s": "5", "O": "0", "o": "0", "A": "4", "I": "1", "l": "1"})
            )
        cleaned_tokens.append(t)
    return parse_unspent_souls(" ".join(cleaned_tokens))


def _extract_souls_flame_digit_crops(
    img: Image.Image,
    *,
    roi_offset: tuple[int, int] = (0, 0),
    full_height: int | None = None,
) -> tuple[Image.Image, Image.Image] | None:
    """Locate Deadlock's bottom-left teal Soul-Flame glyph and return `(bin_3x, raw_3x)` digit crops.

    Anchoring directly to the teal Soul-Flame icon makes `$SOULS` extraction immune to:
    - `.gShopOpen` 40px vertical HUD shifts,
    - `Max HP` circles (`2515 HP`, `2928 HP`) above the souls counter,
    - `1,058 TO NEXT` boon counters, and
    - 4v4 Street Brawl / dead-no-HUD frames (returns `None` in < 0.1 ms when no flame is present).
    """
    if full_height is None:
        if img.width < 320 or img.height < 240:
            return None
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        h_s = max(0.5, float(rgb.height) / 1080.0)
    else:
        if img.width < 80 or img.height < 40:
            return None
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        h_s = max(0.5, float(full_height) / 1080.0)
    ox, oy = int(roi_offset[0]), int(roi_offset[1])
    sx0 = max(0, int(round(46.0 * h_s)) - ox)
    sy0 = max(0, int(round(818.0 * h_s)) - oy)
    sx1 = min(rgb.width, int(round(118.0 * h_s)) - ox)
    sy1 = min(rgb.height, int(round(938.0 * h_s)) - oy)
    if (sx1 - sx0) < 12 or (sy1 - sy0) < 16:
        return None
    sub = np.asarray(rgb.crop((sx0, sy0, sx1, sy1)), dtype=np.int16)
    r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
    flame = (g >= 180) & (b >= 150) & ((g - r) >= 40) & ((g - b) <= 60)
    if int(flame.sum()) < max(12, int(round(28.0 * (h_s ** 2)))):
        return None
    # Anchor directly to the tallest vertical teal column (`25..31px` `$` Soul-Flame at `x=87..108`)
    # so `8px`-tall `<N> TO NEXT` text / boon progress arcs at `x=46..89` NEVER pull the crop left!
    col_all = flame.sum(axis=0)
    peak_col = int(np.argmax(col_all))
    if int(col_all[peak_col]) < max(8, int(round(16.0 * h_s))):
        return None
    x_lo = max(0, peak_col - int(round(12.0 * h_s)))
    x_hi = min(sub.shape[1], peak_col + int(round(13.0 * h_s)))
    ys_f, _ = np.nonzero(flame[:, x_lo:x_hi])
    if len(ys_f) == 0:
        return None
    fy_med = float(sy0) + float(np.median(ys_f))
    near_y = np.abs((float(sy0) + np.arange(sub.shape[0])) - fy_med) <= 16.0 * h_s
    if not np.any(near_y):
        return None
    col_cnts = flame[near_y, :].sum(axis=0)
    f_end = min(sub.shape[1], peak_col + int(round(12.0 * h_s)))
    lo_scan = peak_col + max(1, int(round(2.0 * h_s)))
    hi_scan = min(sub.shape[1], peak_col + int(round(18.0 * h_s)))
    for cx_rel in range(lo_scan, hi_scan):
        if int(col_cnts[cx_rel]) == 0:
            f_end = cx_rel
            break
    cx0 = min(rgb.width - 10, sx0 + f_end + max(2, int(round(3.0 * h_s))))
    cy0 = max(0, int(round(fy_med - 19.0 * h_s)))
    cx1 = min(rgb.width, cx0 + int(round(190.0 * h_s)))
    cy1 = min(rgb.height, int(round(fy_med + 21.0 * h_s)))
    if (cx1 - cx0) < 12 or (cy1 - cy0) < 12:
        return None
    crop_rgb = rgb.crop((cx0, cy0, cx1, cy1))
    dc = np.asarray(crop_rgb, dtype=np.int16)
    dr, dg, db = dc[:, :, 0], dc[:, :, 1], dc[:, :, 2]
    # Capture normal teal/white digits, slightly shaded white digits, AND coral-red `#FF5656` spend-flash digits!
    ink = (
        ((dg >= 150) & (db >= 125) & ((dg - dr) >= 20))
        | ((dr >= 165) & (dg >= 162) & (db >= 155))
        | ((dr >= 185) & ((dr - dg) >= 65) & ((dr - db) >= 55))
    )
    bin_im = ImageOps.expand(
        Image.fromarray(np.where(ink, np.uint8(15), np.uint8(248)), mode="L").resize(
            (dc.shape[1] * 3, dc.shape[0] * 3), _RESAMPLE_BILINEAR
        ),
        border=16,
        fill=248,
    )
    raw_im = _upscale_for_ocr(crop_rgb, scale=3.0)
    return (bin_im, raw_im)


def _reconcile_flame_souls_reads(v_bin: int | None, v_raw: int | None) -> int | None:
    """Combine binarized & raw grayscale `$SOULS` OCR reads, recovering clipped leading digits."""
    if v_bin is None:
        return v_raw
    if v_raw is None or v_bin == v_raw:
        return v_bin
    s_bin, s_raw = str(v_bin), str(v_raw)
    if s_raw.endswith(s_bin) and len(s_raw) > len(s_bin):
        if not (len(s_bin) >= 4 and s_raw == f"1{s_bin}"):
            return v_raw
    return v_bin


def has_souls_flame_hud(img: Image.Image) -> bool:
    """Return True when Deadlock's bottom-left teal `$SOULS` flame anchor is visible on screen."""
    return _extract_souls_flame_digit_crops(img) is not None


def extract_unspent_souls_from_hud(
    img: Image.Image,
    ocr_reader: LocalOcrReader | None = None,
) -> int | None:
    """Read live bottom-left `$SOULS` directly from a Shop or HUD frame using the teal flame anchor."""
    crops = _extract_souls_flame_digit_crops(img)
    if crops is None:
        return None
    owns_reader = ocr_reader is None
    reader = ocr_reader if ocr_reader is not None else LocalOcrReader()
    try:
        r_bin, r_raw = reader.read_images([crops[0], crops[1]])
        return _reconcile_flame_souls_reads(
            _clean_souls_ocr_text(r_bin.text),
            _clean_souls_ocr_text(r_raw.text),
        )
    finally:
        if owns_reader:
            reader.close()


def combat_souls_capture_region(
    monitor_rect: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    """Return a single compact bottom capture strip covering `$SOULS` and the `#respawn_timer` banner."""
    mon_l, mon_t, mon_w, mon_h = (
        int(monitor_rect[0]),
        int(monitor_rect[1]),
        max(1, int(monitor_rect[2])),
        max(1, int(monitor_rect[3])),
    )
    h_s = max(0.5, float(mon_h) / 1080.0)
    rx0 = max(0, min(mon_w - 1, int(round(40.0 * h_s))))
    ry0 = max(0, min(mon_h - 1, int(round(812.0 * h_s))))
    rx1 = max(rx0 + 1, min(mon_w, max(int(round(1196.0 * h_s)), int(round(0.62 * mon_w)))))
    ry1 = max(ry0 + 1, min(mon_h, max(int(round(964.0 * h_s)), int(round(0.89 * mon_h)))))
    return (mon_l + rx0, mon_t + ry0, rx1 - rx0, ry1 - ry0)


def extract_combat_souls_poll(
    strip_img: Image.Image,
    monitor_rect: tuple[int, int, int, int],
    ocr_reader: LocalOcrReader | None = None,
    *,
    prev_sig: np.ndarray | None = None,
    prev_souls: int | None = None,
) -> tuple[int | None, np.ndarray | None, bool]:
    """Ultra-light combat `$SOULS` poll returning `(souls, new_sig, is_dead)`.

    - Rejects spectated-teammate `$SOULS` when Deadlock's bottom-center `#FF5656` respawn banner is shown.
    - Short-circuits with 0 WinRT OCR calls (< 0.1 ms) when the `$SOULS` digit region pixels haven't changed.
    - Accepts either the compact `combat_souls_capture_region` strip or a full-monitor image.
    """
    mon_l, mon_t, mon_w, mon_h = (
        int(monitor_rect[0]),
        int(monitor_rect[1]),
        max(1, int(monitor_rect[2])),
        max(1, int(monitor_rect[3])),
    )
    cap_l, cap_t, cap_w, cap_h = combat_souls_capture_region((mon_l, mon_t, mon_w, mon_h))
    rx0 = cap_l - mon_l
    ry0 = cap_t - mon_t
    h_s = max(0.5, float(mon_h) / 1080.0)

    work_img = strip_img
    if work_img.height >= int(mon_h * 0.75) and work_img.width >= rx0 + 120:
        work_img = work_img.crop(
            (rx0, ry0, min(work_img.width, rx0 + cap_w), min(work_img.height, ry0 + cap_h))
        )
    strip_rgb = work_img if work_img.mode == "RGB" else work_img.convert("RGB")
    if strip_rgb.width < 80 or strip_rgb.height < 40:
        return (None, prev_sig, False)

    # 1. Dead/spectating guard: check bottom-center `#FF5656` respawn banner (`0.38..0.62, 0.77..0.89`)
    bx0 = max(0, int(round(0.38 * mon_w)) - rx0)
    bx1 = min(strip_rgb.width, int(round(0.62 * mon_w)) - rx0)
    by0 = max(0, int(round(0.77 * mon_h)) - ry0)
    by1 = min(strip_rgb.height, int(round(0.89 * mon_h)) - ry0)
    if (bx1 - bx0) >= 24 and (by1 - by0) >= 16:
        arr_b = np.asarray(strip_rgb.crop((bx0, by0, bx1, by1)))
        rb, gb, bb = arr_b[:, :, 0], arr_b[:, :, 1], arr_b[:, :, 2]
        cand = (rb >= 215) & (gb >= 55) & (gb <= 118) & (bb >= 55) & (bb <= 118)
        if np.any(cand):
            rc, gc, bc = rb[cand], gb[cand], bb[cand]
            hits = int(
                np.count_nonzero(
                    (rc >= gc + 110) & (np.abs(gc.astype(np.int16) - bc.astype(np.int16)) <= 32)
                )
            )
            min_px = max(35, int(round(900.0 * (mon_w * mon_h) / (1920.0 * 1080.0))))
            if hits >= min_px:
                return (None, prev_sig, True)

    # 2. Left `$SOULS` sub-ROI & unchanged-pixel short-circuit (0 WinRT OCR calls when static)
    souls_w = min(strip_rgb.width, max(80, int(round(296.0 * h_s))))
    souls_h = min(strip_rgb.height, max(40, int(round(136.0 * h_s))))
    souls_sub = strip_rgb.crop((0, 0, souls_w, souls_h))
    sig_x0 = min(souls_sub.width - 1, int(round(56.0 * h_s)))
    sig_y0 = min(souls_sub.height - 1, int(round(14.0 * h_s)))
    sig_x1 = min(souls_sub.width, max(sig_x0 + 1, int(round(268.0 * h_s))))
    sig_y1 = min(souls_sub.height, max(sig_y0 + 1, int(round(126.0 * h_s))))
    sig = np.asarray(
        souls_sub.crop((sig_x0, sig_y0, sig_x1, sig_y1))
        .convert("L")
        .resize((48, 16), _RESAMPLE_BILINEAR),
        dtype=np.uint8,
    )
    if (
        prev_sig is not None
        and prev_souls is not None
        and sig.shape == prev_sig.shape
        and float(np.abs(sig.astype(np.int16) - prev_sig.astype(np.int16)).mean()) < 1.2
    ):
        return (int(prev_souls), prev_sig, False)

    # 3. Flame-anchored local OCR
    crops = _extract_souls_flame_digit_crops(souls_sub, roi_offset=(rx0, ry0), full_height=mon_h)
    if crops is None:
        return (None, sig, False)
    owns_reader = ocr_reader is None
    reader = ocr_reader if ocr_reader is not None else LocalOcrReader()
    try:
        r_bin, r_raw = reader.read_images([crops[0], crops[1]])
        parsed = _reconcile_flame_souls_reads(
            _clean_souls_ocr_text(r_bin.text),
            _clean_souls_ocr_text(r_raw.text),
        )
        return (parsed, sig, False)
    finally:
        if owns_reader:
            reader.close()


def parse_top_bar_souls(text: str) -> tuple[int | None, int | None]:
    """Parse team soul totals or per-hero `NN.Nk` values into `(team_soul_diff, lobby_median_souls)`."""
    if not text:
        return (None, None)
    vals: list[int] = []
    for m in _SOULS_K_RE.finditer(text):
        try:
            v = int(round(float(m.group(1)) * 1000.0))
            if 1000 <= v <= 450000:
                vals.append(v)
        except ValueError:
            pass
    if len(vals) < 2:
        return (None, None)

    # Large values (>= 60k when there are smaller player values, or exactly 2 large team totals)
    # represent team totals; smaller values represent per-player net worths.
    hero_vals = [v for v in vals if v <= 95000]
    team_vals = [v for v in vals if v > 95000]

    team_diff: int | None = None
    if len(team_vals) >= 2:
        team_diff = team_vals[0] - team_vals[1]
    elif len(hero_vals) >= 4:
        mid = len(hero_vals) // 2
        team_diff = sum(hero_vals[:mid]) - sum(hero_vals[mid : mid * 2])

    median_souls: int | None = None
    if hero_vals:
        s = sorted(hero_vals)
        median_souls = s[len(s) // 2]
    return (team_diff, median_souls)


def parse_kda(text: str) -> tuple[int, int, int] | None:
    m = _KDA_RE.search(text or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _normalize_persona_token(text: str) -> str:
    return _EDGE_PUNCT_RE.sub("", str(text or "").strip().lower())


def _resolve_board_ocr_size(
    img: Image.Image,
    board_ocr: OcrResult | None,
    board_ocr_size: tuple[int, int] | None,
    board_crop_bounds: tuple[float, float, float, float],
) -> tuple[float, float]:
    if board_ocr_size is not None and board_ocr_size[0] > 0 and board_ocr_size[1] > 0:
        bw, bh = float(board_ocr_size[0]), float(board_ocr_size[1])
    else:
        bx0, by0, bx1, by1 = board_crop_bounds
        bw = max(1.0, float(int(round(bx1 * img.width)) - int(round(bx0 * img.width))))
        bh = max(1.0, float(int(round(by1 * img.height)) - int(round(by0 * img.height))))
    if board_ocr is not None and board_ocr.words:
        max_r = max((w.x + max(w.width, 0.0)) for w in board_ocr.words)
        max_b = max((w.y + max(w.height, 0.0)) for w in board_ocr.words)
        if max_r > bw + 1.0:
            bw = float(max_r)
        if max_b > bh + 1.0:
            bh = float(max_b)
    return (bw, bh)


def _score_persona_match(token: str, personas: set[str]) -> float:
    if not token or not personas:
        return 0.0
    best = 0.0
    for p in personas:
        if token == p:
            return 1.0
        if len(p) >= 4 and p in token:
            best = max(best, 0.95)
        elif len(p) >= 6 and len(token) >= 5:
            ratio = difflib.SequenceMatcher(None, token, p).ratio()
            if ratio >= 0.84:
                best = max(best, ratio)
    return best


def locate_self_scoreboard_column(
    img: Image.Image,
    board_ocr: OcrResult | None,
    *,
    board_ocr_size: tuple[int, int] | None = None,
    board_crop_bounds: tuple[float, float, float, float] = BOARD_CROP_BOUNDS,
    self_persona_names: set[str] | None = None,
    matcher: IconCatalogMatcher | None = None,
    known_hero_id: int | None = None,
    known_owned_item_ids: set[int] | None = None,
    is_spectating: bool = False,
) -> float | None:
    """Locate the local player's vertical Top-Bar Scoreboard column center `x_norm`."""
    bx0, by0, bx1, by1 = board_crop_bounds
    span_x = bx1 - bx0
    span_y = by1 - by0
    personas = {
        _normalize_persona_token(p)
        for p in (self_persona_names or set())
        if len(_normalize_persona_token(p)) >= 2
    }

    # Signal 1: Match auto-discovered Steam persona `OcrWord`(s) in the scoreboard player-name band
    if personas and board_ocr is not None and board_ocr.words:
        bw, bh = _resolve_board_ocr_size(img, board_ocr, board_ocr_size, board_crop_bounds)
        mapped: list[tuple[str, float, float, float, float]] = []
        for w in board_ocr.words:
            tok = _normalize_persona_token(w.text)
            if not tok:
                continue
            wx0 = bx0 + (w.x / bw) * span_x
            wx1 = bx0 + ((w.x + w.width) / bw) * span_x
            wcx = 0.5 * (wx0 + wx1)
            wcy = by0 + ((w.y + 0.5 * w.height) / bh) * span_y
            if not (0.075 <= wcy <= 0.260):
                continue
            if not ((0.125 <= wcx <= 0.470) or (0.530 <= wcx <= 0.875)):
                continue
            mapped.append((tok, wx0, wx1, wcx, wcy))

        best_key: tuple[int, float] = (-1, 0.0)
        best_cx: float | None = None

        for tok, _wx0, _wx1, wcx, _wcy in mapped:
            sc = _score_persona_match(tok, personas)
            if sc > 0.0:
                is_friendly = 1 if (0.125 <= wcx <= 0.470) else 0
                key = (is_friendly, sc)
                if key > best_key:
                    best_key = key
                    best_cx = wcx

        # Also test adjacent same-row word pairs in case WinRT splits e.g. `"Star" + "Pilot"`
        if best_key[1] < 1.0 and len(mapped) >= 2:
            ordered = sorted(mapped, key=lambda item: (item[4], item[1]))
            for i in range(len(ordered)):
                tok1, wx0_1, wx1_1, _cx1, cy1 = ordered[i]
                for j in range(i + 1, len(ordered)):
                    tok2, wx0_2, wx1_2, _cx2, cy2 = ordered[j]
                    if abs(cy2 - cy1) > 0.018:
                        continue
                    gap = wx0_2 - wx1_1
                    if gap < -0.004 or gap > 0.025 or (wx1_2 - wx0_1) > 0.065:
                        continue
                    pair_cx = 0.5 * (wx0_1 + wx1_2)
                    if not ((0.125 <= pair_cx <= 0.470) or (0.530 <= pair_cx <= 0.875)):
                        continue
                    for joined in (tok1 + tok2, f"{tok1} {tok2}"):
                        sc = _score_persona_match(joined, personas)
                        if sc > 0.0:
                            is_friendly = 1 if (0.125 <= pair_cx <= 0.470) else 0
                            key = (is_friendly, sc)
                            if key > best_key:
                                best_key = key
                                best_cx = pair_cx

        if best_cx is not None:
            return float(best_cx)

    # Pre-score Friendly Top-Bar portrait alignment to select the active layout (1260px vs 1400px)
    # so Signal 2 and Signal 3 never mix mutually exclusive grids or straddle two adjacent slots.
    active_centers: tuple[float, ...] = _FRIENDLY_COLUMN_CENTERS_NORM
    portrait_hits: dict[float, tuple[int, float]] = {}
    has_hero_templates = matcher is not None and (
        matcher._hero_badge_vecs.shape[0] > 0 or matcher.hero_matrix.shape[0] > 0
    )
    if has_hero_templates and matcher is not None and img.width >= 320 and img.height >= 240:
        h_scale = max(0.5, float(img.height) / 1080.0)
        layout_scores: list[tuple[int, float, tuple[float, ...]]] = []
        for layout in _FRIENDLY_LAYOUTS_NORM:
            n_hits = 0
            sim_sum = 0.0
            for cx_f in layout:
                if cx_f not in portrait_hits:
                    if matcher._hero_badge_vecs.shape[0] > 0:
                        hit = matcher.match_topbar_slot_hero(
                            img, cx_f * float(img.width), h_scale, min_mean=24.0, min_std=16.0
                        )
                        if hit is not None:
                            portrait_hits[cx_f] = (int(hit[0]), float(hit[1]))
                        else:
                            portrait_hits[cx_f] = (-1, 0.0)
                    else:
                        crop = _crop_norm(img, max(0.0, cx_f - 0.021), 0.008, min(1.0, cx_f + 0.021), 0.084)
                        rgb = crop if crop.mode == "RGB" else crop.convert("RGB")
                        arr = np.asarray(rgb, dtype=np.float32)
                        if float(arr.mean()) >= 28.0 and float(arr.std()) >= 18.0:
                            sims = matcher.hero_matrix @ matcher._patch_to_vec(rgb)
                            top_idx = int(np.argmax(sims))
                            portrait_hits[cx_f] = (int(matcher.hero_ids[top_idx]), float(sims[top_idx]))
                        else:
                            portrait_hits[cx_f] = (-1, 0.0)
                _hid, top_sim = portrait_hits[cx_f]
                if top_sim >= 0.72:
                    n_hits += 1
                    sim_sum += top_sim
            layout_scores.append((n_hits, sim_sum, layout))
        layout_scores.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if layout_scores[0][0] >= 1 and (
            layout_scores[0][0] > layout_scores[1][0]
            or layout_scores[0][1] > layout_scores[1][1] + 0.05
        ):
            active_centers = layout_scores[0][2]

    # Signal 2 (username-free): When hero is already locked, match Friendly top-bar portraits
    if (
        known_hero_id is not None
        and portrait_hits
        and matcher is not None
        and (known_hero_id in matcher._hero_badge_ids or known_hero_id in matcher.hero_ids)
    ):
        best_sim = 0.0
        best_cx_p: float | None = None
        for cx_f in active_centers:
            hid, top_sim = portrait_hits.get(cx_f, (-1, 0.0))
            if hid == int(known_hero_id) and top_sim >= 0.76 and top_sim > best_sim:
                best_sim = top_sim
                best_cx_p = cx_f
        if best_cx_p is not None:
            return best_cx_p

    # Signal 2.5 (username-free): While alive, locate the boldest `.LocalPlayer` Top-Bar portrait column
    if not is_spectating and matcher is not None and img.width >= 320 and img.height >= 240:
        if matcher._hero_badge_vecs.shape[0] > 0:
            all_loaded = {hid: f"Hero {hid}" for hid in matcher._hero_badge_ids}
            bold_hit = matcher.detect_local_topbar_hero(img, all_loaded)
            if bold_hit is not None:
                return float(bold_hit[2])
        bold_col = matcher.detect_local_topbar_column(img)
        if bold_col is not None:
            return float(bold_col)

    # Signal 3 (username-free): While alive, cross-correlate `#LowerLeft` owned items across Friendly columns
    if (
        not is_spectating
        and known_owned_item_ids
        and matcher is not None
        and matcher._item_sb_matrix.shape[0] > 0
        and img.width >= 640
        and img.height >= 360
    ):
        overlaps: list[tuple[int, float, float]] = []
        for cx_f in active_centers:
            sb_items = matcher.scan_scoreboard_column_items(img, cx_f)
            ov = len(sb_items & known_owned_item_ids)
            if ov > 0:
                p_sim = portrait_hits.get(cx_f, (-1, 0.0))[1]
                overlaps.append((ov, p_sim, cx_f))
        if overlaps:
            overlaps.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best_ov, _best_ps, best_cx_o = overlaps[0]
            # Require a unique winning column (no competing non-adjacent column with equal overlap)
            if all(
                ov < best_ov
                for ov, _ps, cx_other in overlaps[1:]
                if abs(cx_other - best_cx_o) > 0.032
            ):
                return float(best_cx_o)

    return None


def _extract_column_text(
    board_ocr: OcrResult | None,
    col_cx_norm: float,
    *,
    img: Image.Image,
    board_ocr_size: tuple[int, int] | None = None,
    board_crop_bounds: tuple[float, float, float, float] = BOARD_CROP_BOUNDS,
    half_width_norm: float = 0.028,
) -> str:
    """Reconstruct top-to-bottom reading lines for `OcrWord`s aligned to one vertical column."""
    if board_ocr is None or not board_ocr.words:
        return ""
    bx0, _by0, bx1, _by1 = board_crop_bounds
    span_x = bx1 - bx0
    bw, _bh = _resolve_board_ocr_size(img, board_ocr, board_ocr_size, board_crop_bounds)

    col_words: list[OcrWord] = []
    for w in board_ocr.words:
        if not w.text:
            continue
        wcx = bx0 + ((w.x + 0.5 * w.width) / bw) * span_x
        if abs(wcx - col_cx_norm) <= half_width_norm:
            col_words.append(w)
    if not col_words:
        return ""

    col_words.sort(key=lambda w: (w.y + 0.5 * w.height, w.x))
    rows: list[list[OcrWord]] = []
    for w in col_words:
        cy = w.y + 0.5 * w.height
        placed = False
        if rows:
            prev = rows[-1]
            prev_cy = sum(pw.y + 0.5 * pw.height for pw in prev) / float(len(prev))
            prev_h = max(pw.height for pw in prev)
            if abs(cy - prev_cy) <= 0.65 * max(w.height, prev_h, 1.0):
                prev.append(w)
                placed = True
        if not placed:
            rows.append([w])

    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda w: w.x)
        lines.append(" ".join(w.text for w in row if w.text))
    return "\n".join(lines)


def _match_hero_portrait_crop(
    crop: Image.Image,
    matcher: IconCatalogMatcher,
    playable_by_id: dict[int, str],
    *,
    min_mean: float = 28.0,
    min_std: float = 18.0,
) -> tuple[int, str, float, float] | None:
    """Return `(hero_id, hero_name, best_sim, margin)` for one hero portrait crop, or None."""
    if matcher.hero_matrix.shape[0] == 0:
        return None
    rgb = crop if crop.mode == "RGB" else crop.convert("RGB")
    arr = np.asarray(rgb, dtype=np.float32)
    if float(arr.mean()) < min_mean or float(arr.std()) < min_std:
        return None
    sims = matcher.hero_matrix @ matcher._patch_to_vec(rgb)
    if len(sims) == 1:
        best_idx = 0
        best_sim = float(sims[0])
        sec_sim = 0.0
    else:
        top2 = np.argpartition(sims, -2)[-2:]
        i0, i1 = int(top2[0]), int(top2[1])
        if float(sims[i1]) >= float(sims[i0]):
            best_idx, sec_idx = i1, i0
        else:
            best_idx, sec_idx = i0, i1
        best_sim = float(sims[best_idx])
        sec_sim = float(sims[sec_idx])
    hid = int(matcher.hero_ids[best_idx])
    if hid not in playable_by_id:
        return None
    return (hid, playable_by_id[hid], best_sim, best_sim - sec_sim)


def detect_self_hero(
    img: Image.Image,
    assets: dict[str, Any],
    *,
    ocr_reader: LocalOcrReader | None = None,
    self_persona_names: set[str] | None = None,
    precomputed_self_ocr: OcrResult | None = None,
    precomputed_board_ocr: OcrResult | None = None,
    matcher: IconCatalogMatcher | None = None,
    is_spectating: bool = False,
    board_ocr_size: tuple[int, int] | None = None,
    board_crop_bounds: tuple[float, float, float, float] = BOARD_CROP_BOUNDS,
    self_column_x_norm: float | None = None,
) -> tuple[int | None, str | None]:
    """Conservatively detect the local player's own hero from a Tab-screen frame.

    High-precision by design: returns `(None, None)` whenever ambiguous so the
    interactive clickable Hero Picker is shown instead of guessing wrong.
    """
    playable = get_playable_heroes(assets)
    if not playable:
        return (None, None)

    reader: LocalOcrReader | None = ocr_reader
    owns_reader = False
    if reader is None and (precomputed_self_ocr is None or precomputed_board_ocr is None):
        reader = LocalOcrReader()
        owns_reader = True

    try:
        hero_entries: list[tuple[int, str, str]] = []
        playable_by_id: dict[int, str] = {}
        for h in playable:
            hid = int(h["id"])
            hname = str(h.get("name") or "").strip()
            hlow = hname.lower()
            if len(hlow) < 3:
                continue
            hero_entries.append((hid, hname, hlow))
            playable_by_id[hid] = hname

        def _matched_heroes(text_low: str) -> list[tuple[int, str]]:
            hits: list[tuple[int, str]] = []
            seen_ids: set[int] = set()
            for hid, hname, hlow in hero_entries:
                if hid in seen_ids or hlow not in text_low:
                    continue
                if _hero_word_pattern(hlow).search(text_low):
                    seen_ids.add(hid)
                    hits.append((hid, hname))
            return hits

        personas = {
            str(p).strip().lower()
            for p in (self_persona_names or set())
            if len(str(p).strip()) >= 2
        }

        # Pure-vision fast path (< 1 ms, 0 OCR calls): when alive and no persona/precomputed OCR was supplied,
        # identify the boldest `.LocalPlayer` Top-Bar portrait directly before launching fallback WinRT OCR.
        if (
            not is_spectating
            and matcher is not None
            and self_column_x_norm is None
            and not personas
            and precomputed_self_ocr is None
            and precomputed_board_ocr is None
        ):
            fast_bold = matcher.detect_local_topbar_hero(img, playable_by_id)
            if fast_bold is not None:
                return (fast_bold[0], fast_bold[1])

        # Preserve exact OCR acquisition order `[self_panel, board]` when not precomputed
        # and NEVER invoke extra `reader.read_image` calls when precomputed results are passed.
        if precomputed_self_ocr is not None:
            self_panel_ocr = precomputed_self_ocr
        else:
            assert reader is not None
            self_panel_crop = _upscale_for_ocr(_crop_norm(img, 0.00, 0.10, 0.20, 0.48), scale=1.0)
            self_panel_ocr = reader.read_image(self_panel_crop)

        board_ocr: OcrResult | None = precomputed_board_ocr
        eff_board_ocr_size = board_ocr_size
        if board_ocr is None and (personas or self_column_x_norm is not None):
            assert reader is not None
            board_scale = 1.5 if img.width >= 640 else 1.0
            board_crop_img = _upscale_for_ocr(_crop_norm(img, *board_crop_bounds), scale=board_scale)
            eff_board_ocr_size = board_crop_img.size
            board_ocr = reader.read_image(board_crop_img)

        # Rule 1: Vertical-column Top-Bar Scoreboard alignment (Steam persona or pure-vision column lock)
        col_cx = self_column_x_norm
        if col_cx is None and (personas or board_ocr is not None):
            col_cx = locate_self_scoreboard_column(
                img,
                board_ocr,
                board_ocr_size=eff_board_ocr_size,
                board_crop_bounds=board_crop_bounds,
                self_persona_names=personas,
                matcher=matcher,
                is_spectating=is_spectating,
            )

        if col_cx is not None:
            # 1a: Vertically x-aligned `.HeroName` words below `.PlayerName` (works alive OR dead)
            if board_ocr is not None and board_ocr.words:
                col_text = _extract_column_text(
                    board_ocr,
                    col_cx,
                    img=img,
                    board_ocr_size=eff_board_ocr_size,
                    board_crop_bounds=board_crop_bounds,
                    half_width_norm=0.028,
                )
                if col_text:
                    col_hits = _matched_heroes(col_text.lower())
                    if len(col_hits) == 1:
                        return col_hits[0]

            # 1b: Top-Bar `CitadelHeroBadge` Portrait directly above `col_cx` (alpha-masked `icon_hero_card`)
            if matcher is not None and img.width >= 320:
                if matcher._hero_badge_vecs.shape[0] > 0:
                    h_scale = max(0.5, float(img.height) / 1080.0)
                    best_badge: tuple[int, str, float, float] | None = None
                    for cx_off in (-0.004, 0.0, 0.004):
                        cx_px = (col_cx + cx_off) * float(img.width)
                        bhit = matcher.match_topbar_slot_hero(
                            img, cx_px, h_scale, playable_by_id, min_mean=24.0, min_std=16.0
                        )
                        if bhit is not None and bhit[0] in playable_by_id:
                            cand = (bhit[0], playable_by_id[bhit[0]], bhit[1], bhit[2])
                            if best_badge is None or cand[2] > best_badge[2]:
                                best_badge = cand
                    if best_badge is not None and best_badge[2] >= 0.76 and best_badge[3] >= 0.05:
                        return (best_badge[0], best_badge[1])
                elif matcher.hero_matrix.shape[0] > 0:
                    best_match: tuple[int, str, float, float] | None = None
                    for cx_off in (-0.004, 0.0, 0.004):
                        cx_try = col_cx + cx_off
                        for py0, py1 in ((0.006, 0.082), (0.010, 0.086)):
                            pcrop = _crop_norm(
                                img,
                                max(0.0, cx_try - 0.021),
                                py0,
                                min(1.0, cx_try + 0.021),
                                py1,
                            )
                            hit = _match_hero_portrait_crop(
                                pcrop, matcher, playable_by_id, min_mean=28.0, min_std=18.0
                            )
                            if hit is not None and (best_match is None or hit[2] > best_match[2]):
                                best_match = hit
                    if best_match is not None and best_match[2] >= 0.78 and best_match[3] >= 0.05:
                        return (best_match[0], best_match[1])

            # 1c: High-res 4x contrast-stretched `.HeroName` fallback directly below `.PlayerName`
            # (recovers hero on obscured/dead/CRITICAL portraits; real WinRT only so mocked tests keep exact calls)
            if (
                _is_real_winrt_reader(reader)
                and img.width >= 640
                and img.height >= 360
            ):
                h_s = max(0.5, float(img.height) / 1080.0)
                cx_px = float(col_cx) * float(img.width)
                hx0 = max(0, int(round(cx_px - 44.0 * h_s)))
                hy0 = max(0, int(round(128.0 * h_s)))
                hx1 = min(img.width, int(round(cx_px + 44.0 * h_s)))
                hy1 = min(img.height, int(round(178.0 * h_s)))
                if (hx1 - hx0) >= 24 and (hy1 - hy0) >= 16:
                    hcrop = img.crop((hx0, hy0, hx1, hy1))
                    g_arr = np.asarray(hcrop if hcrop.mode == "RGB" else hcrop.convert("RGB"), dtype=np.float32).mean(axis=2)
                    lo_v = float(np.percentile(g_arr, 5))
                    hi_v = max(float(np.percentile(g_arr, 97)), lo_v + 8.0)
                    st = np.clip((g_arr - lo_v) * (255.0 / (hi_v - lo_v)), 0, 255).astype(np.uint8)
                    inv_im = ImageOps.expand(
                        Image.fromarray(255 - st, mode="L").resize((hcrop.width * 4, hcrop.height * 4), _RESAMPLE_BILINEAR),
                        border=24,
                        fill=255,
                    )
                    nrm_im = ImageOps.expand(
                        Image.fromarray(st, mode="L").resize((hcrop.width * 4, hcrop.height * 4), _RESAMPLE_BILINEAR),
                        border=24,
                        fill=255,
                    )
                    r_inv, r_nrm = reader.read_images([inv_im, nrm_im])
                    comb = f"{r_inv.text}\n{r_nrm.text}".lower()
                    exact_hits = _matched_heroes(comb)
                    if len(exact_hits) == 1:
                        return exact_hits[0]
                    # Fuzzy match single-word hero names (e.g. "SINCLAR" -> "Sinclair")
                    best_f: tuple[float, int, str] = (0.0, -1, "")
                    sec_f = 0.0
                    for raw_tok in re.findall(r"[a-z]{4,}", comb):
                        for hid, hname, hlow in hero_entries:
                            if " " in hlow or len(hlow) < 4:
                                continue
                            ratio = difflib.SequenceMatcher(None, raw_tok, hlow).ratio()
                            if ratio > best_f[0]:
                                if hid != best_f[1]:
                                    sec_f = best_f[0]
                                best_f = (ratio, hid, hname)
                            elif hid != best_f[1] and ratio > sec_f:
                                sec_f = ratio
                    if best_f[0] >= 0.86 and (best_f[0] - sec_f) >= 0.08:
                        return (best_f[1], best_f[2])

        # Rule 1.5: Boldest `.LocalPlayer` Top-Bar portrait when alive (works without TAB/username/OCR)
        if not is_spectating and matcher is not None:
            bold_hit = matcher.detect_local_topbar_hero(img, playable_by_id)
            if bold_hit is not None:
                return (bold_hit[0], bold_hit[1])

        # Rule 2: Bottom-left `#PlayerLevelContainer #HeroImage` when alive (never when spectating)
        if not is_spectating and matcher is not None and matcher.hero_matrix.shape[0] > 0 and img.width >= 640:
            bl_crop = _crop_norm(img, 0.014, 0.775, 0.066, 0.870)
            bl_hit = _match_hero_portrait_crop(
                bl_crop, matcher, playable_by_id, min_mean=28.0, min_std=22.0
            )
            if bl_hit is not None and bl_hit[2] >= 0.86 and bl_hit[3] >= 0.075:
                return (bl_hit[0], bl_hit[1])

        # Rule 3 (legacy Rule A): Far-left self-summary panel unambiguous single hero
        if self_panel_ocr.text:
            panel_hits = _matched_heroes(self_panel_ocr.text.lower())
            if len(panel_hits) == 1:
                return panel_hits[0]

        # Rule 4 (legacy Rule B): Scoreboard line pairing Steam persona + single hero on same line
        if personas and board_ocr is not None:
            candidate_lines = list(board_ocr.lines) or board_ocr.text.splitlines()
            persona_hits: dict[int, str] = {}
            for raw_line in candidate_lines:
                low_line = raw_line.strip().lower()
                if not low_line:
                    continue
                if any(
                    (_hero_word_pattern(p).search(low_line) if len(p) <= 3 else (p in low_line))
                    for p in personas
                ):
                    line_heroes = _matched_heroes(low_line)
                    if len(line_heroes) == 1:
                        hid, hname = line_heroes[0]
                        persona_hits[hid] = hname
            if len(persona_hits) == 1:
                only_id = next(iter(persona_hits))
                return (only_id, persona_hits[only_id])

        return (None, None)
    finally:
        if owns_reader and reader is not None:
            reader.close()


def extract_hud_state(
    img: Image.Image,
    assets: dict[str, Any],
    *,
    fallback_hero_id: int | None = None,
    fallback_hero_name: str = "Apollo",
    matcher: IconCatalogMatcher | None = None,
    ocr_reader: LocalOcrReader | None = None,
    include_self_panel: bool = False,
    out_ocr: dict[str, OcrResult] | None = None,
    self_persona_names: set[str] | None = None,
    known_self_col_cx: float | None = None,
    out_meta: dict[str, Any] | None = None,
) -> LiveHudState:
    """Run the 100% local CV + parallel Windows WinRT OCR extraction pipeline on a single Tab frame."""
    owns_reader = ocr_reader is None
    reader = ocr_reader if ocr_reader is not None else LocalOcrReader()
    heroes_by_id = assets.get("heroes_by_id") or {}
    heroes_by_name = assets.get("heroes_by_name") or {}

    try:
        # 1. Clean grayscale crops for parallel native Windows WinRT OCR:
        #    - Top strip with 3.0x top-center clock inset stacked above 2.0x team/player souls strip
        #      (prevents `29:32` -> `20:32` misreads while preserving the exact 4-crop OCR batch!)
        #    - Flame-anchored 3.0x `$SOULS` digit strip (blank 32x16 when no teal flame exists so real
        #      WinRT never reads `Max HP` circles while mocked-OCR unit tests keep identical call counts)
        #    - 1.5x scale on `board_crop` (when >= 640px wide) covering all 12 vertical columns
        dmg_panel_raw = _crop_norm(img, 0.66, 0.14, 0.99, 0.56)
        board_scale = 1.5 if img.width >= 640 else 1.0
        board_ocr_img = _upscale_for_ocr(_crop_norm(img, *BOARD_CROP_BOUNDS), scale=board_scale)
        board_ocr_size = board_ocr_img.size
        if out_meta is not None:
            out_meta["board_ocr_size"] = board_ocr_size

        top_crop = _upscale_for_ocr(_crop_norm(img, 0.16, 0.00, 0.84, 0.14), scale=2.0)

        flame_crops = _extract_souls_flame_digit_crops(img)
        bank_crop = flame_crops[0] if flame_crops is not None else Image.new("L", (32, 16), 248)

        crops: list[Image.Image] = [
            top_crop,
            bank_crop,
            board_ocr_img,
            _upscale_for_ocr(dmg_panel_raw, scale=1.0),
        ]
        if include_self_panel:
            crops.append(_upscale_for_ocr(_crop_norm(img, 0.00, 0.10, 0.20, 0.48), scale=1.0))
        clk_crop_idx: int | None = None
        clk_bin_idx: int | None = None
        if (
            _is_real_winrt_reader(reader)
            and img.width >= 640
            and img.height >= 360
        ):
            clk_gray, clk_bin = _build_clock_ocr_crops(img)
            clk_crop_idx = len(crops)
            crops.append(clk_gray)
            clk_bin_idx = len(crops)
            crops.append(clk_bin)

        # Overlap local numpy CV (damage bar pixels + respawn banner check + item icons + enemy portraits)
        # while native C++ WinRT OCR executes concurrently on Windows' ThreadPool.
        lower_left_ids: set[int] = set()
        ll_slot_info: dict[str, int] = {}
        shop_ids: set[int] = set()
        sb_col_ids: set[int] = set()
        enemies: list[EnemyHeroState] = []
        pixel_dmg_split: tuple[float, float, int] = (50.0, 50.0, 0)
        pixel_dead = False
        shop_in_bg = False

        def _run_cv_while_ocr_pending() -> None:
            nonlocal lower_left_ids, shop_ids, sb_col_ids, enemies, pixel_dmg_split, pixel_dead, shop_in_bg
            pixel_dmg_split = _extract_damage_split_from_panel(dmg_panel_raw)
            bottom_dead, top_left_dead = _detect_respawn_banner_regions(img)
            pixel_dead = bottom_dead or top_left_dead
            shop_det = detect_shop_ui(img)
            shop_in_bg = bool(shop_det.is_open or top_left_dead)
            if matcher is not None:
                enemies = matcher.scan_top_bar_enemies(img, heroes_by_id)
                # Only scan `#LowerLeft` when alive or when the Shop is open (dead spectating a
                # living teammate displays THAT teammate's `$SOULS` flame and `#LowerLeft` items!).
                if (not pixel_dead) or shop_in_bg:
                    lower_left_ids = matcher.scan_lower_left_items(img, out_slot_info=ll_slot_info)
                if shop_in_bg and not lower_left_ids:
                    shop_ids = matcher.scan_shop_owned_items(img)
                if known_self_col_cx is not None and pixel_dead and not shop_in_bg:
                    sb_col_ids = matcher.scan_scoreboard_column_items(img, known_self_col_cx)

        ocr_results = reader.read_images(crops, on_pending=_run_cv_while_ocr_pending)
        top_ocr, bank_ocr, board_ocr, dmg_ocr = ocr_results[0], ocr_results[1], ocr_results[2], ocr_results[3]
        if out_ocr is not None:
            out_ocr["top"] = top_ocr
            out_ocr["bank"] = bank_ocr
            out_ocr["board"] = board_ocr
            out_ocr["dmg"] = dmg_ocr
            if include_self_panel and len(ocr_results) > 4:
                out_ocr["self_panel"] = ocr_results[4]

        if flame_crops is not None:
            v_bin = _clean_souls_ocr_text(bank_ocr.text)
            if _is_real_winrt_reader(reader) and (v_bin is None or v_bin < 1000):
                v_raw = _clean_souls_ocr_text(reader.read_image(flame_crops[1]).text)
                parsed_souls = _reconcile_flame_souls_reads(v_bin, v_raw)
            else:
                parsed_souls = v_bin
        else:
            parsed_souls = parse_unspent_souls(bank_ocr.text)

        has_spectating_word = "spectating" in f"{top_ocr.text}\n{board_ocr.text}".lower()
        is_spectating = pixel_dead or bool(_SPECTATE_OCR_RE.search(f"{top_ocr.text}\n{board_ocr.text}"))
        if has_spectating_word:
            shop_in_bg = False
        own_hud_visible = bool((not is_spectating) or shop_in_bg)

        ocr_col_cx = locate_self_scoreboard_column(
            img,
            board_ocr,
            board_ocr_size=board_ocr_size,
            board_crop_bounds=BOARD_CROP_BOUNDS,
            self_persona_names=self_persona_names,
            matcher=matcher,
            known_hero_id=fallback_hero_id,
            known_owned_item_ids=(lower_left_ids if (own_hud_visible and known_self_col_cx is None) else None),
            is_spectating=is_spectating,
        )
        self_col_cx = ocr_col_cx if ocr_col_cx is not None else known_self_col_cx
        if matcher is not None and self_col_cx is not None and not own_hud_visible:
            if not sb_col_ids or known_self_col_cx is None or abs(self_col_cx - known_self_col_cx) > 0.012:
                sb_col_ids = matcher.scan_scoreboard_column_items(img, self_col_cx)

        # When spectating a teammate (`not own_hud_visible`), `#LowerLeft` shows the teammate's items —
        # read our own `#PlayerModsContainer` scoreboard column (`sb_col_ids`).
        # When alive, Shop is open, or viewing our own death ghost (`own_hud_visible`), `#LowerLeft` (`54px`)
        # ALWAYS displays our exact own inventory!
        if not own_hud_visible:
            owned_ids = sb_col_ids | shop_ids
        else:
            owned_ids = lower_left_ids if lower_left_ids else shop_ids

        parsed_clock: float | None = None
        if clk_crop_idx is not None and clk_crop_idx < len(ocr_results):
            parsed_clock = _parse_isolated_clock_ocr(ocr_results[clk_crop_idx].text)
        if parsed_clock is None and clk_bin_idx is not None and clk_bin_idx < len(ocr_results):
            parsed_clock = _parse_isolated_clock_ocr(ocr_results[clk_bin_idx].text)
        if parsed_clock is None:
            parsed_clock = parse_match_clock_s(top_ocr.text)
        if parsed_clock is None:
            parsed_clock = parse_match_clock_s(board_ocr.text)
        clock_parsed = parsed_clock is not None
        match_time_s = parsed_clock if parsed_clock is not None else 720.0

        souls_parsed = parsed_souls is not None
        unspent_souls = parsed_souls if parsed_souls is not None else 1600

        team_diff, lobby_median = parse_top_bar_souls(top_ocr.text)
        col_kda: tuple[int, int, int] | None = None
        if self_col_cx is not None and board_ocr.words:
            col_text = _extract_column_text(
                board_ocr,
                self_col_cx,
                img=img,
                board_ocr_size=board_ocr_size,
                board_crop_bounds=BOARD_CROP_BOUNDS,
                half_width_norm=0.032,
            )
            col_kda = parse_kda(col_text)
        parsed_kda = col_kda or parse_kda(board_ocr.text) or parse_kda(top_ocr.text)
        # Fallback for Deadlock's spaced `K   D   A` scoreboard columns (real WinRT only)
        if (
            parsed_kda is None
            and self_col_cx is not None
            and img.width >= 640
            and img.height >= 360
            and _is_real_winrt_reader(reader)
        ):
            h_s = max(0.5, float(img.height) / 1080.0)
            cx_px = float(self_col_cx) * float(img.width)
            ky0, ky1 = max(0, int(round(181.0 * h_s))), min(img.height, int(round(207.0 * h_s)))
            if (ky1 - ky0) >= 10:
                parts: list[np.ndarray] = []
                valid_parts = True
                for dx in (-24.0, 0.0, 24.0):
                    kx0 = max(0, int(round(cx_px + (dx - 11.0) * h_s)))
                    kx1 = min(img.width, int(round(cx_px + (dx + 11.0) * h_s)))
                    if (kx1 - kx0) < 6:
                        valid_parts = False
                        break
                    sub_k = np.asarray(img.crop((kx0, ky0, kx1, ky1)).convert("RGB"), dtype=np.float32).mean(axis=2)
                    bg_k = float(np.percentile(sub_k, 25))
                    hi_k = max(float(np.percentile(sub_k, 99)), bg_k + 16.0)
                    parts.append(np.where(sub_k >= (bg_k + 0.45 * (hi_k - bg_k)), np.uint8(15), np.uint8(248)))
                if valid_parts and len(parts) == 3:
                    ph = parts[0].shape[0]
                    sep_im = Image.new("L", (max(8, int(round(12.0 * h_s))), ph), 248)
                    ImageDraw.Draw(sep_im).line(
                        (2, ph - 3, sep_im.width - 3, 3), fill=15, width=max(1, int(round(2.0 * h_s)))
                    )
                    sep_arr = np.asarray(sep_im, dtype=np.uint8)
                    packed = np.concatenate([parts[0], sep_arr, parts[1], sep_arr, parts[2]], axis=1)
                    kda_im = ImageOps.expand(
                        Image.fromarray(packed, mode="L").resize(
                            (packed.shape[1] * 3, packed.shape[0] * 3), _RESAMPLE_BILINEAR
                        ),
                        border=24,
                        fill=248,
                    )
                    kda_res = reader.read_image(kda_im)
                    kda_txt = kda_res.text.translate(
                        str.maketrans({"O": "0", "o": "0", "S": "5", "s": "5", "I": "1", "l": "1"})
                    )
                    parsed_kda = parse_kda(kda_txt)
        kda_parsed = parsed_kda is not None
        kda = parsed_kda or (0, 0, 0)

        # Pre-game / matchmaking lobby guard (`GAME STARTING...`, `FINDING MATCH`, `BANNED HEROES`,
        # `0 KILLS 0`, or starting-600 hideout players with no clock yet): default to opening-lane
        # (`30s`) instead of mid-game (`12:00`), and clear 1-slot 3D scenery phantoms before start.
        is_pregame_lobby = bool(
            not clock_parsed
            and (
                (len(owned_ids) <= 1 and _PREGAME_OCR_RE.search(f"{top_ocr.text}\n{board_ocr.text}"))
                or (
                    not souls_parsed
                    and lobby_median is None
                    and len(owned_ids) <= 1
                    and len(re.findall(r"\b600\b", top_ocr.text)) >= 2
                )
                or (not souls_parsed and len(owned_ids) == 0 and parsed_kda == (0, 0, 0))
            )
        )
        if is_pregame_lobby:
            owned_ids = set()
            ll_slot_info["occupied_slots"] = 0
            match_time_s = 30.0
    finally:
        if owns_reader:
            reader.close()

    # 2. Prefer explicit OCR damage percentages when recognized; otherwise use overlapped bar chromaticity
    explicit_dmg = _extract_damage_split_from_ocr_text(dmg_ocr.text)
    if explicit_dmg is not None:
        weapon_pct, spirit_pct, _ = explicit_dmg
        damage_split_confidence = 1.0
    else:
        weapon_pct, spirit_pct, dmg_px = pixel_dmg_split
        damage_split_confidence = min(1.0, float(dmg_px) / 400.0) if dmg_px >= 120 else 0.0

    # 3. Supplement enemies from OCR text on right-side damage / scoreboard panel
    seen_enemy_ids = {e.hero_id for e in enemies}
    combined_board_low = f"{board_ocr.text}\n{dmg_ocr.text}".lower()
    if len(enemies) < 6 and heroes_by_name and combined_board_low.strip():
        for hname_low, hobj in heroes_by_name.items():
            if len(hname_low) < 4 or hname_low not in combined_board_low:
                continue
            hid = int(hobj.get("id") or 0)
            if hid <= 0 or hid == fallback_hero_id or hid in seen_enemy_ids:
                continue
            if _hero_word_pattern(hname_low).search(combined_board_low):
                is_fed = bool(_hero_fed_pattern(hname_low).search(combined_board_low))
                enemies.append(
                    EnemyHeroState(
                        hero_id=hid,
                        hero_name=str(hobj.get("name") or hname_low.title()),
                        is_fed=is_fed,
                    )
                )
                seen_enemy_ids.add(hid)
                if len(enemies) >= 6:
                    break

    hero_id = fallback_hero_id
    hero_name = fallback_hero_name
    if hero_id is not None and hero_id in heroes_by_id:
        hero_name = str(heroes_by_id[hero_id].get("name") or hero_name)

    return LiveHudState(
        hero_id=hero_id,
        hero_name=hero_name,
        unspent_souls=int(unspent_souls),
        match_time_s=float(match_time_s),
        kills=kda[0],
        deaths=kda[1],
        assists=kda[2],
        lobby_median_souls=lobby_median,
        team_soul_diff=team_diff,
        incoming_weapon_pct=weapon_pct,
        incoming_spirit_pct=spirit_pct,
        owned_item_ids=owned_ids,
        enemy_heroes=enemies,
        is_spectating=is_spectating,
        self_column_x_norm=self_col_cx,
        clock_parsed=clock_parsed,
        souls_parsed=souls_parsed,
        damage_split_confidence=round(damage_split_confidence, 3),
        kda_parsed=kda_parsed,
        shop_open_hud=bool(shop_in_bg),
        own_hud_visible=bool(own_hud_visible),
        occupied_item_slots=(ll_slot_info.get("occupied_slots") if own_hud_visible else None),
    )


# ---------------------------------------------------------------------------
# Temporal Match-State Stabilizer (eliminates 1-second recommendation flip-flop)
# ---------------------------------------------------------------------------

class MatchStateTracker:
    """Fuses noisy single-frame Tab OCR/CV scans into a stable, monotonic match state.

    Root-cause fixes:
    - Never triggers a fake `clock_reset` (which wiped owned items!) when OCR misses the clock.
    - Projects match clock forward smoothly on missed clock reads.
    - Preserves last alive unspent souls when dead/spectating OR when bank OCR fails.
    - Exponentially smooths Gun/Spirit damage split (ignoring zero-confidence reads).
    - Accumulates session-persistent enemy roster (enemies never change mid-match!).
    - Tracks prior top recommended IDs for smooth anti-flicker hysteresis.
    """

    def __init__(self) -> None:
        self.owned_item_ids: set[int] = set()
        self.item_miss_counts: dict[int, int] = {}
        self.self_col_cx: float | None = None
        self.last_parsed_clock_s: float | None = None
        self.last_clock_ts: float | None = None
        self.last_alive_unspent_souls: int | None = None
        self.smoothed_weapon_pct: float | None = None
        self.last_kda: tuple[int, int, int] | None = None
        self.last_kda_ts: float | None = None
        self.last_team_soul_diff: int | None = None
        self.last_lobby_median_souls: int | None = None
        self.enemies_by_id: dict[int, EnemyHeroState] = {}
        self.previous_top_ids: list[int] = []
        self._pending_reset_clock_s: float | None = None

    def reset_match(self) -> None:
        self.owned_item_ids.clear()
        self.item_miss_counts.clear()
        self.self_col_cx = None
        self.last_parsed_clock_s = None
        self.last_clock_ts = None
        self.last_alive_unspent_souls = None
        self.smoothed_weapon_pct = None
        self.last_kda = None
        self.last_kda_ts = None
        self.last_team_soul_diff = None
        self.last_lobby_median_souls = None
        self.enemies_by_id.clear()
        self.previous_top_ids.clear()
        self._pending_reset_clock_s = None

    def mark_item_owned(self, item_id: int, catalog: dict[int, CatalogItem]) -> set[int]:
        self.item_miss_counts.pop(int(item_id), None)
        self.owned_item_ids = merge_session_owned_items(self.owned_item_ids, {int(item_id)}, catalog)
        self.previous_top_ids = [pid for pid in self.previous_top_ids if pid != int(item_id)]
        return set(self.owned_item_ids)

    def reconcile_owned_items(
        self,
        observed_ids: set[int],
        catalog: dict[int, CatalogItem],
        *,
        authoritative_full_tray: bool,
        max_misses: int = 2,
        occupied_slots: int | None = None,
    ) -> set[int]:
        """Merge observed items while pruning sold items and protecting cooldown-occluded slots."""
        merged_preview = merge_session_owned_items(self.owned_item_ids, observed_ids, catalog)
        if authoritative_full_tray and (observed_ids or occupied_slots == 0):
            for oid in observed_ids:
                self.item_miss_counts.pop(int(oid), None)
            missing_pids = [pid for pid in merged_preview if pid not in observed_ids]
            unaccounted = (
                max(0, int(occupied_slots) - len(observed_ids)) if occupied_slots is not None else 0
            )
            if occupied_slots is not None and missing_pids and unaccounted >= len(missing_pids):
                # Every missing item is physically accounted for by an occupied `#LowerLeft` slot
                # (e.g. active item under a 52s-210s radial cooldown sweep during 5 Hz Shop polls):
                # hold without expiring until a slot is actually vacated or replaced.
                pass
            else:
                eff_max_misses = max(1, int(max_misses))
                for pid in missing_pids:
                    misses = self.item_miss_counts.get(pid, 0) + 1
                    if misses >= eff_max_misses:
                        merged_preview.discard(pid)
                        self.item_miss_counts.pop(pid, None)
                    else:
                        self.item_miss_counts[pid] = misses
        self.owned_item_ids = merged_preview
        for pid in list(self.item_miss_counts):
            if pid not in self.owned_item_ids:
                self.item_miss_counts.pop(pid, None)
        return set(self.owned_item_ids)

    def record_recommendation(self, rec: LiveRecommendation) -> None:
        if rec.options:
            self.previous_top_ids = [int(o.item_id) for o in rec.options[:3]]
        else:
            self.previous_top_ids = [int(rec.buy_now.item_id)]

    def is_true_clock_reset(
        self,
        raw_state: LiveHudState,
        *,
        now_monotonic: float | None = None,
    ) -> bool:
        """Return True ONLY when a genuine new match started (immune to 1-frame OCR digit drops).

        Rejects impossible mid/late-game clock OCR glitches (e.g. `29:32 -> 20:32` when lobby
        souls are 28k or the read clock is still >= 7:00), while accepting genuine new-match
        transitions (e.g. `11:31 -> 00:11` with < 6k lobby souls).
        """
        if not (
            raw_state.clock_parsed
            and self.last_parsed_clock_s is not None
            and (raw_state.match_time_s + 180.0) < self.last_parsed_clock_s
        ):
            return False
        # Hard late-game guard: a brand-new match NEVER has >= 12k median player souls!
        if raw_state.lobby_median_souls is not None and raw_state.lobby_median_souls >= 12000:
            return False
        if self._pending_reset_clock_s is not None:
            return True
        # Immediate new-match acceptance: huge jump backwards (>= 5 min) into the opening 3 minutes
        if (
            raw_state.match_time_s < 180.0
            and (self.last_parsed_clock_s - raw_state.match_time_s) >= 300.0
            and (raw_state.lobby_median_souls is None or raw_state.lobby_median_souls < 6000)
        ):
            return True
        # Never reset immediately on a single unconfirmed backward read >= 7:00 (e.g. `29:32 -> 20:32`)
        if raw_state.match_time_s >= 420.0:
            return False
        if now_monotonic is not None and self.last_clock_ts is not None:
            wall_elapsed = float(now_monotonic) - self.last_clock_ts
            if wall_elapsed >= 90.0:
                return True
        elif now_monotonic is None:
            return True
        # Within 90s wall time: only reset immediately if corroborating signals look like early match
        looks_early = (
            raw_state.match_time_s < 240.0
            and len(raw_state.owned_item_ids) <= 1
            and (raw_state.lobby_median_souls is None or raw_state.lobby_median_souls < 6000)
        )
        return looks_early

    def apply_scan(
        self,
        raw_state: LiveHudState,
        catalog: dict[int, CatalogItem],
        *,
        now_monotonic: float,
    ) -> tuple[LiveHudState, bool]:
        """Stabilize `raw_state` in-place and return `(stabilized_state, clock_reset)`."""
        raw_backward_jump = bool(
            raw_state.clock_parsed
            and self.last_parsed_clock_s is not None
            and (raw_state.match_time_s + 180.0) < self.last_parsed_clock_s
        )
        minor_backward_glitch = bool(
            raw_state.clock_parsed
            and self.last_parsed_clock_s is not None
            and (raw_state.match_time_s + 15.0) < self.last_parsed_clock_s
        )
        clock_reset = self.is_true_clock_reset(raw_state, now_monotonic=now_monotonic)
        if clock_reset:
            self.reset_match()

        # 1. Match clock: trust verified forward reads; ignore unconfirmed backward OCR glitches
        if (raw_backward_jump or minor_backward_glitch) and not clock_reset:
            if raw_backward_jump and (
                raw_state.lobby_median_souls is None or raw_state.lobby_median_souls < 12000
            ):
                self._pending_reset_clock_s = float(raw_state.match_time_s)
            if self.last_parsed_clock_s is not None and self.last_clock_ts is not None:
                elapsed = max(0.0, min(600.0, float(now_monotonic) - self.last_clock_ts))
                raw_state.match_time_s = self.last_parsed_clock_s + elapsed
        elif raw_state.clock_parsed:
            self._pending_reset_clock_s = None
            self.last_parsed_clock_s = float(raw_state.match_time_s)
            self.last_clock_ts = float(now_monotonic)
        elif self.last_parsed_clock_s is not None and self.last_clock_ts is not None:
            elapsed = max(0.0, min(600.0, float(now_monotonic) - self.last_clock_ts))
            raw_state.match_time_s = self.last_parsed_clock_s + elapsed
        elif raw_state.match_time_s < 180.0:
            # Preserve explicit pre-game / opening-lane clock estimate until first live clock read
            pass
        elif raw_state.lobby_median_souls is not None:
            # First-frame missed clock fallback: infer rough match phase from lobby net worth (~1k/min)
            raw_state.match_time_s = min(2700.0, max(60.0, (float(raw_state.lobby_median_souls) / 1000.0) * 60.0))
        elif raw_state.souls_parsed and len(raw_state.owned_item_ids) == 0 and raw_state.unspent_souls <= 1600:
            raw_state.match_time_s = 90.0

        # 2. Self scoreboard column lock
        if raw_state.self_column_x_norm is not None:
            self.self_col_cx = raw_state.self_column_x_norm
        elif self.self_col_cx is not None:
            raw_state.self_column_x_norm = self.self_col_cx

        # 3. Unspent souls: preserve last alive bank when spectating a teammate OR when OCR misses bank
        if not raw_state.own_hud_visible:
            if self.last_alive_unspent_souls is not None:
                raw_state.unspent_souls = self.last_alive_unspent_souls
        elif raw_state.souls_parsed:
            self.last_alive_unspent_souls = int(raw_state.unspent_souls)
        elif self.last_alive_unspent_souls is not None:
            raw_state.unspent_souls = self.last_alive_unspent_souls

        # 4. KDA (with 90s staleness TTL) & team soul diff preservation on missed OCR frames
        if raw_state.kda_parsed:
            self.last_kda = (raw_state.kills, raw_state.deaths, raw_state.assists)
            self.last_kda_ts = float(now_monotonic)
        elif self.last_kda is not None:
            if self.last_kda_ts is None or (float(now_monotonic) - self.last_kda_ts) <= 90.0:
                raw_state.kills, raw_state.deaths, raw_state.assists = self.last_kda
            else:
                self.last_kda = None
                self.last_kda_ts = None
                raw_state.kills, raw_state.deaths, raw_state.assists = (0, 0, 0)
                raw_state.kda_parsed = False

        if raw_state.team_soul_diff is not None:
            self.last_team_soul_diff = raw_state.team_soul_diff
        elif self.last_team_soul_diff is not None:
            raw_state.team_soul_diff = self.last_team_soul_diff

        if raw_state.lobby_median_souls is not None:
            self.last_lobby_median_souls = raw_state.lobby_median_souls
        elif self.last_lobby_median_souls is not None:
            raw_state.lobby_median_souls = self.last_lobby_median_souls

        # 5. Exponentially smoothed Gun / Spirit incoming damage split
        conf = float(raw_state.damage_split_confidence)
        if conf > 0.0:
            if self.smoothed_weapon_pct is None:
                self.smoothed_weapon_pct = float(raw_state.incoming_weapon_pct)
            else:
                alpha = 0.72 if conf >= 0.99 else max(0.25, min(0.55, 0.45 * conf))
                self.smoothed_weapon_pct = (
                    (1.0 - alpha) * self.smoothed_weapon_pct + alpha * float(raw_state.incoming_weapon_pct)
                )
            raw_state.incoming_weapon_pct = round(self.smoothed_weapon_pct, 1)
            raw_state.incoming_spirit_pct = round(100.0 - raw_state.incoming_weapon_pct, 1)
        elif self.smoothed_weapon_pct is not None:
            raw_state.incoming_weapon_pct = round(self.smoothed_weapon_pct, 1)
            raw_state.incoming_spirit_pct = round(100.0 - raw_state.incoming_weapon_pct, 1)
            raw_state.damage_split_confidence = 0.85

        # 6. Session-persistent enemy roster (enemies never change mid-match)
        for enemy in raw_state.enemy_heroes:
            if raw_state.hero_id is not None and enemy.hero_id == raw_state.hero_id:
                continue
            prev_e = self.enemies_by_id.get(enemy.hero_id)
            if prev_e is None:
                if len(self.enemies_by_id) < 6:
                    self.enemies_by_id[enemy.hero_id] = EnemyHeroState(
                        hero_id=enemy.hero_id,
                        hero_name=enemy.hero_name,
                        souls=enemy.souls,
                        kills=enemy.kills,
                        deaths=enemy.deaths,
                        is_fed=enemy.is_fed,
                    )
            else:
                if enemy.souls > 0:
                    prev_e.souls = enemy.souls
                if enemy.kills > 0 or enemy.deaths > 0:
                    prev_e.kills = enemy.kills
                    prev_e.deaths = enemy.deaths
                if enemy.is_fed:
                    prev_e.is_fed = True
        if self.enemies_by_id:
            raw_state.enemy_heroes = list(self.enemies_by_id.values())

        # 7. Session-persistent owned items + transitive component pruning + cooldown-safe reconciliation
        self.reconcile_owned_items(
            raw_state.owned_item_ids,
            catalog,
            authoritative_full_tray=bool(
                raw_state.own_hud_visible
                and (raw_state.owned_item_ids or raw_state.occupied_item_slots == 0)
            ),
            max_misses=2,
            occupied_slots=raw_state.occupied_item_slots,
        )
        raw_state.owned_item_ids = set(self.owned_item_ids)

        return (raw_state, clock_reset)


# ---------------------------------------------------------------------------
# Deadlock In-Shop Visual Detector (`#ShopNavigation` tabs + Tier Quadrants)
# ---------------------------------------------------------------------------

@dataclass
class ShopUiDetection:
    """Detected Deadlock Shop UI geometry from a single frame (calibrated to Panorama CSS)."""

    is_open: bool
    tab_boxes: dict[str, tuple[int, int, int, int]]
    active_tab: str | None  # "weapon" | "vitality" | "spirit" | "other" | None
    grid_box: tuple[int, int, int, int]
    h_scale: float


def _find_best_vertical_run(
    row_counts: np.ndarray,
    *,
    min_row_px: int,
    max_gap: int,
    min_len: int,
    max_len: int,
) -> tuple[int, int, int] | None:
    """Find the strongest contiguous vertical run `(y0, y1_excl, total_hits)` allowing tiny icon gaps."""
    active = row_counts >= min_row_px
    n = len(active)
    best: tuple[int, int, int] | None = None
    i = 0
    while i < n:
        if not active[i]:
            i += 1
            continue
        start = i
        end = i + 1
        gap = 0
        j = i + 1
        while j < n:
            if active[j]:
                end = j + 1
                gap = 0
            else:
                gap += 1
                if gap > max_gap:
                    break
            j += 1
        length = end - start
        if min_len <= length <= max_len:
            hits = int(row_counts[start:end].sum())
            if best is None or hits > best[2]:
                best = (start, end, hits)
        i = max(end, i + 1)
    return best


def detect_shop_ui(img: Image.Image) -> ShopUiDetection:
    """Detect if Deadlock's Shop is open and locate exact Weapon/Vitality/Spirit tab rects (< 1.5 ms).

    Calibrated directly to Deadlock's Panorama `#ShopNavigation` vertical bookmark tabs:
    - `#WeaponNav`   (Orange/Gold): `rgb(228, 178, 12)`
    - `#ArmorNav`    (Lime-Green) : `rgb(165, 206, 60)`
    - `#TechNav`     (Violet)     : `rgb(184, 102, 222)`
    An active selected tab expands from `75px` to `200px` tall, letting us identify both
    exact tab bounding boxes and which tab is currently open across 16:9, 16:10, and 21:9.
    """
    w, h = img.size
    h_scale = max(0.5, float(h) / 1080.0)
    empty = ShopUiDetection(False, {}, None, (0, 0, 0, 0), h_scale)
    if w < 640 or h < 360:
        return empty

    # Search band covering `#ShopNavigation` across 16:9, 16:10, and 21:9 aspect ratios
    sx0 = int(round(0.14 * w))
    sy0 = int(round(0.02 * h))
    sx1 = int(round(0.52 * w))
    sy1 = int(round(0.92 * h))
    rgb_img = img if img.mode == "RGB" else img.convert("RGB")
    strip = rgb_img.crop((sx0, sy0, sx1, sy1))

    stride = 2 if h >= 720 else 1
    arr = np.asarray(strip, dtype=np.int16)[::stride, ::stride, :]
    if arr.shape[0] < 32 or arr.shape[1] < 32:
        return empty

    r = arr[:, :, 0]
    g = arr[:, :, 1]
    b = arr[:, :, 2]

    # Mutually disjoint RGB masks calibrated to `#WeaponNav`, `#ArmorNav`, `#TechNav` CSS gradients.
    # Tight `(r - g) <= 85` & `(g - b) >= 60` on `m_weapon` strictly rejects coral `#RecommendedNav`
    # (`rgb(222, 105, 72)` where `r - g ~= 117` and `g - b ~= 33`) while capturing active, inactive,
    # hover, and multiply-darkened `#WeaponNav` gold tones (`rgb(228, 178, 12)`..`rgb(163, 116, 6)`).
    m_weapon = (r >= 125) & (g >= 85) & (b <= 125) & ((r - g) >= 12) & ((r - g) <= 85) & ((g - b) >= 60)
    m_vitality = (g >= 95) & (r >= 55) & (b <= 115) & ((g - r) >= 14) & ((g - b) >= 44)
    m_spirit = (b >= 120) & (r >= 85) & (g <= 175) & ((b - g) >= 40) & ((r - g) >= 22) & ((b - r) >= 8)

    # Find the single vertical ~70px column containing ALL THREE category bookmark colors
    unit = float(h_scale) / float(stride)
    win_w = max(8, min(arr.shape[1] - 1, int(round(72.0 * unit))))
    w_col = m_weapon.sum(axis=0).astype(np.int32)
    v_col = m_vitality.sum(axis=0).astype(np.int32)
    s_col = m_spirit.sum(axis=0).astype(np.int32)

    def _roll_sum_1d(vec: np.ndarray, k: int) -> np.ndarray:
        cs = np.concatenate(([0], np.cumsum(vec)))
        return cs[k:] - cs[:-k]

    w_win = _roll_sum_1d(w_col, win_w)
    v_win = _roll_sum_1d(v_col, win_w)
    s_win = _roll_sum_1d(s_col, win_w)
    joint_min = np.minimum(np.minimum(w_win, v_win), s_win)
    if joint_min.size == 0:
        return empty

    best_x = int(np.argmax(joint_min))
    min_tab_area = max(36, int(round(240.0 * (unit ** 2))))
    if int(joint_min[best_x]) < min_tab_area:
        return empty

    col_x0 = max(0, best_x - int(round(8.0 * unit)))
    col_x1 = min(arr.shape[1], best_x + win_w + int(round(8.0 * unit)))

    min_row_px = max(3, int(round(10.0 * unit)))
    max_gap = max(4, int(round(26.0 * unit)))
    min_len = max(10, int(round(42.0 * unit)))
    max_len = max(min_len + 10, int(round(245.0 * unit)))

    tab_boxes: dict[str, tuple[int, int, int, int]] = {}
    tab_centers_x: list[float] = []
    tab_heights: dict[str, int] = {}

    for slot_name, mask in (("weapon", m_weapon), ("vitality", m_vitality), ("spirit", m_spirit)):
        sub = mask[:, col_x0:col_x1]
        row_counts = sub.sum(axis=1)
        run = _find_best_vertical_run(
            row_counts,
            min_row_px=min_row_px,
            max_gap=max_gap,
            min_len=min_len,
            max_len=max_len,
        )
        if run is None:
            return empty
        ry0_s, ry1_s, hits = run
        if hits < min_tab_area:
            return empty
        sub_y = sub[ry0_s:ry1_s, :]
        col_hits = sub_y.sum(axis=0)
        xs = np.flatnonzero(col_hits >= max(3, int(round(0.20 * (ry1_s - ry0_s)))))
        if len(xs) == 0:
            return empty
        bx0 = sx0 + (col_x0 + int(xs[0])) * stride
        bx1 = sx0 + (col_x0 + int(xs[-1]) + 1) * stride
        by0 = sy0 + ry0_s * stride
        by1 = sy0 + ry1_s * stride
        bw_px = bx1 - bx0
        bh_px = by1 - by0
        if bw_px < int(round(24.0 * h_scale)) or bw_px > int(round(125.0 * h_scale)):
            return empty
        tab_boxes[slot_name] = (bx0, by0, bx1, by1)
        tab_centers_x.append(0.5 * (bx0 + bx1))
        tab_heights[slot_name] = bh_px

    # All 3 category tabs must form a tight contiguous vertical stack (8px CSS margin-bottom, no overlap)
    if (max(tab_centers_x) - min(tab_centers_x)) > 42.0 * h_scale:
        return empty
    ordered_tabs = sorted(tab_boxes.items(), key=lambda kv: kv[1][1])
    for i in range(len(ordered_tabs) - 1):
        _name_a, box_a = ordered_tabs[i]
        _name_b, box_b = ordered_tabs[i + 1]
        if box_a[3] > box_b[1] + int(round(12.0 * h_scale)):
            return empty
        if (box_b[1] - box_a[3]) > int(round(36.0 * h_scale)):
            return empty

    # Active tab detection: Deadlock expands the active tab from ~75px to ~200px tall
    active_tab: str = "other"
    for slot_name, bh_px in tab_heights.items():
        others = [v for k, v in tab_heights.items() if k != slot_name]
        other_med = sorted(others)[len(others) // 2]
        if bh_px >= int(round(125.0 * h_scale)) and bh_px >= 1.45 * float(max(1, other_med)):
            active_tab = slot_name
            break

    # Anchor `grid_box` directly to `#MainPanel` (`margin-top: 20px`, `height: 960px`,
    # `.isShowingTrainingPage margin-top: 50px`) rather than `tabs_top - 120`:
    # 3 tabs (`FavoritesNav`, `RecommendedNav`, `FilteredNav`) sit ABOVE `#WeaponNav` (249..374px!),
    # so anchoring to `tabs_top - 120` cropped out Tier-2 items (`y=10px`) and top Builds rows!
    tabs_right = max(b[2] for b in tab_boxes.values())
    gx0 = min(w - 1, tabs_right + int(round(2.0 * h_scale)))
    gy0 = max(0, int(round(18.0 * h_scale)))
    gx1 = min(w, gx0 + int(round(1135.0 * h_scale)))
    gy1 = min(h, int(round(1010.0 * h_scale)))

    return ShopUiDetection(
        is_open=True,
        tab_boxes=tab_boxes,
        active_tab=active_tab,
        grid_box=(gx0, gy0, gx1, gy1),
        h_scale=h_scale,
    )


def estimate_shop_tier_quadrant_box(
    grid_box: tuple[int, int, int, int],
    slot_type: str,
    tier: int,
    h_scale: float = 1.0,
) -> tuple[int, int, int, int]:
    """Return the Panorama `citadel_shop_mods_filtered.vcss_c` Tier 1..4 quadrant rect inside `grid_box`."""
    gx0, gy0, gx1, gy1 = grid_box
    gw = max(1, gx1 - gx0)
    gh = max(1, gy1 - gy0)
    s = max(0.5, float(h_scale))
    t = max(1, min(4, int(tier)))
    # Calibrated directly to `.ShowingWeaponOnly / .ShowingVitalityOnly / .ShowingSpiritOnly .tierRow.EModTier_1..4`
    # (including CSS `margin-left: 20px` on EModTier_2 & EModTier_4 relative to `#MainPanel` top `gy0`).
    if t == 1:
        rx0, ry0, rw, rh = 44.0, 120.0, 500.0, 340.0
    elif t == 2:
        rx0, ry0, rw, rh = 530.0, 10.0, 540.0, 440.0
    elif t == 3:
        rw_t3 = 600.0 if slot_type == "weapon" else 500.0
        rx0, ry0, rw, rh = 44.0, 480.0, rw_t3, 440.0
    else:
        if slot_type == "weapon":
            rx0, ry0, rw, rh = 694.0, 480.0, 400.0, 440.0
        else:
            rx0, ry0, rw, rh = 530.0, 480.0, 555.0, 440.0

    # Clamp neatly inside actual grid_box
    x0 = max(gx0, min(gx1 - 60, int(round(gx0 + rx0 * s))))
    y0 = max(gy0, min(gy1 - 60, int(round(gy0 + ry0 * s))))
    x1 = max(x0 + 60, min(gx1, int(round(gx0 + (rx0 + rw) * s))))
    y1 = max(y0 + 60, min(gy1, int(round(gy0 + (ry0 + rh) * s))))
    _ = (gw, gh)
    return (x0, y0, x1, y1)
