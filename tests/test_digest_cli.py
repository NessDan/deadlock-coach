"""Fast unit tests for deadlock.digest and deadlock.cli."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

from deadlock.api_client import DeadlockAPIError
from deadlock.cli import DEFAULT_OUT_DIR, build_parser, main
from deadlock.contracts import (
    DEFAULT_ACCOUNT_ID,
    DamageChunk,
    DemoForensicsSummary,
    FightWindowTelemetry,
    KeyMoment,
    MatchForensicsReport,
    MetaForensicsSummary,
    PlayerActorSnapshot,
    PlayerRosterEntry,
    account_to_steam64,
)
from deadlock.digest import (
    build_match_digest,
    build_trends_digest,
    estimate_image_tokens,
    estimate_text_tokens,
)


def _make_png(path: Path, width: int, height: int, color: tuple[int, int, int] = (20, 24, 34)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), color)
    img.save(path, format="PNG")
    return path


def _sample_standard_report(match_id: int = 153502247, include_demo: bool = True) -> MatchForensicsReport:
    roster = [
        PlayerRosterEntry(
            account_id=DEFAULT_ACCOUNT_ID,
            steam_id64=account_to_steam64(DEFAULT_ACCOUNT_ID),
            name="NessDan",
            team=0,
            hero_id=19,
            hero_name="Shiv",
            pawn_entindex=42,
            controller_entindex=12,
            player_slot=0,
            is_target=True,
        ),
        PlayerRosterEntry(
            account_id=1002,
            steam_id64=account_to_steam64(1002),
            name="EnemyWarden",
            team=1,
            hero_id=25,
            hero_name="Warden",
            pawn_entindex=77,
            controller_entindex=18,
            player_slot=6,
            is_target=False,
        ),
    ]
    meta = MetaForensicsSummary(
        match_id=match_id,
        game_mode=1,
        game_mode_label="6v6 Standard",
        duration_s=3660.0,
        won=False,
        target_player={
            "name": "NessDan",
            "hero_name": "Shiv",
            "kills": 11,
            "deaths": 8,
            "assists": 14,
            "net_worth": 64200,
            "player_damage": 58400,
            "boss_damage": 9200,
            "player_healing": 14500,
            "last_hits": 245,
            "denies": 14,
        },
        roster=roster,
        lane_summary={
            "assigned_lane": 1,
            "last_hits_9m": 38,
            "denies_9m": 4,
            "deny_ratio": 4 / 42,
            "net_worth_9m": 7100,
            "lane_opponent_nw_9m": 8200,
            "net_worth_diff_9m": -1100,
            "lane_opponent_hero": "Warden",
            "deaths_9m": 2,
        },
        economy_snapshots=[
            {
                "label": "09:00",
                "net_worth": 7100,
                "souls_per_min": 789,
                "soul_sources": {"lane_creeps": 4900, "neutrals": 600, "players": 900, "objectives": 700},
                "team_nw_lead": -1800,
            },
            {
                "label": "15:00",
                "net_worth": 14800,
                "souls_per_min": 987,
                "soul_sources": {"lane_creeps": 9100, "neutrals": 2400, "players": 2100, "objectives": 1200},
                "team_nw_lead": 900,
            },
            {
                "label": "End",
                "net_worth": 64200,
                "souls_per_min": 1052,
                "soul_sources": {"lane_creeps": 31000, "neutrals": 15200, "players": 11500, "objectives": 6500},
                "team_nw_lead": -5400,
            },
        ],
        build_audit={
            "slot_counts": {"weapon": 4, "vitality": 4, "spirit": 4},
            "active_items": ["Debuff Remover", "Warp Stone"],
            "counter_items_bought": ["Bullet Armor"],
            "missing_counters": ["Improved Spirit Armor"],
            "purchase_timeline": [
                {"game_time_s": 120, "name": "Close Quarters", "slot": "weapon", "cost": 800, "is_active": False},
                {"game_time_s": 890, "name": "Debuff Remover", "slot": "vitality", "cost": 3200, "is_active": True},
                {"game_time_s": 1420, "name": "Warp Stone", "slot": "weapon", "cost": 3200, "is_active": True},
            ],
        },
        enemy_damage_profile={
            "weapon_damage": 88000,
            "spirit_damage": 142000,
            "other_damage": 12000,
            "weapon_pct": 36.4,
            "spirit_pct": 58.7,
            "dominant_type": "Spirit-heavy",
            "top_threats": [{"hero_name": "Warden", "total_damage": 52000, "dominant_type": "Spirit"}],
        },
        patch_benchmarks={
            "hero_winrate": 0.512,
            "top_items": [{"name": "Improved Spirit Armor", "winrate": 0.561}],
            "hard_counters": [{"hero_name": "Warden", "winrate": 0.468}],
        },
        key_leaks=[
            {"title": "Late Spirit Resistance", "detail": "Took 58.7% Spirit damage without Spirit Armor.", "severity": 81}
        ],
    )

    demo = None
    if include_demo:
        m1 = KeyMoment(
            moment_id="m1",
            kind="death",
            match_time_s=1122.0,
            start_time_s=1107.0,
            end_time_s=1127.0,
            tick=71808,
            start_tick=70848,
            end_tick=72128,
            severity_score=91.5,
            headline="DEATH #1 @ 18:42 — Killed by Warden (TTK 4.2s)",
            pos_xyz=(1240.0, -3420.0, 256.0),
            unspent_souls=3650,
            unused_actives=["Debuff Remover"],
            unused_abilities=["Killing Blow"],
            minimap_warning_s=7.4,
            melee_parry_notes=["Heavy melee parried at -1.2s"],
            damage_taken_weapon=520.0,
            damage_taken_spirit=1480.0,
            damage_taken_other=120.0,
            damage_dealt_total=940.0,
            headshot_crit_rate=0.22,
            ttk_s=4.2,
            killer_hero="Warden",
            ally_pings_pre_window=2,
        )
        m2 = KeyMoment(
            moment_id="m2",
            kind="death",
            match_time_s=2100.0,
            start_time_s=2085.0,
            end_time_s=2105.0,
            tick=134400,
            start_tick=133440,
            end_tick=134720,
            severity_score=84.0,
            headline="DEATH #2 @ 35:00 — Killed by Warden (TTK 2.9s)",
            pos_xyz=(-880.0, 2110.0, 128.0),
            unspent_souls=1950,
            unused_actives=["Warp Stone"],
            unused_abilities=[],
            minimap_warning_s=1.5,
            melee_parry_notes=[],
            damage_taken_weapon=900.0,
            damage_taken_spirit=1100.0,
            damage_taken_other=50.0,
            damage_dealt_total=610.0,
            headshot_crit_rate=0.18,
            ttk_s=2.9,
            killer_hero="Warden",
            ally_pings_pre_window=0,
        )
        t1 = FightWindowTelemetry(
            moment_id="m1",
            frames_by_tick={
                71424: [
                    PlayerActorSnapshot(71424, 1116.0, 42, 19, "Shiv", 0, True, 1100.0, -3200.0, 256.0, 1800, 2100, yaw_deg=45.0),
                    PlayerActorSnapshot(71424, 1116.0, 77, 25, "Warden", 1, False, 1600.0, -3500.0, 256.0, 2200, 2200, revealed_to_target_team=True),
                ],
                71808: [
                    PlayerActorSnapshot(71808, 1122.0, 42, 19, "Shiv", 0, True, 1240.0, -3420.0, 256.0, 0, 2100, yaw_deg=110.0),
                ],
            },
            damage_events=[
                DamageChunk(71744, 1121.0, 77, 42, "Warden", "Shiv", 640.0, damage_absorbed=80.0, citadel_type=2, ability_name="Alchemical Flask"),
                DamageChunk(71792, 1121.75, 42, 77, "Shiv", "Warden", 310.0, crit_damage=120.0, hitgroup_id=1, ability_name="Shotgun"),
            ],
            ability_casts=[{"match_time_s": 1120.5, "caster_name": "Warden", "ability_name": "Binding Word"}],
            melee_parry_events=[{"match_time_s": 1120.8, "actor_name": "Shiv", "kind": "Heavy Melee", "note": "Parried"}],
            pings=[{"match_time_s": 1117.0, "sender_name": "AllyDynamo", "ping_type": "Danger"}],
        )
        demo = DemoForensicsSummary(
            match_id=match_id,
            game_start_curtime=45.0,
            tick_offset=128,
            cost_units=42,
            query_count=18,
            roster=roster,
            net_worth_timeline=[
                {"match_time_s": 600.0, "target_team_lead": -1500},
                {"match_time_s": 1500.0, "target_team_lead": 4200},
                {"match_time_s": 3600.0, "target_team_lead": -5400},
            ],
            unspent_souls_at_deaths=[
                {"match_time_s": 1122.0, "unspent_souls": 3650, "in_shop": False, "killer_hero": "Warden"},
                {"match_time_s": 2100.0, "unspent_souls": 1950, "in_shop": False, "killer_hero": "Warden"},
            ],
            unused_actives_summary={
                "total_deaths": 2,
                "deaths_with_unused_actives": 2,
                "deaths_with_unused_abilities": 1,
                "deaths_with_any_unused": 2,
                "active_counts": {"Debuff Remover": 1, "Warp Stone": 1},
                "ability_counts": {"Killing Blow": 1},
            },
            minimap_awareness_summary={"warned_deaths": 1, "blind_deaths": 1, "avg_warning_s": 7.4},
            combat_micro_summary={
                "damage_taken_weapon": 1420.0,
                "damage_taken_spirit": 2580.0,
                "damage_taken_other": 170.0,
                "damage_dealt_total": 1550.0,
                "damage_absorbed_total": 240.0,
                "headshot_crit_rate": 0.20,
            },
            melee_parry_summary={"heavy_melee_attempts": 3, "parry_attempts": 1, "summary": "1 heavy melee parried"},
            ping_summary={"total_pings": 24, "ally_pings_before_deaths": 2},
            moments=[m1, m2],
            window_telemetry={"m1": t1},
        )

    return MatchForensicsReport(
        match_id=match_id,
        account_id=DEFAULT_ACCOUNT_ID,
        target_name="NessDan",
        target_hero="Shiv",
        game_mode=1,
        game_mode_label="6v6 Standard",
        duration_s=3660.0,
        won=False,
        meta=meta,
        demo=demo,
        salts={"cluster_id": 1, "metadata_salt": 12345, "replay_salt": 67890},
        generated_at="2026-12-18T10:00:00+00:00",
    )


def _assert_markdown_tables_well_formed(testcase: unittest.TestCase, markdown: str) -> None:
    """Assert every Markdown table row has the exact same column count as its header row."""
    table_lines: list[tuple[int, str]] = []
    tables_checked = 0

    def _flush() -> None:
        nonlocal tables_checked
        if not table_lines:
            return
        tables_checked += 1
        header_ln, header = table_lines[0]
        expected_cols = len(header.strip().strip("|").split("|"))
        for ln_no, row in table_lines[1:]:
            cols = len(row.strip().strip("|").split("|"))
            testcase.assertEqual(
                cols,
                expected_cols,
                f"Broken Markdown table at line {ln_no} (header at line {header_ln} has {expected_cols} cols, got {cols}): {row}",
            )
        table_lines.clear()

    for idx, raw in enumerate(markdown.splitlines(), start=1):
        stripped = raw.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            table_lines.append((idx, stripped))
        else:
            _flush()
    _flush()
    testcase.assertGreater(tables_checked, 0, "Expected at least one Markdown table")


def _sample_brawl_report(match_id: int = 153467453, include_demo: bool = False) -> MatchForensicsReport:
    meta = MetaForensicsSummary(
        match_id=match_id,
        game_mode=4,
        game_mode_label="4v4 Street Brawl",
        duration_s=620.0,
        won=True,
        target_player={
            "name": "NessDan",
            "hero_name": "Haze",
            "kills": 9,
            "deaths": 3,
            "assists": 6,
            "net_worth": 18400,
            "player_damage": 21500,
            "boss_damage": 0,
            "player_healing": 1200,
        },
        roster=[
            PlayerRosterEntry(DEFAULT_ACCOUNT_ID, account_to_steam64(DEFAULT_ACCOUNT_ID), "NessDan", 0, 13, "Haze", is_target=True),
            PlayerRosterEntry(2001, account_to_steam64(2001), "Rival", 1, 6, "Infernus", is_target=False),
        ],
        lane_summary={
            "mode": "4v4_street_brawl",
            "applicable": False,
            "total_rounds": 3,
            "rounds_won": 2,
            "rounds_lost": 1,
            "avg_round_duration_s": 148.3,
            "opening_pick_deaths_count": 2,
            "opening_pick_rate_pct": 66.7,
            "target_damage_share_pct": 24.5,
            "avg_ttk_s": 8.4,
        },
        brawl_rounds=[
            {
                "round_index": 1,
                "round_duration_s": 135,
                "winning_team": 0,
                "won_round": True,
                "target_deaths_count": 1,
                "team_deaths_count": 1,
                "enemy_deaths_count": 4,
                "target_was_opening_pick": True,
                "first_death_overall_is_target": False,
                "first_death_overall_hero": "Seven",
                "drafted_items": [{"name": "Active Reload"}],
            },
            {
                "round_index": 2,
                "round_duration_s": 148,
                "winning_team": 1,
                "won_round": False,
                "target_deaths_count": 2,
                "team_deaths_count": 4,
                "enemy_deaths_count": 2,
                "target_was_opening_pick": True,
                "first_death_overall_is_target": True,
                "first_death_overall_hero": "Haze",
                "drafted_items": [{"name": "Bullet Resist Shredder"}],
            },
            {
                "round_index": 3,
                "round_duration_s": 162,
                "winning_team": 0,
                "won_round": True,
                "target_deaths_count": 0,
                "team_deaths_count": 2,
                "enemy_deaths_count": 4,
                "target_was_opening_pick": False,
                "first_death_overall_is_target": False,
                "first_death_overall_hero": "Infernus",
                "drafted_items": [{"name": "Divine Barrier"}],
            },
        ],
        enemy_damage_profile={
            "weapon_damage": 6000,
            "spirit_damage": 24000,
            "misc_damage": 500,
            "weapon_share_pct": 19.7,
            "spirit_share_pct": 78.7,
            "weapon_vs_spirit_pct": {"weapon": 20.0, "spirit": 80.0},
            "dominant_threat_type": "spirit",
        },
        build_audit={
            "active_items": [{"name": "Divine Barrier", "game_time_s": 420}],
            "spirit_defense_items": [{"name": "Divine Barrier", "game_time_s": 420}],
            "defense_audit_notes": ["First Spirit counter-item (Divine Barrier) arrived late at 07:00."],
        },
    )
    demo = None
    if include_demo:
        bm1 = KeyMoment(
            moment_id="moment_1",
            kind="death",
            match_time_s=240.0,
            start_time_s=225.0,
            end_time_s=245.0,
            tick=15360,
            start_tick=14400,
            end_tick=15680,
            severity_score=112.0,
            headline="DEATH #1 @ 04:00 — Killed by Shiv (TTK 5.1s)",
            pos_xyz=(1200.0, -400.0, 200.0),
            unspent_souls=34000,  # Intentionally stale Brawl gold value — digest MUST suppress it!
            unused_actives=["Divine Barrier"],
            unused_abilities=["Smoke Bomb"],
            minimap_warning_s=7.2,
            damage_taken_weapon=300.0,
            damage_taken_spirit=1900.0,
            damage_taken_other=0.0,
            damage_dealt_total=1450.0,
            headshot_crit_rate=32.5,
            ttk_s=5.1,
            killer_hero="Shiv",
        )
        demo = DemoForensicsSummary(
            match_id=match_id,
            game_start_curtime=12.0,
            tick_offset=0,
            cost_units=12,
            query_count=16,
            unspent_souls_at_deaths=[],
            unused_actives_summary={
                "deaths_analyzed": 3,
                "deaths_with_unused": 2,
                "deaths_with_unused_active": 1,
                "deaths_with_unused_ability": 2,
                "by_item": {"Divine Barrier": 1},
                "by_ability": {"Smoke Bomb": 2},
                "per_death": [
                    {"death_index": 1, "tick": 15360, "match_time_s": 240.0, "unused_actives": ["Divine Barrier"], "unused_abilities": ["Smoke Bomb"]},
                    {"death_index": 2, "tick": 21000, "match_time_s": 328.0, "unused_actives": [], "unused_abilities": ["Smoke Bomb"]},
                    {"death_index": 3, "tick": 26000, "match_time_s": 406.0, "unused_actives": [], "unused_abilities": []},
                ],
            },
            minimap_awareness_summary={
                "total_deaths": 3,
                "warned_deaths": 2,
                "blind_flank_deaths_lt_4s": 1,
                "awareness_ratio_pct": 66.7,
                "avg_warning_s": 7.2,
                "per_death": [{"death_index": 1, "killer_hero": "Shiv", "minimap_warning_s": 7.2, "warned": True}],
            },
            combat_micro_summary={
                "damage_taken_weapon": 5200.0,
                "damage_taken_spirit": 22800.0,
                "damage_taken_other": 400.0,
                "damage_dealt_weapon": 18000.0,
                "damage_dealt_spirit": 9200.0,
                "damage_dealt_total": 27200.0,
                "damage_absorbed_total": 1400.0,
                "headshot_crit_rate_pct": 34.2,
            },
            melee_parry_summary={"target_heavy_melees": 3, "target_parries": 1, "potential_parried_melees": 0, "successful_counter_parries": 1},
            ping_summary={"total_pings": 10, "ally_pings": 3, "ally_pings_before_deaths": 0},
            moments=[bm1],
        )
    return MatchForensicsReport(
        match_id=match_id,
        account_id=DEFAULT_ACCOUNT_ID,
        target_name="NessDan",
        target_hero="Haze",
        game_mode=4,
        game_mode_label="4v4 Street Brawl",
        duration_s=620.0,
        won=True,
        meta=meta,
        demo=demo,
        generated_at="2026-12-18T10:05:00+00:00",
    )


class TestTokenEstimation(unittest.TestCase):
    def test_estimate_text_tokens(self) -> None:
        self.assertEqual(estimate_text_tokens(""), 1)
        self.assertEqual(estimate_text_tokens("abcd"), 1)
        self.assertEqual(estimate_text_tokens("a" * 4000), 1000)

    def test_estimate_image_tokens_dimensions_and_tiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            overview = _make_png(root / "overview.png", 1440, 900)
            m1 = _make_png(root / "moment_1.png", 1440, 1160)
            vid = _make_png(root / "video_moment_1.png", 1920, 1080)
            hud = _make_png(root / "video_hud_strip_1.png", 1600, 320)
            small = _make_png(root / "badge.png", 512, 256)
            missing = root / "does_not_exist.png"

            est = estimate_image_tokens([overview, m1, vid, hud, small, missing])
            self.assertEqual(est["count"], 6)
            self.assertEqual(est["existing_count"], 5)

            by_name = {item["filename"]: item for item in est["images"]}
            # 1440x900 -> 2x2=4 tiles (1032) & 1290 high-res
            self.assertEqual(by_name["overview.png"]["tiles"], 4)
            self.assertEqual(by_name["overview.png"]["tile_tokens"], 4 * 258)
            self.assertEqual(by_name["overview.png"]["high_res_tokens"], 1290)
            # 1440x1160 -> 2x2=4 tiles (1032) & 1290 high-res
            self.assertEqual(by_name["moment_1.png"]["tiles"], 4)
            self.assertEqual(by_name["moment_1.png"]["high_res_tokens"], 1290)
            # 1920x1080 -> 3x2=6 tiles (1548) & 1290 high-res
            self.assertEqual(by_name["video_moment_1.png"]["tiles"], 6)
            self.assertEqual(by_name["video_moment_1.png"]["tile_tokens"], 6 * 258)
            self.assertEqual(by_name["video_moment_1.png"]["high_res_tokens"], 1290)
            # HUD strip -> 3x1=3 tiles (774) & 258 high-res strip
            self.assertEqual(by_name["video_hud_strip_1.png"]["kind"], "strip")
            self.assertEqual(by_name["video_hud_strip_1.png"]["tiles"], 3)
            self.assertEqual(by_name["video_hud_strip_1.png"]["tile_tokens"], 3 * 258)
            self.assertEqual(by_name["video_hud_strip_1.png"]["high_res_tokens"], 258)
            # Small 512x256 -> 1x1=1 tile (258) & 258 strip
            self.assertEqual(by_name["badge.png"]["high_res_tokens"], 258)
            # Missing file -> 0
            self.assertFalse(by_name["does_not_exist.png"]["exists"])
            self.assertEqual(by_name["does_not_exist.png"]["high_res_tokens"], 0)

            expected_high_res = 1290 * 3 + 258 * 2
            expected_tiles = (4 + 4 + 6 + 3 + 1) * 258
            self.assertEqual(est["total_high_res_tokens"], expected_high_res)
            self.assertEqual(est["total_tile_tokens"], expected_tiles)


class TestDigestGeneration(unittest.TestCase):
    def test_standard_6v6_digest_and_packet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = [
                _make_png(root / "overview.png", 1440, 900),
                _make_png(root / "moment_1.png", 1440, 1160),
                _make_png(root / "moment_2.png", 1440, 1160),
            ]
            video_sheets = [
                _make_png(root / "video_moment_1.png", 1920, 1080),
                _make_png(root / "video_hud_strip_1.png", 1600, 320),
            ]
            cfg_path = root / "coach_capture_153502247.cfg"
            cfg_path.write_text("alias coach_m1 \"demo_gototick 70848\"\n", encoding="utf-8")

            report = _sample_standard_report()
            md, packet = build_match_digest(
                report,
                images,
                video_sheet_paths=video_sheets,
                replay_cfg_path=cfg_path,
            )

            # Exact text-token self-consistency inside audit table & packet
            actual_text_tokens = estimate_text_tokens(md)
            self.assertEqual(packet["token_budget"]["text_tokens"], actual_text_tokens)
            self.assertIn(f"| {actual_text_tokens:,} | {actual_text_tokens:,} |", md)

            # All 5 sections + key forensic details present
            self.assertIn("## 1. Verified Token Budget Audit", md)
            self.assertIn("## 2. 6v6 Standard Macro, Lane Economy & Build Audit", md)
            self.assertIn("0–9m Lane Efficiency Audit", md)
            self.assertIn("Improved Spirit Armor", md)
            self.assertIn("## 3. Tick-Level `.dem` Execution Scorecard", md)
            self.assertIn("Combat Damage Taken Mix (64 Hz Match)", md)
            self.assertNotIn("Combat Damage Taken Mix (Windows)", md)
            self.assertIn("3,650", md)
            self.assertIn("Debuff Remover", md)
            self.assertIn("Killing Blow", md)
            self.assertIn("7.4s", md)
            self.assertIn("## 4. Moment-by-Moment Fight Forensics", md)
            self.assertIn("`moment_1.png`", md)
            self.assertIn("`video_moment_1.png`", md)
            self.assertIn("`video_hud_strip_1.png`", md)
            self.assertIn("`coach_m1`", md)
            self.assertIn("## 5. Concrete Prioritized Action Plan (Top 3 Highest-ROI Fixes)", md)
            self.assertEqual(len(packet["prioritized_action_plan"]), 3)
            for item in packet["prioritized_action_plan"]:
                self.assertLessEqual(item["impact_score"], 100.0)
            _assert_markdown_tables_well_formed(self, md)

            # Packet must be JSON serializable
            encoded = json.dumps(packet)
            self.assertIn("153502247", encoded)

    def test_street_brawl_4v4_digest_branches_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = [
                _make_png(root / "overview.png", 1440, 900),
                _make_png(root / "moment_1.png", 1440, 1160),
            ]
            report = _sample_brawl_report(include_demo=True)
            md, packet = build_match_digest(report, images)

            _assert_markdown_tables_well_formed(self, md)
            self.assertIn("## 2. 4v4 Street Brawl Macro, Round-by-Round & Draft Audit", md)
            self.assertIn("Street Brawl Round-by-Round Breakdown", md)
            self.assertIn("| R1 |", md)
            # Non-contradictory opening-pick copy: R1 had Seven die first overall, R2 had Haze die first overall
            self.assertIn("**First death on your team**; Round first death: Seven", md)
            self.assertIn("**First blood victim (opening pick)**", md)
            self.assertNotIn("Target died first (opening pick)", md)
            self.assertNotIn("0–9m Lane Efficiency Audit", md)

            # Zero 6v6 shop / unspent-souls / wave / zipline copy anywhere in Street Brawl digest
            self.assertEqual(
                re.findall(r"\b(shop|wave|zipline|unspent)\b", md, flags=re.IGNORECASE),
                [],
                "Found 6v6-only shop/wave/zipline/unspent copy in 4v4 Street Brawl digest",
            )
            md_lower = md.lower()
            self.assertNotIn("crit >= 3,200", md_lower)
            self.assertNotIn("crit >=3.2k", md_lower)
            self.assertIn("Combat Damage Taken Mix (64 Hz Match)", md)
            self.assertIn("### Unused Off-CD Actives & Abilities at Death (Per-Death Audit)", md)
            self.assertEqual(packet["game_mode"], 4)
            self.assertEqual(len(packet["prioritized_action_plan"]), 3)

    def test_trends_digest_splits_modes_and_leaks(self) -> None:
        trends = {
            "account_id": DEFAULT_ACCOUNT_ID,
            "player_name": "NessDan",
            "total_matches": 29,
            "date_range": "2026-11-01 to 2026-12-18",
            "standard_6v6": {
                "matches": 18,
                "wins": 10,
                "losses": 8,
                "winrate": 10 / 18,
                "avg_kda": 2.45,
                "deaths_per_10m": 2.1,
                "net_worth_per_min": 1040,
                "avg_last_hits": 182,
                "avg_denies": 11.4,
                "avg_duration_s": 2150,
                "heroes": [
                    {"hero_name": "Shiv", "games": 9, "wins": 5, "losses": 4, "avg_kda": 2.6, "deaths_per_10m": 1.9, "net_worth_per_min": 1090},
                    {"hero_name": "Haze", "games": 5, "wins": 3, "losses": 2, "avg_kda": 2.8, "deaths_per_10m": 2.0, "net_worth_per_min": 1015},
                ],
            },
            "street_brawl_4v4": {
                "matches": 11,
                "wins": 7,
                "losses": 4,
                "winrate": 7 / 11,
                "avg_kda": 3.10,
                "deaths_per_10m": 3.4,
                "net_worth_per_min": 1620,
                "avg_duration_s": 610,
                "heroes": [
                    {"hero_name": "Haze", "games": 6, "wins": 4, "losses": 2, "avg_kda": 3.4, "deaths_per_10m": 3.1, "net_worth_per_min": 1680},
                ],
            },
            "recurring_leaks": [
                {
                    "title": "Mid-Game Death Spikes",
                    "mode": "6v6 Standard",
                    "detail": "Deaths/10m rises in 25m+ losses.",
                    "action": "Reset to spend >=1600 souls before side-lane pushes.",
                }
            ],
        }
        md = build_trends_digest(trends)
        _assert_markdown_tables_well_formed(self, md)
        self.assertIn("Standard 6v6 (Midtown)", md)
        self.assertIn("Street Brawl 4v4", md)
        self.assertIn("| **Shiv** | 9 |", md)
        self.assertIn("| **Haze** | 6 |", md)
        self.assertIn("Mid-Game Death Spikes", md)


class TestCLI(unittest.TestCase):
    def test_parser_arguments(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "analyze",
                "153502247",
                "--account",
                "12345",
                "--video",
                "clip.mp4",
                "--clock-offset",
                "4.5",
                "--max-moments",
                "4",
                "--prepare-cfg",
                "--out-dir",
                "custom_out",
                "--no-demo",
            ]
        )
        self.assertEqual(args.command, "analyze")
        self.assertEqual(args.match_id, "153502247")
        self.assertEqual(args.account, 12345)
        self.assertEqual(args.video, Path("clip.mp4"))
        self.assertAlmostEqual(args.clock_offset, 4.5)
        self.assertEqual(args.max_moments, 4)
        self.assertTrue(args.prepare_cfg)
        self.assertEqual(args.out_dir, Path("custom_out"))
        self.assertTrue(args.no_demo)

        from deadlock import cli as _cli_mod

        t_args = parser.parse_args(["trends", "--limit", "15"])
        self.assertEqual(t_args.command, "trends")
        self.assertEqual(t_args.account, DEFAULT_ACCOUNT_ID)
        self.assertEqual(t_args.limit, 15)
        self.assertEqual(t_args.out_dir, DEFAULT_OUT_DIR)
        self.assertEqual(t_args.out_dir.name, "output")
        self.assertEqual(t_args.out_dir.parent, Path(_cli_mod.__file__).resolve().parent.parent)

        name_args = parser.parse_args(["analyze", "latest", "--account", "SamplePlayer92"])
        self.assertEqual(name_args.account, "SamplePlayer92")

        steam64_args = parser.parse_args(["analyze", "latest", "--account", "76561197970265731"])
        self.assertEqual(steam64_args.account, 10000003)

        url_args = parser.parse_args(
            ["trends", "--account", "https://steamcommunity.com/id/VanityHero31/"]
        )
        self.assertEqual(url_args.account, "https://steamcommunity.com/id/VanityHero31/")

        from deadlock.cli import _select_match_out_dir
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(_select_match_out_dir(root, 152179431, 10000001), root / "152179431")
            (root / "152179431").mkdir(parents=True)
            (root / "152179431" / "match_152179431_packet.json").write_text(
                json.dumps({"account_id": 10000001}), encoding="utf-8"
            )
            # Same account reuses base dir; different account gets isolated `<match_id>_<account_id>`
            self.assertEqual(_select_match_out_dir(root, 152179431, 10000001), root / "152179431")
            self.assertEqual(
                _select_match_out_dir(root, 152179431, 10000002),
                root / "152179431_10000002",
            )

    def test_cli_analyze_end_to_end_mocked(self) -> None:
        report = _sample_standard_report()

        with tempfile.TemporaryDirectory() as tmp:
            out_root = Path(tmp) / "out"
            dummy_video = Path(tmp) / "recording.mp4"
            dummy_video.write_bytes(b"fake-mp4")

            fake_client = MagicMock()
            fake_client.get_match_metadata.return_value = {
                "match_id": 153502247,
                "game_mode": 1,
                "players": [{"account_id": 10000001, "hero_id": 19}],
            }
            fake_client.get_assets.return_value = {"heroes_by_id": {19: {"name": "Shiv"}}, "hero_icon_paths": {}}
            fake_client.prefetch_hero_icons.return_value = {}
            fake_client.get_patch_analytics.return_value = {}
            fake_client.get_match_salts.return_value = {"replay_salt": 999}

            def fake_overview(_report, _assets, out_path):
                return _make_png(Path(out_path), 1440, 900)

            def fake_fight(_moment, _tel, _assets, out_path, report_meta=None):
                return _make_png(Path(out_path), 1440, 1160)

            def fake_video(_vpath, _moments, out_dir, clock_offset_s=0.0):
                p1 = _make_png(Path(out_dir) / "video_moment_1.png", 1920, 1080)
                p2 = _make_png(Path(out_dir) / "video_hud_strip_1.png", 1600, 320)
                return [{"sheet_path": p1, "hud_strip_path": p2}]

            def fake_cfg(mid, _moments, _salts, out_dir):
                cfg = Path(out_dir) / f"coach_capture_{mid}.cfg"
                cfg.write_text("// replay cfg\n", encoding="utf-8")
                return cfg

            stdout_buf = io.StringIO()
            with (
                patch("deadlock.cli.DeadlockAPIClient", return_value=fake_client),
                patch("deadlock.cli.analyze_meta", return_value=report.meta),
                patch("deadlock.cli.analyze_demo", return_value=report.demo),
                patch("deadlock.cli.render_match_overview_sheet", side_effect=fake_overview),
                patch("deadlock.cli.render_fight_contact_sheet", side_effect=fake_fight),
                patch("deadlock.cli.slice_video_contact_sheets", side_effect=fake_video),
                patch("deadlock.cli.write_vconsole_replay_cfg", side_effect=fake_cfg),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = main(
                    [
                        "analyze",
                        "153502247",
                        "--account",
                        "10000001",
                        "--video",
                        str(dummy_video),
                        "--clock-offset",
                        "10.0",
                        "--prepare-cfg",
                        "--out-dir",
                        str(out_root),
                    ]
                )

            self.assertEqual(rc, 0)
            match_dir = out_root / "153502247"
            self.assertTrue((match_dir / "match_153502247_digest.md").exists())
            self.assertTrue((match_dir / "match_153502247_packet.json").exists())
            self.assertTrue((match_dir / "overview.png").exists())
            self.assertTrue((match_dir / "moment_1.png").exists())
            self.assertTrue((match_dir / "moment_2.png").exists())
            self.assertTrue((match_dir / "video_moment_1.png").exists())
            self.assertTrue((match_dir / "video_hud_strip_1.png").exists())
            self.assertTrue((match_dir / "coach_capture_153502247.cfg").exists())

            out_text = stdout_buf.getvalue()
            self.assertIn("Match 153502247", out_text)
            self.assertIn("Verified Token Budget:", out_text)
            self.assertIn("TOTAL", out_text)

    def test_cli_analyze_latest_no_demo_and_trends(self) -> None:
        brawl_report = _sample_brawl_report(153467453)
        with tempfile.TemporaryDirectory() as tmp:
            out_root = Path(tmp) / "out"
            fake_client = MagicMock()
            fake_client.get_match_history.return_value = [
                {"match_id": 150000001, "start_time": 1700000000},
                {"match_id": 153467453, "start_time": 1765000000},
            ]
            fake_client.get_match_metadata.return_value = {
                "match_id": 153467453,
                "game_mode": 4,
                "players": [{"account_id": 10000001, "hero_id": 13}],
            }
            fake_client.get_assets.return_value = {"heroes_by_id": {13: {"name": "Haze"}}, "hero_icon_paths": {}}
            fake_client.prefetch_hero_icons.return_value = {}
            fake_client.get_patch_analytics.return_value = {}
            fake_client.get_match_salts.return_value = {}

            demo_mock = MagicMock()
            stdout_buf = io.StringIO()
            with (
                patch("deadlock.cli.DeadlockAPIClient", return_value=fake_client),
                patch("deadlock.cli.analyze_meta", return_value=brawl_report.meta),
                patch("deadlock.cli.analyze_demo", demo_mock),
                patch(
                    "deadlock.cli.render_match_overview_sheet",
                    side_effect=lambda _r, _a, p: _make_png(Path(p), 1440, 900),
                ),
                patch("deadlock.cli.render_fight_contact_sheet", MagicMock()),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = main(["analyze", "latest", "--account", "10000001", "--no-demo", "--out-dir", str(out_root)])

            self.assertEqual(rc, 0)
            demo_mock.assert_not_called()
            self.assertTrue((out_root / "153467453" / "match_153467453_digest.md").exists())

            # Test `trends` subcommand
            trends_buf = io.StringIO()
            fake_trends = {
                "account_id": 10000001,
                "player_name": "SamplePlayer",
                "total_matches": 5,
                "standard_6v6": {"matches": 3, "wins": 2, "losses": 1},
                "street_brawl_4v4": {"matches": 2, "wins": 1, "losses": 1},
                "recurring_leaks": [],
            }
            with (
                patch("deadlock.cli.DeadlockAPIClient", return_value=fake_client),
                patch("deadlock.cli.analyze_player_trends", return_value=fake_trends),
                contextlib.redirect_stdout(trends_buf),
            ):
                rc2 = main(["trends", "--account", "10000001", "--limit", "5", "--out-dir", str(out_root)])

            self.assertEqual(rc2, 0)
            trends_file = out_root / "trends_10000001.md"
            self.assertTrue(trends_file.exists())
            self.assertIn("Standard 6v6 (Midtown)", trends_file.read_text(encoding="utf-8"))
            self.assertIn("Trends Profile", trends_buf.getvalue())

    def test_cli_analyze_falls_back_to_meta_on_demo_404(self) -> None:
        report = _sample_standard_report(match_id=158171509, include_demo=False)
        with tempfile.TemporaryDirectory() as tmp:
            out_root = Path(tmp) / "out"
            fake_client = MagicMock()
            fake_client.get_match_metadata.return_value = {
                "match_id": 158171509,
                "game_mode": 1,
                "players": [{"account_id": 10000001, "hero_id": 77}],
            }
            fake_client.get_assets.return_value = {"heroes_by_id": {77: {"name": "Apollo"}}, "hero_icon_paths": {}}
            fake_client.prefetch_hero_icons.return_value = {}
            fake_client.get_patch_analytics.return_value = {}
            fake_client.get_match_salts.return_value = {"demo_url": None}

            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                patch("deadlock.cli.DeadlockAPIClient", return_value=fake_client),
                patch("deadlock.cli.analyze_meta", return_value=report.meta),
                patch(
                    "deadlock.cli.analyze_demo",
                    side_effect=DeadlockAPIError("No demo available", status_code=404),
                ),
                patch(
                    "deadlock.cli.render_match_overview_sheet",
                    side_effect=lambda _r, _a, p: _make_png(Path(p), 1440, 900),
                ),
                patch("deadlock.cli.render_fight_contact_sheet", MagicMock()),
                contextlib.redirect_stdout(stdout_buf),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc = main(["analyze", "158171509", "--account", "10000001", "--out-dir", str(out_root)])

            self.assertEqual(rc, 0)
            self.assertTrue((out_root / "158171509" / "overview.png").exists())
            self.assertTrue((out_root / "158171509" / "match_158171509_digest.md").exists())
            self.assertIn("falling back to .meta-only analysis", stderr_buf.getvalue())

    def test_exact_forensics_schema_compatibility(self) -> None:
        """Verify digest handles exact key shapes emitted by meta_forensics and demo_forensics."""
        report = _sample_standard_report()
        assert report.meta is not None and report.demo is not None
        # Exact meta_forensics key shapes (string severities, nested dicts, objectives, etc.)
        report.meta.lane_summary = {
            "mode": "6v6_standard",
            "applicable": True,
            "assigned_lane": 2,
            "last_hits_9m": 41,
            "possible_creeps_9m": 64,
            "cs_efficiency_pct": 64.1,
            "gold_lane_creep_9m": 2018,
            "gold_lane_creep_orbs_9m": 1956,
            "wave_souls_9m": 3974,
            "avg_ally_wave_souls_9m": 3378.0,
            "wave_souls_diff_vs_ally_9m": 596.0,
            "avg_opponent_wave_souls_9m": 3497.5,
            "wave_souls_diff_vs_opponent_9m": 476.5,
            "denies_9m": 7,
            "team_denies_9m": 7,
            "opponent_denies_9m": 2,
            "net_orb_deny_swing_9m": 5,
            "gold_denied_9m": 240,
            "deny_ratio_9m": 0.146,
            "net_worth_9m": 7800,
            "avg_opponent_net_worth_9m": 8500.0,
            "lane_net_worth_diff_9m": -700.0,
            "lane_status": "behind",
            "kills_9m": 1,
            "deaths_9m": 2,
            "assists_9m": 1,
            "lane_opponents": [{"hero_name": "Warden", "net_worth_9m": 8500}],
            "objectives": {
                "boss_damage_total": 8400,
                "team_boss_damage_total": 42000,
                "boss_damage_share_pct": 20.0,
                "objectives_destroyed_by_team": 5,
                "objectives_lost_by_team": 7,
                "mid_boss_kills_team": 1,
                "mid_boss_kills_enemy": 2,
            },
        }
        report.meta.enemy_damage_profile = {
            "total_damage_taken": 60000,
            "weapon_damage": 21000,
            "spirit_damage": 36000,
            "misc_damage": 3000,
            "weapon_share_pct": 35.0,
            "spirit_share_pct": 60.0,
            "weapon_vs_spirit_pct": {"weapon": 36.8, "spirit": 63.2},
            "dominant_threat_type": "spirit",
            "top_enemy_dealers": [{"hero_name": "Warden", "total_damage": 22000, "share_pct": 36.7}],
            "top_damage_sources": [{"source_name": "Alchemical Flask", "damage": 9400, "share_pct": 15.7}],
            "cc_received_ms": {"Stun": 12400, "Root": 9200},
        }
        report.meta.build_audit = {
            "slot_counts": {"weapon": 4, "vitality": 4, "spirit": 4},
            "tier_counts": {"T1": 3, "T2": 4, "T3": 3, "T4": 2},
            "active_items": [{"name": "Debuff Remover", "game_time_s": 900}],
            "spirit_defense_items": [],
            "weapon_defense_items": [{"name": "Bullet Armor", "game_time_s": 700}],
            "cc_defense_items": [{"name": "Debuff Remover", "game_time_s": 900}],
            "defense_audit_notes": ["Enemy damage skewed Spirit (63.2%), but no dedicated Spirit defense was purchased."],
            "purchase_timeline": [
                {"game_time_s": 900, "name": "Debuff Remover", "slot_type": "vitality", "tier": 3, "cost": 3200, "active": True, "sold_time_s": 0, "imbued_ability_name": "Slice and Dice"}
            ],
        }
        report.meta.patch_benchmarks = {
            "available": True,
            "top_hero_builds": [{"hero_build_id": 12345, "matches": 4200, "wins": 2210, "winrate_pct": 52.6}],
            "purchased_item_wpa": [{"item_id": 1, "name": "Debuff Remover", "wpa": 0.85, "grade": "A", "purchases": 1200}],
            "missed_high_wpa_items": [{"item_id": 2, "name": "Spirit Resilience", "wpa": 1.42, "grade": "S", "purchases": 2500}],
            "enemy_matchups": [{"enemy_hero_id": 25, "enemy_hero_name": "Warden", "matches_played": 900, "winrate_pct": 47.2}],
        }
        report.meta.key_leaks = [
            {"id": "lane_deficit_9m", "severity": "high", "category": "laning", "title": "9-minute laning net-worth deficit", "metric": "-700 souls", "detail": "Missed early orbs."}
        ]
        # Exact demo_forensics key shapes
        report.demo.unused_actives_summary = {
            "deaths_analyzed": 2,
            "deaths_with_unused": 2,
            "deaths_with_unused_active": 2,
            "deaths_with_unused_ability": 1,
            "by_item": {"Debuff Remover": 1, "Warp Stone": 1},
            "by_ability": {"Killing Blow": 1},
            "per_death": [{"death_index": 1, "unused_actives": ["Debuff Remover"], "unused_abilities": ["Killing Blow"]}],
        }
        report.demo.minimap_awareness_summary = {
            "total_deaths": 2,
            "warned_deaths": 1,
            "blind_flank_deaths_lt_4s": 1,
            "awareness_ratio_pct": 50.0,
            "avg_warning_s": 7.4,
        }
        report.demo.combat_micro_summary["headshot_crit_rate_pct"] = 19.4
        report.demo.melee_parry_summary = {
            "target_heavy_melees": 4,
            "target_parries": 2,
            "potential_parried_melees": 1,
            "successful_counter_parries": 1,
            "notable_exchanges": ["18:40: Target heavy melee met by Warden parry"],
        }

        with tempfile.TemporaryDirectory() as tmp:
            imgs = [_make_png(Path(tmp) / "overview.png", 1440, 900), _make_png(Path(tmp) / "moment_1.png", 1440, 1160)]
            md, packet = build_match_digest(report, imgs)
            _assert_markdown_tables_well_formed(self, md)
            self.assertIn("0–9m Wave Souls (Creeps + Orbs)", md)
            self.assertIn("3,974 (Ground 2,018 + Air Orbs 1,956)", md)
            self.assertIn("Duo partner: 3,378 (+596)", md)
            self.assertIn("0–9m Orb Denies & Net Swing", md)
            self.assertIn("7 you (7 lane vs 2 enemy; +5 swing, +240 deny souls)", md)
            self.assertNotIn("Target >= 65% creep efficiency", md)
            self.assertIn("Spirit Resilience (+1.42 WPA, S)", md)
            self.assertIn("vs Warden (47.2%)", md)
            self.assertIn("Slice and Dice", md)
            self.assertIn("19.4%", md)
            self.assertIn("Target heavy melee met by Warden parry", md)
            self.assertEqual(packet["scorecard"]["blind_deaths"], 1)

        # Exact analyze_player_trends shape
        trends_live_shape = {
            "account_id": DEFAULT_ACCOUNT_ID,
            "player_name": "NessDan",
            "total_matches_analyzed": 29,
            "total_history_available": 100,
            "overall": {"matches": 29, "wins": 17, "losses": 12, "winrate_pct": 58.6},
            "modes": {
                "standard_6v6": {
                    "matches": 18,
                    "wins": 10,
                    "losses": 8,
                    "winrate_pct": 55.6,
                    "avg_duration_min": 35.8,
                    "avg_kills": 8.2,
                    "avg_deaths": 6.1,
                    "avg_assists": 10.4,
                    "avg_kda": 3.05,
                    "avg_last_hits": 195.0,
                    "avg_denies": 9.5,
                    "avg_net_worth_per_min": 1080.0,
                    "avg_deaths_per_10m": 1.71,
                    "heroes": [
                        {"hero_name": "Shiv", "matches": 10, "wins": 6, "losses": 4, "winrate_pct": 60.0, "kda": 3.2, "avg_deaths_per_10m": 1.6, "avg_net_worth_per_min": 1110.0, "avg_last_hits": 205.0, "avg_denies": 10.2}
                    ],
                    "recent_matches": [
                        {"match_id": 153502247, "hero_name": "Shiv", "won": False, "kills": 11, "deaths": 8, "assists": 14, "net_worth": 64200, "net_worth_per_min": 1052.0, "duration_s": 3660.0}
                    ],
                },
                "street_brawl_4v4": {
                    "matches": 11,
                    "wins": 7,
                    "losses": 4,
                    "winrate_pct": 63.6,
                    "avg_duration_min": 10.2,
                    "avg_brawl_round_time_s": 145.0,
                    "avg_kda": 2.9,
                    "avg_deaths_per_10m": 3.2,
                    "avg_net_worth_per_min": 1650.0,
                    "heroes": [
                        {"hero_name": "Haze", "matches": 7, "wins": 5, "losses": 2, "winrate_pct": 71.4, "kda": 3.4, "avg_deaths_per_10m": 2.9, "avg_net_worth_per_min": 1700.0}
                    ],
                    "recent_matches": [],
                },
                "other": {},
            },
            "recurring_leaks": [
                {"id": "loss_death_spike", "game_mode": 1, "severity": "high", "title": "Deaths spike sharply in 6v6 losses", "metric": "2.9 vs 1.4 deaths/10m", "detail": "Avoid forcing solo skirmishes when behind."}
            ],
        }
        t_md = build_trends_digest(trends_live_shape)
        _assert_markdown_tables_well_formed(self, t_md)
        self.assertIn("`29` (of `100` available)", t_md)
        self.assertIn("55.6%", t_md)
        self.assertIn("63.6%", t_md)
        self.assertIn("35:48", t_md)
        self.assertIn("[HIGH] Deaths spike sharply in 6v6 losses", t_md)
        self.assertIn("_[6v6 Standard]_", t_md)

        # Verify match & trends benchmark tables are well-formed and stay within budget
        bench_report = _sample_standard_report()
        bench_report.meta.roster[0].rank_name = "Unranked"
        bench_report.meta.roster[1].rank_name = "Acolyte 3"
        bench_report.meta.lobby_benchmarks = {
            "bracket_label": "Seeker 4 – Acolyte 3 (Median Seeker 5; 2 ranked peers)",
            "ranked_peers": [{"hero_name": "Warden", "rank_name": "Acolyte 3"}],
            "metric_order": ["souls_per_min", "deaths_per_10m"],
            "metrics": {
                "souls_per_min": {
                    "label": "Souls / Min",
                    "target_value": 1248.0,
                    "lobby_avg": 1050.0,
                    "lobby_median": 1030.0,
                    "ally_avg": 1100.0,
                    "enemy_avg": 1000.0,
                    "delta_vs_lobby_pct": 18.9,
                    "rank": 2,
                    "lobby_size": 12,
                    "verdict": "TOP 25%",
                },
                "deaths_per_10m": {
                    "label": "Deaths / 10m",
                    "target_value": 1.88,
                    "lobby_avg": 2.30,
                    "lobby_median": 2.25,
                    "ally_avg": 2.00,
                    "enemy_avg": 2.60,
                    "delta_vs_lobby_pct": -18.3,
                    "rank": 3,
                    "lobby_size": 12,
                    "verdict": "TOP 25%",
                },
            },
        }
        bench_report.meta.rank_benchmarks = {
            "hero_name": "Shiv",
            "matches": 48770,
            "hero_winrate_pct": 49.0,
            "bracket_label": "Seeker 1 – Sentinel 6",
            "duration_label": "38–52m duration-matched",
            "metric_order": ["net_worth", "deaths"],
            "metrics": {
                "net_worth": {
                    "label": "Net Worth",
                    "target_value": 59820.0,
                    "rank_avg": 50479.0,
                    "delta_vs_rank_pct": 18.5,
                    "verdict": "ABOVE RANK AVG",
                },
                "deaths": {
                    "label": "Deaths",
                    "target_value": 9.0,
                    "rank_avg": 8.7,
                    "delta_vs_rank_pct": 3.4,
                    "verdict": "ON PAR",
                },
            },
        }
        bench_report.demo.lobby_unspent_benchmark = {
            "players_compared": 12,
            "target_avg_unspent_at_death": 2400.0,
            "lobby_avg_unspent_at_death": 1600.0,
            "lobby_median_unspent_at_death": 1450.0,
            "ally_avg_unspent_at_death": 1500.0,
            "enemy_avg_unspent_at_death": 1700.0,
            "delta_vs_lobby_pct": 50.0,
            "discipline_rank": 10,
        }
        with tempfile.TemporaryDirectory() as tmp:
            imgs = [_make_png(Path(tmp) / f"s{i}.png", 1440, 1160) for i in range(6)]
            b_md, b_pkt = build_match_digest(bench_report, imgs)
            _assert_markdown_tables_well_formed(self, b_md)
            self.assertIn("Same-Lobby & Rank-Bracket Benchmarks", b_md)
            self.assertIn("Acolyte 3", b_md)
            self.assertIn("Unspent Souls at Death (64 Hz `.dem`)", b_md)
            self.assertIn("#10/12", b_md)
            self.assertIn("48,770", b_md)
            self.assertLessEqual(b_pkt["token_budget"]["total_high_res_tokens"], 25000)

        trends_live_shape["lobby_and_rank_standing"] = {
            "matches_sampled": 10,
            "inferred_bracket_label": "Seeker 1 – Sentinel 6 (Median Peer: Acolyte 3)",
            "avg_lobby_metrics": [
                {
                    "key": "souls_per_min",
                    "label": "Souls / Min",
                    "avg_target_value": 1050.0,
                    "avg_lobby_value": 1020.0,
                    "avg_delta_vs_lobby_pct": 2.9,
                    "avg_lobby_rank": 5.4,
                    "lobby_size": 12,
                    "verdict": "ON PAR",
                }
            ],
            "hero_rank_comparisons": [
                {
                    "hero_name": "Apollo",
                    "user_matches": 4,
                    "user_winrate_pct": 25.0,
                    "rank_winrate_pct": 49.0,
                    "user_kda": 1.23,
                    "rank_kda": 2.49,
                    "user_deaths": 9.8,
                    "rank_deaths": 8.7,
                    "user_last_hits": 169.0,
                    "rank_last_hits": 167.9,
                    "user_denies": 5.8,
                    "rank_denies": 2.5,
                    "rank_matches_sample": 48770,
                }
            ],
        }
        t_bench_md = build_trends_digest(trends_live_shape)
        _assert_markdown_tables_well_formed(self, t_bench_md)
        self.assertIn("Same-Lobby & Rank-Bracket Standing", t_bench_md)
        self.assertIn("#5.4/12", t_bench_md)
        self.assertIn("Apollo", t_bench_md)


if __name__ == "__main__":
    unittest.main()
