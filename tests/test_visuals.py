"""Fast unit, optical-alignment lint, and synthetic ffmpeg tests for Deadlock visual renderers."""

from __future__ import annotations

import math
from pathlib import Path
import subprocess
import tempfile
import unittest

from PIL import Image, ImageDraw, ImageStat

from deadlock.contact_sheets import (
    FIGHT_SHEET_SIZE,
    OVERVIEW_SHEET_SIZE,
    draw_centered_text,
    draw_pill,
    load_font,
    make_circular_portrait,
    render_fight_contact_sheet,
    render_match_overview_sheet,
)
from deadlock.contracts import (
    DamageChunk,
    DemoForensicsSummary,
    FightWindowTelemetry,
    KeyMoment,
    MatchForensicsReport,
    MetaForensicsSummary,
    PlayerActorSnapshot,
)
from deadlock.video_slicer import (
    VIDEO_SHEET_SIZE,
    find_ffmpeg,
    slice_video_contact_sheets,
    write_vconsole_replay_cfg,
)


def _measure_ink_center(
    crop: Image.Image,
    bg_rgb: tuple[int, int, int],
    *,
    inset: int = 3,
    threshold: int = 35,
) -> tuple[tuple[float, float], tuple[float, float], int]:
    """Measure foreground ink bounding-box center & weighted centroid inside a cropped widget.

    Returns `((bbox_cx, bbox_cy), (centroid_x, centroid_y), ink_pixel_count)` in `crop` coordinates.
    """
    rgb = crop.convert("RGB")
    w, h = rgb.size
    px = rgb.load()
    br, bg, bb = bg_rgb

    min_x, min_y = w, h
    max_x, max_y = -1, -1
    sum_x = 0.0
    sum_y = 0.0
    sum_w = 0.0
    count = 0

    for y in range(inset, max(inset, h - inset)):
        for x in range(inset, max(inset, w - inset)):
            r, g, b = px[x, y]
            dist = abs(r - br) + abs(g - bg) + abs(b - bb)
            if dist > threshold:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
                sum_x += x * dist
                sum_y += y * dist
                sum_w += dist
                count += 1

    if count == 0:
        raise AssertionError(f"No foreground ink pixels detected inside crop of size {(w, h)} against bg {bg_rgb}")

    bbox_center = ((min_x + max_x) / 2.0, (min_y + max_y) / 2.0)
    centroid = (sum_x / sum_w, sum_y / sum_w)
    return (bbox_center, centroid, count)


