"""FFmpeg first-person video contact-sheet & 1:1 HUD micro-strip slicer + Source 2 replay .cfg helper."""

from __future__ import annotations

import io
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from PIL import Image, ImageDraw

from deadlock.contact_sheets import (
    BG_CANVAS,
    BG_HEADER,
    BG_PANEL,
    BORDER_STRONG,
    BORDER_SUBTLE,
    COLOR_ALLY,
    COLOR_AMBER,
    COLOR_ENEMY,
    COLOR_RED,
    COLOR_TARGET,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    draw_centered_text,
    draw_pill,
    format_match_time,
    load_font,
    measure_text,
    truncate_text,
)
from deadlock.contracts import KeyMoment

DEFAULT_FFMPEG_FALLBACK = Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe")
VIDEO_SHEET_SIZE: tuple[int, int] = (1920, 1080)

# Native 1920x1080 Deadlock HUD crop boxes (x0, y0, x1, y1) extracted at 1:1 pixels
HUD_CROSSHAIR_STAMINA_BOX: tuple[int, int, int, int] = (760, 420, 1160, 700)  # 400 x 280
HUD_HEALTH_BOTTOM_LEFT_BOX: tuple[int, int, int, int] = (20, 900, 420, 1080)  # 400 x 180
HUD_ACTIVES_BOTTOM_CENTER_BOX: tuple[int, int, int, int] = (760, 900, 1160, 1080)  # 400 x 180

HUD_KEY_OFFSETS_S: tuple[float, ...] = (-4.0, -2.0, -1.0, -0.3, 0.0)

_RESAMPLE_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*fps\b")


def find_ffmpeg(ffmpeg_bin: str | None = None) -> str:
    """Locate `ffmpeg` via explicit arg, `shutil.which("ffmpeg")`, or standard Windows fallback."""
    if ffmpeg_bin:
        cand = Path(ffmpeg_bin)
        if cand.is_file():
            return str(cand)
        resolved = shutil.which(ffmpeg_bin)
        if resolved:
            return resolved
        raise FileNotFoundError(f"Specified ffmpeg binary not found: {ffmpeg_bin}")

    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path
    if DEFAULT_FFMPEG_FALLBACK.is_file():
        return str(DEFAULT_FFMPEG_FALLBACK)
    raise FileNotFoundError(
        "ffmpeg not found on PATH or at C:\\Program Files\\ffmpeg\\bin\\ffmpeg.exe. "
        "Install ffmpeg or pass --ffmpeg / ffmpeg_bin."
    )