def _make_mock_minimap(path: Path, size: int = 512) -> Path:
    """Create a realistic synthetic Midtown-like minimap PNG with lanes and quadrants."""
    img = Image.new("RGB", (size, size), (22, 34, 48))
    draw = ImageDraw.Draw(img)
    # Four lanes running North-South with midlane crossing
    for lx in (96, 200, 312, 416):
        draw.line([(lx, 24), (lx, size - 24)], fill=(58, 78, 96), width=16)
    draw.line([(40, size // 2), (size - 40, size // 2)], fill=(70, 92, 112), width=12)
    draw.ellipse((size // 2 - 48, size // 2 - 48, size // 2 + 48, size // 2 + 48), outline=(90, 120, 145), width=4)
    img.save(path, format="PNG")
    return path


def _make_mock_portrait(path: Path, size: tuple[int, int] = (96, 64)) -> Path:
    """Create a non-square synthetic portrait to test `make_circular_portrait` normalization."""
    img = Image.new("RGB", size, (48, 72, 110))
    draw = ImageDraw.Draw(img)
    draw.ellipse((size[0] // 4, 8, (size[0] * 3) // 4, size[1] - 8), fill=(220, 180, 110))
    img.save(path, format="PNG")
    return path


def _build_mock_fight() -> tuple[KeyMoment, FightWindowTelemetry]:
    t_event = 1122.0  # 18:42
    moment = KeyMoment(
        moment_id="m1",
        kind="death",
        match_time_s=t_event,
        start_time_s=t_event - 15.0,
        end_time_s=t_event + 5.0,
        tick=int(t_event * 64),
        start_tick=int((t_event - 15.0) * 64),
        end_tick=int((t_event + 5.0) * 64),
        severity_score=9.2,
        headline="DEATH #1 @ 18:42 — Killed by Warden (TTK 4.2s)",
        pos_xyz=(1800.0, -900.0, 256.0),
        unspent_souls=2450,
        unused_actives=["Metal Skin", "Fleetfoot"],
        unused_abilities=["Killing Blow"],
        minimap_warning_s=7.4,
        melee_parry_notes=["Missed heavy melee punish window at -1.2s"],
        damage_taken_weapon=1340.0,
        damage_taken_spirit=760.0,
        damage_taken_other=120.0,
        damage_dealt_total=980.0,
        headshot_crit_rate=0.22,
        ttk_s=4.2,
        killer_hero="Warden",
        ally_pings_pre_window=2,
    )

    frames_by_tick: dict[int, list[PlayerActorSnapshot]] = {}
    all_snaps: list[PlayerActorSnapshot] = []
    # 4 Hz snapshots from t_event - 15s to t_event + 2s
    for step in range(0, 69):
        dt = -15.0 + step * 0.25
        t_s = t_event + dt
        tick = int(round(t_s * 64))
        progress = max(0.0, min(1.0, (dt + 15.0) / 15.0))

        # Target player (Shiv) moves east-northeast looking east, unaware of south flank
        shiv_x = 900.0 + progress * 900.0
        shiv_y = -1100.0 + progress * 200.0
        shiv_hp = max(0, int(2200 * (1.0 - max(0.0, (dt + 4.2) / 4.2)))) if dt <= 0.0 else 0
        shiv_yaw = 18.0 + math.sin(progress * 4.0) * 20.0

        # Ally Dynamo trailing slightly behind
        dyn_x = shiv_x - 750.0 + progress * 200.0
        dyn_y = shiv_y + 420.0

        # Enemy Warden flanking from south (revealed on minimap!)
        war_x = 1950.0 - (1.0 - progress) * 200.0
        war_y = -2400.0 + progress * 1250.0

        # Enemy Haze rotating from north-east (unrevealed)
        haze_x = 2900.0 - progress * 800.0
        haze_y = 350.0 - progress * 950.0

        snaps = [
            PlayerActorSnapshot(
                tick=tick,
                match_time_s=t_s,
                entity_index=10,
                hero_id=19,
                hero_name="Shiv",
                team=2,
                is_target=True,
                x=shiv_x,
                y=shiv_y,
                z=256.0,
                health=shiv_hp,
                max_health=2200,
                yaw_deg=shiv_yaw,
            ),
            PlayerActorSnapshot(
                tick=tick,
                match_time_s=t_s,
                entity_index=11,
                hero_id=11,
                hero_name="Dynamo",
                team=2,
                is_target=False,
                x=dyn_x,
                y=dyn_y,
                z=256.0,
                health=1950,
                max_health=2300,
                yaw_deg=-15.0,
            ),
            PlayerActorSnapshot(
                tick=tick,
                match_time_s=t_s,
                entity_index=20,
                hero_id=25,
                hero_name="Warden",
                team=3,
                is_target=False,
                x=war_x,
                y=war_y,
                z=256.0,
                health=1780,
                max_health=2100,
                yaw_deg=95.0,
                revealed_to_target_team=(dt >= -7.4),
            ),
            PlayerActorSnapshot(
                tick=tick,
                match_time_s=t_s,
                entity_index=21,
                hero_id=13,
                hero_name="Haze",
                team=3,
                is_target=False,
                x=haze_x,
                y=haze_y,
                z=256.0,
                health=1450,
                max_health=1800,
                yaw_deg=-130.0,
                revealed_to_target_team=False,
            ),
        ]
        frames_by_tick[tick] = snaps
        all_snaps.extend(snaps)

    damage_events = [
        DamageChunk(
            tick=int((t_event - 2.0) * 64),
            match_time_s=t_event - 2.0,
            attacker_entindex=20,
            victim_entindex=10,
            attacker_name="Warden",
            victim_name="Shiv",
            damage=420.0,
            citadel_type=1,
            crit_damage=90.0,
            hitgroup_id=1,
        ),
        DamageChunk(
            tick=int((t_event - 0.3) * 64),
            match_time_s=t_event - 0.3,
            attacker_entindex=21,
            victim_entindex=10,
            attacker_name="Haze",
            victim_name="Shiv",
            damage=510.0,
            citadel_type=2,
        ),
    ]

    telemetry = FightWindowTelemetry(
        moment_id=moment.moment_id,
        frames_by_tick=frames_by_tick,
        snapshots=all_snaps,
        damage_events=damage_events,
    )
    return (moment, telemetry)


def _build_mock_report(game_mode: int = 1) -> MatchForensicsReport:
    moment1, tel1 = _build_mock_fight()
    moment2 = KeyMoment(
        moment_id="m2",
        kind="death",
        match_time_s=1580.0,
        start_time_s=1565.0,
        end_time_s=1585.0,
        tick=int(1580.0 * 64),
        start_tick=int(1565.0 * 64),
        end_tick=int(1585.0 * 64),
        headline="DEATH #2 @ 26:20 — Killed by Haze (TTK 3.1s)",
        pos_xyz=(1920.0, -820.0, 256.0),  # Deliberately close to moment1 to exercise marker de-overlap
        unspent_souls=3650,
        unused_actives=["Metal Skin"],
        minimap_warning_s=None,
        damage_taken_weapon=1600.0,
        damage_taken_spirit=400.0,
        killer_hero="Haze",
    )
    moment3 = KeyMoment(
        moment_id="m3",
        kind="teamfight_swing",
        match_time_s=2100.0,
        start_time_s=2085.0,
        end_time_s=2105.0,
        tick=int(2100.0 * 64),
        start_tick=int(2085.0 * 64),
        end_tick=int(2105.0 * 64),
        headline="TEAMFIGHT @ 35:00 — Mid Boss Contest",
        pos_xyz=(-2400.0, 3100.0, 256.0),
        unspent_souls=900,
        damage_taken_weapon=800.0,
        damage_taken_spirit=950.0,
        killer_hero="",
    )

    nw_timeline = [
        {"match_time_s": 0.0, "lead": 0.0},
        {"match_time_s": 300.0, "lead": 1800.0},
        {"match_time_s": 600.0, "lead": 4200.0},
        {"match_time_s": 1122.0, "lead": 1100.0},
        {"match_time_s": 1580.0, "lead": -3900.0},
        {"match_time_s": 2100.0, "lead": -7400.0},
        {"match_time_s": 2400.0, "lead": 2600.0},
    ]

    meta = MetaForensicsSummary(
        match_id=153502247,
        game_mode=game_mode,
        game_mode_label="6v6 Standard" if game_mode == 1 else "4v4 Street Brawl",
        duration_s=2400.0,
        won=(game_mode == 1),
        target_player={"kills": 9, "deaths": 5, "assists": 14, "net_worth": 48200},
    )
    demo = DemoForensicsSummary(
        match_id=153502247,
        cost_units=32,
        query_count=14,
        net_worth_timeline=nw_timeline,
        unspent_souls_at_deaths=[
            {"label": "D1", "unspent_souls": 950},
            {"label": "D2", "unspent_souls": 2450},
            {"label": "D3", "unspent_souls": 3650},
            {"label": "D4", "unspent_souls": 1800},
        ],
        unused_actives_summary={"total_unused_instances": 4, "top_unused": ["Metal Skin"]},
        minimap_awareness_summary={"warned_deaths": 3, "total_deaths": 5, "avg_warning_s": 6.4},
        combat_micro_summary={
            "damage_taken_weapon": 14800.0,
            "damage_taken_spirit": 9200.0,
            "damage_taken_other": 1400.0,
            "headshot_crit_rate": 0.19,
        },
        melee_parry_summary={"heavy_melees": 6, "parries": 3},
        ping_summary={"total_pings": 5},
        moments=[moment1, moment2, moment3],
        window_telemetry={moment1.moment_id: tel1},
    )
    return MatchForensicsReport(
        match_id=153502247,
        account_id=10000001,
        target_name="SamplePlayer",
        target_hero="Shiv" if game_mode == 1 else "Haze",
        game_mode=game_mode,
        game_mode_label="6v6 Standard" if game_mode == 1 else "4v4 Street Brawl",
        duration_s=2400.0,
        won=(game_mode == 1),
        meta=meta,
        demo=demo,
        salts={"cluster_id": 14, "replay_salt": 987654321},
    )


class TestVisualsOpticalAndRenderers(unittest.TestCase):
    def test_optical_centering_symmetry_lint_isolated_widgets(self) -> None:
        """Automated <= 2.0 px ink-center optical alignment lint on pills, badges, and tokens."""
        img = Image.new("RGB", (600, 260), (11, 15, 23))
        draw = ImageDraw.Draw(img)

        # 1. Pills with varied typography (uppercase, digits, punctuation)
        pill_cases = [
            (20, 20, "6v6 STANDARD", load_font("bold", 12), (30, 41, 59), (199, 210, 254), (99, 102, 241), 30),
            (20, 64, "UNSPENT SOULS: 2,450", load_font("bold", 12), (69, 26, 3), (253, 230, 138), (245, 158, 11), 34),
            (20, 112, "MINIMAP WARN 7.4s", load_font("bold", 12), (8, 51, 68), (165, 243, 252), (34, 211, 238), 34),
            (20, 160, "0.0s DEATH", load_font("mono_bold", 12), (127, 29, 29), (254, 226, 226), (239, 68, 68), 24),
            (20, 198, "-15.0s", load_font("mono_bold", 12), (15, 23, 42), (248, 250, 252), (55, 72, 100), 24),
        ]
        for x, y, text, font, bg, fg, border, h in pill_cases:
            box = draw_pill(draw, x, y, text, font, bg=bg, fg=fg, border=border, height=h, pad_x=12, radius=7)
            crop = img.crop((box[0], box[1], box[2] + 1, box[3] + 1))
            (ink_cx, ink_cy), (_, _), count = _measure_ink_center(crop, bg, inset=3)
            box_cx = (crop.width - 1) / 2.0
            box_cy = (crop.height - 1) / 2.0
            self.assertGreater(count, 15)
            self.assertLessEqual(
                abs(ink_cx - box_cx),
                2.0,
                f"Pill '{text}' horizontal drift {ink_cx - box_cx:+.2f}px exceeds 2.0px",
            )
            self.assertLessEqual(
                abs(ink_cy - box_cy),
                2.0,
                f"Pill '{text}' vertical drift {ink_cy - box_cy:+.2f}px exceeds 2.0px",
            )

        # 2. Circular hero monogram tokens & numbered overview markers
        token_cases = [
            (360, 60, 16, "SH", load_font("bold", 12), (42, 36, 16), (250, 204, 21)),
            (415, 60, 14, "WA", load_font("bold", 12), (26, 33, 48), (248, 250, 252)),
            (465, 60, 14, "GT", load_font("bold", 12), (26, 33, 48), (248, 250, 252)),
            (360, 130, 14, "1", load_font("bold", 13), (69, 10, 10), (248, 250, 252)),
            (415, 130, 14, "4", load_font("bold", 13), (69, 10, 10), (248, 250, 252)),
            (465, 130, 14, "6", load_font("bold", 13), (52, 40, 8), (248, 250, 252)),
        ]
        for cx, cy, r, label, font, bg, fg in token_cases:
            box = (cx - r, cy - r, cx + r, cy + r)
            draw.ellipse(box, fill=bg)
            draw_centered_text(draw, box, label, font, fg)
            crop = img.crop((box[0], box[1], box[2] + 1, box[3] + 1))
            (ink_cx, ink_cy), (cent_x, cent_y), count = _measure_ink_center(crop, bg, inset=3)
            box_cx = (crop.width - 1) / 2.0
            box_cy = (crop.height - 1) / 2.0
            self.assertGreater(count, 8)
            self.assertLessEqual(
                abs(ink_cx - box_cx),
                2.0,
                f"Token '{label}' ink-bbox X drift {ink_cx - box_cx:+.2f}px > 2.0px",
            )
            self.assertLessEqual(
                abs(ink_cy - box_cy),
                2.0,
                f"Token '{label}' ink-bbox Y drift {ink_cy - box_cy:+.2f}px > 2.0px",
            )
            self.assertLessEqual(
                abs(cent_x - box_cx),
                2.0,
                f"Token '{label}' ink-centroid X drift {cent_x - box_cx:+.2f}px > 2.0px",
            )
            self.assertLessEqual(
                abs(cent_y - box_cy),
                2.0,
                f"Token '{label}' ink-centroid Y drift {cent_y - box_cy:+.2f}px > 2.0px",
            )

    def test_circular_portrait_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src_path = _make_mock_portrait(Path(td) / "hero.png", size=(120, 72))
            with Image.open(src_path) as src:
                badge = make_circular_portrait(src, 32)
            self.assertEqual(badge.size, (32, 32))
            self.assertEqual(badge.mode, "RGBA")
            # Corner must be transparent; center must be opaque
            self.assertEqual(badge.getpixel((0, 0))[3], 0)
            self.assertEqual(badge.getpixel((31, 31))[3], 0)
            self.assertEqual(badge.getpixel((16, 16))[3], 255)

    def test_render_fight_contact_sheet_and_live_crop_alignment(self) -> None:
        moment, telemetry = _build_mock_fight()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            minimap_path = _make_mock_minimap(td_path / "minimap_midtown_mid.png")
            portrait_path = _make_mock_portrait(td_path / "shiv.png")
            assets = {
                "minimap_path": str(minimap_path),
                "hero_icon_paths": {19: str(portrait_path)},
                "map_info": {"radius": 10752.0},
            }
            out_png = td_path / "moment_1.png"
            result = render_fight_contact_sheet(
                moment,
                telemetry,
                assets,
                out_png,
                report_meta={"match_id": 153502247, "game_mode": 1, "game_mode_label": "6v6 Standard"},
            )
            self.assertEqual(result, out_png)
            self.assertTrue(out_png.is_file())

            with Image.open(out_png) as img:
                self.assertEqual(img.size, FIGHT_SHEET_SIZE)
                stat = ImageStat.Stat(img)
                self.assertGreater(max(stat.stddev), 12.0, "Contact sheet appears visually flat/empty")

                # Live crop lint 1: Header Mode Pill ('6v6 STANDARD') at x=18, y=16, h=30
                f_badge = load_font("bold", 12)
                tmp_d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
                tw = tmp_d.textbbox((0, 0), "6v6 STANDARD", font=f_badge)
                mode_w = int(math.ceil((tw[2] - tw[0]) + 22))
                mode_crop = img.crop((18, 16, 18 + mode_w + 1, 16 + 30 + 1))
                (icx, icy), _, _ = _measure_ink_center(mode_crop, (30, 41, 59), inset=3)
                self.assertLessEqual(abs(icx - (mode_crop.width - 1) / 2.0), 2.0)
                self.assertLessEqual(abs(icy - (mode_crop.height - 1) / 2.0), 2.0)

                # Live crop lint 2: Cell 0 top-left timestamp pill ('-15.0s')
                f_ts = load_font("mono_bold", 12)
                ts_bb = tmp_d.textbbox((0, 0), "-15.0s", font=f_ts)
                ts_w = int(math.ceil((ts_bb[2] - ts_bb[0]) + 18))
                cell0_px, cell0_py = 12 + 8, 124 + 10 + 8
                ts_crop = img.crop((cell0_px, cell0_py, cell0_px + ts_w + 1, cell0_py + 24 + 1))
                (icx, icy), _, _ = _measure_ink_center(ts_crop, (15, 23, 42), inset=3)
                self.assertLessEqual(abs(icx - (ts_crop.width - 1) / 2.0), 2.0)
                self.assertLessEqual(abs(icy - (ts_crop.height - 1) / 2.0), 2.0)

                # Live crop lint 3: Cell 8 final death pill ('0.0s DEATH')
                d_bb = tmp_d.textbbox((0, 0), "0.0s DEATH", font=f_ts)
                d_w = int(math.ceil((d_bb[2] - d_bb[0]) + 18))
                cell8_px = 12 + 2 * (464 + 12) + 8
                cell8_py = 124 + 10 + 2 * (332 + 10) + 8
                d_crop = img.crop((cell8_px, cell8_py, cell8_px + d_w + 1, cell8_py + 24 + 1))
                (icx, icy), _, _ = _measure_ink_center(d_crop, (127, 29, 29), inset=3)
                self.assertLessEqual(abs(icx - (d_crop.width - 1) / 2.0), 2.0)
                self.assertLessEqual(abs(icy - (d_crop.height - 1) / 2.0), 2.0)

            # Fallback without minimap image or hero portraits (tactical grid + monograms)
            fallback_png = td_path / "moment_fallback.png"
            render_fight_contact_sheet(
                moment,
                telemetry,
                {},
                fallback_png,
                report_meta={"match_id": 153467453, "game_mode": 4, "game_mode_label": "4v4 Street Brawl"},
            )
            with Image.open(fallback_png) as img_fb:
                self.assertEqual(img_fb.size, FIGHT_SHEET_SIZE)
                self.assertGreater(max(ImageStat.Stat(img_fb).stddev), 10.0)

    def test_overview_plots_all_13_deaths_and_unused_split_kpi(self) -> None:
        """Verify 13+ deaths are all plotted (no [:10] truncation) with crisp OFF-CD UNUSED KPI."""
        report = _build_mock_report(game_mode=1)
        assert report.demo is not None
        report.demo.unspent_souls_at_deaths = [
            {"death_index": i + 1, "unspent_souls": v}
            for i, v in enumerate(
                [1003, 1108, 2949, 2265, 2244, 3748, 4741, 1288, 5316, 4623, 11637, 8320, 4120]
            )
        ]
        report.demo.unused_actives_summary = {
            "total_unused_instances": 43,
            "total_unused_active_instances": 15,
            "total_unused_ability_instances": 28,
            "by_item": {"Decay": 4},
        }
        with tempfile.TemporaryDirectory() as td:
            out_png = Path(td) / "overview_13_deaths.png"
            render_match_overview_sheet(report, {}, out_png)
            with Image.open(out_png) as img:
                self.assertEqual(img.size, OVERVIEW_SHEET_SIZE)
                # Inspect chart slot centers for D11 (index 10), D12 (11), D13 (12)
                # Chart panel: rbot_box = (728, 502, 1424, 884); inner_x0 = 746, inner_w = 660, usable_w = 596
                inner_x0 = 728 + 18
                usable_w = (1424 - 18 - inner_x0) - 64
                slot_w = usable_w / 13.0
                plot_bot = (502 + 242) - 22  # 722
                for bar_idx in (10, 11, 12):
                    cx = int(round(inner_x0 + 10 + (bar_idx + 0.5) * slot_w))
                    # Sample slightly above plot_bot inside each crimson bar
                    r, g, b = img.getpixel((cx, plot_bot - 10))
                    self.assertGreater(
                        r,
                        200,
                        f"Expected crimson bar for D{bar_idx + 1} at x={cx}, got RGB={(r, g, b)}",
                    )
                    self.assertLess(g, 100)

    def test_street_brawl_mode_aware_pill_and_rounds_chart(self) -> None:
        """Verify Street Brawl omits Unspent Souls pill and renders W/L Brawl Rounds chart with <=2px lint."""
        moment, telemetry = _build_mock_fight()
        moment.unspent_souls = 0
        moment.ttk_s = 14.1

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            brawl_sheet = td_path / "moment_brawl.png"
            render_fight_contact_sheet(
                moment,
                telemetry,
                {},
                brawl_sheet,
                report_meta={"match_id": 153467453, "game_mode": 4, "game_mode_label": "4v4 Street Brawl"},
            )
            with Image.open(brawl_sheet) as img:
                self.assertEqual(img.size, FIGHT_SHEET_SIZE)
                # Row 2 Pill #1 must be purple 'BRAWL DRAFT · TTK 14.1s' (not amber/red Unspent Souls)
                f_pill = load_font("bold", 12)
                tmp_d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
                lbl = "BRAWL DRAFT · TTK 14.1s"
                bb = tmp_d.textbbox((0, 0), lbl, font=f_pill)
                pw = min(240, int(math.ceil((bb[2] - bb[0]) + 26)))
                pill_crop = img.crop((18, 68, 18 + pw + 1, 68 + 34 + 1))
                (icx, icy), _, count = _measure_ink_center(pill_crop, (46, 16, 101), inset=3)
                self.assertGreater(count, 30)
                self.assertLessEqual(abs(icx - (pill_crop.width - 1) / 2.0), 2.0)
                self.assertLessEqual(abs(icy - (pill_crop.height - 1) / 2.0), 2.0)

            # Brawl overview sheet with empty unspent_souls_at_deaths + 5 Street Brawl rounds
            report = _build_mock_report(game_mode=4)
            assert report.meta is not None and report.demo is not None
            report.demo.unspent_souls_at_deaths = []
            report.demo.unused_actives_summary = {
                "total_unused_instances": 14,
                "total_unused_active_instances": 4,
                "total_unused_ability_instances": 10,
            }
            report.meta.brawl_rounds = [
                {"round_index": 1, "round_duration_s": 72.0, "won_round": True, "target_deaths_count": 1},
                {"round_index": 2, "round_duration_s": 259.0, "won_round": True, "target_deaths_count": 2},
                {"round_index": 3, "round_duration_s": 145.0, "won_round": False, "target_deaths_count": 2},
                {"round_index": 4, "round_duration_s": 198.0, "won_round": False, "target_deaths_count": 3},
                {"round_index": 5, "round_duration_s": 164.0, "won_round": True, "target_deaths_count": 2},
            ]
            brawl_ov = td_path / "overview_brawl.png"
            render_match_overview_sheet(report, {}, brawl_ov)
            with Image.open(brawl_ov) as ov_img:
                self.assertEqual(ov_img.size, OVERVIEW_SHEET_SIZE)
                # Verify green bar for Round 1 (win) and crimson bar for Round 3 (loss) + optical centering of W/L
                inner_x0 = 728 + 18
                usable_w = (1424 - 18 - inner_x0) - 24
                slot_w = usable_w / 5.0
                bar_w = min(78, max(28, int(slot_w * 0.62)))
                plot_top = (502 + 114 + 18) + 22
                plot_bot = (502 + 242) - 22
                plot_h = plot_bot - plot_top
                for r_idx, dur_s, expected_bg in ((0, 72.0, (21, 128, 61)), (2, 145.0, (159, 18, 57))):
                    cx = inner_x0 + 12 + (r_idx + 0.5) * slot_w
                    bh = max(22, int(round((dur_s / 259.0) * plot_h)))
                    bx0 = int(round(cx - bar_w / 2.0))
                    bx1 = bx0 + bar_w
                    by0 = plot_bot - bh
                    bar_crop = ov_img.crop((bx0, by0, bx1 + 1, plot_bot + 1))
                    (icx, icy), _, count = _measure_ink_center(bar_crop, expected_bg, inset=3)
                    self.assertGreater(count, 10)
                    self.assertLessEqual(abs(icx - (bar_crop.width - 1) / 2.0), 2.0)
                    self.assertLessEqual(abs(icy - (bar_crop.height - 1) / 2.0), 2.0)

    def test_render_match_overview_sheet_standard_and_brawl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            minimap_path = _make_mock_minimap(td_path / "minimap_midtown_mid.png")

            for mode in (1, 4):
                report = _build_mock_report(game_mode=mode)
                out_png = td_path / f"overview_mode_{mode}.png"
                assets = {"minimap_path": str(minimap_path)} if mode == 1 else {}
                res = render_match_overview_sheet(report, assets, out_png)
                self.assertEqual(res, out_png)
                with Image.open(out_png) as img:
                    self.assertEqual(img.size, OVERVIEW_SHEET_SIZE)
                    self.assertGreater(max(ImageStat.Stat(img).stddev), 15.0)

                    # Live crop lint on header Victory/Defeat pill at (18, 16, h=28)
                    lbl = "VICTORY" if report.won else "DEFEAT"
                    bg = (5, 46, 22) if report.won else (69, 10, 10)
                    f_badge = load_font("bold", 12)
                    tmp_d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
                    bb = tmp_d.textbbox((0, 0), lbl, font=f_badge)
                    pw = int(math.ceil((bb[2] - bb[0]) + 24))
                    pill_crop = img.crop((18, 16, 18 + pw + 1, 16 + 28 + 1))
                    (icx, icy), _, _ = _measure_ink_center(pill_crop, bg, inset=3)
                    self.assertLessEqual(abs(icx - (pill_crop.width - 1) / 2.0), 2.0)
                    self.assertLessEqual(abs(icy - (pill_crop.height - 1) / 2.0), 2.0)

    def test_ffmpeg_video_slicer_and_hud_micro_strip(self) -> None:
        ffmpeg = find_ffmpeg()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            video_path = td_path / "synthetic_1080p.mp4"
            cmd = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=1920x1080:rate=5:duration=2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(video_path),
            ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
            self.assertEqual(
                proc.returncode,
                0,
                f"Failed to create synthetic test video: {proc.stderr.decode('utf-8', errors='replace')}",
            )

            moment = KeyMoment(
                moment_id="m1",
                kind="death",
                match_time_s=1.8,
                start_time_s=0.1,
                end_time_s=1.9,
                tick=115,
                start_tick=6,
                end_tick=122,
                headline="DEATH #1 @ 00:02 — Synthetic Test",
            )
            out_dir = td_path / "sliced"
            outputs = slice_video_contact_sheets(video_path, [moment], out_dir, clock_offset_s=0.0, ffmpeg_bin=ffmpeg)
            self.assertEqual(len(outputs), 1)
            entry = outputs[0]
            sheet_path = Path(entry["contact_sheet_path"])
            hud_path = Path(entry["hud_strip_path"])
            self.assertTrue(sheet_path.is_file())
            self.assertTrue(hud_path.is_file())
            self.assertEqual(len(entry["frame_times_s"]), 9)
            self.assertEqual(len(entry["hud_times_s"]), 5)

            with Image.open(sheet_path) as sheet_img:
                self.assertEqual(sheet_img.size, VIDEO_SHEET_SIZE)
                self.assertGreater(max(ImageStat.Stat(sheet_img).stddev), 20.0)

            with Image.open(hud_path) as hud_img:
                # 5 columns x 400px + 4*8px gutters + 2*12px margins = 2056px wide
                # 46 header + 12 pad + 24 col_hdr + 280 + 8 + 180 + 8 + 180 + 12 = 750px high
                self.assertEqual(hud_img.size, (2056, 750))
                self.assertGreater(max(ImageStat.Stat(hud_img).stddev), 20.0)

                # Optical centering lint on the final death column header bar in HUD micro-strip
                col4_x0 = 12 + 4 * (400 + 8)
                col_hdr_crop = hud_img.crop((col4_x0, 58, col4_x0 + 400, 81))
                (icx, icy), _, _ = _measure_ink_center(col_hdr_crop, (127, 29, 29), inset=3)
                self.assertLessEqual(abs(icx - (col_hdr_crop.width - 1) / 2.0), 2.0)
                self.assertLessEqual(abs(icy - (col_hdr_crop.height - 1) / 2.0), 2.0)

    def test_write_vconsole_replay_cfg(self) -> None:
        moment, _ = _build_mock_fight()
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            cfg_path = write_vconsole_replay_cfg(
                153502247,
                [moment],
                {"cluster_id": 14, "replay_salt": 987654321},
                out_dir,
            )
            self.assertEqual(cfg_path, out_dir / "coach_capture_153502247.cfg")
            self.assertTrue(cfg_path.is_file())
            text = cfg_path.read_text(encoding="utf-8")
            self.assertIn("-console -condebug -vconsole", text)
            self.assertIn('"con_enable" "true"', text)
            self.assertIn("http://replay14.valve.net/1422450/153502247_987654321.dem.bz2", text)
            self.assertIn(f'alias coach_m1 "demo_gototick {moment.start_tick}; demo_timescale 1;', text)
            self.assertIn('alias coach_slow "demo_timescale 0.25"', text)
            self.assertIn('alias coach_normal "demo_timescale 1"', text)


if __name__ == "__main__":
    unittest.main()