def _probe_video_info(ffmpeg: str, video_path: Path) -> tuple[float | None, float | None]:
    """Read `(duration_s, fps)` from `ffmpeg -i` stderr (no ffprobe dependency)."""
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(video_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return (None, None)
    stderr = proc.stderr or ""
    duration_s: float | None = None
    m_dur = _DURATION_RE.search(stderr)
    if m_dur:
        hours, mins, secs = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
        duration_s = hours * 3600.0 + mins * 60.0 + secs
    fps: float | None = None
    m_fps = _FPS_RE.search(stderr)
    if m_fps:
        try:
            fps_val = float(m_fps.group(1))
            if fps_val > 0.0:
                fps = fps_val
        except ValueError:
            pass
    return (duration_s, fps)


def _max_frame_pts(duration_s: float | None, fps: float | None) -> float | None:
    """Compute the latest valid frame PTS (`duration - 1/fps`) so seeking never overshoots EOF."""
    if duration_s is None:
        return None
    frame_step = (1.0 / fps) if (fps is not None and fps > 0.0) else 0.05
    return max(0.0, duration_s - frame_step - 0.005)


def _extract_frame_at(
    ffmpeg: str,
    video_path: Path,
    timestamp_s: float,
    *,
    max_pts_s: float | None = None,
) -> Image.Image:
    """Extract a single RGB frame at `timestamp_s` using fast + frame-accurate ffmpeg seeking."""
    ts = max(0.0, float(timestamp_s))
    if max_pts_s is not None:
        ts = min(ts, max_pts_s)

    # Two-stage seek: fast keyframe jump to (ts - 1.5s) then accurate decode for large recordings;
    # direct accurate seek for timestamps within first 2.0s.
    if ts > 2.0:
        fast_ss = ts - 1.5
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{fast_ss:.3f}",
            "-i",
            str(video_path),
            "-ss",
            "1.500",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]
    else:
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-ss",
            f"{ts:.3f}",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]

    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout:
        with Image.open(io.BytesIO(proc.stdout)) as decoded:
            return decoded.convert("RGB")

    # Fallback retry using fast input seek directly (covers quirky container timestamps)
    retry_cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, ts - 0.05):.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "pipe:1",
    ]
    retry = subprocess.run(
        retry_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    if retry.returncode == 0 and retry.stdout:
        with Image.open(io.BytesIO(retry.stdout)) as decoded:
            return decoded.convert("RGB")

    err_msg = (retry.stderr or proc.stderr or b"").decode("utf-8", errors="replace").strip()
    raise RuntimeError(f"ffmpeg failed to extract frame at t={ts:.3f}s from {video_path}: {err_msg}")


def _crop_native_box(
    frame: Image.Image,
    ref_box_1080p: tuple[int, int, int, int],
) -> Image.Image:
    """Crop a HUD region at native 1:1 pixels for 1920x1080 frames (proportional scale otherwise)."""
    fw, fh = frame.size
    x0, y0, x1, y1 = ref_box_1080p
    target_w = x1 - x0
    target_h = y1 - y0
    if fw == 1920 and fh == 1080:
        # Pure 1:1 native pixel crop — zero interpolation
        return frame.crop((x0, y0, x1, y1))

    sx = fw / 1920.0
    sy = fh / 1080.0
    cx0 = max(0, min(fw - 1, int(round(x0 * sx))))
    cy0 = max(0, min(fh - 1, int(round(y0 * sy))))
    cx1 = max(cx0 + 1, min(fw, int(round(x1 * sx))))
    cy1 = max(cy0 + 1, min(fh, int(round(y1 * sy))))
    return frame.crop((cx0, cy0, cx1, cy1)).resize((target_w, target_h), resample=_RESAMPLE_LANCZOS)


def _compute_9_frame_times(
    moment: KeyMoment,
    clock_offset_s: float,
    max_pts_s: float | None,
) -> list[float]:
    start_t = max(0.0, float(moment.start_time_s) + float(clock_offset_s))
    end_t = max(start_t, float(moment.end_time_s) + float(clock_offset_s))
    if max_pts_s is not None:
        end_t = min(end_t, max_pts_s)
        start_t = min(start_t, end_t)
    if end_t - start_t < 1e-4:
        return [start_t for _ in range(9)]
    return [start_t + (i / 8.0) * (end_t - start_t) for i in range(9)]


def _compute_5_hud_times(
    moment: KeyMoment,
    clock_offset_s: float,
    max_pts_s: float | None,
) -> list[float]:
    start_t = max(0.0, float(moment.start_time_s) + float(clock_offset_s))
    end_t = max(start_t, float(moment.end_time_s) + float(clock_offset_s))
    event_t = max(0.0, float(moment.match_time_s) + float(clock_offset_s))
    if max_pts_s is not None:
        end_t = min(end_t, max_pts_s)
        start_t = min(start_t, end_t)
        event_t = min(max(start_t, event_t), max_pts_s)

    pre_span = event_t - start_t
    if pre_span >= 4.0:
        return [max(start_t, event_t + dt) for dt in HUD_KEY_OFFSETS_S]
    if pre_span > 0.1:
        # Proportionally preserve (-4, -2, -1, -0.3, 0) spacing inside shorter clips
        weights = (0.0, 0.50, 0.75, 0.925, 1.0)
        return [start_t + w * pre_span for w in weights]
    span = end_t - start_t
    if span > 0.1:
        return [start_t + (i / 4.0) * span for i in range(5)]
    return [event_t for _ in range(5)]


def _render_fpv_contact_sheet(
    moment: KeyMoment,
    moment_idx: int,
    frames: list[tuple[float, Image.Image]],
    clock_offset_s: float,
    out_path: Path,
) -> Path:
    """Composite a 1920x1080 3x3 first-person contact-sheet PNG with optically centered pills."""
    width, height = VIDEO_SHEET_SIZE
    canvas = Image.new("RGB", (width, height), BG_CANVAS)
    draw = ImageDraw.Draw(canvas)

    # Exact pixel math: 6 + 634 + 3 + 634 + 3 + 634 + 6 = 1920; 6 + 354 + 3 + 354 + 3 + 354 + 6 = 1080
    outer = 6
    gap = 3
    cell_w = 634
    cell_h = 354

    event_vid_t = float(moment.match_time_s) + float(clock_offset_s)
    is_death = "death" in (moment.kind or "").lower()
    closest_idx = min(range(len(frames)), key=lambda i: abs(frames[i][0] - event_vid_t))

    f_pill = load_font("mono_bold", 13)
    f_hdr = load_font("bold", 13)

    for idx, (vid_t, frame_img) in enumerate(frames[:9]):
        row = idx // 3
        col = idx % 3
        x0 = outer + col * (cell_w + gap)
        y0 = outer + row * (cell_h + gap)
        resized = frame_img.resize((cell_w, cell_h), resample=_RESAMPLE_LANCZOS)
        canvas.paste(resized, (x0, y0))

        dt = vid_t - event_vid_t
        if abs(dt) < 0.05:
            dt = 0.0
        is_event_cell = idx == closest_idx
        match_t = max(0.0, vid_t - float(clock_offset_s))
        if is_event_cell and abs(dt) <= 0.35:
            tag = "DEATH" if is_death else "EVENT"
            ts_text = f"{format_match_time(match_t)} (0.0s {tag})"
        else:
            dt_str = "0.0s" if dt == 0.0 else f"{dt:+.1f}s"
            ts_text = f"{format_match_time(match_t)} ({dt_str})"

        p_bg = (127, 29, 29) if (is_event_cell and is_death) else (15, 23, 42)
        p_bd = COLOR_RED if (is_event_cell and is_death) else BORDER_STRONG
        p_fg = (254, 226, 226) if (is_event_cell and is_death) else TEXT_PRIMARY

        draw_pill(
            draw,
            x0 + 10,
            y0 + 10,
            ts_text,
            f_pill,
            bg=p_bg,
            fg=p_fg,
            border=p_bd,
            height=26,
            pad_x=10,
            radius=6,
        )

        # Put compact moment header badge on cell 0 top-right
        if idx == 0:
            hdr_lbl = moment.headline.strip() if moment.headline else f"M{moment_idx} @ {format_match_time(moment.match_time_s)}"
            draw_pill(
                draw,
                x0 + cell_w - 10,
                y0 + 10,
                hdr_lbl,
                f_hdr,
                bg=(17, 24, 39),
                fg=COLOR_TARGET,
                border=COLOR_AMBER,
                height=26,
                pad_x=10,
                radius=6,
                max_width=360,
                right_aligned=True,
            )

        border_col = COLOR_ENEMY if (is_event_cell and is_death) else BORDER_SUBTLE
        border_w = 2 if (is_event_cell and is_death) else 1
        draw.rectangle((x0, y0, x0 + cell_w - 1, y0 + cell_h - 1), outline=border_col, width=border_w)

    canvas.save(out_path, format="PNG", optimize=True)
    return out_path


def _render_hud_micro_strip(
    moment: KeyMoment,
    moment_idx: int,
    hud_frames: list[tuple[float, Image.Image]],
    clock_offset_s: float,
    out_path: Path,
) -> Path:
    """Composite a 1:1 native-resolution 5-frame HUD micro-strip PNG (crosshair/stamina + health + actives)."""
    n_cols = len(hud_frames)
    col_w = HUD_CROSSHAIR_STAMINA_BOX[2] - HUD_CROSSHAIR_STAMINA_BOX[0]   # 400
    row1_h = HUD_CROSSHAIR_STAMINA_BOX[3] - HUD_CROSSHAIR_STAMINA_BOX[1]  # 280
    row2_h = HUD_HEALTH_BOTTOM_LEFT_BOX[3] - HUD_HEALTH_BOTTOM_LEFT_BOX[1]  # 180
    row3_h = HUD_ACTIVES_BOTTOM_CENTER_BOX[3] - HUD_ACTIVES_BOTTOM_CENTER_BOX[1]  # 180

    header_h = 46
    pad = 12
    gap_x = 8
    gap_y = 8
    label_strip_h = 24

    total_w = 2 * pad + n_cols * col_w + max(0, n_cols - 1) * gap_x
    total_h = header_h + pad + label_strip_h + row1_h + gap_y + row2_h + gap_y + row3_h + pad

    canvas = Image.new("RGB", (total_w, total_h), BG_CANVAS)
    draw = ImageDraw.Draw(canvas)

    # Header bar
    draw.rectangle((0, 0, total_w - 1, header_h - 1), fill=BG_HEADER)
    draw.line([(0, header_h - 1), (total_w - 1, header_h - 1)], fill=BORDER_STRONG, width=1)

    f_title = load_font("bold", 16)
    f_badge = load_font("mono_bold", 12)
    f_tag = load_font("bold", 11)

    b_tag = draw_pill(
        draw,
        pad,
        9,
        "1:1 NATIVE HUD MICRO-STRIP",
        f_badge,
        bg=(8, 51, 68),
        fg=(165, 243, 252),
        border=COLOR_ALLY,
        height=28,
        pad_x=11,
        radius=6,
    )
    headline = moment.headline.strip() if moment.headline else f"Moment #{moment_idx} @ {format_match_time(moment.match_time_s)}"
    title_x = b_tag[2] + 14
    title_fit = truncate_text(draw, f"M{moment_idx}: {headline}", f_title, float(total_w - title_x - 240))
    tw, _, _ = measure_text(draw, title_fit, f_title)
    draw_centered_text(draw, (title_x, 9, title_x + tw, 37), title_fit, f_title, TEXT_PRIMARY)

    draw_pill(
        draw,
        total_w - pad,
        9,
        "ROWS: CROSSHAIR/STAMINA · HEALTH · ACTIVES",
        f_tag,
        bg=BG_PANEL,
        fg=TEXT_SECONDARY,
        border=BORDER_SUBTLE,
        height=28,
        pad_x=10,
        radius=6,
        right_aligned=True,
    )

    event_vid_t = float(moment.match_time_s) + float(clock_offset_s)
    is_death = "death" in (moment.kind or "").lower()

    y_col_hdr = header_h + pad
    y_row1 = y_col_hdr + label_strip_h
    y_row2 = y_row1 + row1_h + gap_y
    y_row3 = y_row2 + row2_h + gap_y

    for col_i, (vid_t, frame_img) in enumerate(hud_frames):
        x0 = pad + col_i * (col_w + gap_x)
        dt = vid_t - event_vid_t
        if abs(dt) < 0.05:
            dt = 0.0
        is_last = col_i == n_cols - 1
        if is_last and abs(dt) <= 0.35:
            col_lbl = "0.0s DEATH" if is_death else "0.0s EVENT"
        else:
            col_lbl = "0.0s" if dt == 0.0 else f"{dt:+.1f}s"

        # Optically centered column header bar
        hdr_box = (x0, y_col_hdr, x0 + col_w - 1, y_row1 - 2)
        h_bg = (127, 29, 29) if (is_last and is_death) else (20, 29, 46)
        h_bd = COLOR_RED if (is_last and is_death) else BORDER_STRONG
        h_fg = (254, 226, 226) if (is_last and is_death) else TEXT_PRIMARY
        draw.rounded_rectangle(hdr_box, radius=5, fill=h_bg, outline=h_bd, width=1)
        draw_centered_text(draw, hdr_box, col_lbl, f_badge, h_fg)

        # Row 1: 1:1 Center Crosshair + Stamina Pips (760, 420, 1160, 700)
        crop1 = _crop_native_box(frame_img, HUD_CROSSHAIR_STAMINA_BOX)
        canvas.paste(crop1, (x0, y_row1))
        draw.rectangle((x0, y_row1, x0 + col_w - 1, y_row1 + row1_h - 1), outline=BORDER_STRONG, width=1)
        if col_i == 0:
            draw_pill(draw, x0 + 6, y_row1 + 6, "CROSSHAIR + STAMINA", f_tag, bg=(11, 15, 23), fg=COLOR_TARGET, border=BORDER_STRONG, height=20, pad_x=7, radius=4)

        # Row 2: 1:1 Bottom-Left Health & Souls HUD (20, 900, 420, 1080)
        crop2 = _crop_native_box(frame_img, HUD_HEALTH_BOTTOM_LEFT_BOX)
        canvas.paste(crop2, (x0, y_row2))
        draw.rectangle((x0, y_row2, x0 + col_w - 1, y_row2 + row2_h - 1), outline=BORDER_SUBTLE, width=1)
        if col_i == 0:
            draw_pill(draw, x0 + 6, y_row2 + 6, "HEALTH / SOULS HUD", f_tag, bg=(11, 15, 23), fg=COLOR_ALLY, border=BORDER_STRONG, height=20, pad_x=7, radius=4)

        # Row 3: 1:1 Bottom-Center Active Items & Abilities HUD (760, 900, 1160, 1080)
        crop3 = _crop_native_box(frame_img, HUD_ACTIVES_BOTTOM_CENTER_BOX)
        canvas.paste(crop3, (x0, y_row3))
        draw.rectangle((x0, y_row3, x0 + col_w - 1, y_row3 + row3_h - 1), outline=BORDER_SUBTLE, width=1)
        if col_i == 0:
            draw_pill(draw, x0 + 6, y_row3 + 6, "ACTIVES / ABILITIES", f_tag, bg=(11, 15, 23), fg=COLOR_AMBER, border=BORDER_STRONG, height=20, pad_x=7, radius=4)

    canvas.save(out_path, format="PNG", optimize=True)
    return out_path


def slice_video_contact_sheets(
    video_path: Path,
    moments: list[KeyMoment],
    out_dir: Path,
    clock_offset_s: float = 0.0,
    ffmpeg_bin: str | None = None,
) -> list[dict[str, Any]]:
    """Slice first-person 1920x1080 3x3 contact sheets + 1:1 HUD micro-strips from a local recording."""
    video_path = Path(video_path)
    if not video_path.is_file():
        raise FileNotFoundError(f"Video recording not found: {video_path}")

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = find_ffmpeg(ffmpeg_bin)
    duration_s, fps = _probe_video_info(ffmpeg, video_path)
    max_pts_s = _max_frame_pts(duration_s, fps)

    results: list[dict[str, Any]] = []
    for idx, moment in enumerate(moments, start=1):
        frame_cache: dict[int, Image.Image] = {}

        def get_frame(ts: float) -> Image.Image:
            key = int(round(ts * 50.0))  # 20ms dedupe bucket
            if key not in frame_cache:
                frame_cache[key] = _extract_frame_at(ffmpeg, video_path, ts, max_pts_s=max_pts_s)
            return frame_cache[key]

        sheet_times = _compute_9_frame_times(moment, clock_offset_s, max_pts_s)
        sheet_frames = [(t, get_frame(t)) for t in sheet_times]

        hud_times = _compute_5_hud_times(moment, clock_offset_s, max_pts_s)
        hud_frames = [(t, get_frame(t)) for t in hud_times]

        sheet_path = out_dir / f"video_moment_{idx}.png"
        hud_strip_path = out_dir / f"video_hud_strip_{idx}.png"

        _render_fpv_contact_sheet(moment, idx, sheet_frames, clock_offset_s, sheet_path)
        _render_hud_micro_strip(moment, idx, hud_frames, clock_offset_s, hud_strip_path)

        results.append(
            {
                "moment_id": moment.moment_id,
                "index": idx,
                "contact_sheet_path": sheet_path,
                "hud_strip_path": hud_strip_path,
                "frame_times_s": [round(t, 3) for t in sheet_times],
                "hud_times_s": [round(t, 3) for t in hud_times],
            }
        )

    return results


def _build_replay_url(match_id: int, salts: dict[str, Any] | None) -> str:
    if not isinstance(salts, dict):
        return f"http://replay<cluster_id>.valve.net/1422450/{match_id}_<replay_salt>.dem.bz2"
    for key in ("demo_url", "replay_url", "dem_url"):
        val = salts.get(key)
        if val:
            return str(val)
    cluster_id = salts.get("cluster_id")
    replay_salt = salts.get("replay_salt")
    if cluster_id is not None and replay_salt is not None:
        return f"http://replay{cluster_id}.valve.net/1422450/{match_id}_{replay_salt}.dem.bz2"
    return f"http://replay<cluster_id>.valve.net/1422450/{match_id}_<replay_salt>.dem.bz2"


def write_vconsole_replay_cfg(
    match_id: int,
    moments: list[KeyMoment],
    salts: dict[str, Any],
    out_dir: Path,
) -> Path:
    """Write a Source 2 `-vconsole` replay jump `.cfg` into `out_dir` (never launches Deadlock)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = out_dir / f"coach_capture_{match_id}.cfg"

    replay_url = _build_replay_url(match_id, salts)
    lines: list[str] = [
        f"// ============================================================================",
        f"// Deadlock Coaching Replay Helper — Match #{match_id}",
        f"// Generated by deadlock.video_slicer (read-only helper; never auto-launches)",
        f"// ============================================================================",
        f"//",
        f"// 1. Steam Launch Options for Deadlock:",
        f"//      -console -condebug -vconsole",
        f"//",
        f"// 2. Ensure developer console is enabled in your user config:",
        f'//      "con_enable" "true"',
        f"//",
        f"// 3. Download & extract the Valve replay archive (.dem.bz2 -> .dem):",
        f"//      URL: {replay_url}",
        f"//      Place the extracted .dem inside your local citadel/replays/ folder",
        f"//      and copy this .cfg into your local citadel/cfg/ folder.",
        f"//",
        f"// 4. In Deadlock console or vconsole2, load the replay & execute this file:",
        f"//      playdemo replays/{match_id}.dem",
        f"//      exec coach_capture_{match_id}.cfg",
        f"//",
        f"// Playback speed helpers:",
        'alias coach_slow "demo_timescale 0.25"',
        'alias coach_half "demo_timescale 0.5"',
        'alias coach_normal "demo_timescale 1"',
        'alias coach_pause "demo_togglepause"',
        "",
        "// Moment jump aliases (jumps to start_tick of each flagged fight window):",
    ]

    for idx, m in enumerate(moments, start=1):
        start_tick = max(0, int(m.start_tick))
        event_tick = max(0, int(m.tick))
        safe_headline = (m.headline or f"{m.kind} @ {format_match_time(m.match_time_s)}").replace('"', "'")
        lines.append(
            f"// Moment #{idx} ({m.moment_id}) @ {format_match_time(m.match_time_s)} "
            f"[ticks {start_tick}..{int(m.end_tick)}]: {safe_headline}"
        )
        lines.append(
            f'alias coach_m{idx} "demo_gototick {start_tick}; demo_timescale 1; '
            f'echo [COACH] M{idx}: {safe_headline}"'
        )
        lines.append(
            f'alias coach_m{idx}_event "demo_gototick {event_tick}; demo_timescale 0.5"'
        )

    lines.append("")
    lines.append(f'echo "[COACH] Loaded coach_capture_{match_id}.cfg ({len(moments)} moments)"')
    if moments:
        lines.append(f'echo "[COACH] Commands: coach_m1..coach_m{len(moments)}, coach_slow, coach_normal, coach_pause"')
    lines.append("")

    cfg_path.write_text("\n".join(lines), encoding="utf-8")
    return cfg_path
