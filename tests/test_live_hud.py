"""Fast, offline unit tests for the 100% local Deadlock Tab-triggered Live HUD."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image, ImageDraw

from deadlock import cli
from deadlock.api_client import DeadlockAPIClient
from deadlock.item_recommender import (
    EnemyHeroState,
    LiveHudState,
    LiveRecommendation,
    RecommendedItem,
    build_shop_catalog,
    effective_purchase_cost,
    get_playable_heroes,
    merge_session_owned_items,
    recommend_items,
)
from deadlock.steam_local import (
    LocalSteamIdentity,
    discover_local_steam_identity,
    discover_shop_tab_meta,
)
from deadlock.live_overlay import (
    CARD_SIZE,
    DebugSessionRecorder,
    FastScreenGrabber,
    LayeredCardOverlay,
    ShopGuidePlan,
    _load_item_icon,
    _pil_to_premultiplied_bgra,
    build_debug_session_audit_markdown,
    hit_test_picker_tile,
    patch_hero_picker_hover,
    plan_shop_guide,
    render_hero_picker_card,
    render_live_hud_card,
    render_shop_guide_overlay,
)
from deadlock.tab_vision import (
    BOARD_CROP_BOUNDS,
    IconCatalogMatcher,
    LocalOcrReader,
    MatchStateTracker,
    OcrResult,
    OcrWord,
    detect_self_hero,
    detect_shop_ui,
    detect_spectating_or_dead,
    extract_hud_state,
    extract_incoming_damage_split,
    locate_self_scoreboard_column,
    parse_kda,
    parse_match_clock_s,
    parse_top_bar_souls,
    parse_unspent_souls,
)


def _make_synthetic_assets(icon_dir: Path | None = None) -> dict:
    """Build a compact realistic Deadlock shop & hero asset bundle for fast offline tests."""
    items = [
        {
            "id": 1001,
            "class_name": "upgrade_magic_burst",
            "name": "Mystic Burst",
            "type": "upgrade",
            "item_slot_type": "spirit",
            "item_tier": 1,
            "cost": 800,
            "is_active_item": False,
            "description": {"desc": "Abilities deal bonus burst spirit damage."},
            "properties": {},
        },
        {
            "id": 1002,
            "class_name": "upgrade_tankbuster",
            "name": "Tankbuster",
            "type": "upgrade",
            "item_slot_type": "spirit",
            "item_tier": 3,
            "cost": 3200,
            "is_active_item": False,
            "component_items": ["upgrade_magic_burst"],
            "description": {"desc": "Charges up over time with bonus spirit damage, dealing max HP burst."},
            "properties": {},
        },
        {
            "id": 1003,
            "class_name": "upgrade_bullet_resilience",
            "name": "Bullet Resilience",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 3,
            "cost": 3200,
            "is_active_item": False,
            "description": {"desc": "Gain high Bullet Resist, boosted further below 50% HP."},
            "properties": {"BulletResist": {"value": "35"}},
        },
        {
            "id": 1004,
            "class_name": "upgrade_plated_armor",
            "name": "Plated Armor",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 4,
            "cost": 6400,
            "is_active_item": False,
            "description": {"desc": "Deflect incoming bullets and prevent on-hit procs."},
            "properties": {"BulletResist": {"value": "30"}},
        },
        {
            "id": 1005,
            "class_name": "upgrade_spirit_resilience",
            "name": "Spirit Resilience",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 3,
            "cost": 3200,
            "is_active_item": False,
            "description": {"desc": "Gain high Spirit Resist, boosted further below 50% HP."},
            "properties": {"TechResist": {"value": "30"}},
        },
        {
            "id": 1006,
            "class_name": "upgrade_healbane",
            "name": "Healbane",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 2,
            "cost": 1600,
            "is_active_item": False,
            "description": {"desc": "Your spirit damage reduces the enemy's Incoming Healing."},
            "properties": {"HealAmpReceivePenaltyPercent": {"value": "-35"}},
        },
        {
            "id": 1007,
            "class_name": "upgrade_unstoppable",
            "name": "Unstoppable",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 4,
            "cost": 6400,
            "is_active_item": True,
            "description": {"desc": "Temporarily suppress negative status effects and become immune to stun."},
            "properties": {"StatusResistancePercent": {"value": "25"}},
        },
        {
            "id": 1008,
            "class_name": "upgrade_hollow_point",
            "name": "Hollow Point",
            "type": "upgrade",
            "item_slot_type": "weapon",
            "item_tier": 3,
            "cost": 3200,
            "is_active_item": False,
            "description": {"desc": "Deal bonus weapon damage and reduce enemy Bullet Resist."},
            "properties": {"BulletArmorReduction": {"value": "-10"}},
        },
        {
            "id": 1009,
            "class_name": "upgrade_mystic_vulnerability",
            "name": "Mystic Vulnerability",
            "type": "upgrade",
            "item_slot_type": "spirit",
            "item_tier": 2,
            "cost": 1600,
            "is_active_item": False,
            "description": {"desc": "When an enemy takes spirit damage, reduce their Spirit Resist."},
            "properties": {"TechArmorDamageReduction": {"value": "-8"}, "TechResist": {"value": "8"}},
        },
        {
            "id": 1010,
            "class_name": "upgrade_cheat_death",
            "name": "Cheat Death",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 4,
            "cost": 6400,
            "is_active_item": False,
            "description": {"desc": "Briefly survive lethal damage with self-healing reduced."},
            "properties": {"BulletResist": {"value": "15"}, "HealAmpReceivePenaltyPercent": {"value": "-60"}},
        },
        {
            "id": 1011,
            "class_name": "upgrade_spirit_lifesteal",
            "name": "Spirit Lifesteal",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 2,
            "cost": 1600,
            "is_active_item": False,
            "description": {"desc": "Heal for a percentage of Spirit damage dealt."},
            "properties": {"TechLifestealPercent": {"value": "20"}},
        },
        {
            "id": 1012,
            "class_name": "upgrade_glass_cannon",
            "name": "Glass Cannon",
            "type": "upgrade",
            "item_slot_type": "weapon",
            "item_tier": 4,
            "cost": 6400,
            "is_active_item": False,
            "description": {"desc": "High weapon damage per kill at the cost of max health."},
            "properties": {},
        },
        {
            "id": 9999,
            "class_name": "upgrade_haunting_shot_brawl",
            "name": "Haunting Shot",
            "type": "upgrade",
            "item_slot_type": "weapon",
            "item_tier": 5,
            "cost": 9999,
            "is_active_item": False,
            "description": {"desc": "Street Brawl test item."},
            "properties": {},
        },
    ]

    item_icon_paths: dict[int, str] = {}
    if icon_dir is not None:
        icon_dir.mkdir(parents=True, exist_ok=True)
        palette = [
            (220, 120, 40),
            (150, 90, 235),
            (70, 175, 100),
            (215, 175, 65),
            (110, 175, 225),
            (210, 80, 120),
        ]
        for idx, it in enumerate(items):
            if it["item_tier"] > 4:
                continue
            im = Image.new("RGBA", (64, 64), (26, 26, 28, 255))
            d = ImageDraw.Draw(im)
            c1 = palette[idx % len(palette)]
            c2 = palette[(idx + 2) % len(palette)]
            # Distinct geometric pattern per item for reliable template matching
            d.rectangle((6, 6, 58, 58), fill=c1)
            d.polygon(
                [
                    (12 + (idx * 7) % 24, 12),
                    (52, 20 + (idx * 9) % 28),
                    (18, 52),
                ],
                fill=c2,
            )
            d.ellipse((20 + (idx * 5) % 16, 18, 44, 46), fill=(245, 245, 240, 255))
            p = icon_dir / f"{it['id']}.png"
            im.save(p, format="PNG")
            item_icon_paths[it["id"]] = str(p)

    heroes_list = [
        {"id": 77, "name": "Apollo"},
        {"id": 80, "name": "Silver"},
        {"id": 64, "name": "Drifter"},
        {"id": 15, "name": "Bebop"},
        {"id": 4, "name": "Lady Geist"},
        {"id": 6, "name": "Abrams"},
        {"id": 67, "name": "Victor"},
        {"id": 11, "name": "Dynamo"},
        {"id": 31, "name": "Lash"},
    ]
    return {
        "items_by_id": {it["id"]: it for it in items},
        "items_by_class": {it["class_name"]: it for it in items},
        "active_items_by_id": {1007: items[6]},
        "heroes_by_id": {h["id"]: h for h in heroes_list},
        "heroes_by_name": {h["name"].lower(): h for h in heroes_list},
        "item_icon_paths": item_icon_paths,
        "hero_icon_paths": {},
    }


def _make_hero_stats() -> dict[int, dict]:
    return {
        1001: {"item_id": 1001, "matches": 400000, "wins": 204000, "avg_buy_time_s": 360.0},
        1002: {"item_id": 1002, "matches": 500000, "wins": 260000, "avg_buy_time_s": 1150.0},
        1003: {"item_id": 1003, "matches": 80000, "wins": 37600, "avg_buy_time_s": 1600.0},
        1004: {"item_id": 1004, "matches": 75000, "wins": 39000, "avg_buy_time_s": 2100.0},
        1005: {"item_id": 1005, "matches": 110000, "wins": 53900, "avg_buy_time_s": 1550.0},
        1006: {"item_id": 1006, "matches": 90000, "wins": 45500, "avg_buy_time_s": 1020.0},
        1007: {"item_id": 1007, "matches": 65000, "wins": 34500, "avg_buy_time_s": 2050.0},
        1008: {"item_id": 1008, "matches": 180000, "wins": 91800, "avg_buy_time_s": 1400.0},
        1011: {"item_id": 1011, "matches": 140000, "wins": 71400, "avg_buy_time_s": 1050.0},
        1012: {"item_id": 1012, "matches": 100000, "wins": 52000, "avg_buy_time_s": 2100.0},
    }


class TestItemRecommender(unittest.TestCase):
    def setUp(self) -> None:
        self.assets = _make_synthetic_assets()
        self.catalog = build_shop_catalog(self.assets)
        self.stats = _make_hero_stats()

    def test_catalog_filters_tier5_and_computes_upgrade_discount(self) -> None:
        self.assertNotIn(9999, self.catalog)
        tankbuster = self.catalog[1002]
        eff_cost, up_from = effective_purchase_cost(tankbuster, {1001}, self.catalog)
        self.assertEqual(eff_cost, 2400)
        self.assertEqual(up_from, "Mystic Burst")

        # Owning Tankbuster excludes both Tankbuster and its superseded component Mystic Burst
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=3500,
            match_time_s=1100.0,
            owned_item_ids={1002},
        )
        rec = recommend_items(state, self.assets, hero_item_stats=self.stats, catalog=self.catalog)
        self.assertNotIn(rec.buy_now.item_id, {1001, 1002})
        if rec.next_up is not None:
            self.assertNotIn(rec.next_up.item_id, {1001, 1002})

    def test_resist_shredders_and_self_penalties_not_misclassified(self) -> None:
        self.assertNotIn("bullet_resist", self.catalog[1008].tags)  # Hollow Point
        self.assertNotIn("spirit_resist", self.catalog[1009].tags)  # Mystic Vulnerability
        self.assertNotIn("anti_heal", self.catalog[1010].tags)  # Cheat Death
        self.assertIn("bullet_resist", self.catalog[1003].tags)
        self.assertIn("spirit_resist", self.catalog[1005].tags)
        self.assertIn("anti_heal", self.catalog[1006].tags)
        self.assertIn("cc_defense", self.catalog[1007].tags)

    def test_recommends_bullet_resilience_into_heavy_gun_lobby(self) -> None:
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=3620,
            match_time_s=1570.0,
            kills=6,
            deaths=4,
            assists=8,
            team_soul_diff=4200,
            incoming_weapon_pct=68.0,
            incoming_spirit_pct=32.0,
            owned_item_ids={1001},
            enemy_heroes=[EnemyHeroState(80, "Silver", is_fed=True), EnemyHeroState(64, "Drifter", is_fed=True)],
        )
        rec = recommend_items(state, self.assets, hero_item_stats=self.stats, catalog=self.catalog)
        self.assertEqual(rec.buy_now.name, "Bullet Resilience")
        self.assertEqual(rec.buy_now.slot_type, "vitality")
        self.assertIn("68%", rec.buy_now.why)

    def test_recommends_spirit_resilience_into_heavy_spirit_lobby(self) -> None:
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=3500,
            match_time_s=1440.0,
            kills=4,
            deaths=5,
            assists=4,
            incoming_weapon_pct=28.0,
            incoming_spirit_pct=72.0,
            enemy_heroes=[EnemyHeroState(15, "Bebop", is_fed=True), EnemyHeroState(4, "Lady Geist", is_fed=True)],
        )
        rec = recommend_items(state, self.assets, hero_item_stats=self.stats, catalog=self.catalog)
        self.assertEqual(rec.buy_now.name, "Spirit Resilience")
        self.assertEqual(rec.buy_now.slot_type, "vitality")

    def test_recommends_anti_heal_vs_drain_tanks(self) -> None:
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=2000,
            match_time_s=960.0,
            incoming_weapon_pct=50.0,
            incoming_spirit_pct=50.0,
            enemy_heroes=[EnemyHeroState(6, "Abrams", is_fed=True), EnemyHeroState(67, "Victor", is_fed=True)],
        )
        rec = recommend_items(state, self.assets, hero_item_stats=self.stats, catalog=self.catalog)
        self.assertEqual(rec.buy_now.name, "Healbane")

    def test_recommends_unstoppable_vs_heavy_cc_with_bank(self) -> None:
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=6600,
            match_time_s=1800.0,
            incoming_weapon_pct=48.0,
            incoming_spirit_pct=52.0,
            enemy_heroes=[EnemyHeroState(11, "Dynamo", is_fed=True), EnemyHeroState(31, "Lash", is_fed=True)],
        )
        rec = recommend_items(state, self.assets, hero_item_stats=self.stats, catalog=self.catalog)
        self.assertEqual(rec.buy_now.name, "Unstoppable")
        self.assertTrue(rec.buy_now.is_active)

    def test_recommends_discounted_upgrade_when_ahead_balanced(self) -> None:
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=2600,
            match_time_s=780.0,
            kills=5,
            deaths=1,
            assists=3,
            team_soul_diff=4500,
            incoming_weapon_pct=50.0,
            incoming_spirit_pct=50.0,
            owned_item_ids={1001},
        )
        rec = recommend_items(state, self.assets, hero_item_stats=self.stats, catalog=self.catalog)
        self.assertEqual(rec.buy_now.name, "Tankbuster")
        self.assertEqual(rec.buy_now.effective_cost, 2400)
        self.assertEqual(rec.buy_now.upgrades_from_name, "Mystic Burst")

    def test_stabilizes_with_vitality_when_behind(self) -> None:
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=2000,
            match_time_s=1080.0,
            kills=1,
            deaths=6,
            assists=2,
            team_soul_diff=-9000,
            incoming_weapon_pct=52.0,
            incoming_spirit_pct=48.0,
        )
        rec = recommend_items(state, self.assets, hero_item_stats=self.stats, catalog=self.catalog)
        self.assertEqual(rec.buy_now.slot_type, "vitality")

    def test_get_playable_heroes_filters_disabled_and_in_dev(self) -> None:
        assets = {
            "heroes_by_id": {
                1: {"id": 1, "name": "Shiv", "player_selectable": True, "in_development": False},
                2: {"id": 2, "name": "Abrams", "player_selectable": True, "in_development": False},
                3: {"id": 3, "name": "TestHero", "player_selectable": False, "in_development": True},
                4: {"id": 4, "name": "DisabledHero", "disabled": True},
                5: {"id": 5, "name": "DevOnly", "in_development": True},
            }
        }
        playable = get_playable_heroes(assets)
        self.assertEqual([h["name"] for h in playable], ["Abrams", "Shiv"])


class TestTabVision(unittest.TestCase):
    def test_parsers(self) -> None:
        self.assertEqual(parse_match_clock_s("26:10  164.2k  158.0k"), 1570.0)
        self.assertEqual(parse_unspent_souls("Souls 3,620"), 3620)
        self.assertEqual(parse_unspent_souls("2.4k"), 2400)
        self.assertEqual(parse_kda("Apollo  6 / 4 / 8  28.9k"), (6, 4, 8))
        diff, med = parse_top_bar_souls("164.2k  160.0k  28.5k 27.0k 29.0k")
        self.assertEqual(diff, 4200)
        self.assertEqual(med, 28500)

    def test_extract_incoming_damage_split_from_bar_colors(self) -> None:
        img = Image.new("RGB", (1920, 1080), (20, 20, 22))
        d = ImageDraw.Draw(img)
        # Draw a 70% Weapon-Orange / 30% Spirit-Purple bar inside right panel (x: 0.66..0.99)
        d.rectangle((1350, 300, 1350 + 350, 320), fill=(229, 139, 58))
        d.rectangle((1700, 300, 1700 + 150, 320), fill=(168, 117, 245))
        wp, sp, total_px = extract_incoming_damage_split(img)
        self.assertGreater(total_px, 1000)
        self.assertAlmostEqual(wp, 70.0, delta=2.5)
        self.assertAlmostEqual(sp, 30.0, delta=2.5)

        # Explicit OCR % takes precedence cleanly
        wp2, sp2, _ = extract_incoming_damage_split(img, right_panel_ocr_text="Weapon 74% Spirit 26%")
        self.assertEqual(wp2, 74.0)
        self.assertEqual(sp2, 26.0)

    def test_icon_catalog_matcher_and_inventory_slot_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])
            # Direct patch match >= 0.90
            with Image.open(assets["item_icon_paths"][1003]) as target_icon:
                hit = matcher.match_patch(target_icon.resize((44, 44)), catalog="items", min_similarity=0.90)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit[0], 1003)
            self.assertGreaterEqual(hit[1], 0.90)

            # Place 2 icons into standard bottom-left slot boxes on a 1920x1080 canvas
            frame = Image.new("RGB", (1920, 1080), (18, 18, 19))
            for col, iid in ((0, 1001), (1, 1006)):
                x0 = int(round((0.018 + col * 0.036) * 1920))
                y0 = int(round(0.875 * 1080))
                x1 = int(round((0.018 + col * 0.036 + 0.032) * 1920))
                y1 = int(round((0.875 + 0.046) * 1080))
                with Image.open(assets["item_icon_paths"][iid]) as ic:
                    frame.paste(ic.convert("RGB").resize((x1 - x0, y1 - y0)), (x0, y0))

            found = matcher.scan_item_slots(frame, min_similarity=0.82)
            self.assertEqual(found, {1001, 1006})

    def test_extract_hud_state_with_mocked_ocr(self) -> None:
        assets = _make_synthetic_assets()
        frame = Image.new("RGB", (1920, 1080), (18, 18, 19))
        d = ImageDraw.Draw(frame)
        d.rectangle((1400, 320, 1400 + 280, 340), fill=(229, 139, 58))
        d.rectangle((1680, 320, 1680 + 120, 340), fill=(168, 117, 245))

        responses = iter(
            [
                OcrResult(text="26:10  164.2k  160.0k", lines=["26:10 164.2k 160.0k"], words=[]),
                OcrResult(text="3,450", lines=["3,450"], words=[]),
                OcrResult(text="Apollo 6/3/9\nSilver 11/2/4", lines=["Apollo 6/3/9", "Silver 11/2/4"], words=[]),
                OcrResult(text="Incoming Damage", lines=["Incoming Damage"], words=[]),
            ]
        )
        reader = LocalOcrReader(ocr_fn=lambda _im: next(responses))
        state = extract_hud_state(frame, assets, fallback_hero_id=77, fallback_hero_name="Apollo", ocr_reader=reader)
        self.assertEqual(state.unspent_souls, 3450)
        self.assertEqual(state.match_time_s, 1570.0)
        self.assertEqual((state.kills, state.deaths, state.assists), (6, 3, 9))
        self.assertEqual(state.team_soul_diff, 4200)
        self.assertAlmostEqual(state.incoming_weapon_pct, 70.0, delta=2.5)
        self.assertTrue(any(e.hero_name == "Silver" and e.is_fed for e in state.enemy_heroes))

    def test_detect_self_hero_conservative_precision(self) -> None:
        assets = _make_synthetic_assets()
        frame = Image.new("RGB", (1920, 1080), (18, 18, 19))

        # Rule A: unambiguous single hero in left self-panel
        r1 = LocalOcrReader(ocr_fn=lambda _im: OcrResult(text="APOLLO\nLevel 14", lines=["APOLLO", "Level 14"], words=[]))
        self.assertEqual(detect_self_hero(frame, assets, ocr_reader=r1), (77, "Apollo"))

        # Rule B: scoreboard line pairing player's Steam persona with exactly 1 hero
        seq_b = iter(
            [
                OcrResult(text="Stats Panel", lines=["Stats Panel"], words=[]),
                OcrResult(
                    text="NessDan  Lady Geist  6/2/5\nOtherPlayer  Silver  8/1/2",
                    lines=["NessDan  Lady Geist  6/2/5", "OtherPlayer  Silver  8/1/2"],
                    words=[],
                ),
            ]
        )
        r2 = LocalOcrReader(ocr_fn=lambda _im: next(seq_b))
        self.assertEqual(
            detect_self_hero(frame, assets, ocr_reader=r2, self_persona_names={"nessdan"}),
            (4, "Lady Geist"),
        )

        # Conservative fallback: ambiguous multiple heroes in self-panel + no persona match -> (None, None)
        seq_c = iter(
            [
                OcrResult(text="Apollo Silver Dynamo", lines=["Apollo Silver Dynamo"], words=[]),
                OcrResult(text="Abrams 2/1/4\nBebop 3/3/1", lines=["Abrams 2/1/4", "Bebop 3/3/1"], words=[]),
            ]
        )
        r3 = LocalOcrReader(ocr_fn=lambda _im: next(seq_c))
        self.assertEqual(
            detect_self_hero(frame, assets, ocr_reader=r3, self_persona_names={"nessdan"}),
            (None, None),
        )


class TestLiveCardOpticalAlignmentAndCli(unittest.TestCase):
    def test_card_render_optical_centering_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            cat = build_shop_catalog(assets)
            stats = _make_hero_stats()

            for bank, gun_pct in ((3620, 68.0), (500, 50.0)):
                state = LiveHudState(
                    hero_id=77,
                    hero_name="Apollo",
                    unspent_souls=bank,
                    match_time_s=1570.0,
                    kills=6,
                    deaths=4,
                    assists=8,
                    incoming_weapon_pct=gun_pct,
                    incoming_spirit_pct=round(100.0 - gun_pct, 1),
                    owned_item_ids={1001},
                    enemy_heroes=[EnemyHeroState(80, "Silver", is_fed=True)],
                )
                rec = recommend_items(state, assets, hero_item_stats=stats, catalog=cat)
                rec.latency_ms = 14.2

                layout: dict = {}
                card = render_live_hud_card(rec, assets, out_layout=layout)
                self.assertEqual(card.size, CARD_SIZE)
                self.assertEqual(card.mode, "RGBA")
                self.assertGreaterEqual(len(layout["pills"]), 3)

                for pill in layout["pills"]:
                    x0, y0, x1, y1 = pill["box"]
                    ix0, iy0, ix1, iy1 = pill["ink_box"]
                    box_cx, box_cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                    ink_cx, ink_cy = (ix0 + ix1) / 2.0, (iy0 + iy1) / 2.0

                    # 1. Exact glyph ink-box centering <= 2.0 px
                    self.assertLessEqual(
                        abs(ink_cx - box_cx),
                        2.0,
                        f"Pill {pill['id']} horizontal glyph drift > 2px",
                    )
                    self.assertLessEqual(
                        abs(ink_cy - box_cy),
                        2.0,
                        f"Pill {pill['id']} vertical glyph drift > 2px",
                    )

                    # 2. Rendered pixel ink bounding-box centering inside the pill crop <= 2.0 px
                    crop = np.asarray(
                        card.crop((int(x0) + 2, int(y0) + 2, int(x1) - 2, int(y1) - 2)),
                        dtype=np.float32,
                    )
                    bg = crop[0, 0, :3]
                    dist = np.abs(crop[:, :, :3] - bg).sum(axis=2)
                    ys, xs = np.where(dist > 45.0)
                    self.assertGreater(len(xs), 10, f"Pill {pill['id']} rendered blank text")
                    px_cx = int(x0) + 2 + (float(xs.min()) + float(xs.max())) / 2.0
                    px_cy = int(y0) + 2 + (float(ys.min()) + float(ys.max())) / 2.0
                    self.assertLessEqual(
                        abs(px_cx - box_cx),
                        2.0,
                        f"Pill {pill['id']} rendered horizontal bbox drift > 2px ({abs(px_cx - box_cx):.2f}px)",
                    )
                    self.assertLessEqual(
                        abs(px_cy - box_cy),
                        2.0,
                        f"Pill {pill['id']} rendered vertical bbox drift > 2px ({abs(px_cy - box_cy):.2f}px)",
                    )

    def test_cli_live_hud_preview_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            assets = _make_synthetic_assets(tmp_path / "icons")
            stats = _make_hero_stats()
            out_png = tmp_path / "preview.png"

            class _FakeAPI:
                def get_assets(self) -> dict:
                    return assets

                def get_hero_item_stats(self, hero_id: int, **kwargs) -> dict:
                    return stats

                def get_patch_analytics(self, hero_id: int, **kwargs) -> dict:
                    return {"item_wpa_by_id": {}}

                def prefetch_item_icons(self, item_ids) -> dict:
                    return assets["item_icon_paths"]

            buf = io.StringIO()
            with (
                patch.object(cli, "DeadlockAPIClient", return_value=_FakeAPI()),
                patch("sys.stdout", buf),
            ):
                rc = cli.main(["live-hud", "--hero", "Apollo", "--preview-out", str(out_png)])

            self.assertEqual(rc, 0)
            self.assertTrue(out_png.is_file())
            with Image.open(out_png) as rendered:
                self.assertEqual(rendered.size, CARD_SIZE)
            self.assertIn("BUY NOW:", buf.getvalue())

    def test_hero_picker_render_hit_boxes_and_optical_centering_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            playable = get_playable_heroes(assets)
            layout: dict = {}
            picker = render_hero_picker_card(
                playable,
                assets,
                recent_hero_ids=[77, 15],
                hovered_tile_key="all:80",
                current_hero_id=77,
                out_layout=layout,
            )
            w, h = picker.size
            self.assertEqual(w, 518)
            self.assertLess(h, 820)
            self.assertEqual(picker.mode, "RGBA")

            # 1. Verify PICK HERO header pill passes <= 2.0 px optical centering (glyph + pixels)
            self.assertEqual(len(layout["pills"]), 1)
            pill = layout["pills"][0]
            px0, py0, px1, py1 = pill["box"]
            ix0, iy0, ix1, iy1 = pill["ink_box"]
            box_cx, box_cy = (px0 + px1) / 2.0, (py0 + py1) / 2.0
            self.assertLessEqual(abs((ix0 + ix1) / 2.0 - box_cx), 2.0)
            self.assertLessEqual(abs((iy0 + iy1) / 2.0 - box_cy), 2.0)

            crop = np.asarray(
                picker.crop((int(px0) + 2, int(py0) + 2, int(px1) - 2, int(py1) - 2)),
                dtype=np.float32,
            )
            bg = crop[0, 0, :3]
            dist = np.abs(crop[:, :, :3] - bg).sum(axis=2)
            ys, xs = np.where(dist > 45.0)
            self.assertGreater(len(xs), 10)
            r_cx = int(px0) + 2 + (float(xs.min()) + float(xs.max())) / 2.0
            r_cy = int(py0) + 2 + (float(ys.min()) + float(ys.max())) / 2.0
            self.assertLessEqual(abs(r_cx - box_cx), 2.0)
            self.assertLessEqual(abs(r_cy - box_cy), 2.0)

            # 2. Verify every hero tile has <= 2.0 px vertical optical centering, hit-tests cleanly, and does not overlap
            tiles = layout["tiles"]
            self.assertEqual(len(tiles), len(playable) + 2)  # 2 recent + all playable
            for idx, tile in enumerate(tiles):
                tx0, ty0, tx1, ty1 = tile["box"]
                tix0, tiy0, tix1, tiy1 = tile["ink_box"]
                t_cy = (ty0 + ty1) / 2.0
                ink_cy = (tiy0 + tiy1) / 2.0
                self.assertLessEqual(
                    abs(ink_cy - t_cy),
                    2.0,
                    f"Tile {tile['hero_name']} vertical glyph drift > 2px",
                )
                hit = hit_test_picker_tile(layout, int((tx0 + tx1) / 2), int((ty0 + ty1) / 2))
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit["key"], tile["key"])
                for other in tiles[idx + 1 :]:
                    ox0, oy0, ox1, oy1 = other["box"]
                    overlaps = (tx0 < ox1) and (tx1 > ox0) and (ty0 < oy1) and (ty1 > oy0)
                    self.assertFalse(overlaps, f"Tiles {tile['key']} and {other['key']} overlap")

            # Outside any tile returns None
            self.assertIsNone(hit_test_picker_tile(layout, 2, 2))

    def test_cli_live_hud_preview_picker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            assets = _make_synthetic_assets(tmp_path / "icons")
            out_png = tmp_path / "picker.png"

            class _FakeAPI:
                def get_assets(self) -> dict:
                    return assets

                def get_match_history(self, account_id: int = 0) -> list:
                    return [{"match_id": 1, "start_time": 100, "hero_id": 77}]

                def prefetch_hero_icons(self, hero_ids) -> dict:
                    return {}

            buf = io.StringIO()
            with (
                patch.object(cli, "DeadlockAPIClient", return_value=_FakeAPI()),
                patch("sys.stdout", buf),
            ):
                rc = cli.main(["live-hud", "--preview-picker", "--preview-out", str(out_png)])

            self.assertEqual(rc, 0)
            self.assertTrue(out_png.is_file())
            with Image.open(out_png) as rendered:
                self.assertEqual(rendered.width, 518)
            self.assertIn("Hero Picker Preview", buf.getvalue())


class TestLiveHudPerformanceAndEdgeCases(unittest.TestCase):
    def test_patch_hero_picker_hover_pixel_identical_and_clears_old_border(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            playable = get_playable_heroes(assets)
            layout: dict = {}
            base = render_hero_picker_card(
                playable,
                assets,
                recent_hero_ids=[77, 15],
                hovered_tile_key=None,
                current_hero_id=77,
                out_layout=layout,
            )
            self.assertIn("tiles_by_key", layout)
            self.assertEqual(len(layout["tiles_by_key"]), len(layout["tiles"]))

            working = base.copy()
            # Transition: None -> all:80 -> recent:15 -> all:77 (current hero!) -> None
            prev_key: str | None = None
            for next_key in ("all:80", "recent:15", "all:77", None):
                patch_hero_picker_hover(
                    base,
                    working,
                    layout,
                    prev_key,
                    next_key,
                    assets,
                    current_hero_id=77,
                )
                expected = render_hero_picker_card(
                    playable,
                    assets,
                    recent_hero_ids=[77, 15],
                    hovered_tile_key=next_key,
                    current_hero_id=77,
                )
                self.assertTrue(
                    np.array_equal(np.asarray(working), np.asarray(expected)),
                    f"Dirty-tile hover patch diverged from full render on transition {prev_key} -> {next_key}",
                )
                prev_key = next_key

    def test_pil_to_premultiplied_bgra_exact_match_and_edge_alphas(self) -> None:
        # Exercise alpha boundaries: 0, 1, 127, 128, 244, 255
        img = Image.new("RGBA", (6, 2), (0, 0, 0, 0))
        pixels = [
            (255, 100, 50, 0),
            (255, 100, 50, 1),
            (229, 139, 58, 127),
            (168, 117, 245, 128),
            (24, 24, 23, 244),
            (114, 224, 196, 255),
        ]
        for x, rgba in enumerate(pixels):
            img.putpixel((x, 0), rgba)
            img.putpixel((x, 1), (rgba[2], rgba[0], rgba[1], rgba[3]))

        actual = np.frombuffer(_pil_to_premultiplied_bgra(img), dtype=np.uint8).reshape((2, 6, 4))
        arr = np.asarray(img, dtype=np.uint16)
        alpha = arr[:, :, 3:4]
        rgb_pre = (arr[:, :, :3] * alpha + 127) // 255
        expected = np.empty_like(arr, dtype=np.uint8)
        expected[:, :, 0] = rgb_pre[:, :, 2]
        expected[:, :, 1] = rgb_pre[:, :, 1]
        expected[:, :, 2] = rgb_pre[:, :, 0]
        expected[:, :, 3] = arr[:, :, 3].astype(np.uint8)
        self.assertTrue(np.array_equal(actual, expected))

        # RGB input converts cleanly with full alpha=255
        rgb_img = Image.new("RGB", (4, 3), (10, 20, 30))
        rgb_bgra = np.frombuffer(_pil_to_premultiplied_bgra(rgb_img), dtype=np.uint8).reshape((3, 4, 4))
        self.assertEqual(tuple(int(v) for v in rgb_bgra[0, 0]), (30, 20, 10, 255))

    def test_icon_cache_invalidates_when_file_mtime_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "item_1001.png"
            Image.new("RGBA", (32, 32), (240, 20, 20, 255)).save(p, format="PNG")
            assets = {"item_icon_paths": {1001: str(p)}}
            icon1 = _load_item_icon(1001, assets, 26, "weapon", "Test Item")
            c1 = icon1.getpixel((13, 13))
            self.assertGreater(c1[0], 180)
            self.assertLess(c1[2], 60)

            # Overwrite with distinctly different color & bump mtime explicitly
            Image.new("RGBA", (32, 32), (20, 40, 240, 255)).save(p, format="PNG")
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            icon2 = _load_item_icon(1001, assets, 26, "weapon", "Test Item")
            c2 = icon2.getpixel((13, 13))
            self.assertGreater(c2[2], 180)
            self.assertLess(c2[0], 60)

    def test_extract_hud_state_with_self_panel_and_precomputed_ocr_zero_redundant_calls(self) -> None:
        assets = _make_synthetic_assets()
        frame = Image.new("RGB", (1920, 1080), (18, 18, 19))
        d = ImageDraw.Draw(frame)
        d.rectangle((1400, 320, 1400 + 280, 340), fill=(229, 139, 58))
        d.rectangle((1680, 320, 1680 + 120, 340), fill=(168, 117, 245))

        call_count = 0
        payloads = [
            OcrResult(text="18:45  120.0k  118.0k", lines=["18:45 120.0k 118.0k"], words=[]),
            OcrResult(text="2,850", lines=["2,850"], words=[]),
            OcrResult(
                text="NessDan  Lady Geist  5/2/7\nEnemyOne  Silver  9/1/2",
                lines=["NessDan  Lady Geist  5/2/7", "EnemyOne  Silver  9/1/2"],
                words=[],
            ),
            OcrResult(text="Incoming Damage", lines=["Incoming Damage"], words=[]),
            OcrResult(text="Stats Panel", lines=["Stats Panel"], words=[]),
        ]

        def _mock_ocr(_im: Image.Image) -> OcrResult:
            nonlocal call_count
            res = payloads[call_count]
            call_count += 1
            return res

        reader = LocalOcrReader(ocr_fn=_mock_ocr)
        ocr_out: dict[str, OcrResult] = {}
        state = extract_hud_state(
            frame,
            assets,
            fallback_hero_id=None,
            fallback_hero_name="Unknown",
            ocr_reader=reader,
            include_self_panel=True,
            out_ocr=ocr_out,
        )
        self.assertEqual(call_count, 5)
        self.assertEqual(set(ocr_out.keys()), {"top", "bank", "board", "dmg", "self_panel"})
        self.assertEqual(state.unspent_souls, 2850)
        self.assertAlmostEqual(state.incoming_weapon_pct, 70.0, delta=2.5)

        # Passing precomputed OCR results to detect_self_hero performs ZERO extra OCR calls
        det_id, det_name = detect_self_hero(
            frame,
            assets,
            ocr_reader=reader,
            self_persona_names={"nessdan"},
            precomputed_self_ocr=ocr_out["self_panel"],
            precomputed_board_ocr=ocr_out["board"],
        )
        self.assertEqual(call_count, 5)
        self.assertEqual((det_id, det_name), (4, "Lady Geist"))

    def test_local_ocr_reader_batch_empty_on_pending_and_close(self) -> None:
        ran_pending = False

        def _mark() -> None:
            nonlocal ran_pending
            ran_pending = True

        reader = LocalOcrReader(ocr_fn=lambda _im: OcrResult(text="ok", lines=["ok"], words=[]))
        self.assertEqual(reader.read_images([], on_pending=_mark), [])
        self.assertTrue(ran_pending)

        # close() is idempotent
        reader.close()
        reader.close()

    def test_extract_incoming_damage_split_uint8_boundary_exactness(self) -> None:
        # Test RGBA input + high-value pixels where naive uint8 addition could overflow (b=200, g=250)
        img = Image.new("RGBA", (600, 400), (250, 250, 250, 255))
        d = ImageDraw.Draw(img)
        # Put bright non-orange/non-purple noise in right panel (0.66..0.99 = 396..594)
        d.rectangle((400, 80, 580, 120), fill=(255, 240, 220, 255))  # b=220 -> b+75 wraps in uint8 if unguarded!
        d.rectangle((400, 130, 580, 170), fill=(200, 220, 250, 255))  # g=220 -> g+40 wraps in uint8 if unguarded!
        # Valid orange + purple bar (300 px orange, 300 px purple -> exact 50/50)
        d.rectangle((410, 200, 439, 209), fill=(229, 139, 58, 255))  # 30x10 = 300 px
        d.rectangle((450, 200, 479, 209), fill=(168, 117, 245, 255))  # 30x10 = 300 px

        wp, sp, total_px = extract_incoming_damage_split(img)
        self.assertEqual(total_px, 600)
        self.assertAlmostEqual(wp, 50.0, delta=0.5)
        self.assertAlmostEqual(sp, 50.0, delta=0.5)

        # Tiny frame safety
        tiny = Image.new("RGB", (8, 8), (0, 0, 0))
        self.assertEqual(extract_incoming_damage_split(tiny), (50.0, 50.0, 0))

    def test_api_client_hero_item_wpa_and_peek_cached_hero_analytics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = [{"item_id": 1002, "wpa": 2.4}]
            session.request.return_value = resp

            api = DeadlockAPIClient(cache_dir=Path(tmp), session=session)
            # Before caching: peek returns empty + not fresh with ZERO HTTP calls
            s0, w0, f0 = api.peek_cached_hero_analytics(77)
            self.assertEqual((s0, w0, f0), ({}, {}, False))
            self.assertEqual(session.request.call_count, 0)

            # get_hero_item_wpa fetches ONLY /v1/analytics/item-wpa-stats
            wpa = api.get_hero_item_wpa(77, timeout_s=5.0)
            self.assertEqual(wpa[1002]["wpa"], 2.4)
            self.assertEqual(session.request.call_count, 1)
            self.assertIn("/v1/analytics/item-wpa-stats", session.request.call_args[0][1])

            # Seed item_stats cache file directly and verify peek reads both with ZERO HTTP
            stats_path = Path(tmp) / "analytics" / "item_stats_hero_77_normal.json"
            stats_path.write_text(json.dumps([{"item_id": 1002, "matches": 500, "wins": 260}]), encoding="utf-8")
            session.request.side_effect = AssertionError("peek_cached_hero_analytics must never call HTTP")

            s1, w1, f1 = api.peek_cached_hero_analytics(77, max_age_s=86400.0)
            self.assertTrue(f1)
            self.assertIn(1002, s1)
            self.assertIn(1002, w1)

            # Make files stale -> peek STILL returns cached data immediately with is_fresh=False
            old_ts = time.time() - 200_000.0
            os.utime(stats_path, (old_ts, old_ts))
            s2, w2, f2 = api.peek_cached_hero_analytics(77, max_age_s=86400.0)
            self.assertFalse(f2)
            self.assertIn(1002, s2)
            self.assertIn(1002, w2)

    @unittest.skipUnless(sys.platform == "win32", "Win32 layered overlay test only runs on Windows")
    def test_layered_card_overlay_nonblocking_animation_and_grabber_lifecycle(self) -> None:
        overlay = LayeredCardOverlay()
        grabber = FastScreenGrabber()
        try:
            card = Image.new("RGBA", CARD_SIZE, (24, 24, 23, 244))
            overlay.show_card(card, interactive=False, animate=True, blocking=False)
            self.assertTrue(overlay.visible)
            self.assertTrue(overlay.is_animating)

            # Updating content mid-animation preserves active fade-in
            card2 = Image.new("RGBA", CARD_SIZE, (32, 32, 30, 244))
            overlay.update_content(card2)
            self.assertTrue(overlay.is_animating)

            # Step fade-in to completion -> settles cleanly to 0% idle animation work
            start = overlay._anim_start
            steps = 0
            while overlay.tick_animation(start + (steps + 1) * 0.02):
                steps += 1
                self.assertLess(steps, 30)
            self.assertFalse(overlay.is_animating)
            self.assertEqual(overlay._cur_alpha, 255)
            self.assertEqual(overlay._cur_y_offset, 0)

            # Non-blocking fade-out makes click-through immediately and hides when complete
            overlay.hide_card(animate=True, blocking=False)
            self.assertFalse(overlay._interactive)
            self.assertTrue(overlay.is_animating)
            start_out = overlay._anim_start
            steps = 0
            while overlay.tick_animation(start_out + (steps + 1) * 0.02):
                steps += 1
                self.assertLess(steps, 30)
            self.assertFalse(overlay.is_animating)
            self.assertFalse(overlay.visible)

            # Hiding while still at alpha=0 hides immediately without flashing to alpha=255
            overlay.show_card(card, interactive=False, animate=True, blocking=False)
            self.assertEqual(overlay._cur_alpha, 0)
            overlay.hide_card(animate=True, blocking=False)
            self.assertFalse(overlay.visible)
            self.assertFalse(overlay.is_animating)

            # Dirty-rect hover upload keeps persistent DIB bit-for-bit identical to full premultiplied BGRA
            assets = _make_synthetic_assets()
            playable = get_playable_heroes(assets)
            layout: dict = {}
            base = render_hero_picker_card(playable, assets, out_layout=layout)
            work = base.copy()
            overlay.show_card(work, interactive=False, animate=False, blocking=False)
            first_key = layout["tiles"][0]["key"]
            dirty: list[tuple[int, int, int, int]] = []
            patch_hero_picker_hover(base, work, layout, None, first_key, assets, out_dirty_boxes=dirty)
            self.assertEqual(len(dirty), 1)
            overlay.update_dirty_rects(work, dirty)
            expected_bgra = np.frombuffer(_pil_to_premultiplied_bgra(work), dtype=np.uint8).reshape(
                (work.height, work.width, 4)
            )
            self.assertIsNotNone(overlay._dib_view)
            self.assertTrue(np.array_equal(overlay._dib_view, expected_bgra))

            # Multi-monitor rect anchoring (`top_left` TAB, `shop_left` Shop, `top_right` Picker) & y_offset-aware hover mapping
            overlay.set_monitor_rect(1920, 0, 1920, 1080)
            self.assertEqual(overlay._base_x, 1920 + 16)
            self.assertEqual(overlay._base_y, 114)
            overlay.set_anchor("top_left")
            self.assertEqual(overlay._base_x, 1920 + 16)
            self.assertEqual(overlay._base_y, 14)
            overlay.set_anchor("top_right")
            self.assertEqual(overlay._base_x, 1920 + (1920 - work.width - overlay.margin_right))
            self.assertEqual(overlay._base_y, overlay.margin_top)
            overlay._cur_y_offset = -5
            with patch("deadlock.live_overlay._is_os_cursor_visible", return_value=(True, overlay._base_x + 10, overlay._base_y + 15)):
                self.assertEqual(overlay.get_hovered_local_pos(), (10, 20))

            # FastScreenGrabber captures primary display and closes cleanly
            shot = grabber.grab()
            self.assertEqual(shot.mode, "RGB")
            self.assertGreater(shot.width, 0)
            self.assertGreater(shot.height, 0)

            # Real Win32 ShopGuideOverlay lifecycle (DIB upload, signature dedup, hide, close)
            from deadlock.live_overlay import ShopGuideOverlay

            shop_ov = ShopGuideOverlay()
            try:
                sg_img = Image.new("RGBA", (180, 90), (20, 22, 21, 220))
                sig = ("tab", 1003, None, 1, (10, 10, 20, 30), (), None)
                shop_ov.show_at(sg_img, 100, 100, signature=sig)
                self.assertTrue(shop_ov.visible)
                self.assertEqual(shop_ov._dib_size, (180, 90))
                # Identical signature is a 0-work no-op
                shop_ov.show_at(sg_img, 100, 100, signature=sig)
                self.assertTrue(shop_ov.visible)
                # Resizing recreates DIB cleanly
                sg_img2 = Image.new("RGBA", (220, 110), (20, 22, 21, 220))
                shop_ov.show_at(sg_img2, 120, 140, signature=("items", 1003))
                self.assertEqual(shop_ov._dib_size, (220, 110))
                shop_ov.hide()
                self.assertFalse(shop_ov.visible)
            finally:
                shop_ov.close()
        finally:
            grabber.close()
            overlay.close()

    def test_run_live_hud_nonblocking_scan_click_and_alt_tab_safety(self) -> None:
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            frame = Image.new("RGB", (640, 360), (20, 20, 22))
            real_sleep = time.sleep
            http_gate = threading.Event()
            card_shown_before_http_finished = False

            class _SlowHttpFakeAPI:
                def get_assets(self) -> dict:
                    return assets

                def get_match_history(self, account_id: int = 0) -> list:
                    return [{"match_id": 1, "start_time": 100, "hero_id": 77}]

                def get_steam_profiles(self, account_ids) -> dict:
                    return {}

                def get_item_icon_path(self, item_id: int):
                    return None

                def get_hero_icon_path(self, hero_id: int):
                    return None

                def peek_cached_hero_analytics(self, hero_id: int, game_mode: int = 1, **kwargs):
                    return ({}, {}, False)

                def get_hero_item_stats(self, hero_id: int, **kwargs) -> dict:
                    http_gate.wait(timeout=2.0)
                    return stats

                def get_hero_item_wpa(self, hero_id: int, **kwargs) -> dict:
                    return {}

            class _FakeOverlay:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.interactive = False
                    self.show_calls: list[tuple[tuple[int, int], bool]] = []
                    self.hide_calls: list[bool] = []
                    self.clicks: list[tuple[int, int]] = []
                    self.hover_pos: tuple[int, int] | None = None
                    self.closed = False

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, interactive: bool) -> None:
                    self.interactive = bool(interactive)

                def pop_clicks(self) -> list[tuple[int, int]]:
                    out = list(self.clicks)
                    self.clicks.clear()
                    return out

                def get_hovered_local_pos(self):
                    return self.hover_pos

                def update_content(self, img: Image.Image) -> None:
                    pass

                def show_card(self, img: Image.Image, *, interactive: bool = False, animate: bool = True, blocking: bool = False) -> None:
                    nonlocal card_shown_before_http_finished
                    self.visible = True
                    self.interactive = interactive
                    self.show_calls.append((img.size, interactive))
                    if img.size == CARD_SIZE and not http_gate.is_set():
                        card_shown_before_http_finished = True

                def hide_card(self, *, animate: bool = True, blocking: bool = False) -> None:
                    self.visible = False
                    self.interactive = False
                    self.hide_calls.append(animate)

                def tick_animation(self, now: float | None = None) -> bool:
                    return False

                def close(self) -> None:
                    self.closed = True

            class _FakeGrabber:
                def __init__(self) -> None:
                    self.closed = False

                def grab(self) -> Image.Image:
                    return frame

                def close(self) -> None:
                    self.closed = True

            class _FakeOcr:
                available = True

                def warmup(self, pool_size: int = 5) -> None:
                    pass

                def read_images(self, images, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [OcrResult(text="", lines=[], words=[]) for _ in images]

                def read_image(self, image):
                    return OcrResult(text="", lines=[], words=[])

                def close(self) -> None:
                    pass

            fake_overlay = _FakeOverlay()
            fake_grabber = _FakeGrabber()
            tick_state = {"tick": 0, "fg": True, "tab": True, "clicked": False, "alt_tabbed": False}

            def _fake_fg() -> bool:
                return tick_state["fg"]

            def _fake_key(vk: int) -> bool:
                if vk == 0x09:  # TAB
                    return tick_state["tab"]
                return False

            def _fake_cursor():
                return (True, 100, 100)

            def _fake_sleep(_s: float) -> None:
                tick_state["tick"] += 1
                # Once picker appears (interactive=True), queue a click on first tile center
                if not tick_state["clicked"] and any(inter for _, inter in fake_overlay.show_calls):
                    tick_state["clicked"] = True
                    fake_overlay.clicks.append((40, 82))
                # After Tactical Card is shown, simulate Alt-Tab out of Deadlock -> must auto-hide
                elif any(sz == CARD_SIZE for sz, _ in fake_overlay.show_calls) and not tick_state["alt_tabbed"]:
                    tick_state["alt_tabbed"] = True
                    tick_state["fg"] = False
                    tick_state["tab"] = False
                elif tick_state["alt_tabbed"] and not fake_overlay.visible:
                    raise KeyboardInterrupt()
                if tick_state["tick"] >= 40:
                    raise KeyboardInterrupt()
                real_sleep(0.01)

            buf = io.StringIO()
            try:
                with (
                    patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                    patch.object(live_overlay, "_set_below_normal_priority"),
                    patch.object(live_overlay, "LayeredCardOverlay", return_value=fake_overlay),
                    patch.object(live_overlay, "FastScreenGrabber", return_value=fake_grabber),
                    patch.object(live_overlay, "LocalOcrReader", return_value=_FakeOcr()),
                    patch.object(live_overlay, "_is_deadlock_foreground", side_effect=_fake_fg),
                    patch.object(live_overlay, "_is_key_down", side_effect=_fake_key),
                    patch.object(live_overlay, "_is_os_cursor_visible", side_effect=_fake_cursor),
                    patch.object(live_overlay.time, "sleep", side_effect=_fake_sleep),
                    patch("sys.stdout", buf),
                ):
                    live_overlay.run_live_hud(
                        hero_arg=None,
                        hold_ms=50,
                        any_window=False,
                        api_client=_SlowHttpFakeAPI(),
                    )
            finally:
                http_gate.set()

            # 1. Picker opened when hero was unknown
            self.assertTrue(any(inter for _, inter in fake_overlay.show_calls))
            # 2. Clicking a hero tile showed the Tactical Card IMMEDIATELY before 150ms HTTP finished
            self.assertTrue(any(sz == CARD_SIZE and not inter for sz, inter in fake_overlay.show_calls))
            self.assertTrue(card_shown_before_http_finished)
            # 3. Alt-Tab hid the card cleanly with animate=False and resources were closed
            self.assertIn(False, fake_overlay.hide_calls)
            self.assertTrue(fake_overlay.closed)
            self.assertTrue(fake_grabber.closed)

    def test_foreground_detection_handles_boot_title_and_rejects_browsers_and_explorer(self) -> None:
        from deadlock import live_overlay

        fake_titles = {
            1001: "",
            2002: "Deadlock Wiki - Google Chrome",
            3003: "Deadlock (Vulkan)",
            4004: "deadlock",
            5005: "live_overlay.py - coaching - Visual Studio Code",
        }
        fake_classes = {
            1001: "SDL_app",
            2002: "Chrome_WidgetWin_1",
            3003: "SDL_app",
            4004: "CabinetWClass",
            5005: "Chrome_WidgetWin_1",
        }

        class _FakeU32:
            def __init__(self, fg: int) -> None:
                self.fg = fg

            def GetForegroundWindow(self) -> int:
                return self.fg

            def GetWindowTextW(self, hwnd: int, buf, _n: int) -> int:
                txt = fake_titles.get(hwnd, "")
                buf.value = txt
                return len(txt)

            def GetClassNameW(self, hwnd: int, buf, _n: int) -> int:
                cls = fake_classes.get(hwnd, "")
                buf.value = cls
                return len(cls)

        u32_mock = _FakeU32(1001)
        with (
            patch.object(live_overlay.sys, "platform", "win32"),
            patch.object(live_overlay, "_get_win32_apis", return_value=(u32_mock, None)),
        ):
            # Booting Deadlock HWND with empty title -> transitions cleanly once titled (no stale cache trap)
            self.assertFalse(live_overlay._is_deadlock_foreground())
            fake_titles[1001] = "Deadlock"
            self.assertTrue(live_overlay._is_deadlock_foreground())

            # Browser tabs, VS Code, and File Explorer folders containing 'deadlock' must NOT trigger
            u32_mock.fg = 2002
            self.assertFalse(live_overlay._is_deadlock_foreground())
            u32_mock.fg = 4004
            self.assertFalse(live_overlay._is_deadlock_foreground())
            u32_mock.fg = 5005
            self.assertFalse(live_overlay._is_deadlock_foreground())

            # Source 2 SDL window with renderer suffix still matches cleanly
            u32_mock.fg = 3003
            self.assertTrue(live_overlay._is_deadlock_foreground())

    def test_extract_hud_state_zero_clock_and_temp_reader_cleanup(self) -> None:
        frame = Image.new("RGB", (320, 180), (20, 20, 20))
        reader = LocalOcrReader(ocr_fn=lambda _im: OcrResult(text="00:00", lines=["00:00"], words=[]))
        state = extract_hud_state(frame, {"heroes_by_id": {}, "heroes_by_name": {}}, ocr_reader=reader)
        self.assertEqual(state.match_time_s, 0.0)

        # Standalone extract_hud_state closes any temporary LocalOcrReader it constructs
        created: list[MagicMock] = []

        def _make_temp_reader(*_a, **_kw):
            m = MagicMock()
            m.read_images.side_effect = lambda imgs, *, on_pending=None: (
                on_pending() if on_pending else None,
                [OcrResult("", [], []) for _ in imgs],
            )[1]
            created.append(m)
            return m

        with patch("deadlock.tab_vision.LocalOcrReader", side_effect=_make_temp_reader):
            extract_hud_state(frame, {"heroes_by_id": {}, "heroes_by_name": {}})
        self.assertEqual(len(created), 1)
        created[0].close.assert_called_once()

    def test_api_client_peek_history_profiles_and_thread_local_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            api = DeadlockAPIClient(cache_dir=Path(tmp))
            try:
                # Empty cache -> zero network I/O
                hist0, fresh0 = api.peek_cached_match_history(10000001)
                self.assertEqual((hist0, fresh0), ([], False))
                prof0, pfresh0 = api.peek_cached_steam_profiles([10000001])
                self.assertEqual((prof0, pfresh0), ({}, False))

                # Seed local cache files and verify fresh + stale peeks
                hpath = Path(tmp) / "history" / "account_10000001_history.json"
                hpath.parent.mkdir(parents=True, exist_ok=True)
                hpath.write_text(json.dumps([{"match_id": 1, "hero_id": 77}]), encoding="utf-8")
                hist1, fresh1 = api.peek_cached_match_history(10000001, max_age_s=300.0)
                self.assertTrue(fresh1)
                self.assertEqual(hist1[0]["hero_id"], 77)

                old_ts = time.time() - 1000.0
                os.utime(hpath, (old_ts, old_ts))
                hist2, fresh2 = api.peek_cached_match_history(10000001, max_age_s=300.0)
                self.assertFalse(fresh2)
                self.assertEqual(hist2[0]["hero_id"], 77)

                # Worker thread gets its own thread-local requests.Session, distinct from main thread
                worker_sessions: list[object] = []

                def _grab_sess() -> None:
                    worker_sessions.append(api._get_session())

                t = threading.Thread(target=_grab_sess)
                t.start()
                t.join(timeout=2.0)
                self.assertEqual(len(worker_sessions), 1)
                self.assertIsNot(worker_sessions[0], api.session)
                self.assertEqual(len(api._extra_sessions), 1)
            finally:
                api.close()
            self.assertEqual(len(api._extra_sessions), 0)

    def test_priority_daemon_worker_ordering_and_instant_shutdown(self) -> None:
        from deadlock.live_overlay import _PriorityDaemonWorker

        gate = threading.Event()
        order: list[str] = []
        worker = _PriorityDaemonWorker(name="test-prio")
        self.assertTrue(worker._thread.daemon)
        try:
            # Block the worker momentarily so queued items reorder by priority
            worker.submit(gate.wait, 2.0, priority=0)
            f_low = worker.submit(lambda: order.append("low"), priority=2)
            f_high = worker.submit(lambda: order.append("high"), priority=0)
            gate.set()
            f_high.result(timeout=2.0)
            f_low.result(timeout=2.0)
            self.assertEqual(order, ["high", "low"])
        finally:
            t0 = time.perf_counter()
            worker.shutdown(wait_s=0.0)
            self.assertLess(time.perf_counter() - t0, 0.2)

    def test_run_live_hud_races_mid_fade_analytics_f8_unknown_and_queued_rescan(self) -> None:
        from deadlock import live_overlay

        assets = _make_synthetic_assets()
        stats = _make_hero_stats()
        frame = Image.new("RGB", (320, 180), (20, 20, 22))
        real_sleep = time.sleep

        class _MockOcr:
            available = True

            def warmup(self, _n: int = 5) -> None:
                pass

            def read_images(self, imgs, *, on_pending=None):
                if on_pending is not None:
                    on_pending()
                return [OcrResult("", [], []) for _ in imgs]

            def read_image(self, _im):
                return OcrResult("", [], [])

            def close(self) -> None:
                pass

        class _BaseOverlay:
            def __init__(self) -> None:
                self.visible = False
                self.is_animating = False
                self.is_fading_out = False
                self.events: list[tuple] = []
                self.update_count = 0

            def pump_messages(self) -> None:
                pass

            def set_interactive(self, _i: bool) -> None:
                pass

            def set_monitor_rect(self, *_a) -> None:
                pass

            def pop_clicks(self):
                return []

            def get_hovered_local_pos(self):
                return None

            def update_content(self, _img: Image.Image) -> None:
                self.update_count += 1

            def show_card(self, img: Image.Image, *, interactive: bool = False, **_kw) -> None:
                self.visible = True
                self.events.append(("show", img.size, interactive))

            def hide_card(self, **_kw) -> None:
                self.visible = False
                self.is_animating = False
                self.events.append(("hide",))

            def tick_animation(self, _now=None) -> bool:
                return self.is_animating

            def close(self) -> None:
                pass

        # (a) Analytics completing mid-fade-in must refresh the visible card via update_content
        http_gate = threading.Event()

        class _ApiMidFade:
            def get_assets(self):
                return assets

            def peek_cached_match_history(self, _aid, **_kw):
                return ([], True)

            def peek_cached_steam_profiles(self, _aids, **_kw):
                return ({}, True)

            def peek_cached_hero_analytics(self, _hid, **_kw):
                return ({}, {}, False)

            def get_hero_item_stats(self, _hid, **_kw):
                http_gate.wait(timeout=1.0)
                return stats

            def get_hero_item_wpa(self, _hid, **_kw):
                return {}

            def get_item_icon_path(self, _iid, **_kw):
                return None

            def get_hero_icon_path(self, _hid, **_kw):
                return None

        class _AnimatingOverlay(_BaseOverlay):
            def show_card(self, img: Image.Image, *, interactive: bool = False, **_kw) -> None:
                super().show_card(img, interactive=interactive)
                self.is_animating = True  # stays mid-fade-in while HTTP completes

        class _SimpleGrab:
            def grab(self, **_kw):
                return frame

            def close(self) -> None:
                pass

        ov_a = _AnimatingOverlay()
        ticks_a = [0]

        def _sleep_a(_s: float) -> None:
            ticks_a[0] += 1
            if ov_a.events and not http_gate.is_set():
                http_gate.set()
            if ov_a.update_count >= 1 or ticks_a[0] >= 30:
                raise KeyboardInterrupt()
            real_sleep(0.01)

        with (
            patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
            patch.object(live_overlay, "_set_below_normal_priority"),
            patch.object(live_overlay, "LayeredCardOverlay", return_value=ov_a),
            patch.object(live_overlay, "FastScreenGrabber", return_value=_SimpleGrab()),
            patch.object(live_overlay, "LocalOcrReader", return_value=_MockOcr()),
            patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
            patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09),
            patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
            patch.object(live_overlay.time, "sleep", side_effect=_sleep_a),
            patch("sys.stdout", io.StringIO()),
        ):
            live_overlay.run_live_hud(hero_arg="Apollo", hold_ms=10, api_client=_ApiMidFade())
        self.assertGreaterEqual(ov_a.update_count, 1)

        # (b) F8 with unknown hero & tab_down=False opens picker in manual mode and keeps it open
        ov_b = _BaseOverlay()
        ticks_b = [0]

        def _sleep_b(_s: float) -> None:
            ticks_b[0] += 1
            if ticks_b[0] >= 12:
                raise KeyboardInterrupt()
            real_sleep(0.01)

        http_gate.set()
        with (
            patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
            patch.object(live_overlay, "_set_below_normal_priority"),
            patch.object(live_overlay, "LayeredCardOverlay", return_value=ov_b),
            patch.object(live_overlay, "FastScreenGrabber", return_value=_SimpleGrab()),
            patch.object(live_overlay, "LocalOcrReader", return_value=_MockOcr()),
            patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
            patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x77 and ticks_b[0] == 1),
            patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
            patch.object(live_overlay.time, "sleep", side_effect=_sleep_b),
            patch("sys.stdout", io.StringIO()),
        ):
            live_overlay.run_live_hud(hero_arg=None, hold_ms=10, any_window=True, api_client=_ApiMidFade())
        # Exactly one show (picker interactive=True) and one hide (from finally on exit)
        self.assertEqual(len(ov_b.events), 2)
        self.assertEqual(ov_b.events[0][0], "show")
        self.assertTrue(ov_b.events[0][2])
        self.assertEqual(ov_b.events[1], ("hide",))

        # (c) F8 -> F7 -> F8 while scan #1 is still in flight queues scan #2 & never leaves a ghost picker
        scan1_gate = threading.Event()

        class _SlowFirstGrab:
            def __init__(self) -> None:
                self.calls = 0

            def grab(self, **_kw):
                self.calls += 1
                if self.calls == 1:
                    scan1_gate.wait(timeout=0.5)
                return frame

            def close(self) -> None:
                pass

        ov_c = _BaseOverlay()
        grab_c = _SlowFirstGrab()
        ticks_c = [0]

        def _key_c(vk: int) -> bool:
            t = ticks_c[0]
            if vk == 0x77 and t == 0:
                return True  # F8 #1 starts scan 1
            if vk == 0x76 and t == 2:
                return True  # F7 opens picker (invalidates scan 1)
            if vk == 0x77 and t == 3:
                return True  # F8 #2 closes picker & queues scan 2
            return False

        def _sleep_c(_s: float) -> None:
            ticks_c[0] += 1
            if ticks_c[0] == 6:
                scan1_gate.set()
            if any(e[0] == "show" and e[1] == CARD_SIZE and e[2] is False for e in ov_c.events) or ticks_c[0] >= 25:
                raise KeyboardInterrupt()
            real_sleep(0.01)

        with (
            patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
            patch.object(live_overlay, "_set_below_normal_priority"),
            patch.object(live_overlay, "LayeredCardOverlay", return_value=ov_c),
            patch.object(live_overlay, "FastScreenGrabber", return_value=grab_c),
            patch.object(live_overlay, "LocalOcrReader", return_value=_MockOcr()),
            patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
            patch.object(live_overlay, "_is_key_down", side_effect=_key_c),
            patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
            patch.object(live_overlay.time, "sleep", side_effect=_sleep_c),
            patch("sys.stdout", io.StringIO()),
        ):
            live_overlay.run_live_hud(hero_arg="Apollo", hold_ms=10, any_window=True, api_client=_ApiMidFade())
        self.assertEqual(grab_c.calls, 2)
        self.assertTrue(any(e[0] == "show" and e[1] == CARD_SIZE and e[2] is False for e in ov_c.events))

    def test_card_hides_instantly_on_tab_release_and_late_scan_does_not_pop(self) -> None:
        from deadlock import live_overlay

        assets = _make_synthetic_assets()
        stats = _make_hero_stats()
        frame = Image.new("RGB", (320, 180), (20, 20, 22))
        real_sleep = time.sleep

        class _MockOcr:
            available = True

            def warmup(self, _n: int = 5) -> None:
                pass

            def read_images(self, imgs, *, on_pending=None):
                if on_pending is not None:
                    on_pending()
                return [OcrResult("", [], []) for _ in imgs]

            def close(self) -> None:
                pass

        class _FastApi:
            def get_assets(self):
                return assets

            def peek_cached_match_history(self, _aid, **_kw):
                return ([], True)

            def peek_cached_steam_profiles(self, _aids, **_kw):
                return ({}, True)

            def peek_cached_hero_analytics(self, _hid, **_kw):
                return (stats, {}, True)

            def get_item_icon_path(self, _iid, **_kw):
                return None

            def get_hero_icon_path(self, _hid, **_kw):
                return None

        class _TrackOverlay:
            def __init__(self) -> None:
                self.visible = False
                self.is_animating = False
                self.is_fading_out = False
                self.shows: list[tuple[tuple[int, int], bool]] = []
                self.hides: list[bool] = []

            def pump_messages(self) -> None:
                pass

            def set_interactive(self, _i: bool) -> None:
                pass

            def set_monitor_rect(self, *_a) -> None:
                pass

            def pop_clicks(self):
                return []

            def get_hovered_local_pos(self):
                return None

            def show_card(self, img: Image.Image, *, interactive: bool = False, **_kw) -> None:
                self.visible = True
                self.shows.append((img.size, interactive))

            def hide_card(self, *, animate: bool = True, **_kw) -> None:
                if self.visible or self.is_animating:
                    self.hides.append(animate)
                self.visible = False
                self.is_animating = False

            def tick_animation(self, _now=None) -> bool:
                return False

            def close(self) -> None:
                pass

        class _InstantGrab:
            def grab(self, **_kw):
                return frame

            def close(self) -> None:
                pass

        # (a) Default linger_s=0.0: releasing Tab hides Card IMMEDIATELY (animate=False) on next tick
        ov1 = _TrackOverlay()
        st1 = {"tab": True, "released": False, "ticks": 0}

        def _sleep1(_s: float) -> None:
            st1["ticks"] += 1
            if ov1.visible and not st1["released"]:
                st1["released"] = True
                st1["tab"] = False
            elif st1["released"] and not ov1.visible:
                raise KeyboardInterrupt()
            if st1["ticks"] >= 30:
                raise KeyboardInterrupt()
            real_sleep(0.008)

        with (
            patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
            patch.object(live_overlay, "_set_below_normal_priority"),
            patch.object(live_overlay, "LayeredCardOverlay", return_value=ov1),
            patch.object(live_overlay, "FastScreenGrabber", return_value=_InstantGrab()),
            patch.object(live_overlay, "LocalOcrReader", return_value=_MockOcr()),
            patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
            patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and st1["tab"]),
            patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
            patch.object(live_overlay.time, "sleep", side_effect=_sleep1),
            patch("sys.stdout", io.StringIO()),
        ):
            live_overlay.run_live_hud(hero_arg="Apollo", hold_ms=10, api_client=_FastApi())
        self.assertEqual(len(ov1.shows), 1)
        self.assertFalse(ov1.visible)
        self.assertEqual(ov1.hides, [False])

        # (b) Slow scan completing AFTER Tab was released must NEVER pop the Card on screen
        scan_gate = threading.Event()
        scan_started = threading.Event()

        class _DelayedGrab:
            def grab(self, **_kw):
                scan_started.set()
                scan_gate.wait(timeout=0.5)
                return frame

            def close(self) -> None:
                pass

        ov2 = _TrackOverlay()
        st2 = {"tab": True, "ticks": 0}

        def _sleep2(_s: float) -> None:
            st2["ticks"] += 1
            if scan_started.is_set() and st2["tab"]:
                st2["tab"] = False  # user lets go of Tab while scan is still in flight
            elif not st2["tab"] and not scan_gate.is_set():
                scan_gate.set()
            elif scan_gate.is_set() and st2["ticks"] >= 14:
                raise KeyboardInterrupt()
            real_sleep(0.008)

        with (
            patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
            patch.object(live_overlay, "_set_below_normal_priority"),
            patch.object(live_overlay, "LayeredCardOverlay", return_value=ov2),
            patch.object(live_overlay, "FastScreenGrabber", return_value=_DelayedGrab()),
            patch.object(live_overlay, "LocalOcrReader", return_value=_MockOcr()),
            patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
            patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and st2["tab"]),
            patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
            patch.object(live_overlay.time, "sleep", side_effect=_sleep2),
            patch("sys.stdout", io.StringIO()),
        ):
            live_overlay.run_live_hud(hero_arg="Apollo", hold_ms=10, api_client=_FastApi())
        self.assertTrue(scan_started.is_set())
        self.assertEqual(ov2.shows, [])
        self.assertFalse(ov2.visible)

    def test_masked_multiscale_item_scan_handles_shifted_shop_active_circle_and_tier_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])
            target_ids = [1001, 1003, 1007]  # Spirit passive, Vitality passive, Active circular

            def _paste_deadlock_slot(canvas: Image.Image, iid: int, x0: int, y0: int, sz: int) -> None:
                item_meta = assets["items_by_id"][iid]
                with Image.open(assets["item_icon_paths"][iid]) as raw:
                    art = raw.convert("RGBA").resize((sz, sz), Image.Resampling.BILINEAR)
                slot = Image.new("RGBA", (sz, sz), (18, 18, 20, 255))
                if item_meta.get("is_active_item"):
                    cmask = Image.new("L", (sz, sz), 0)
                    ImageDraw.Draw(cmask).ellipse((0, 0, sz - 1, sz - 1), fill=255)
                    slot.paste(art, (0, 0), cmask)
                else:
                    slot.paste(art, (0, 0))
                sd = ImageDraw.Draw(slot)
                cap = int(round(sz * 0.45))
                sd.polygon([(sz - cap - 2, 0), (sz, 0), (sz, cap + 2)], fill=(10, 10, 10))
                sd.polygon([(sz - cap, 0), (sz, 0), (sz, cap)], fill=(255, 168, 38))
                dimmed = (np.asarray(slot.convert("RGB"), dtype=np.float32) * 0.82).astype(np.uint8)
                canvas.paste(Image.fromarray(dimmed), (x0, y0))

            # 1. Shifted Shop-open `#LowerLeft .ModsContainer` (54x54 icons @ 61px pitch, y=892)
            hud_frame = Image.new("RGB", (1920, 1080), (22, 24, 26))
            for idx, iid in enumerate(target_ids):
                _paste_deadlock_slot(hud_frame, iid, 27 + idx * 61, 892, 54)
            found_hud = matcher.scan_item_slots(hud_frame)
            self.assertEqual(found_hud, set(target_ids))

            # 2. `CitadelHudHeroShop .ModsPurchasedContainer` fallback (45x45 icons @ x=385, y=780)
            shop_frame = Image.new("RGB", (1920, 1080), (22, 24, 26))
            for idx, iid in enumerate(target_ids):
                _paste_deadlock_slot(shop_frame, iid, 385 + idx * 51, 780, 45)
            found_shop = matcher.scan_item_slots(shop_frame)
            self.assertEqual(found_shop, set(target_ids))

    def test_merge_session_owned_items_persists_across_cooldown_and_prunes_components(self) -> None:
        assets = _make_synthetic_assets()
        catalog = build_shop_catalog(assets)
        stats = _make_hero_stats()

        # Frame 1: Mystic Burst (1001) + Bullet Resilience (1003) visible
        session = merge_session_owned_items(set(), {1001, 1003}, catalog)
        self.assertEqual(session, {1001, 1003})

        # Frame 2: Bullet Resilience covered by #CooldownMask (missing from scan), Tankbuster (1002) bought
        session = merge_session_owned_items(session, {1002}, catalog)
        # Mystic Burst (1001) is pruned as consumed component; Bullet Resilience (1003) persists!
        self.assertEqual(session, {1002, 1003})

        # Recommender must NOT suggest already-owned Bullet Resilience, Tankbuster, or Mystic Burst
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=3600,
            match_time_s=1570.0,
            incoming_weapon_pct=68.0,
            incoming_spirit_pct=32.0,
            owned_item_ids=set(session),
            enemy_heroes=[EnemyHeroState(80, "Silver", is_fed=True)],
        )
        rec = recommend_items(state, assets, hero_item_stats=stats, catalog=catalog)
        self.assertNotIn(rec.buy_now.item_id, {1001, 1002, 1003})

    def test_f6_marks_recommended_item_owned_and_advances_recommendation(self) -> None:
        from deadlock import live_overlay

        assets = _make_synthetic_assets()
        stats = _make_hero_stats()
        frame = Image.new("RGB", (320, 180), (20, 20, 22))
        real_sleep = time.sleep

        class _MockOcr:
            available = True

            def warmup(self, _n: int = 5) -> None:
                pass

            def read_images(self, imgs, *, on_pending=None):
                if on_pending is not None:
                    on_pending()
                return [
                    OcrResult("26:00", ["26:00"], []),
                    OcrResult("3,600", ["3,600"], []),
                    OcrResult("Apollo 4/2/6", ["Apollo 4/2/6"], []),
                    OcrResult("Weapon 70% Spirit 30%", ["Weapon 70% Spirit 30%"], []),
                ]

            def close(self) -> None:
                pass

        class _FastApi:
            def get_assets(self):
                return assets

            def peek_cached_match_history(self, _aid, **_kw):
                return ([], True)

            def peek_cached_steam_profiles(self, _aids, **_kw):
                return ({}, True)

            def peek_cached_hero_analytics(self, _hid, **_kw):
                return (stats, {}, True)

            def get_item_icon_path(self, _iid, **_kw):
                return None

            def get_hero_icon_path(self, _hid, **_kw):
                return None

        class _CapOverlay:
            def __init__(self) -> None:
                self.visible = False
                self.is_animating = False
                self.is_fading_out = False
                self.show_count = 0

            def pump_messages(self) -> None:
                pass

            def set_interactive(self, _i: bool) -> None:
                pass

            def set_monitor_rect(self, *_a) -> None:
                pass

            def pop_clicks(self):
                return []

            def get_hovered_local_pos(self):
                return None

            def show_card(self, _img: Image.Image, **_kw) -> None:
                self.visible = True
                self.show_count += 1

            def hide_card(self, **_kw) -> None:
                self.visible = False

            def tick_animation(self, _now=None) -> bool:
                return False

            def close(self) -> None:
                pass

        class _SimpleGrab:
            def grab(self, **_kw):
                return frame

            def close(self) -> None:
                pass

        ov = _CapOverlay()
        st = {"f6": False, "f6_sent": False, "ticks": 0}

        def _key_fn(vk: int) -> bool:
            if vk == 0x09:
                return True
            if vk == 0x75:  # F6
                return st["f6"]
            return False

        def _sleep_fn(_s: float) -> None:
            st["ticks"] += 1
            if ov.show_count == 1 and not st["f6_sent"]:
                st["f6_sent"] = True
                st["f6"] = True
            elif st["f6"]:
                st["f6"] = False
            if ov.show_count >= 2 or st["ticks"] >= 30:
                raise KeyboardInterrupt()
            real_sleep(0.008)

        buf = io.StringIO()
        with (
            patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
            patch.object(live_overlay, "_set_below_normal_priority"),
            patch.object(live_overlay, "LayeredCardOverlay", return_value=ov),
            patch.object(live_overlay, "FastScreenGrabber", return_value=_SimpleGrab()),
            patch.object(live_overlay, "LocalOcrReader", return_value=_MockOcr()),
            patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
            patch.object(live_overlay, "_is_key_down", side_effect=_key_fn),
            patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
            patch.object(live_overlay.time, "sleep", side_effect=_sleep_fn),
            patch("sys.stdout", buf),
        ):
            live_overlay.run_live_hud(hero_arg="Apollo", hold_ms=10, api_client=_FastApi())

        out = buf.getvalue()
        self.assertGreaterEqual(ov.show_count, 2)
        self.assertIn("Marked Bullet Resilience owned -> BUY NOW:", out)
        self.assertNotIn("owned -> BUY NOW: Bullet Resilience", out)

    def test_detect_spectating_or_dead_respawn_banner_and_ocr(self) -> None:
        # 1. Alive frame with Weapon-Orange damage bars must NOT trigger dead/spectating
        alive = Image.new("RGB", (1920, 1080), (20, 22, 24))
        d = ImageDraw.Draw(alive)
        d.rectangle((1360, 260, 1740, 290), fill=(229, 139, 58))
        d.rectangle((1360, 310, 1740, 340), fill=(168, 117, 245))
        self.assertFalse(detect_spectating_or_dead(alive, ocr_text="22:15 140.0k 136.0k"))

        # 2. Standard bottom-center `#FF5656` respawn timer banner -> True
        dead_center = alive.copy()
        ImageDraw.Draw(dead_center).rectangle((760, 865, 960, 915), fill=(255, 86, 86))
        self.assertTrue(detect_spectating_or_dead(dead_center))

        # 3. Shop-open `.gShopOpen` top-left `#FF5656` respawn banner -> True
        dead_shop = alive.copy()
        ImageDraw.Draw(dead_shop).rectangle((20, 20, 220, 70), fill=(255, 86, 86))
        self.assertTrue(detect_spectating_or_dead(dead_shop))

        # 4. Explicit OCR keywords (`SPECTATING` / `RESPAWNING`) -> True even without pixels
        self.assertTrue(detect_spectating_or_dead(alive, ocr_text="SPECTATING Abrams"))
        self.assertTrue(detect_spectating_or_dead(alive, ocr_text="RESPAWNING IN 24"))

    def test_dead_spectating_ignores_teammate_lower_left_and_reads_own_scoreboard_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            frame = Image.new("RGB", (1920, 1080), (22, 23, 25))
            d = ImageDraw.Draw(frame)
            # Dead/spectating `#FF5656` respawn banner at bottom-center
            d.rectangle((760, 865, 960, 915), fill=(255, 86, 86))

            # Teammate's items in `#LowerLeft` (must be IGNORED while dead/spectating!)
            for idx, iid in enumerate((1004, 1012)):
                with Image.open(assets["item_icon_paths"][iid]) as raw:
                    ic = raw.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR)
                frame.paste(ic, (27 + idx * 61, 892))

            # Column 2 (`x_center = 550`): KDA text + 3 colored `CitadelHudItemBarGraph` bars at y=175..225
            d.text((520, 175), "6 / 4 / 8", fill=(235, 235, 230))
            d.rectangle((525, 200, 535, 226), fill=(229, 139, 58))
            d.rectangle((545, 204, 555, 226), fill=(109, 211, 140))
            d.rectangle((565, 198, 575, 226), fill=(168, 117, 245))

            # Local player's OWN items (`1001`, `1003`) as `16x16` team-washed + tier-capped thumbnails in Column 2
            wash = np.array([255.0, 200.0, 110.0], dtype=np.float32)
            for idx, iid in enumerate((1001, 1003)):
                with Image.open(assets["item_icon_paths"][iid]) as raw:
                    ic = raw.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
                ImageDraw.Draw(ic).polygon([(11, 0), (15, 0), (15, 4)], fill=(255, 168, 38))
                arr = np.clip((np.asarray(ic, dtype=np.float32) * 0.65 + wash * 0.35) * 0.80, 0, 255).astype(
                    np.uint8
                )
                frame.paste(Image.fromarray(arr), (524 + idx * 22, 255))

            # Build `OcrWord`s in `1.5x`-upscaled `board_crop` coordinates (`BOARD_CROP_BOUNDS`)
            bx0, by0, bx1, by1 = BOARD_CROP_BOUNDS
            bw = int(round((bx1 - bx0) * 1920 * 1.5))
            bh = int(round((by1 - by0) * 1080 * 1.5))

            def _word_at(text: str, cx_px: float, cy_px: float, w_px: float = 54.0, h_px: float = 16.0) -> OcrWord:
                u = ((cx_px / 1920.0) - bx0) / (bx1 - bx0)
                v = ((cy_px / 1080.0) - by0) / (by1 - by0)
                ww = (w_px / 1920.0) / (bx1 - bx0) * bw
                hh = (h_px / 1080.0) / (by1 - by0) * bh
                return OcrWord(text=text, x=u * bw - ww * 0.5, y=v * bh - hh * 0.5, width=ww, height=hh)

            board_words = [
                _word_at("AllyZero", 374, 128),
                _word_at("NessDan", 550, 128),
                _word_at("1/7/2", 374, 180),
                _word_at("6/4/8", 550, 180),
            ]
            payloads = iter(
                [
                    OcrResult("24:10 150.0k 146.0k", ["24:10 150.0k 146.0k"], []),
                    OcrResult("420", ["420"], []),
                    OcrResult("AllyZero NessDan\n1/7/2 6/4/8", ["AllyZero NessDan", "1/7/2 6/4/8"], board_words),
                    OcrResult("Weapon 60% Spirit 40%", ["Weapon 60% Spirit 40%"], []),
                ]
            )
            reader = LocalOcrReader(ocr_fn=lambda _im: next(payloads))
            state = extract_hud_state(
                frame,
                assets,
                fallback_hero_id=77,
                fallback_hero_name="Apollo",
                matcher=matcher,
                ocr_reader=reader,
                self_persona_names={"nessdan"},
            )
            self.assertTrue(state.is_spectating)
            self.assertIsNotNone(state.self_column_x_norm)
            assert state.self_column_x_norm is not None
            self.assertAlmostEqual(state.self_column_x_norm, 550.0 / 1920.0, delta=0.015)
            # ONLY local player's scoreboard items; zero teammate `#LowerLeft` items (`1004`, `1012`)!
            self.assertEqual(state.owned_item_ids, {1001, 1003})
            # Own-column KDA `(6, 4, 8)`, not Slot 0's `(1, 7, 2)`
            self.assertEqual((state.kills, state.deaths, state.assists), (6, 4, 8))

    def test_detect_self_hero_vertical_scoreboard_column_text_and_topbar_portrait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            hero_dir = Path(tmp) / "hero_icons"
            hero_dir.mkdir(parents=True, exist_ok=True)
            hero_styles = [
                (6, (215, 70, 60), (60, 190, 220), "rect"),
                (15, (230, 175, 45), (50, 70, 180), "tri"),
                (77, (85, 205, 165), (245, 220, 120), "diag"),
                (31, (175, 95, 235), (240, 130, 60), "ring"),
            ]
            hero_icon_paths: dict[int, str] = {}
            for hid, c1, c2, shape in hero_styles:
                im = Image.new("RGB", (80, 80), c1)
                hd = ImageDraw.Draw(im)
                if shape == "rect":
                    hd.rectangle((14, 14, 66, 40), fill=c2)
                elif shape == "tri":
                    hd.polygon([(40, 10), (70, 68), (10, 68)], fill=c2)
                elif shape == "diag":
                    hd.polygon([(0, 0), (80, 0), (0, 80)], fill=c2)
                    hd.ellipse((24, 24, 56, 56), fill=(255, 255, 255))
                else:
                    hd.ellipse((12, 12, 68, 68), fill=c2)
                    hd.rectangle((26, 26, 54, 54), fill=c1)
                hp = hero_dir / f"{hid}.png"
                im.save(hp, format="PNG")
                hero_icon_paths[hid] = str(hp)
            assets["hero_icon_paths"] = hero_icon_paths
            matcher = IconCatalogMatcher(hero_icon_paths=hero_icon_paths)

            frame = Image.new("RGB", (1920, 1080), (20, 21, 23))
            bx0, by0, bx1, by1 = BOARD_CROP_BOUNDS
            bw = int(round((bx1 - bx0) * 1920 * 1.5))
            bh = int(round((by1 - by0) * 1080 * 1.5))

            def _w(text: str, cx_px: float, cy_px: float, w_px: float = 48.0) -> OcrWord:
                u = ((cx_px / 1920.0) - bx0) / (bx1 - bx0)
                v = ((cy_px / 1080.0) - by0) / (by1 - by0)
                ww = (w_px / 1920.0) / (bx1 - bx0) * bw
                hh = (16.0 / 1080.0) / (by1 - by0) * bh
                return OcrWord(text=text, x=u * bw - ww * 0.5, y=v * bh - hh * 0.5, width=ww, height=hh)

            # Case A: Vertical-column `OcrWord`s — names on Row 1, multi-word hero `"LADY GEIST"` on Row 2 under `"NessDan"`
            board_words_a = [
                _w("AllyOne", 374, 124),
                _w("AllyTwo", 462, 124),
                _w("NessDan", 550, 124),
                _w("AllyFour", 638, 124),
                _w("ABRAMS", 374, 148),
                _w("BEBOP", 462, 148),
                _w("LADY", 536, 148, 24.0),
                _w("GEIST", 564, 148, 26.0),
                _w("DYNAMO", 638, 148),
            ]
            board_ocr_a = OcrResult(
                text="AllyOne AllyTwo NessDan AllyFour\nABRAMS BEBOP LADY GEIST DYNAMO",
                lines=["AllyOne AllyTwo NessDan AllyFour", "ABRAMS BEBOP LADY GEIST DYNAMO"],
                words=board_words_a,
            )
            ocr_calls = 0

            def _should_not_call(_im: Image.Image) -> OcrResult:
                nonlocal ocr_calls
                ocr_calls += 1
                return OcrResult("", [], [])

            reader = LocalOcrReader(ocr_fn=_should_not_call)
            col_cx = locate_self_scoreboard_column(
                frame, board_ocr_a, board_ocr_size=(bw, bh), self_persona_names={"nessdan"}
            )
            self.assertIsNotNone(col_cx)
            assert col_cx is not None
            self.assertAlmostEqual(col_cx, 550.0 / 1920.0, delta=0.01)

            det_id, det_name = detect_self_hero(
                frame,
                assets,
                ocr_reader=reader,
                self_persona_names={"nessdan"},
                precomputed_self_ocr=OcrResult("", [], []),
                precomputed_board_ocr=board_ocr_a,
                matcher=matcher,
                board_ocr_size=(bw, bh),
            )
            self.assertEqual(ocr_calls, 0)
            self.assertEqual((det_id, det_name), (4, "Lady Geist"))

            # Case B: Top-bar `80x80` portrait directly above `"NessDan"` when faint `.HeroName` wasn't OCR'd
            slot_centers = [374, 462, 550, 638]
            for cx_px, (hid, _, _, _) in zip(slot_centers, hero_styles):
                with Image.open(hero_icon_paths[hid]) as hp_im:
                    frame.paste(hp_im.resize((80, 80)), (cx_px - 40, 10))
            board_ocr_names_only = OcrResult(
                text="AllyOne AllyTwo NessDan AllyFour",
                lines=["AllyOne AllyTwo NessDan AllyFour"],
                words=board_words_a[:4],
            )
            det_p_id, det_p_name = detect_self_hero(
                frame,
                assets,
                ocr_reader=reader,
                self_persona_names={"nessdan"},
                precomputed_self_ocr=OcrResult("", [], []),
                precomputed_board_ocr=board_ocr_names_only,
                matcher=matcher,
                board_ocr_size=(bw, bh),
            )
            self.assertEqual((det_p_id, det_p_name), (77, "Apollo"))

            # When dead (`.Dead #HeroIcon { brightness: 0.1; saturation: 0 }`), darkened portrait must NOT misclassify
            dead_frame = frame.copy()
            ImageDraw.Draw(dead_frame).rectangle((550 - 40, 10, 550 + 40, 90), fill=(12, 12, 12))
            det_dead = detect_self_hero(
                dead_frame,
                assets,
                ocr_reader=reader,
                self_persona_names={"nessdan"},
                precomputed_self_ocr=OcrResult("", [], []),
                precomputed_board_ocr=board_ocr_names_only,
                matcher=matcher,
                is_spectating=True,
                board_ocr_size=(bw, bh),
            )
            self.assertEqual(det_dead, (None, None))

    def test_live_hud_preserves_last_alive_unspent_souls_and_rejects_teammate_items_while_dead(self) -> None:
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            real_sleep = time.sleep
            wash = np.array([255.0, 200.0, 110.0], dtype=np.float32)

            # Frame 1 (Alive): `#LowerLeft` has `1001` (Mystic Burst), bank = 3,400
            frame_alive = Image.new("RGB", (1920, 1080), (22, 23, 25))
            with Image.open(assets["item_icon_paths"][1001]) as raw:
                frame_alive.paste(raw.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))

            # Frame 2 (Dead/Spectating): `#FF5656` banner + teammate's `1004` in `#LowerLeft` + teammate's 420 bank,
            # while the local player's Column 2 (`x=550`) has `1001` + newly bought `1003` (Bullet Resilience)!
            frame_dead = Image.new("RGB", (1920, 1080), (22, 23, 25))
            ImageDraw.Draw(frame_dead).rectangle((760, 865, 960, 915), fill=(255, 86, 86))
            with Image.open(assets["item_icon_paths"][1004]) as raw:
                frame_dead.paste(raw.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))
            for idx, iid in enumerate((1001, 1003)):
                with Image.open(assets["item_icon_paths"][iid]) as raw:
                    ic = raw.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
                ImageDraw.Draw(ic).polygon([(11, 0), (15, 0), (15, 4)], fill=(255, 168, 38))
                arr = np.clip((np.asarray(ic, dtype=np.float32) * 0.65 + wash * 0.35) * 0.80, 0, 255).astype(
                    np.uint8
                )
                frame_dead.paste(Image.fromarray(arr), (524 + idx * 22, 255))

            bx0, by0, bx1, by1 = BOARD_CROP_BOUNDS
            bw = int(round((bx1 - bx0) * 1920 * 1.5))
            bh = int(round((by1 - by0) * 1080 * 1.5))
            u = ((550.0 / 1920.0) - bx0) / (bx1 - bx0)
            v = ((128.0 / 1080.0) - by0) / (by1 - by0)
            self_word = OcrWord("StarPilot", u * bw - 30.0, v * bh - 10.0, 60.0, 20.0)

            scan_idx = {"n": 0}

            class _TwoFrameGrab:
                def grab(self, **_kw):
                    scan_idx["n"] += 1
                    return frame_alive if scan_idx["n"] == 1 else frame_dead

                def close(self) -> None:
                    pass

            class _TwoScanOcr:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    if scan_idx["n"] == 1:
                        return [
                            OcrResult("25:00 150.0k 148.0k", ["25:00 150.0k 148.0k"], []),
                            OcrResult("3,400", ["3,400"], []),
                            OcrResult("StarPilot", ["StarPilot"], [self_word]),
                            OcrResult("Weapon 68% Spirit 32%", ["Weapon 68% Spirit 32%"], []),
                        ]
                    return [
                        OcrResult("25:45 152.0k 151.0k", ["25:45 152.0k 151.0k"], []),
                        OcrResult("420", ["420"], []),
                        OcrResult("StarPilot", ["StarPilot"], [self_word]),
                        OcrResult("Weapon 68% Spirit 32%", ["Weapon 68% Spirit 32%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _FastApi:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _CapOverlay:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False
                    self.show_count = 0

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True
                    self.show_count += 1

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            ov = _CapOverlay()
            st = {"f8": False, "sent_second": False, "ticks": 0}
            seen_states: list[LiveHudState] = []
            real_rec = live_overlay.recommend_items

            def _capture_rec(state: LiveHudState, *a, **kw):
                seen_states.append(
                    LiveHudState(
                        hero_id=state.hero_id,
                        hero_name=state.hero_name,
                        unspent_souls=state.unspent_souls,
                        match_time_s=state.match_time_s,
                        owned_item_ids=set(state.owned_item_ids),
                        is_spectating=state.is_spectating,
                    )
                )
                return real_rec(state, *a, **kw)

            def _key_fn(vk: int) -> bool:
                if vk == 0x09:
                    return True
                if vk == 0x77:  # F8 triggers scan 2
                    return st["f8"]
                return False

            def _sleep_fn(_s: float) -> None:
                st["ticks"] += 1
                if ov.show_count == 1 and not st["sent_second"]:
                    st["sent_second"] = True
                    st["f8"] = True
                elif st["f8"]:
                    st["f8"] = False
                if ov.show_count >= 2 or st["ticks"] >= 40:
                    raise KeyboardInterrupt()
                real_sleep(0.01)

            buf = io.StringIO()
            fake_ident = LocalSteamIdentity(
                account_id=424242,
                persona_names=frozenset({"starpilot"}),
                steam_path=None,
            )
            with (
                patch.object(live_overlay, "discover_local_steam_identity", return_value=fake_ident),
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=ov),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_TwoFrameGrab()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_TwoScanOcr()),
                patch.object(live_overlay, "recommend_items", side_effect=_capture_rec),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=_key_fn),
                patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_fn),
                patch("sys.stdout", buf),
            ):
                live_overlay.run_live_hud(hero_arg="Apollo", hold_ms=10, cooldown_s=0.0, api_client=_FastApi())

            self.assertEqual(len(seen_states), 2)
            # Scan 1 (alive): 3,400 souls + Mystic Burst (1001)
            self.assertFalse(seen_states[0].is_spectating)
            self.assertEqual(seen_states[0].unspent_souls, 3400)
            self.assertEqual(seen_states[0].owned_item_ids, {1001})
            # Scan 2 (dead/spectating): preserves last alive 3,400 bank, reads own scoreboard `1003`, rejects teammate's `1004`!
            self.assertTrue(seen_states[1].is_spectating)
            self.assertEqual(seen_states[1].unspent_souls, 3400)
            self.assertEqual(seen_states[1].owned_item_ids, {1001, 1003})
            self.assertIn("[DEAD/SPEC]", buf.getvalue())

    def test_discover_local_steam_identity_and_shop_keybinds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            fake_steam = tmp_root / "Steam"
            (fake_steam / "config").mkdir(parents=True)
            (fake_steam / "userdata" / "555123" / "config").mkdir(parents=True)
            (fake_steam / "userdata" / "555123" / "1422450" / "remote" / "cfg").mkdir(parents=True)

            # Two accounts: 111000 (older) and 555123 (MostRecent=1)
            steam64_old = 76561197960265728 + 111000
            steam64_cur = 76561197960265728 + 555123
            (fake_steam / "config" / "loginusers.vdf").write_text(
                f'''"users"
{{
\t"{steam64_old}"
\t{{
\t\t"AccountName"\t\t"older_user"
\t\t"PersonaName"\t\t"OlderAlias"
\t\t"MostRecent"\t\t"0"
\t\t"Timestamp"\t\t"1700000000"
\t}}
\t"{steam64_cur}"
\t{{
\t\t"AccountName"\t\t"current_user"
\t\t"PersonaName"\t\t"OldAlias"
\t\t"MostRecent"\t\t"1"
\t\t"Timestamp"\t\t"1750000000"
\t}}
}}
''',
                encoding="utf-8",
            )

            # localconfig.vdf: includes self PersonaName, self account sub-block, and friends (incl. braces in name!)
            (fake_steam / "userdata" / "555123" / "config" / "localconfig.vdf").write_text(
                '''"UserLocalConfigStore"
{
\t"friends"
\t{
\t\t"PersonaName"\t\t"LiveAlias"
\t\t"555000"
\t\t{
\t\t\t"name"\t\t"{Brace}Friend"
\t\t}
\t\t"555123"
\t\t{
\t\t\t"name"\t\t"SelfBlockAlias"
\t\t}
\t\t"999888"
\t\t{
\t\t\t"name"\t\t"FriendMustNotMatch"
\t\t}
\t}
}
''',
                encoding="utf-8",
            )

            # Deadlock custom shop-tab keybinds (weapon->F1, spirit->MOUSE4, vitality->unbound NONE)
            (fake_steam / "userdata" / "555123" / "1422450" / "remote" / "cfg" / "citadelkeys_personal.lst").write_text(
                '''"KeyBindings"
{
\t"ShopTabWeapon"
\t{
\t\t"Key"\t\t"KEY_F1"
\t\t"Key2"\t\t"NONE"
\t}
\t"ShopTabSpirit"
\t{
\t\t"Key"\t\t"NONE"
\t\t"Key2"\t\t"MOUSE4"
\t}
\t"ShopTabVitality"
\t{
\t\t"Key"\t\t"NONE"
\t\t"Key2"\t\t"NONE"
\t}
}
''',
                encoding="utf-8",
            )

            ident = discover_local_steam_identity(steam_path_override=fake_steam)
            self.assertEqual(ident.account_id, 555123)
            self.assertEqual(ident.steam_path, fake_steam)
            self.assertIn("livealias", ident.persona_names)
            self.assertIn("selfblockalias", ident.persona_names)
            self.assertIn("oldalias", ident.persona_names)
            self.assertNotIn("friendmustnotmatch", ident.persona_names)
            self.assertNotIn("{brace}friend", ident.persona_names)
            self.assertNotIn("olderalias", ident.persona_names)

            custom_meta = discover_shop_tab_meta(steam_path=fake_steam, account_id=555123)
            self.assertEqual(
                custom_meta,
                {
                    "weapon": ("ORANGE", "F1"),
                    "spirit": ("PURPLE", "MOUSE4"),
                    "vitality": ("GREEN", ""),
                },
            )

            # Render card with custom keybinds: vitality omits empty `[]` -> "GREEN", weapon shows "ORANGE [F1]"
            assets = _make_synthetic_assets(tmp_root / "icons")
            state = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=3600,
                match_time_s=1200.0,
                incoming_weapon_pct=68.0,
                incoming_spirit_pct=32.0,
            )
            rec = LiveRecommendation(
                state=state,
                buy_now=RecommendedItem(
                    item_id=1003,
                    name="Bullet Resilience",
                    slot_type="vitality",
                    tier=3,
                    base_cost=3200,
                    effective_cost=3200,
                    is_active=False,
                    upgrades_from_name=None,
                    why="Blocks heavy enemy bullet damage.",
                    score=100.0,
                    affordable_now=True,
                ),
                next_up=RecommendedItem(
                    item_id=1004,
                    name="Headshot Booster",
                    slot_type="weapon",
                    tier=1,
                    base_cost=800,
                    effective_cost=800,
                    is_active=False,
                    upgrades_from_name=None,
                    why="Cheap lane weapon spike.",
                    score=80.0,
                    affordable_now=True,
                ),
                pulse="Steady lane pressure.",
                latency_ms=11.0,
            )
            layout: dict = {}
            card = render_live_hud_card(rec, assets, out_layout=layout, shop_tab_meta=custom_meta)
            pills_by_id = {p["id"]: p for p in layout["pills"]}
            self.assertEqual(pills_by_id["buy_shop_tab"]["text"], "GREEN")
            self.assertEqual(pills_by_id["next_shop_tab"]["text"], "ORANGE [F1]")

            for pill in layout["pills"]:
                x0, y0, x1, y1 = pill["box"]
                ix0, iy0, ix1, iy1 = pill["ink_box"]
                box_cx, box_cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                self.assertLessEqual(abs((ix0 + ix1) / 2.0 - box_cx), 2.0)
                self.assertLessEqual(abs((iy0 + iy1) / 2.0 - box_cy), 2.0)
                crop = np.asarray(
                    card.crop((int(x0) + 2, int(y0) + 2, int(x1) - 2, int(y1) - 2)),
                    dtype=np.float32,
                )
                bg = crop[0, 0, :3]
                ys, xs = np.where(np.abs(crop[:, :, :3] - bg).sum(axis=2) > 45.0)
                self.assertGreater(len(xs), 10)
                px_cx = int(x0) + 2 + (float(xs.min()) + float(xs.max())) / 2.0
                px_cy = int(y0) + 2 + (float(ys.min()) + float(ys.max())) / 2.0
                self.assertLessEqual(abs(px_cx - box_cx), 2.0)
                self.assertLessEqual(abs(px_cy - box_cy), 2.0)

            # Missing Steam directory returns empty identity cleanly
            missing_ident = discover_local_steam_identity(steam_path_override=tmp_root / "nonexistent")
            self.assertEqual(missing_ident, LocalSteamIdentity(None, frozenset(), None))

    def test_username_free_scoreboard_column_and_hero_detection_without_persona(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            hero_dir = Path(tmp) / "heroes"
            hero_dir.mkdir()
            hero_styles = [
                (1, (220, 40, 40), (255, 210, 40), "diag"),
                (15, (40, 195, 220), (25, 45, 195), "rings"),
                (77, (230, 155, 40), (35, 190, 95), "cross"),
                (20, (195, 55, 225), (245, 240, 60), "checks"),
            ]
            hero_icon_paths: dict[int, Path] = {}
            for hid, c1, c2, pat in hero_styles:
                im = Image.new("RGB", (64, 64), c1)
                dr = ImageDraw.Draw(im)
                if pat == "diag":
                    dr.polygon([(0, 0), (64, 0), (0, 64)], fill=c2)
                    dr.rectangle((36, 36, 58, 58), fill=(250, 250, 250))
                elif pat == "rings":
                    dr.ellipse((8, 8, 56, 56), fill=c2)
                    dr.ellipse((22, 22, 42, 42), fill=(255, 255, 255))
                elif pat == "cross":
                    dr.rectangle((0, 22, 64, 42), fill=c2)
                    dr.rectangle((22, 0, 42, 64), fill=(245, 245, 245))
                else:
                    for gx in range(0, 64, 16):
                        for gy in range(0, 64, 16):
                            if ((gx // 16) + (gy // 16)) % 2 == 0:
                                dr.rectangle((gx, gy, gx + 15, gy + 15), fill=c2)
                p = hero_dir / f"{hid}.png"
                im.save(p)
                hero_icon_paths[hid] = p

            matcher = IconCatalogMatcher(
                item_icon_paths=assets["item_icon_paths"],
                hero_icon_paths=hero_icon_paths,
            )

            # Alive 1920x1080 frame for a user with an unreadable symbol/CJK handle ("★ツ" -> self_persona_names=set())
            frame = Image.new("RGB", (1920, 1080), (20, 21, 23))
            # Own `#LowerLeft` has Mystic Burst (1001)
            with Image.open(assets["item_icon_paths"][1001]) as raw:
                frame.paste(raw.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))

            wash = np.array([255.0, 200.0, 110.0], dtype=np.float32)

            def _paste_board_item(iid: int, cx_px: int, y_px: int = 255) -> None:
                with Image.open(assets["item_icon_paths"][iid]) as raw:
                    ic = raw.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
                ImageDraw.Draw(ic).polygon([(11, 0), (15, 0), (15, 4)], fill=(255, 168, 38))
                arr = np.clip((np.asarray(ic, dtype=np.float32) * 0.65 + wash * 0.35) * 0.80, 0, 255).astype(
                    np.uint8
                )
                frame.paste(Image.fromarray(arr), (cx_px - 26, y_px))

            # Friendly Slot 0 (x=374) has Headshot Booster (1004); Friendly Slot 2 (x=550) has Mystic Burst (1001)
            _paste_board_item(1004, 374)
            _paste_board_item(1001, 550)

            # Distinct Top-Bar 80x80 hero portraits across Friendly Slots 0..3 with Apollo (77) at Slot 2 (x=550)
            for cx_px, (hid, _, _, _) in zip((374, 462, 550, 638), hero_styles):
                with Image.open(hero_icon_paths[hid]) as hp_im:
                    frame.paste(hp_im.resize((80, 80)), (cx_px - 40, 10))

            class _StubOcr:
                available = True

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [
                        OcrResult("14:20 72.0k 70.0k", ["14:20 72.0k 70.0k"], []),
                        OcrResult("2,150", ["2,150"], []),
                        OcrResult("AllyOne AllyTwo AllyFour", ["AllyOne AllyTwo AllyFour"], []),
                        OcrResult("Weapon 55% Spirit 45%", ["Weapon 55% Spirit 45%"], []),
                    ]

            state = extract_hud_state(
                frame,
                assets,
                ocr_reader=_StubOcr(),
                matcher=matcher,
                self_persona_names=set(),
            )
            self.assertFalse(state.is_spectating)
            self.assertIn(1001, state.owned_item_ids)
            self.assertIsNotNone(state.self_column_x_norm)
            assert state.self_column_x_norm is not None
            self.assertAlmostEqual(state.self_column_x_norm, 550.0 / 1920.0, delta=0.015)

            # Hero detection resolves Apollo (77) purely from Slot 2's Top-Bar portrait with zero username!
            det_id, det_name = detect_self_hero(
                frame,
                assets,
                ocr_reader=LocalOcrReader(ocr_fn=lambda _im: OcrResult("", [], [])),
                self_persona_names=set(),
                precomputed_self_ocr=OcrResult("", [], []),
                precomputed_board_ocr=OcrResult("", [], []),
                matcher=matcher,
                self_column_x_norm=state.self_column_x_norm,
            )
            self.assertEqual((det_id, det_name), (77, "Apollo"))

    def test_live_hud_cli_and_runtime_have_no_personal_account_defaults(self) -> None:
        from deadlock import live_overlay

        parsed = cli.build_parser().parse_args(["live-hud"])
        self.assertIsNone(parsed.account)

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            frame = Image.new("RGB", (1920, 1080), (22, 23, 25))
            real_sleep = time.sleep

            class _NoAccountApi:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, *_a, **_kw):
                    raise AssertionError("Must not query match history when no Steam account is detected")

                def peek_cached_steam_profiles(self, *_a, **_kw):
                    raise AssertionError("Must not query Steam profiles when no Steam account is detected")

                def get_match_history(self, *_a, **_kw):
                    raise AssertionError("Must not fetch match history when no Steam account is detected")

                def get_steam_profiles(self, *_a, **_kw):
                    raise AssertionError("Must not fetch Steam profiles when no Steam account is detected")

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return ({}, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _BlankOcr:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [OcrResult("", [], []) for _ in imgs]

                def close(self) -> None:
                    pass

            class _BlankGrab:
                def grab(self, **_kw):
                    return frame

                def close(self) -> None:
                    pass

            class _PickerCapOverlay:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False
                    self.shows: list[bool] = []

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, *, interactive: bool = False, **_kw) -> None:
                    self.visible = True
                    self.shows.append(interactive)

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            ov = _PickerCapOverlay()
            st = {"ticks": 0}

            def _sleep_fn(_s: float) -> None:
                st["ticks"] += 1
                if ov.shows or st["ticks"] >= 30:
                    raise KeyboardInterrupt()
                real_sleep(0.01)

            with (
                patch.object(
                    live_overlay,
                    "discover_local_steam_identity",
                    return_value=LocalSteamIdentity(None, frozenset(), None),
                ),
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=ov),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_BlankGrab()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_BlankOcr()),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09),
                patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_fn),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(hero_arg=None, hold_ms=10, api_client=_NoAccountApi())

            self.assertEqual(ov.shows, [True])

    def test_mid_late_game_excludes_tier1_and_surfaces_spend_now_with_calibrated_probs(self) -> None:
        assets = _make_synthetic_assets()
        catalog = build_shop_catalog(assets)
        stats = _make_hero_stats()

        # Mid-game (18m) with 1,600 bank and heavy Gun pressure: #1 Bullet Resilience (3,200 SAVE +1,600)
        # MUST NOT suggest Tier-1 Mystic Burst (1001) AND must surface an affordable 1,600 SPEND NOW option!
        state_mid = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=1600,
            match_time_s=18 * 60.0,
            kills=4,
            deaths=3,
            assists=5,
            incoming_weapon_pct=68.0,
            incoming_spirit_pct=32.0,
            enemy_heroes=[EnemyHeroState(80, "Silver", is_fed=True)],
        )
        rec_mid = recommend_items(state_mid, assets, hero_item_stats=stats, catalog=catalog)
        self.assertEqual(len(rec_mid.options), 3)
        self.assertTrue(all(o.tier >= 2 for o in rec_mid.options), f"Tier-1 leaked mid-game: {rec_mid.options}")
        self.assertEqual(int(round(sum(o.buy_prob_pct for o in rec_mid.options))), 100)
        self.assertGreaterEqual(rec_mid.options[0].buy_prob_pct, rec_mid.options[1].buy_prob_pct)
        self.assertGreaterEqual(rec_mid.options[1].buy_prob_pct, rec_mid.options[2].buy_prob_pct)
        self.assertTrue(all(o.buy_prob_pct >= 4.0 for o in rec_mid.options))
        self.assertIsNotNone(rec_mid.spend_now)
        assert rec_mid.spend_now is not None
        self.assertLessEqual(rec_mid.spend_now.effective_cost, 1600)
        self.assertIn(rec_mid.spend_now.item_id, [o.item_id for o in rec_mid.options])
        if not rec_mid.options[0].affordable_now:
            self.assertEqual(rec_mid.spend_now.option_tag, "SPEND NOW")

        # Late-game (28m) with 900 bank: ZERO standalone Tier-1 filler, while unaffordable Tankbuster (3,200)
        # cleanly steps down to its affordable Mystic Burst (800) component; with 400 bank (< 800), strictly Tier >= 2!
        state_late = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=900,
            match_time_s=28 * 60.0,
            kills=7,
            deaths=4,
            assists=8,
            owned_item_ids={1003, 1008},
        )
        rec_late = recommend_items(state_late, assets, hero_item_stats=stats, catalog=catalog)
        self.assertTrue(all(o.tier >= 2 or o.builds_into_name is not None for o in rec_late.options))
        self.assertEqual(rec_late.buy_now.item_id, 1001)
        self.assertEqual(rec_late.buy_now.builds_into_name, "Tankbuster")
        self.assertEqual(int(round(sum(o.buy_prob_pct for o in rec_late.options))), 100)

        state_late_400 = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=400,
            match_time_s=28 * 60.0,
            kills=7,
            deaths=4,
            assists=8,
            owned_item_ids={1003, 1008},
        )
        rec_late_400 = recommend_items(state_late_400, assets, hero_item_stats=stats, catalog=catalog)
        self.assertTrue(all(o.tier >= 2 for o in rec_late_400.options))
        self.assertEqual(int(round(sum(o.buy_prob_pct for o in rec_late_400.options))), 100)

        # Early lane (4m, 850 bank): Tier-1 Mystic Burst IS still eligible and recommended!
        state_early = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=850,
            match_time_s=4 * 60.0,
        )
        rec_early = recommend_items(state_early, assets, hero_item_stats=stats, catalog=catalog)
        self.assertTrue(any(o.tier == 1 for o in rec_early.options))

    def test_patch_ml_model_phase_synergy_sellout_and_api_disk_cache(self) -> None:
        assets = _make_synthetic_assets()
        catalog = build_shop_catalog(assets)

        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            calls: list[tuple[str, dict]] = []

            def _fake_request(method: str, url: str, *, params=None, **_kw):
                calls.append((url, dict(params or {})))
                resp = MagicMock()
                resp.status_code = 200
                if url.endswith("/v1/patches/big-days"):
                    resp.json.return_value = ["2026-09-29T20:25:11Z"]
                elif url.endswith("/v1/analytics/item-stats") and (params or {}).get("bucket") == "game_time_min":
                    resp.json.return_value = [
                        {"item_id": 1001, "bucket": 3, "matches": 10000, "wins": 5100},
                        {"item_id": 1008, "bucket": 15, "matches": 9000, "wins": 4950},
                        {"item_id": 1012, "bucket": 26, "matches": 12000, "wins": 6900},
                        {"item_id": 1002, "bucket": 16, "matches": 8000, "wins": 4400},
                        {"item_id": 1011, "bucket": 14, "matches": 7000, "wins": 3600},
                    ]
                elif url.endswith("/v1/analytics/item-stats"):
                    resp.json.return_value = [
                        {"item_id": 1001, "matches": 10000, "wins": 5100, "sold": 8500, "avg_buy_time_s": 240.0, "avg_sell_time_s": 900.0},
                        {"item_id": 1008, "matches": 9000, "wins": 4950, "sold": 1000, "avg_buy_time_s": 960.0, "avg_sell_time_s": 2400.0},
                        {"item_id": 1012, "matches": 12000, "wins": 6900, "sold": 400, "avg_buy_time_s": 1620.0, "avg_sell_time_s": 2600.0},
                        {"item_id": 1002, "matches": 8000, "wins": 4400, "sold": 800, "avg_buy_time_s": 980.0, "avg_sell_time_s": 2400.0},
                        {"item_id": 1011, "matches": 7000, "wins": 3600, "sold": 5500, "avg_buy_time_s": 820.0, "avg_sell_time_s": 1080.0},
                    ]
                elif url.endswith("/v1/analytics/item-permutation-stats"):
                    # Strong synergy between owned 1008 (Hollow Point) and 1012 (Glass Cannon)
                    resp.json.return_value = [
                        {"item_ids": [1008, 1012], "matches": 6000, "wins": 3700},
                        {"item_ids": [1008, 1002], "matches": 400, "wins": 190},
                    ]
                elif url.endswith("/v1/analytics/item-wpa-stats"):
                    resp.json.return_value = [
                        {"item_id": 1012, "wpa": 2.4, "standard_error": 0.25, "purchases": 12000},
                        {"item_id": 1002, "wpa": 0.4, "standard_error": 0.30, "purchases": 8000},
                    ]
                else:
                    resp.json.return_value = []
                return resp

            session.request.side_effect = _fake_request
            api = DeadlockAPIClient(cache_dir=Path(tmp), session=session)
            try:
                # Before fetch: peek makes 0 HTTP calls
                m0, f0 = api.peek_cached_hero_patch_model_data(77)
                self.assertEqual((m0, f0), ({}, False))
                self.assertEqual(len(calls), 0)

                model = api.get_hero_patch_model_data(77)
                self.assertEqual(model["version"], 1)
                self.assertEqual(model["patch_ts"], 1790713511)
                self.assertIn("1012", model["items"])
                self.assertIn("1008", model["pairs"])
                self.assertIn("1012", model["wpa"])

                # Verify patch min_unix_timestamp was sent and WPA respects <= 62-day cap
                wpa_calls = [p for u, p in calls if u.endswith("/v1/analytics/item-wpa-stats")]
                self.assertEqual(len(wpa_calls), 1)
                self.assertGreaterEqual(int(wpa_calls[0]["min_unix_timestamp"]), int(time.time()) - 61 * 86400)

                # Cached peek uses ZERO network calls
                session.request.side_effect = AssertionError("Cached peek must never call HTTP")
                m1, f1 = api.peek_cached_hero_patch_model_data(77)
                self.assertTrue(f1)
                self.assertEqual(m1["patch_ts"], model["patch_ts"])
            finally:
                api.close()

        # Late-game (26m, owns 1008 Hollow Point, 6,500 bank): synergy + late phase + WPA picks Glass Cannon (1012)!
        state = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=6500,
            match_time_s=26 * 60.0,
            owned_item_ids={1008},
        )
        rec = recommend_items(state, assets, patch_model=model, catalog=catalog)
        self.assertEqual(rec.model_source, "Patch ML")
        self.assertEqual(rec.buy_now.item_id, 1012)
        self.assertIsNotNone(rec.buy_now.patch_win_rate_pct)
        self.assertIsNotNone(rec.buy_now.wpa_delta)
        self.assertEqual(int(round(sum(o.buy_prob_pct for o in rec.options))), 100)

    def test_temporal_match_state_tracker_prevents_fake_clock_reset_and_1s_flip_flop(self) -> None:
        assets = _make_synthetic_assets()
        catalog = build_shop_catalog(assets)
        stats = _make_hero_stats()
        tracker = MatchStateTracker()

        # Scan 1 (t=100s monotonic): clock 24:00, bank 3,400, Gun 61%, owns Tankbuster (1002), enemies Silver+Drifter
        s1 = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=3400,
            match_time_s=24 * 60.0,
            kills=6,
            deaths=3,
            assists=7,
            incoming_weapon_pct=61.0,
            incoming_spirit_pct=39.0,
            owned_item_ids={1002},
            enemy_heroes=[EnemyHeroState(80, "Silver", is_fed=True), EnemyHeroState(64, "Drifter", is_fed=False)],
            clock_parsed=True,
            souls_parsed=True,
            damage_split_confidence=0.9,
            kda_parsed=True,
        )
        st1, reset1 = tracker.apply_scan(s1, catalog, now_monotonic=100.0)
        self.assertFalse(reset1)
        rec1 = recommend_items(st1, assets, hero_item_stats=stats, catalog=catalog)
        tracker.record_recommendation(rec1)
        # Owns Tankbuster (1002) -> neither Tankbuster nor its component Mystic Burst (1001) may appear
        self.assertNotIn(1001, {o.item_id for o in rec1.options})
        self.assertNotIn(1002, {o.item_id for o in rec1.options})

        # Scan 2 (1.5s later!): OCR misses clock (defaults 720s!), misses bank (defaults 1600!),
        # misses KDA, misses enemies, and has 2% damage jitter (59% Gun)
        s2 = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=1600,
            match_time_s=720.0,
            kills=0,
            deaths=0,
            assists=0,
            incoming_weapon_pct=59.0,
            incoming_spirit_pct=41.0,
            owned_item_ids=set(),
            enemy_heroes=[],
            clock_parsed=False,
            souls_parsed=False,
            damage_split_confidence=0.5,
            kda_parsed=False,
        )
        st2, reset2 = tracker.apply_scan(s2, catalog, now_monotonic=101.5)
        # MUST NOT fake-reset match or wipe Tankbuster (1002)!
        self.assertFalse(reset2)
        self.assertIn(1002, st2.owned_item_ids)
        self.assertAlmostEqual(st2.match_time_s, 24 * 60.0 + 1.5, delta=0.1)
        self.assertEqual(st2.unspent_souls, 3400)
        self.assertEqual((st2.kills, st2.deaths, st2.assists), (6, 3, 7))
        self.assertEqual({e.hero_id for e in st2.enemy_heroes}, {80, 64})
        self.assertGreater(st2.incoming_weapon_pct, 60.0)  # EMA smoothed!

        rec2 = recommend_items(
            st2,
            assets,
            hero_item_stats=stats,
            previous_top_ids=tracker.previous_top_ids,
            catalog=catalog,
        )
        # Rock-solid #1 recommendation across 1.5s noisy Tab re-hold!
        self.assertEqual(rec2.buy_now.item_id, rec1.buy_now.item_id)
        self.assertNotIn(1001, {o.item_id for o in rec2.options})

        # Scan 3: GENUINE new match (clock_parsed=True jumping from 24:00 -> 01:30) cleanly resets session!
        s3 = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=500,
            match_time_s=90.0,
            owned_item_ids=set(),
            clock_parsed=True,
            souls_parsed=True,
        )
        st3, reset3 = tracker.apply_scan(s3, catalog, now_monotonic=300.0)
        self.assertTrue(reset3)
        self.assertEqual(st3.owned_item_ids, set())
        self.assertEqual(st3.unspent_souls, 500)
        self.assertEqual(st3.enemy_heroes, [])

    def test_detect_shop_ui_and_locate_washed_shop_items_across_aspect_ratios(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            # 1. Negative test: combat frame with random colors -> shop NOT open
            combat = Image.new("RGB", (1920, 1080), (24, 28, 32))
            ImageDraw.Draw(combat).rectangle((1360, 260, 1740, 290), fill=(229, 139, 58))
            self.assertFalse(detect_shop_ui(combat).is_open)

            # 2. 16:9 (1920x1080) with REAL VPK 6-tab `#ShopNavigation` order:
            #    FavoritesNav (Builds), RecommendedNav (coral), FilteredNav, WeaponNav, TechNav, ArmorNav (EXPANDED 200px)
            #    plus dark center emblems, 0.85x multiply darken, Tier-2 item at real VPK y=55,
            #    and REAL Panorama multiplicative `wash-color: #e70023ba` + `opacity: 0.5`!
            shop_16_9 = Image.new("RGB", (1920, 1080), (16, 20, 22))
            d = ImageDraw.Draw(shop_16_9)
            d.rectangle((635, 20, 1760, 980), fill=(26, 38, 28))
            vpk_tabs = [
                ("favorites", 70, (63, 153, 171), 75),
                ("recommended", 70, (225, 115, 70), 75),
                ("filtered", 70, (170, 176, 124), 75),
                ("weapon", 60, (200, 150, 10), 75),
                ("spirit", 60, (150, 76, 188), 75),
                ("vitality", 60, (165, 206, 60), 200),
            ]
            ty = 20
            for _tn, tw, col, th in vpk_tabs:
                dc = tuple(int(c * 0.85) for c in col)
                d.rectangle((635 - tw, ty, 635, ty + th), fill=dc)
                cx_t, cy_t = 635 - tw // 2, ty + th // 2
                d.ellipse((cx_t - 18, cy_t - 18, cx_t + 18, cy_t + 18), fill=(24, 22, 20))
                ty += th + 8

            # Paste Tier-2 Healbane (1006) at real VPK top-of-grid y=55 (previously cropped out!)
            # and Bullet Resilience (1003) with REAL Panorama multiplicative `#e70023ba` + `opacity: 0.5`!
            with Image.open(assets["item_icon_paths"][1006]) as raw6:
                shop_16_9.paste(raw6.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (1180, 55))
            with Image.open(assets["item_icon_paths"][1003]) as raw3:
                arr3 = np.asarray(raw3.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), dtype=np.float32)
                gain = np.array([0.9314, 0.2706, 0.3707], dtype=np.float32)
                bg_v = np.array([26.0, 38.0, 28.0], dtype=np.float32)
                washed = np.clip(0.5 * (arr3 * gain[None, None, :]) + 0.5 * bg_v[None, None, :], 0, 255).astype(np.uint8)
                shop_16_9.paste(Image.fromarray(washed), (720, 560))

            det = detect_shop_ui(shop_16_9)
            self.assertTrue(det.is_open)
            self.assertEqual(det.active_tab, "vitality")
            self.assertEqual(set(det.tab_boxes.keys()), {"weapon", "vitality", "spirit"})
            self.assertLessEqual(det.grid_box[1], 24)  # Anchored to `#MainPanel` top (never crops Tier 2!)

            located = matcher.locate_shop_items(
                shop_16_9, [1003, 1006, 1012], det.grid_box, h_scale=det.h_scale
            )
            self.assertIn(1003, located)
            self.assertIn(1006, located)
            self.assertNotIn(1012, located)  # Not on screen -> zero false highlight
            cx3 = 0.5 * (located[1003][0] + located[1003][2])
            self.assertAlmostEqual(cx3, 720 + 35, delta=10.0)
            cx6 = 0.5 * (located[1006][0] + located[1006][2])
            self.assertAlmostEqual(cx6, 1180 + 35, delta=10.0)

            # 3. Warm-tinted ACTIVE `#RecommendedNav` (coral 200px) must NEVER masquerade as `#WeaponNav`!
            shop_rec = Image.new("RGB", (1920, 1080), (16, 20, 22))
            dr = ImageDraw.Draw(shop_rec)
            ry = 20
            for _tn, tw, col, th in [
                ("favorites", 70, (63, 153, 171), 75),
                ("recommended", 70, (225, 115, 70), 200),
                ("filtered", 70, (170, 176, 124), 75),
                ("weapon", 60, (200, 150, 10), 75),
                ("spirit", 60, (150, 76, 188), 75),
                ("vitality", 60, (138, 176, 38), 75),
            ]:
                dr.rectangle((635 - tw, ry, 635, ry + th), fill=col)
                ry += th + 8
            det_rec = detect_shop_ui(shop_rec)
            self.assertTrue(det_rec.is_open)
            self.assertEqual(det_rec.active_tab, "other")
            self.assertGreaterEqual(det_rec.tab_boxes["weapon"][1], 380)  # True WeaponNav, NOT RecommendedNav!

            # 4. 21:9 ultrawide (2560x1080) with all 3 color tabs collapsed (`active_tab == "other"`, e.g. Builds)
            shop_21_9 = Image.new("RGB", (2560, 1080), (16, 20, 22))
            d2 = ImageDraw.Draw(shop_21_9)
            d2.rectangle((930, 394, 990, 469), fill=(228, 178, 12))
            d2.rectangle((930, 477, 990, 552), fill=(184, 102, 222))
            d2.rectangle((930, 560, 990, 635), fill=(165, 206, 60))
            det_uw = detect_shop_ui(shop_21_9)
            self.assertTrue(det_uw.is_open)
            self.assertEqual(det_uw.active_tab, "other")

    def test_shop_guide_plan_and_render_optical_centering_all_three_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            catalog = build_shop_catalog(assets)
            stats = _make_hero_stats()
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            state = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1600,
                match_time_s=18 * 60.0,
                incoming_weapon_pct=68.0,
                incoming_spirit_pct=32.0,
                enemy_heroes=[EnemyHeroState(80, "Silver", is_fed=True)],
            )
            rec = recommend_items(state, assets, hero_item_stats=stats, catalog=catalog)
            custom_meta = {"weapon": ("ORANGE", "F1"), "vitality": ("GREEN", "6"), "spirit": ("PURPLE", "")}

            # Build base shop frame (Builds tab active -> all 3 tabs collapsed)
            base_shop = Image.new("RGB", (1920, 1080), (16, 20, 22))
            db = ImageDraw.Draw(base_shop)
            db.rectangle((560, 140, 625, 215), fill=(228, 178, 12))
            db.rectangle((560, 223, 625, 298), fill=(165, 206, 60))
            db.rectangle((560, 306, 625, 381), fill=(184, 102, 222))
            det_other = detect_shop_ui(base_shop)

            # Mode 1: Tab Callout ("CLICK GREEN [6]")
            plan_tab = plan_shop_guide(det_other, rec, matcher, base_shop, shop_tab_meta=custom_meta)
            self.assertEqual(plan_tab.mode, "tab")

            # Mode 2: Tier Quadrant Hint (Vitality expanded, but item icon occluded/absent)
            vit_empty = Image.new("RGB", (1920, 1080), (16, 20, 22))
            dv = ImageDraw.Draw(vit_empty)
            dv.rectangle((560, 140, 625, 215), fill=(228, 178, 12))
            dv.rectangle((560, 223, 625, 423), fill=(165, 206, 60))
            dv.rectangle((560, 431, 625, 506), fill=(184, 102, 222))
            det_vit = detect_shop_ui(vit_empty)
            plan_tier = plan_shop_guide(det_vit, rec, matcher, vit_empty, shop_tab_meta=custom_meta)
            self.assertEqual(plan_tier.mode, "tier_hint")

            # Mode 3: Exact Item Card Reticle(s) (primary + secondary both visible on Vitality tab)
            vit_items = vit_empty.copy()
            p_item = rec.options[0]
            s_item = rec.spend_now or rec.options[1]
            with Image.open(assets["item_icon_paths"][p_item.item_id]) as im1:
                vit_items.paste(im1.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (720, 560))
            with Image.open(assets["item_icon_paths"][s_item.item_id]) as im2:
                vit_items.paste(im2.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (1160, 160))
            plan_items = plan_shop_guide(det_vit, rec, matcher, vit_items, shop_tab_meta=custom_meta)
            self.assertEqual(plan_items.mode, "items")
            self.assertIn(p_item.item_id, plan_items.item_boxes)

            # Verify <= 2.0 px glyph AND rendered-pixel ink-centroid centering on EVERY pill in ALL 3 modes!
            for plan in (plan_tab, plan_tier, plan_items):
                layout: dict = {}
                rendered = render_shop_guide_overlay(plan, monitor_rect=(0, 0, 1920, 1080), out_layout=layout)
                self.assertIsNotNone(rendered)
                assert rendered is not None
                ov_img, ox, oy = rendered
                self.assertGreaterEqual(ox, 0)
                self.assertGreaterEqual(oy, 0)
                self.assertGreaterEqual(len(layout["pills"]), 1)
                for pill in layout["pills"]:
                    x0, y0, x1, y1 = pill["box"]
                    ix0, iy0, ix1, iy1 = pill["ink_box"]
                    box_cx, box_cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                    self.assertLessEqual(abs((ix0 + ix1) / 2.0 - box_cx), 2.0, f"{plan.mode}:{pill['id']} glyph dx")
                    self.assertLessEqual(abs((iy0 + iy1) / 2.0 - box_cy), 2.0, f"{plan.mode}:{pill['id']} glyph dy")

                    crop = np.asarray(
                        ov_img.crop((int(x0) + 2, int(y0) + 2, int(x1) - 2, int(y1) - 2)),
                        dtype=np.float32,
                    )
                    bg = crop[0, 0, :3]
                    ys, xs = np.where(np.abs(crop[:, :, :3] - bg).sum(axis=2) > 45.0)
                    self.assertGreater(len(xs), 10, f"{plan.mode}:{pill['id']} blank pixels")
                    px_cx = int(x0) + 2 + (float(xs.min()) + float(xs.max())) / 2.0
                    px_cy = int(y0) + 2 + (float(ys.min()) + float(ys.max())) / 2.0
                    self.assertLessEqual(abs(px_cx - box_cx), 2.0, f"{plan.mode}:{pill['id']} pixel dx")
                    self.assertLessEqual(abs(px_cy - box_cy), 2.0, f"{plan.mode}:{pill['id']} pixel dy")

    def test_live_hud_instant_tab_popup_f5_shop_guide_and_combat_silence(self) -> None:
        from deadlock import live_overlay

        # Verify CLI defaults: fast instant 40ms Tab hold and Shop Guide enabled by default
        parsed_def = cli.build_parser().parse_args(["live-hud"])
        self.assertEqual(parsed_def.hold_ms, 40)
        self.assertFalse(parsed_def.no_shop_guide)
        parsed_no_sg = cli.build_parser().parse_args(["live-hud", "--no-shop-guide"])
        self.assertTrue(parsed_no_sg.no_shop_guide)

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            real_sleep = time.sleep

            # Shop frame with Builds tab active (all 3 color tabs collapsed -> tab callout triggers!)
            shop_frame = Image.new("RGB", (1920, 1080), (18, 20, 22))
            ds = ImageDraw.Draw(shop_frame)
            ds.rectangle((560, 140, 625, 215), fill=(228, 178, 12))
            ds.rectangle((560, 223, 625, 298), fill=(165, 206, 60))
            ds.rectangle((560, 306, 625, 381), fill=(184, 102, 222))

            class _FastApi:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _FakeOcr:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [
                        OcrResult("18:00 110.0k 108.0k", ["18:00 110.0k 108.0k"], []),
                        OcrResult("1,600", ["1,600"], []),
                        OcrResult("Apollo 5/3/6", ["Apollo 5/3/6"], []),
                        OcrResult("Weapon 68% Spirit 32%", ["Weapon 68% Spirit 32%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _TrackCardOverlay:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False
                    self.show_events: list[tuple[tuple[int, int], bool]] = []
                    self.updates = 0

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, img: Image.Image, *, animate: bool = True, **_kw) -> None:
                    self.visible = True
                    self.show_events.append((img.size, animate))

                def update_content(self, _img: Image.Image) -> None:
                    self.updates += 1

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _TrackShopOverlay:
                def __init__(self) -> None:
                    self.visible = False
                    self.show_calls: list[tuple[int, int, tuple | None]] = []
                    self.hide_count = 0
                    self.closed = False

                def show_at(self, _img: Image.Image, x: int, y: int, *, signature=None) -> None:
                    self.visible = True
                    self.show_calls.append((x, y, signature))

                def hide(self) -> None:
                    if self.visible:
                        self.hide_count += 1
                    self.visible = False

                def close(self) -> None:
                    self.closed = True

            second_scan_gate = threading.Event()
            grab_calls = {"n": 0}

            class _GatedGrab:
                def grab(self, **_kw):
                    grab_calls["n"] += 1
                    if grab_calls["n"] == 2:
                        second_scan_gate.wait(timeout=0.4)
                    return shop_frame

                def close(self) -> None:
                    pass

            card_ov = _TrackCardOverlay()
            shop_ov = _TrackShopOverlay()
            sim = {
                "phase": "tab1",
                "tab": True,
                "f5": False,
                "cursor": False,
                "ticks": 0,
                "instant_shown_before_scan2": False,
            }

            def _key_fn(vk: int) -> bool:
                if vk == 0x09:
                    return sim["tab"]
                if vk == 0x74:  # F5
                    return sim["f5"]
                return False

            def _sleep_fn(_s: float) -> None:
                sim["ticks"] += 1
                if sim["phase"] == "tab1" and len(card_ov.show_events) >= 1:
                    # Release TAB -> enters combat (cursor=False) -> shop guide must stay SILENT
                    sim["tab"] = False
                    sim["cursor"] = False
                    sim["phase"] = "combat"
                elif sim["phase"] == "combat" and not card_ov.visible:
                    # Second TAB press -> MUST pop up cached card immediately (animate=False) BEFORE scan 2 finishes!
                    sim["tab"] = True
                    sim["phase"] = "tab2"
                elif sim["phase"] == "tab2" and len(card_ov.show_events) >= 2:
                    if not second_scan_gate.is_set():
                        sim["instant_shown_before_scan2"] = True
                    second_scan_gate.set()
                    sim["tab"] = False
                    sim["cursor"] = True  # Player opens Deadlock Shop!
                    sim["phase"] = "shop_open"
                elif sim["phase"] == "shop_open" and len(shop_ov.show_calls) >= 1:
                    # Press F5 to cycle shop target (#1 -> #2)
                    sim["f5"] = True
                    sim["phase"] = "f5_sent"
                elif sim["phase"] == "f5_sent":
                    sim["f5"] = False
                    sim["phase"] = "shop_f5_wait"
                elif sim["phase"] == "shop_f5_wait" and len(shop_ov.show_calls) >= 2:
                    # Close shop (cursor disappears) -> shop overlay must hide immediately!
                    sim["cursor"] = False
                    sim["phase"] = "shop_closed"
                elif sim["phase"] == "shop_closed" and not shop_ov.visible:
                    raise KeyboardInterrupt()
                if sim["ticks"] >= 120:
                    second_scan_gate.set()
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            buf = io.StringIO()
            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=card_ov),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=shop_ov),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_GatedGrab()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_FakeOcr()),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=_key_fn),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim["cursor"], 500, 500)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_fn),
                patch("sys.stdout", buf),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo",
                    hold_ms=0,
                    cooldown_s=0.0,
                    shop_guide=True,
                    api_client=_FastApi(),
                )

            # 1. Second TAB hold showed cached card IMMEDIATELY (0ms, animate=False) before slow scan #2 finished!
            self.assertTrue(sim["instant_shown_before_scan2"])
            self.assertEqual(card_ov.show_events[1], (CARD_SIZE, False))
            # 2. Shop Guide activated when cursor showed over Shop, reacted to F5, and hid when cursor vanished!
            self.assertGreaterEqual(len(shop_ov.show_calls), 2)
            self.assertIn("Shop guide pinned to #2:", buf.getvalue())
            self.assertGreaterEqual(shop_ov.hide_count, 1)
            self.assertTrue(shop_ov.closed)

    def test_review_regressions_recommender_tracker_parsers_and_inshop_lifecycle(self) -> None:
        from deadlock import live_overlay

        assets = _make_synthetic_assets()
        # Add a multi-component Tier-4 item (Leech-like) to verify full multi-component discount
        assets["items_by_id"][1020] = {
            "id": 1020,
            "class_name": "upgrade_dual_leech",
            "name": "Dual Leech",
            "type": "upgrade",
            "item_slot_type": "vitality",
            "item_tier": 4,
            "cost": 6400,
            "is_active_item": False,
            "component_items": ["upgrade_healbane", "upgrade_spirit_lifesteal"],
            "description": {"desc": "Massive weapon and spirit lifesteal."},
            "properties": {},
        }
        assets["items_by_class"]["upgrade_dual_leech"] = assets["items_by_id"][1020]
        catalog = build_shop_catalog(assets)
        stats = _make_hero_stats()

        # 1. Multi-component discount sums ALL owned direct components (6400 - 1600 - 1600 = 3200)
        eff_c, comp_lbl = effective_purchase_cost(catalog[1020], {1006, 1011}, catalog)
        self.assertEqual(eff_c, 3200)
        self.assertIsNotNone(comp_lbl)

        # 2. Identical consecutive frames with previous_top_ids produce ZERO hysteresis probability inflation
        st_same = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=1600,
            match_time_s=18 * 60.0,
            incoming_weapon_pct=50.0,
            incoming_spirit_pct=50.0,
            owned_item_ids={1001},
        )
        r1 = recommend_items(st_same, assets, hero_item_stats=stats, catalog=catalog)
        r2 = recommend_items(
            st_same,
            assets,
            hero_item_stats=stats,
            previous_top_ids=[o.item_id for o in r1.options],
            catalog=catalog,
        )
        self.assertEqual(
            [(o.item_id, o.buy_prob_pct) for o in r1.options],
            [(o.item_id, o.buy_prob_pct) for o in r2.options],
        )

        # 3. Smooth bank readiness across 1599 -> 1600 (zero 6..8pt binary cliff) + zero standalone Tier-1 filler at 12.0m
        st_1599 = LiveHudState(hero_id=77, hero_name="Apollo", unspent_souls=1599, match_time_s=12 * 60.0)
        st_1600 = LiveHudState(hero_id=77, hero_name="Apollo", unspent_souls=1600, match_time_s=12 * 60.0)
        rec_1599 = recommend_items(st_1599, assets, hero_item_stats=stats, catalog=catalog)
        rec_1600 = recommend_items(st_1600, assets, hero_item_stats=stats, catalog=catalog)
        self.assertTrue(all(o.tier >= 2 or o.builds_into_name is not None for o in rec_1599.options))
        s_map_99 = {o.item_id: o.score for o in rec_1599.options}
        s_map_00 = {o.item_id: o.score for o in rec_1600.options}
        for common_id in set(s_map_99) & set(s_map_00):
            self.assertLess(abs(s_map_00[common_id] - s_map_99[common_id]), 0.5)

        # 4. parse_unspent_souls strips HP bars & Lv labels and parses 0..99 post-purchase balances
        self.assertEqual(parse_unspent_souls("1850 / 2400\n450"), 450)
        self.assertEqual(parse_unspent_souls("1,850/2,400\nLv 14\n80"), 80)
        self.assertEqual(parse_unspent_souls("0"), 0)
        self.assertIsNone(parse_unspent_souls("1850 / 2400\nLv 14"))

        # 5. MatchStateTracker rejects single-frame OCR clock digit-drop (`24:15 -> 4:15`) mid-match
        tracker = MatchStateTracker()
        ok_s = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=2400,
            match_time_s=24 * 60.0 + 15.0,
            owned_item_ids={1002, 1003},
            lobby_median_souls=26000,
            clock_parsed=True,
            souls_parsed=True,
        )
        _, rst_ok = tracker.apply_scan(ok_s, catalog, now_monotonic=100.0)
        self.assertFalse(rst_ok)
        glitch_s = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=2450,
            match_time_s=4 * 60.0 + 15.0,
            owned_item_ids={1002, 1003},
            lobby_median_souls=26000,
            clock_parsed=True,
            souls_parsed=True,
        )
        st_after, rst_glitch = tracker.apply_scan(glitch_s, catalog, now_monotonic=103.0)
        self.assertFalse(rst_glitch)
        self.assertEqual(st_after.owned_item_ids, {1002, 1003})
        self.assertGreater(st_after.match_time_s, 24 * 60.0)

        # 6. plan_shop_guide skips locate_shop_items completely (0 calls!) when on a different color tab
        shop_det_weapon = live_overlay.ShopUiDetection(
            is_open=True,
            tab_boxes={
                "weapon": (575, 394, 635, 594),
                "spirit": (575, 602, 635, 677),
                "vitality": (575, 685, 635, 760),
            },
            active_tab="weapon",
            grid_box=(637, 18, 1772, 1010),
            h_scale=1.0,
        )
        vit_rec = recommend_items(
            LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=3200,
                match_time_s=20 * 60.0,
                incoming_weapon_pct=70.0,
                incoming_spirit_pct=30.0,
                enemy_heroes=[EnemyHeroState(80, "Silver", is_fed=True)],
            ),
            assets,
            hero_item_stats=stats,
            catalog=catalog,
        )
        self.assertEqual(vit_rec.buy_now.slot_type, "vitality")
        spy_matcher = MagicMock()
        blank = Image.new("RGB", (1920, 1080), (16, 20, 22))
        plan_wrong_tab = plan_shop_guide(shop_det_weapon, vit_rec, spy_matcher, blank)
        self.assertEqual(plan_wrong_tab.mode, "tab")
        spy_matcher.locate_shop_items.assert_not_called()

        # 7. Mode C `tier_hint` truncates long names cleanly inside narrow 720p quadrants with <= 2px centering
        narrow_plan = ShopGuidePlan(
            mode="tier_hint",
            primary_item=RecommendedItem(
                item_id=1020,
                name="Transcendent Super-Long-Name Cooldown",
                slot_type="weapon",
                tier=4,
                base_cost=6400,
                effective_cost=6400,
                is_active=False,
                upgrades_from_name=None,
                why="Core.",
                score=50.0,
                affordable_now=False,
                buy_prob_pct=45.0,
            ),
            tier_box=(900, 340, 1166, 630),
        )
        n_layout: dict = {}
        n_rend = render_shop_guide_overlay(narrow_plan, monitor_rect=(0, 0, 1280, 720), out_layout=n_layout)
        self.assertIsNotNone(n_rend)
        assert n_rend is not None
        n_img, _nx, _ny = n_rend
        pill = n_layout["pills"][0]
        self.assertLessEqual(pill["box"][2], n_img.width)
        box_cx = 0.5 * (pill["box"][0] + pill["box"][2])
        ink_cx = 0.5 * (pill["ink_box"][0] + pill["ink_box"][2])
        self.assertLessEqual(abs(ink_cx - box_cx), 2.0)

        # 8. api_client patch-day guard: picks max date regardless of sort order & widens sparse <5000 patch
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            now_s = int(time.time())
            recent_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s - 1800))
            old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s - 40 * 86400))
            seen_min_ts: list[int] = []

            def _patch_day_req(method: str, url: str, *, params=None, **_kw):
                resp = MagicMock()
                resp.status_code = 200
                if url.endswith("/v1/patches/big-days"):
                    # Deliberately unsorted (oldest first!) to verify max() selection
                    resp.json.return_value = [old_iso, recent_iso]
                elif url.endswith("/v1/analytics/item-stats"):
                    mts = int((params or {}).get("min_unix_timestamp") or 0)
                    seen_min_ts.append(mts)
                    if mts > now_s - 7 * 86400:
                        # Brand-new patch day: only 20 matches recorded so far!
                        resp.json.return_value = [{"item_id": 1002, "matches": 20, "wins": 10}]
                    else:
                        # 14-day fallback has rich data
                        resp.json.return_value = [{"item_id": 1002, "matches": 25000, "wins": 13000}]
                else:
                    resp.json.return_value = []
                return resp

            session.request.side_effect = _patch_day_req
            api = DeadlockAPIClient(cache_dir=Path(tmp), session=session)
            try:
                latest_ts = api.get_latest_patch_timestamp()
                self.assertGreaterEqual(int(latest_ts or 0), now_s - 3600)
                model = api.get_hero_patch_model_data(77)
                self.assertEqual(model["items"]["1002"]["matches"], 25000)
                self.assertTrue(any(ts <= now_s - 13 * 86400 for ts in seen_min_ts))
            finally:
                api.close()

        # 9. run_live_hud: true 0ms cached-card pop-up even when `hold_ms=120` (shows BEFORE hold_ms elapses!)
        real_sleep = time.sleep
        blank_frame = Image.new("RGB", (320, 180), (20, 20, 22))

        class _FastApi2:
            def get_assets(self):
                return assets

            def peek_cached_match_history(self, _aid, **_kw):
                return ([], True)

            def peek_cached_steam_profiles(self, _aids, **_kw):
                return ({}, True)

            def peek_cached_hero_analytics(self, _hid, **_kw):
                return (stats, {}, True)

            def get_item_icon_path(self, _iid, **_kw):
                return None

            def get_hero_icon_path(self, _hid, **_kw):
                return None

        class _MockOcr2:
            available = True

            def warmup(self, _n: int = 5) -> None:
                pass

            def read_images(self, imgs, *, on_pending=None):
                if on_pending is not None:
                    on_pending()
                return [
                    OcrResult("18:00", ["18:00"], []),
                    OcrResult("1,600", ["1,600"], []),
                    OcrResult("Apollo 4/2/5", ["Apollo 4/2/5"], []),
                    OcrResult("Weapon 55% Spirit 45%", ["Weapon 55% Spirit 45%"], []),
                ]

            def close(self) -> None:
                pass

        class _RecCardOverlay:
            def __init__(self) -> None:
                self.visible = False
                self.is_animating = False
                self.is_fading_out = False
                self.shows: list[tuple[float, bool]] = []

            def pump_messages(self) -> None:
                pass

            def set_interactive(self, _i: bool) -> None:
                pass

            def set_monitor_rect(self, *_a) -> None:
                pass

            def pop_clicks(self):
                return []

            def get_hovered_local_pos(self):
                return None

            def show_card(self, _img: Image.Image, *, animate: bool = True, **_kw) -> None:
                self.visible = True
                self.shows.append((time.monotonic(), animate))

            def update_content(self, _img: Image.Image) -> None:
                pass

            def hide_card(self, **_kw) -> None:
                self.visible = False

            def tick_animation(self, _now=None) -> bool:
                return False

            def close(self) -> None:
                pass

        class _Grab2:
            def grab(self, **_kw):
                return blank_frame

            def close(self) -> None:
                pass

        ov_i = _RecCardOverlay()
        st_i = {"phase": "tab1", "tab": True, "tab2_start": 0.0, "ticks": 0}

        def _sleep_i(_s: float) -> None:
            st_i["ticks"] += 1
            if st_i["phase"] == "tab1" and len(ov_i.shows) >= 1:
                st_i["tab"] = False
                st_i["phase"] = "released"
            elif st_i["phase"] == "released" and not ov_i.visible:
                st_i["tab2_start"] = time.monotonic()
                st_i["tab"] = True
                st_i["phase"] = "tab2"
            elif st_i["phase"] == "tab2" and len(ov_i.shows) >= 2:
                raise KeyboardInterrupt()
            if st_i["ticks"] >= 80:
                raise KeyboardInterrupt()
            real_sleep(0.010)

        with (
            patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
            patch.object(live_overlay, "_set_below_normal_priority"),
            patch.object(live_overlay, "LayeredCardOverlay", return_value=ov_i),
            patch.object(live_overlay, "FastScreenGrabber", return_value=_Grab2()),
            patch.object(live_overlay, "LocalOcrReader", return_value=_MockOcr2()),
            patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
            patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and st_i["tab"]),
            patch.object(live_overlay, "_is_os_cursor_visible", return_value=(False, 0, 0)),
            patch.object(live_overlay.time, "sleep", side_effect=_sleep_i),
            patch("sys.stdout", io.StringIO()),
        ):
            live_overlay.run_live_hud(hero_arg="Apollo", hold_ms=120, shop_guide=False, api_client=_FastApi2())

        self.assertGreaterEqual(len(ov_i.shows), 2)
        second_pop_ms = (ov_i.shows[1][0] - st_i["tab2_start"]) * 1000.0
        # Must pop up IMMEDIATELY (~0-30ms) well BEFORE the 120ms hold_ms scan threshold!
        self.assertLess(second_pop_ms, 80.0)
        self.assertFalse(ov_i.shows[1][1])  # animate=False instant snap!

        # 10. In-shop component upgrade purchase (len(merged) == prev_cnt) deducts exact net cost & hides stale reticle!
        with tempfile.TemporaryDirectory() as tmp_inshop:
            sh_assets = _make_synthetic_assets(Path(tmp_inshop) / "icons")
            # Frame 1 (Tab): owns Mystic Burst (1001) at 54px in LowerLeft, bank 3,200 -> recommends Tankbuster (1002, 2400 net)
            tab_f = Image.new("RGB", (1920, 1080), (20, 22, 24))
            with Image.open(sh_assets["item_icon_paths"][1001]) as ic1:
                tab_f.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))

            # Frame 2 (Shop opens, baseline before buy): still owns Mystic Burst (1001); Tankbuster (1002) in Spirit grid
            shop_before_f = Image.new("RGB", (1920, 1080), (16, 20, 22))
            ds0 = ImageDraw.Draw(shop_before_f)
            ds0.rectangle((575, 394, 635, 469), fill=(200, 150, 10))
            ds0.rectangle((575, 477, 635, 677), fill=(184, 102, 222))  # Spirit active
            ds0.rectangle((575, 685, 635, 760), fill=(138, 176, 38))
            with Image.open(sh_assets["item_icon_paths"][1001]) as ic1:
                shop_before_f.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))
            with Image.open(sh_assets["item_icon_paths"][1002]) as ic2:
                shop_before_f.paste(ic2.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (720, 560))

            # Frame 3+ (Shop already open): player JUST upgraded Mystic Burst -> Tankbuster (1002) in LowerLeft (`len == 1` unchanged!)
            shop_after_f = Image.new("RGB", (1920, 1080), (16, 20, 22))
            ds = ImageDraw.Draw(shop_after_f)
            ds.rectangle((575, 394, 635, 469), fill=(200, 150, 10))
            ds.rectangle((575, 477, 635, 677), fill=(184, 102, 222))  # Spirit active
            ds.rectangle((575, 685, 635, 760), fill=(138, 176, 38))
            with Image.open(sh_assets["item_icon_paths"][1002]) as ic2:
                # Newly bought Tankbuster visible in LowerLeft AND still drawn in Spirit shop grid
                shop_after_f.paste(ic2.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))
                shop_after_f.paste(ic2.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (720, 560))

            class _InShopApi:
                def get_assets(self):
                    return sh_assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _InShopOcr:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [
                        OcrResult("18:00", ["18:00"], []),
                        OcrResult("3,200", ["3,200"], []),
                        OcrResult("Apollo 5/1/4", ["Apollo 5/1/4"], []),
                        OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _InShopOverlay:
                def __init__(self) -> None:
                    self.visible = False
                    self.shown_primary_ids: list[int | None] = []
                    self.post_purchase_primary_ids: list[int | None] = []
                    self.hide_count = 0

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True
                    pid = signature[1] if signature else None
                    self.shown_primary_ids.append(pid)
                    if len(seen_souls) >= 2:
                        self.post_purchase_primary_ids.append(pid)

                def hide(self) -> None:
                    if self.visible:
                        self.hide_count += 1
                    self.visible = False

                def close(self) -> None:
                    pass

            seen_souls: list[int] = []
            real_rec_fn = live_overlay.recommend_items

            def _spy_rec(st: LiveHudState, *a, **kw):
                seen_souls.append(int(st.unspent_souls))
                return real_rec_fn(st, *a, **kw)

            grab_step = {"n": 0}

            class _InShopGrab:
                def grab(self, **_kw):
                    grab_step["n"] += 1
                    if grab_step["n"] == 1:
                        return tab_f
                    if grab_step["n"] == 2:
                        return shop_before_f
                    return shop_after_f

                def close(self) -> None:
                    pass

            c_ov = _RecCardOverlay()
            s_ov = _InShopOverlay()
            sh_sim = {"tab": True, "cursor": False, "ticks": 0}

            def _sleep_sh(_s: float) -> None:
                sh_sim["ticks"] += 1
                if len(c_ov.shows) >= 1 and sh_sim["tab"]:
                    sh_sim["tab"] = False
                    sh_sim["cursor"] = True
                if len(seen_souls) >= 2 and len(s_ov.post_purchase_primary_ids) >= 1:
                    raise KeyboardInterrupt()
                if sh_sim["ticks"] >= 140:
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=c_ov),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=s_ov),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_InShopGrab()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_InShopOcr()),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_rec),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and sh_sim["tab"]),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sh_sim["cursor"], 500, 500)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_sh),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo", hold_ms=0, cooldown_s=0.0, shop_guide=True, api_client=_InShopApi()
                )

            # First rec saw 3,200 bank (Tankbuster 2,400 net); after upgrading in open shop, net cost 2,400 deducted -> 800 bank!
            self.assertGreaterEqual(len(seen_souls), 2)
            self.assertEqual(seen_souls[0], 3200)
            self.assertEqual(seen_souls[1], 800)
            # Pre-purchase shop poll highlighted Tankbuster (1002); post-purchase hid it and NEVER painted 1002 again!
            self.assertIn(1002, s_ov.shown_primary_ids)
            self.assertGreaterEqual(s_ov.hide_count, 1)
            self.assertTrue(len(s_ov.post_purchase_primary_ids) >= 1)
            self.assertNotIn(1002, s_ov.post_purchase_primary_ids)

    def test_shop_guide_direct_click_onto_alt_tab_and_visual_consistency(self) -> None:
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            # Scenario: #1 is unaffordable Purple (Tankbuster SAVE +800), #2 is Green SPEND NOW (Healbane 1,600),
            # #3 is affordable Purple (Mystic Vulnerability 1,600).
            opt1 = RecommendedItem(
                item_id=1002,
                name="Tankbuster",
                slot_type="spirit",
                tier=3,
                base_cost=3200,
                effective_cost=2400,
                is_active=False,
                upgrades_from_name="Mystic Burst",
                why="Core spirit burst upgrade.",
                score=92.0,
                affordable_now=False,
                buy_prob_pct=48.0,
                patch_win_rate_pct=52.0,
                option_tag="SAVE +800",
            )
            opt2 = RecommendedItem(
                item_id=1006,
                name="Healbane",
                slot_type="vitality",
                tier=2,
                base_cost=1600,
                effective_cost=1600,
                is_active=False,
                upgrades_from_name=None,
                why="Cuts enemy healing now.",
                score=85.0,
                affordable_now=True,
                buy_prob_pct=29.0,
                patch_win_rate_pct=50.5,
                option_tag="SPEND NOW",
            )
            opt3_buy = RecommendedItem(
                item_id=1009,
                name="Mystic Vulnerability",
                slot_type="spirit",
                tier=2,
                base_cost=1600,
                effective_cost=1600,
                is_active=False,
                upgrades_from_name=None,
                why="Shreds spirit resist.",
                score=81.0,
                affordable_now=True,
                buy_prob_pct=23.0,
                patch_win_rate_pct=51.0,
                option_tag="SPEND NOW",
            )
            opt3_save = RecommendedItem(
                item_id=1009,
                name="Mystic Vulnerability",
                slot_type="spirit",
                tier=2,
                base_cost=1600,
                effective_cost=2400,
                is_active=False,
                upgrades_from_name=None,
                why="Shreds spirit resist.",
                score=81.0,
                affordable_now=False,
                buy_prob_pct=23.0,
                patch_win_rate_pct=51.0,
                option_tag="SAVE +800",
            )
            state = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1600,
                match_time_s=18 * 60.0,
                incoming_weapon_pct=52.0,
                incoming_spirit_pct=48.0,
                owned_item_ids={1001},
            )
            rec = LiveRecommendation(
                state=state,
                buy_now=opt1,
                next_up=opt2,
                pulse="Ahead +2.8k — press tempo with Tankbuster.",
                options=[opt1, opt2, opt3_buy],
                spend_now=opt2,
                model_source="Patch ML",
            )

            tab_boxes = {
                "weapon": (575, 394, 635, 469),
                "spirit": (575, 477, 635, 552),
                "vitality": (575, 560, 635, 760),
            }
            det_vit = live_overlay.ShopUiDetection(
                is_open=True,
                tab_boxes=tab_boxes,
                active_tab="vitality",
                grid_box=(637, 18, 1772, 1010),
                h_scale=1.0,
            )
            det_weap = live_overlay.ShopUiDetection(
                is_open=True,
                tab_boxes=tab_boxes,
                active_tab="weapon",
                grid_box=(637, 18, 1772, 1010),
                h_scale=1.0,
            )
            det_spirit = live_overlay.ShopUiDetection(
                is_open=True,
                tab_boxes=tab_boxes,
                active_tab="spirit",
                grid_box=(637, 18, 1772, 1010),
                h_scale=1.0,
            )

            # 1. Clicking directly onto GREEN (vitality) WITHOUT pressing F5 highlights #2 Healbane right on Green!
            vit_frame = Image.new("RGB", (1920, 1080), (16, 20, 22))
            with Image.open(assets["item_icon_paths"][1006]) as ic_hb:
                vit_frame.paste(ic_hb.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (1160, 160))
            plan_vit = plan_shop_guide(det_vit, rec, matcher, vit_frame, pinned_option_index=0)
            self.assertEqual(plan_vit.mode, "items")
            self.assertIsNotNone(plan_vit.primary_item)
            assert plan_vit.primary_item is not None
            self.assertEqual(plan_vit.primary_item.item_id, 1006)
            self.assertEqual(plan_vit.primary_rank, 2)
            self.assertIn(1006, plan_vit.item_boxes)
            vit_layout: dict = {}
            vit_rend = render_shop_guide_overlay(plan_vit, monitor_rect=(0, 0, 1920, 1080), out_layout=vit_layout)
            self.assertIsNotNone(vit_rend)
            self.assertEqual(vit_layout["pills"][0]["text"], "BUY #2")

            # 1b. Clicking GREEN when TWO Top-3 options belong to GREEN (#2 SAVE + #3 SPEND NOW) highlights BOTH
            # with their true #3/#2 ranks and prioritizes affordable SPEND NOW!
            opt2_vit_save = RecommendedItem(
                item_id=1003,
                name="Bullet Resilience",
                slot_type="vitality",
                tier=3,
                base_cost=3200,
                effective_cost=3200,
                is_active=False,
                upgrades_from_name=None,
                why="High bullet resist.",
                score=86.0,
                affordable_now=False,
                buy_prob_pct=29.0,
                patch_win_rate_pct=51.0,
                option_tag="SAVE +1,600",
            )
            opt3_vit_buy = RecommendedItem(
                item_id=1006,
                name="Healbane",
                slot_type="vitality",
                tier=2,
                base_cost=1600,
                effective_cost=1600,
                is_active=False,
                upgrades_from_name=None,
                why="Cuts enemy healing now.",
                score=82.0,
                affordable_now=True,
                buy_prob_pct=23.0,
                patch_win_rate_pct=50.5,
                option_tag="SPEND NOW",
            )
            rec_two_vit = LiveRecommendation(
                state=state,
                buy_now=opt1,
                next_up=opt2_vit_save,
                pulse=rec.pulse,
                options=[opt1, opt2_vit_save, opt3_vit_buy],
                spend_now=opt3_vit_buy,
                model_source="Patch ML",
            )
            vit_two_frame = Image.new("RGB", (1920, 1080), (16, 20, 22))
            with Image.open(assets["item_icon_paths"][1003]) as ic_br:
                vit_two_frame.paste(ic_br.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (720, 560))
            with Image.open(assets["item_icon_paths"][1006]) as ic_hb:
                vit_two_frame.paste(ic_hb.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (1160, 160))
            plan_two_vit = plan_shop_guide(det_vit, rec_two_vit, matcher, vit_two_frame, pinned_option_index=0)
            self.assertEqual(plan_two_vit.mode, "items")
            self.assertIsNotNone(plan_two_vit.primary_item)
            self.assertIsNotNone(plan_two_vit.secondary_item)
            assert plan_two_vit.primary_item is not None and plan_two_vit.secondary_item is not None
            self.assertEqual((plan_two_vit.primary_item.item_id, plan_two_vit.primary_rank), (1006, 3))
            self.assertEqual((plan_two_vit.secondary_item.item_id, plan_two_vit.secondary_rank), (1003, 2))

            # 2. Clicking GREEN when #2 Healbane is occluded/scrolled falls back to Tier-2 quadrant preserving #2!
            empty_frame = Image.new("RGB", (1920, 1080), (16, 20, 22))
            plan_vit_tier = plan_shop_guide(det_vit, rec, matcher, empty_frame, pinned_option_index=0)
            self.assertEqual(plan_vit_tier.mode, "tier_hint")
            self.assertIsNotNone(plan_vit_tier.primary_item)
            assert plan_vit_tier.primary_item is not None
            self.assertEqual(plan_vit_tier.primary_item.item_id, 1006)
            self.assertEqual(plan_vit_tier.primary_rank, 2)
            tier_layout: dict = {}
            self.assertIsNotNone(
                render_shop_guide_overlay(plan_vit_tier, monitor_rect=(0, 0, 1920, 1080), out_layout=tier_layout)
            )
            self.assertIn("#2 Healbane", tier_layout["pills"][0]["text"])

            # 3. Clicking ORANGE (weapon) which holds NONE of Top-3 keeps the 0ms fast-path pointing at #1 Purple!
            spy_matcher = MagicMock()
            plan_weap = plan_shop_guide(det_weap, rec, spy_matcher, empty_frame, pinned_option_index=0)
            self.assertEqual(plan_weap.mode, "tab")
            self.assertIsNotNone(plan_weap.primary_item)
            assert plan_weap.primary_item is not None
            self.assertEqual(plan_weap.primary_item.item_id, 1002)
            self.assertEqual(plan_weap.tab_box, tab_boxes["spirit"])
            spy_matcher.locate_shop_items.assert_not_called()

            # 4. Explicit F5 pin (`pinned_option_index=1` -> #2 Green) while standing on Purple MUST point at Green!
            plan_f5 = plan_shop_guide(det_spirit, rec, spy_matcher, empty_frame, pinned_option_index=1)
            self.assertEqual(plan_f5.mode, "tab")
            self.assertIsNotNone(plan_f5.primary_item)
            assert plan_f5.primary_item is not None
            self.assertEqual(plan_f5.primary_item.item_id, 1006)
            self.assertEqual(plan_f5.primary_rank, 2)
            self.assertEqual(plan_f5.tab_box, tab_boxes["vitality"])
            spy_matcher.locate_shop_items.assert_not_called()

            # 5. Mode B secondary reticle color language: affordable #3 BUY -> _INK_TEAL; unaffordable #3 SAVE -> amber!
            spirit_frame = Image.new("RGB", (1920, 1080), (16, 20, 22))
            with Image.open(assets["item_icon_paths"][1002]) as ic_tb:
                spirit_frame.paste(ic_tb.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (720, 560))
            with Image.open(assets["item_icon_paths"][1009]) as ic_mv:
                spirit_frame.paste(ic_mv.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (1160, 160))

            plan_sp_buy = plan_shop_guide(det_spirit, rec, matcher, spirit_frame, pinned_option_index=0)
            self.assertEqual(plan_sp_buy.mode, "items")
            self.assertIsNotNone(plan_sp_buy.secondary_item)
            assert plan_sp_buy.secondary_item is not None
            self.assertEqual(plan_sp_buy.secondary_item.item_id, 1009)
            self.assertEqual(plan_sp_buy.secondary_rank, 3)

            buy_layout: dict = {}
            buy_rend = render_shop_guide_overlay(plan_sp_buy, monitor_rect=(0, 0, 1920, 1080), out_layout=buy_layout)
            self.assertIsNotNone(buy_rend)
            assert buy_rend is not None
            buy_img, _, _ = buy_rend
            sec_pill_buy = next(p for p in buy_layout["pills"] if p["id"] == "shop_item_secondary")
            self.assertEqual(sec_pill_buy["text"], "BUY #3")
            bx0, by0, bx1, _by1 = sec_pill_buy["box"]
            # Sample top border midpoint of the secondary pill — must match _INK_TEAL (114, 224, 196)!
            px_teal = buy_img.getpixel((int((bx0 + bx1) / 2), int(by0)))
            self.assertEqual(px_teal[:3], live_overlay._INK_TEAL[:3])

            rec_save_sec = LiveRecommendation(
                state=state,
                buy_now=opt1,
                next_up=opt2,
                pulse=rec.pulse,
                options=[opt1, opt2, opt3_save],
                spend_now=opt2,
                model_source="Patch ML",
            )
            plan_sp_save = plan_shop_guide(det_spirit, rec_save_sec, matcher, spirit_frame, pinned_option_index=0)
            save_layout: dict = {}
            save_rend = render_shop_guide_overlay(plan_sp_save, monitor_rect=(0, 0, 1920, 1080), out_layout=save_layout)
            self.assertIsNotNone(save_rend)
            assert save_rend is not None
            save_img, _, _ = save_rend
            sec_pill_save = next(p for p in save_layout["pills"] if p["id"] == "shop_item_secondary")
            self.assertEqual(sec_pill_save["text"], "SAVE #3")
            sx0, sy0, sx1, _sy1 = sec_pill_save["box"]
            px_amber = save_img.getpixel((int((sx0 + sx1) / 2), int(sy0)))
            self.assertEqual(px_amber[:3], (242, 166, 90))

            # 6. Card OTHER OPTIONS subheader is non-redundant (never repeats "F5 shop target") & tracks pinned #N!
            c_layout_0: dict = {}
            render_live_hud_card(rec, assets, out_layout=c_layout_0, pinned_option_index=0)
            self.assertIn("Buy %", c_layout_0["other_options_header"])
            self.assertNotIn("F5 shop target", c_layout_0["other_options_header"])

            c_layout_1: dict = {}
            render_live_hud_card(rec, assets, out_layout=c_layout_1, pinned_option_index=1)
            self.assertIn("Shop -> #2", c_layout_1["other_options_header"])
            self.assertNotIn("F5 shop target", c_layout_1["other_options_header"])

    def test_shop_open_first_frame_baseline_no_phantom_debit_then_second_frame_purchase_debits(self) -> None:
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            real_sleep = time.sleep

            # Frame 1 (Tab): Bank 3,200; only Mystic Burst (1001) visible in LowerLeft
            # (already-owned Healbane 1006 was obscured by #CooldownMask during Tab!).
            tab_f = Image.new("RGB", (1920, 1080), (20, 22, 24))
            with Image.open(assets["item_icon_paths"][1001]) as ic1:
                tab_f.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))

            def _make_shop_base() -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (16, 20, 22))
                d = ImageDraw.Draw(im)
                d.rectangle((575, 394, 635, 469), fill=(200, 150, 10))
                d.rectangle((575, 477, 635, 677), fill=(184, 102, 222))  # Spirit active
                d.rectangle((575, 685, 635, 760), fill=(138, 176, 38))
                return im

            # Frame 2 (Shop opens — 1st shop poll): scan_shop_owned_items discovers already-owned Healbane (1006)
            # inside `.ModsPurchasedContainer` alongside Mystic Burst (1001) in LowerLeft. MUST NOT debit 1,600!
            shop_open_baseline_f = _make_shop_base()
            with Image.open(assets["item_icon_paths"][1001]) as ic1:
                shop_open_baseline_f.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))
            with Image.open(assets["item_icon_paths"][1006]) as ic_hb:
                shop_open_baseline_f.paste(ic_hb.convert("RGB").resize((45, 45), Image.Resampling.BILINEAR), (420, 770))

            # Frame 3 (2nd shop poll while shop stays open): player buys Tankbuster (1002, 2,400 net upgrading 1001).
            # MUST debit 2,400 -> 800!
            shop_buy_f = _make_shop_base()
            with Image.open(assets["item_icon_paths"][1002]) as ic2:
                shop_buy_f.paste(ic2.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))
            with Image.open(assets["item_icon_paths"][1006]) as ic_hb:
                shop_buy_f.paste(ic_hb.convert("RGB").resize((45, 45), Image.Resampling.BILINEAR), (420, 770))

            # Frame 4 (Re-open shop after cursor hid & reset baseline): discovers Spirit Lifesteal (1011) on first
            # poll of the new shop visit. MUST merge 1011 WITHOUT debiting remaining 800 bank!
            shop_reopen_f = _make_shop_base()
            with Image.open(assets["item_icon_paths"][1002]) as ic2:
                shop_reopen_f.paste(ic2.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))
            with Image.open(assets["item_icon_paths"][1006]) as ic_hb:
                shop_reopen_f.paste(ic_hb.convert("RGB").resize((45, 45), Image.Resampling.BILINEAR), (420, 770))
            with Image.open(assets["item_icon_paths"][1011]) as ic_sl:
                shop_reopen_f.paste(ic_sl.convert("RGB").resize((45, 45), Image.Resampling.BILINEAR), (475, 770))

            class _Api:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _Ocr:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [
                        OcrResult("18:00", ["18:00"], []),
                        OcrResult("3,200", ["3,200"], []),
                        OcrResult("Apollo 5/1/4", ["Apollo 5/1/4"], []),
                        OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _CardOv:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False
                    self.shows = 0

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True
                    self.shows += 1

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _ShopOv:
                def __init__(self) -> None:
                    self.visible = False
                    self.show_count = 0

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True
                    self.show_count += 1

                def hide(self) -> None:
                    self.visible = False

                def close(self) -> None:
                    pass

            rec_trace: list[tuple[int, set[int]]] = []
            real_rec = live_overlay.recommend_items

            def _spy_rec(st: LiveHudState, *a, **kw):
                rec_trace.append((int(st.unspent_souls), set(st.owned_item_ids)))
                return real_rec(st, *a, **kw)

            sim = {"stage": "tab", "tab": True, "cursor": False, "ticks": 0}

            class _StageGrab:
                def grab(self, **_kw):
                    stage = sim["stage"]
                    if stage == "tab":
                        return tab_f
                    if stage == "shop_baseline":
                        return shop_open_baseline_f
                    if stage == "shop_buy":
                        return shop_buy_f
                    return shop_reopen_f

                def close(self) -> None:
                    pass

            c_ov = _CardOv()
            s_ov = _ShopOv()

            def _sleep_fn(_s: float) -> None:
                sim["ticks"] += 1
                if sim["stage"] == "tab" and len(rec_trace) >= 1:
                    sim["tab"] = False
                    sim["cursor"] = True
                    sim["stage"] = "shop_baseline"
                elif sim["stage"] == "shop_baseline" and len(rec_trace) >= 2:
                    # Baseline poll finished & merged 1006; now simulate player buying Tankbuster (1002)!
                    sim["stage"] = "shop_buy"
                elif sim["stage"] == "shop_buy" and len(rec_trace) >= 3:
                    # Close shop (cursor hides -> resets shop_was_open_prev_poll)
                    sim["cursor"] = False
                    sim["stage"] = "shop_closed"
                elif sim["stage"] == "shop_closed" and not s_ov.visible:
                    # Re-open shop with a missed item (1011) visible on first poll of the new visit
                    sim["cursor"] = True
                    sim["stage"] = "shop_reopen"
                elif sim["stage"] == "shop_reopen" and len(rec_trace) >= 4:
                    raise KeyboardInterrupt()
                if sim["ticks"] >= 160:
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=c_ov),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=s_ov),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_StageGrab()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_Ocr()),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_rec),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and sim["tab"]),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim["cursor"], 500, 500)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_fn),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo", hold_ms=0, cooldown_s=0.0, shop_guide=True, api_client=_Api()
                )

            self.assertEqual(len(rec_trace), 4)
            # 1. Tab scan: bank 3,200, owns {1001}
            self.assertEqual(rec_trace[0], (3200, {1001}))
            # 2. 1st shop-open poll discovers 1006 -> merged WITHOUT debiting bank (stays 3,200!)
            self.assertEqual(rec_trace[1], (3200, {1001, 1006}))
            # 3. 2nd shop poll while open: upgrades 1001 -> 1002 -> debits exact net 2,400 -> 800 bank!
            self.assertEqual(rec_trace[2], (800, {1002, 1006}))
            # 4. After cursor hid & shop reopened: 1st poll of new visit discovers 1011 -> merged WITHOUT debiting bank!
            self.assertEqual(rec_trace[3], (800, {1002, 1006, 1011}))

    def test_shop_guide_edge_cases_signature_collisions_stale_flip_pin_and_dead_shop(self) -> None:
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            real_sleep = time.sleep

            # 1. ShopGuidePlan.signature() tracks buy_prob_pct & effective_cost changes (no frozen %/cost!)
            opt1_a = RecommendedItem(
                item_id=1002, name="Tankbuster", slot_type="spirit", tier=3,
                base_cost=3200, effective_cost=3200, is_active=False, upgrades_from_name=None,
                why="Core spirit burst.", score=90.0, affordable_now=False, buy_prob_pct=48.0,
            )
            opt1_b = RecommendedItem(
                item_id=1002, name="Tankbuster", slot_type="spirit", tier=3,
                base_cost=3200, effective_cost=3200, is_active=False, upgrades_from_name=None,
                why="Core spirit burst.", score=90.0, affordable_now=False, buy_prob_pct=56.0,
            )
            opt1_c = RecommendedItem(
                item_id=1002, name="Tankbuster", slot_type="spirit", tier=3,
                base_cost=3200, effective_cost=2400, is_active=False, upgrades_from_name="Mystic Burst",
                why="Core spirit burst.", score=90.0, affordable_now=False, buy_prob_pct=56.0,
            )
            opt3 = RecommendedItem(
                item_id=1009, name="Mystic Vulnerability", slot_type="spirit", tier=2,
                base_cost=1600, effective_cost=1600, is_active=False, upgrades_from_name=None,
                why="Spirit shred.", score=80.0, affordable_now=True, buy_prob_pct=23.0,
            )
            sig_a = live_overlay.ShopGuidePlan(
                mode="items", primary_item=opt1_a, secondary_item=opt3,
                primary_rank=1, secondary_rank=3, item_boxes={1002: (720, 560, 796, 674), 1009: (1160, 160, 1236, 274)},
            ).signature()
            sig_b = live_overlay.ShopGuidePlan(
                mode="items", primary_item=opt1_b, secondary_item=opt3,
                primary_rank=1, secondary_rank=3, item_boxes={1002: (720, 560, 796, 674), 1009: (1160, 160, 1236, 274)},
            ).signature()
            sig_c = live_overlay.ShopGuidePlan(
                mode="items", primary_item=opt1_c, secondary_item=opt3,
                primary_rank=1, secondary_rank=3, item_boxes={1002: (720, 560, 796, 674), 1009: (1160, 160, 1236, 274)},
            ).signature()
            self.assertNotEqual(sig_a, sig_b)
            self.assertNotEqual(sig_b, sig_c)

            # 2. Mode B adjacent (84px pitch) AND vertically stacked cards NEVER overlap pills or sibling cards!
            def _rect_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
                ox = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
                oy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
                return ox * oy

            for case_name, boxes in (
                ("adjacent_row", {1002: (720, 560, 796, 674), 1009: (804, 560, 880, 674)}),
                ("stacked_prim_top", {1002: (720, 440, 796, 554), 1009: (720, 562, 796, 676)}),
                ("stacked_sec_top", {1002: (720, 562, 796, 676), 1009: (720, 440, 796, 554)}),
            ):
                plan_c = live_overlay.ShopGuidePlan(
                    mode="items", primary_item=opt1_c, secondary_item=opt3,
                    primary_rank=1, secondary_rank=3, item_boxes=boxes,
                )
                lay_c: dict = {}
                rend_c = render_shop_guide_overlay(plan_c, monitor_rect=(0, 0, 1920, 1080), out_layout=lay_c)
                self.assertIsNotNone(rend_c)
                assert rend_c is not None
                ov_x0, ov_y0, _, _ = lay_c["overlay_rect"]
                p_prim = next(p["box"] for p in lay_c["pills"] if p["id"] == "shop_item_primary")
                p_sec = next(p["box"] for p in lay_c["pills"] if p["id"] == "shop_item_secondary")
                self.assertEqual(_rect_overlap(p_prim, p_sec), 0.0, f"{case_name}: pills overlapped")
                lb_prim = (boxes[1002][0] - ov_x0, boxes[1002][1] - ov_y0, boxes[1002][2] - ov_x0, boxes[1002][3] - ov_y0)
                lb_sec = (boxes[1009][0] - ov_x0, boxes[1009][1] - ov_y0, boxes[1009][2] - ov_x0, boxes[1009][3] - ov_y0)
                self.assertEqual(_rect_overlap(p_prim, lb_sec), 0.0, f"{case_name}: primary pill covered secondary card")
                self.assertEqual(_rect_overlap(p_sec, lb_prim), 0.0, f"{case_name}: secondary pill covered primary card")
                for pill in lay_c["pills"]:
                    bx0, by0, bx1, by1 = pill["box"]
                    ix0, iy0, ix1, iy1 = pill["ink_box"]
                    self.assertLessEqual(abs((ix0 + ix1) / 2.0 - (bx0 + bx1) / 2.0), 2.0)
                    self.assertLessEqual(abs((iy0 + iy1) / 2.0 - (by0 + by1) / 2.0), 2.0)

            # 3. In-shop live scenarios:
            #    (a) Buying a 1,600 item flips #1 Tankbuster (2,400 net) from BUY -> SAVE while still in Top-3:
            #        stale BUY #1 reticle MUST be invalidated (never painted with affordable_now=True post-buy),
            #        and F5 pin MUST reset BEFORE re-rendering cached last_card_img!
            #    (b) Rapid 2nd in-shop purchase debits accurately without resetting shop session!
            #    (c) Dying after Tab & opening Shop with `.gShopOpen` top-left respawn banner skips spectated
            #        teammate `#LowerLeft` items (never contaminating owned items or bank)!
            tab_f = Image.new("RGB", (1920, 1080), (20, 22, 24))
            with Image.open(assets["item_icon_paths"][1001]) as ic1:
                tab_f.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))

            def _shop_spirit_frame(*, lower_left_ids: list[int], shop_owned_ids: list[int], dead_banner: bool = False) -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (16, 20, 22))
                d = ImageDraw.Draw(im)
                d.rectangle((575, 394, 635, 469), fill=(200, 150, 10))
                d.rectangle((575, 477, 635, 677), fill=(184, 102, 222))  # Spirit active
                d.rectangle((575, 685, 635, 760), fill=(138, 176, 38))
                if dead_banner:
                    # Deadlock `.gShopOpen` top-left `#respawn_timer` coral-red banner (#FF5656)
                    d.rectangle((20, 15, 220, 65), fill=(245, 86, 86))
                with Image.open(assets["item_icon_paths"][1002]) as ic_tb:
                    im.paste(ic_tb.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (720, 560))
                for idx_l, iid in enumerate(lower_left_ids):
                    with Image.open(assets["item_icon_paths"][iid]) as ic:
                        im.paste(ic.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27 + idx_l * 60, 892))
                for idx_s, iid in enumerate(shop_owned_ids):
                    with Image.open(assets["item_icon_paths"][iid]) as ic:
                        im.paste(ic.convert("RGB").resize((45, 45), Image.Resampling.BILINEAR), (420 + idx_s * 52, 770))
                return im

            # Baseline open shop: owns {1001}, bank 3,200 -> #1 Tankbuster (2,400 net) is BUY #1
            f_base = _shop_spirit_frame(lower_left_ids=[1001], shop_owned_ids=[])
            # Buy #1: player buys Healbane (1006, 1,600) while on Spirit -> bank drops 3,200 -> 1,600 -> Tankbuster flips BUY -> SAVE!
            f_buy1 = _shop_spirit_frame(lower_left_ids=[1001], shop_owned_ids=[1006])
            # Buy #2 (rapid follow-up while shop stays open): buys Mystic Vulnerability (1009, 1,600) -> bank 1,600 -> 0!
            f_buy2 = _shop_spirit_frame(lower_left_ids=[1001], shop_owned_ids=[1006, 1009])
            # Dead-in-shop frame: Deadlock's open Shop ALWAYS displays the local player's own `#LowerLeft`
            # inventory even under the top-left `.gShopOpen` `Respawn in:` banner, so buying 1011 while dead IS detected!
            f_dead = _shop_spirit_frame(lower_left_ids=[1011], shop_owned_ids=[1006, 1009], dead_banner=True)

            class _Api2:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _Ocr2:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [
                        OcrResult("18:00", ["18:00"], []),
                        OcrResult("3,200", ["3,200"], []),
                        OcrResult("Apollo 5/1/4", ["Apollo 5/1/4"], []),
                        OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _CardOv2:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _ShopOv2:
                def __init__(self) -> None:
                    self.visible = False
                    self.sigs: list[tuple] = []
                    self.post_buy1_sigs: list[tuple] = []

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True
                    if signature is not None:
                        self.sigs.append(signature)
                        if len(rec_log) >= 2:
                            self.post_buy1_sigs.append(signature)

                def hide(self) -> None:
                    self.visible = False

                def close(self) -> None:
                    pass

            rec_log: list[tuple[int, set[int]]] = []
            render_pins: list[int] = []
            real_rec = live_overlay.recommend_items
            real_render = live_overlay.render_live_hud_card

            def _spy_rec2(st: LiveHudState, *a, **kw):
                rec_log.append((int(st.unspent_souls), set(st.owned_item_ids)))
                return real_rec(st, *a, **kw)

            def _spy_render2(*a, **kw):
                render_pins.append(int(kw.get("pinned_option_index", 0)))
                return real_render(*a, **kw)

            sim2 = {"stage": "tab", "tab": True, "f5": False, "cursor": False, "ticks": 0, "dead_polls": 0}

            class _Grab2:
                def grab(self, **_kw):
                    st_name = sim2["stage"]
                    if st_name == "tab":
                        return tab_f
                    if st_name in ("base", "f5_wait"):
                        return f_base
                    if st_name == "buy1":
                        return f_buy1
                    if st_name == "buy2":
                        return f_buy2
                    sim2["dead_polls"] += 1
                    return f_dead

                def close(self) -> None:
                    pass

            c_ov2 = _CardOv2()
            s_ov2 = _ShopOv2()

            def _key2(vk: int) -> bool:
                if vk == 0x09:
                    return sim2["tab"]
                if vk == 0x74:
                    return sim2["f5"]
                return False

            def _sleep2(_s: float) -> None:
                sim2["ticks"] += 1
                if sim2["stage"] == "tab" and len(rec_log) >= 1:
                    sim2["tab"] = False
                    sim2["cursor"] = True
                    sim2["stage"] = "base"
                elif sim2["stage"] == "base" and len(s_ov2.sigs) >= 1:
                    # Pin #2 via F5 while shop is open, then buy 1006 -> pin must reset BEFORE card re-render!
                    sim2["f5"] = True
                    sim2["stage"] = "f5_wait"
                elif sim2["stage"] == "f5_wait":
                    sim2["f5"] = False
                    if 1 in render_pins:
                        sim2["stage"] = "buy1"
                elif sim2["stage"] == "buy1" and len(s_ov2.post_buy1_sigs) >= 1:
                    # After Tankbuster repainted as SAVE (affordable_now=False), immediately buy 1009!
                    sim2["stage"] = "buy2"
                elif sim2["stage"] == "buy2" and len(rec_log) >= 3:
                    # Switch to dead shop frame with spectated teammate item 1011 in LowerLeft
                    sim2["stage"] = "dead"
                elif sim2["stage"] == "dead" and sim2["dead_polls"] >= 2:
                    raise KeyboardInterrupt()
                if sim2["ticks"] >= 200:
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=c_ov2),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=s_ov2),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_Grab2()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_Ocr2()),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_rec2),
                patch.object(live_overlay, "render_live_hud_card", side_effect=_spy_render2),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=_key2),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim2["cursor"], 500, 500)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep2),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo", hold_ms=0, cooldown_s=0.0, shop_guide=True, api_client=_Api2()
                )

            # Bank debited accurately across rapid back-to-back purchases (3200 -> 1600 -> 0) and dead-in-shop purchase 1011 DETECTED!
            self.assertEqual(
                rec_log,
                [
                    (3200, {1001}),
                    (1600, {1001, 1006}),
                    (0, {1001, 1006, 1009}),
                    (0, {1001, 1006, 1009, 1011}),
                ],
            )
            # Post-buy1 overlay NEVER flashed stale BUY (affordable_now=True) for Tankbuster (1002); painted SAVE (False)!
            tb_post = [s for s in s_ov2.post_buy1_sigs if s[1] == 1002]
            self.assertGreaterEqual(len(tb_post), 1)
            self.assertTrue(all(s[8] is False for s in tb_post), f"Stale BUY flashed after bank drop: {tb_post}")
            # Card re-renders after F5 pin + in-shop buys had pinned_option_index reset to 0 BEFORE rendering!
            f5_idx = render_pins.index(1)
            self.assertGreaterEqual(len(render_pins), f5_idx + 2)
            self.assertEqual(render_pins[f5_idx + 1 :], [0] * (len(render_pins) - f5_idx - 1))

    def test_shop_guide_tab_while_open_dead_purchase_and_bg_analytics_refresh(self) -> None:
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            real_sleep = time.sleep

            # Tab while alive: bank 3,200, owns {1001}
            tab_alive_f = Image.new("RGB", (1920, 1080), (20, 22, 24))
            with Image.open(assets["item_icon_paths"][1001]) as ic1:
                tab_alive_f.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))

            def _shop_f(*, shop_owned_ids: list[int], dead_banner: bool = False) -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (16, 20, 22))
                d = ImageDraw.Draw(im)
                d.rectangle((575, 394, 635, 469), fill=(200, 150, 10))
                d.rectangle((575, 477, 635, 677), fill=(184, 102, 222))  # Spirit active
                d.rectangle((575, 685, 635, 760), fill=(138, 176, 38))
                if dead_banner:
                    d.rectangle((20, 15, 220, 65), fill=(245, 86, 86))
                with Image.open(assets["item_icon_paths"][1002]) as ic_tb:
                    im.paste(ic_tb.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (720, 560))
                for idx_s, iid in enumerate(shop_owned_ids):
                    with Image.open(assets["item_icon_paths"][iid]) as ic:
                        im.paste(ic.convert("RGB").resize((45, 45), Image.Resampling.BILINEAR), (420 + idx_s * 52, 770))
                return im

            f_shop_base = _shop_f(shop_owned_ids=[1001], dead_banner=False)
            # After tapping Tab while hovering over Shop, returning to Shop discovers 1011 on 1st poll -> NO debit!
            f_shop_after_tab = _shop_f(shop_owned_ids=[1001, 1011], dead_banner=False)
            # While dead (spectating), baseline open shop sees {1001, 1011}; next poll buys Healbane (1006, 1,600)!
            f_shop_dead_base = _shop_f(shop_owned_ids=[1001, 1011], dead_banner=True)
            f_shop_dead_buy = _shop_f(shop_owned_ids=[1001, 1011, 1006], dead_banner=True)
            tab_dead_f = Image.new("RGB", (1920, 1080), (20, 22, 24))
            ImageDraw.Draw(tab_dead_f).rectangle((760, 840, 1140, 930), fill=(245, 86, 86))

            bg_gate = threading.Event()
            sim = {
                "stage": "tab_alive",
                "tab": True,
                "cursor": False,
                "ticks": 0,
                "dead_base_shows": 0,
                "tab_dead2_done": False,
            }

            class _ApiBg:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return ({}, {}, False)  # force async background refresh

                def get_hero_item_stats(self, _hid, **_kw):
                    bg_gate.wait(timeout=1.5)
                    return stats

                def get_hero_item_wpa(self, _hid, **_kw):
                    return {}

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _OcrBg:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    if sim["stage"] in ("tab_dead1", "tab_dead2"):
                        return [
                            OcrResult("18:30", ["18:30"], []),
                            OcrResult("9,999", ["9,999"], []),  # spectated teammate bank — MUST be ignored!
                            OcrResult("RESPAWNING IN 20s", ["RESPAWNING IN 20s"], []),
                            OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                        ]
                    return [
                        OcrResult("18:00", ["18:00"], []),
                        OcrResult("3,200", ["3,200"], []),
                        OcrResult("Apollo 5/1/4", ["Apollo 5/1/4"], []),
                        OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _CardOvBg:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _ShopOvBg:
                def __init__(self) -> None:
                    self.visible = False
                    self.show_count = 0
                    self.hide_count = 0

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True
                    self.show_count += 1
                    if sim["stage"] == "shop_dead_base":
                        sim["dead_base_shows"] += 1

                def hide(self) -> None:
                    if self.visible:
                        self.hide_count += 1
                    self.visible = False

                def close(self) -> None:
                    pass

            rec_events: list[tuple[int, set[int], str, bool]] = []
            real_rec = live_overlay.recommend_items

            def _spy_rec_bg(st: LiveHudState, *a, **kw):
                out = real_rec(st, *a, **kw)
                rec_events.append((int(st.unspent_souls), set(st.owned_item_ids), out.model_source, bool(st.is_spectating)))
                return out

            class _GrabBg:
                def grab(self, **_kw):
                    st_name = sim["stage"]
                    if st_name == "tab_alive":
                        return tab_alive_f
                    if st_name == "shop_open_bg":
                        return f_shop_base
                    if st_name == "shop_after_tab":
                        return f_shop_after_tab
                    if st_name == "shop_dead_base":
                        return f_shop_dead_base
                    if st_name == "shop_dead_buy":
                        return f_shop_dead_buy
                    return tab_dead_f

                def close(self) -> None:
                    pass

            c_ov = _CardOvBg()
            s_ov = _ShopOvBg()

            def _sleep_bg(_s: float) -> None:
                sim["ticks"] += 1
                if sim["stage"] == "tab_alive" and len(rec_events) >= 1:
                    # Close Tab (card hidden) and open Shop while background stats are still pending!
                    sim["tab"] = False
                    sim["cursor"] = True
                    sim["stage"] = "shop_open_bg"
                elif sim["stage"] == "shop_open_bg" and s_ov.show_count >= 1 and not bg_gate.is_set():
                    # Release background analytics while overlay is HIDDEN & Shop is open!
                    bg_gate.set()
                elif sim["stage"] == "shop_open_bg" and any(m != "Heuristic" for _, _, m, _ in rec_events):
                    # Background analytics refreshed last_recommendation while card hidden!
                    # Now do a quick Tab tap (< hold_ms=45) while hovering over Shop!
                    sim["tab"] = True
                    sim["stage"] = "tab_in_shop"
                elif sim["stage"] == "tab_in_shop" and not s_ov.visible:
                    # Release Tab quickly before hold_ms -> returns to Shop with shop_was_open_prev_poll reset!
                    sim["tab"] = False
                    sim["stage"] = "shop_after_tab"
                elif sim["stage"] == "shop_after_tab" and any(1011 in o for _, o, _, _ in rec_events):
                    # Now player dies and holds Tab (`tab_dead1`) -> sets is_spectating=True while keeping 3,200 bank!
                    sim["tab"] = True
                    sim["cursor"] = False
                    sim["stage"] = "tab_dead1"
                elif sim["stage"] == "tab_dead1" and any(sp for _, _, _, sp in rec_events):
                    # Open Shop while STILL dead (`is_spectating=True`): 1st poll establishes baseline
                    sim["tab"] = False
                    sim["cursor"] = True
                    sim["stage"] = "shop_dead_base"
                elif sim["stage"] == "shop_dead_base" and sim["dead_base_shows"] >= 1:
                    # 2nd poll while dead & shop open: buys Healbane (1006, 1,600) -> debits 3,200 -> 1,600!
                    sim["stage"] = "shop_dead_buy"
                elif sim["stage"] == "shop_dead_buy" and any(1006 in o for _, o, _, _ in rec_events):
                    # Hold Tab again while STILL dead -> must preserve 1,600 (NOT rollback to 3,200 or read 9,999!)
                    sim["tab"] = True
                    sim["cursor"] = False
                    sim["stage"] = "tab_dead2"
                elif sim["stage"] == "tab_dead2":
                    post_buy_recs = [e for e in rec_events if 1006 in e[1]]
                    if len(post_buy_recs) >= 2:
                        sim["tab_dead2_done"] = True
                        raise KeyboardInterrupt()
                if sim["ticks"] >= 260:
                    bg_gate.set()
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=c_ov),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=s_ov),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_GrabBg()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_OcrBg()),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_rec_bg),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and sim["tab"]),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim["cursor"], 500, 500)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_bg),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo", hold_ms=45, cooldown_s=0.0, shop_guide=True, api_client=_ApiBg()
                )

            # 1. Initial scan used Heuristic; background analytics upgraded to Patch Stats even with card hidden!
            self.assertEqual(rec_events[0][2], "Heuristic")
            self.assertTrue(any(m == "Patch Stats" for _, _, m, _ in rec_events))
            # 2. After tapping Tab over Shop, discovering 1011 on 1st poll back kept bank at 3,200 (zero phantom debit)!
            rec_1011 = next(e for e in rec_events if 1011 in e[1] and 1006 not in e[1])
            self.assertEqual(rec_1011[0], 3200)
            # 3. Buying 1006 WHILE DEAD (`is_spectating=True`) debited 3,200 -> 1,600 AND synced last_alive_unspent_souls
            #    so the subsequent dead Tab scan preserved 1,600 (no rollback to 3,200 and no spectated 9,999)!
            self.assertTrue(sim["tab_dead2_done"])
            post_buy_recs = [e for e in rec_events if 1006 in e[1]]
            self.assertGreaterEqual(len(post_buy_recs), 2)
            self.assertTrue(post_buy_recs[0][3])   # bought while dead (is_spectating=True)
            self.assertEqual(post_buy_recs[0][0], 1600)
            self.assertTrue(post_buy_recs[-1][3])  # subsequent Tab scan while dead
            self.assertEqual(post_buy_recs[-1][0], 1600)

    def test_boldest_local_topbar_hero_detection_amber_sapphire_sky_and_dead_spectating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            card_dir = Path(tmp) / "hero_cards"
            card_dir.mkdir(parents=True, exist_ok=True)

            # Build 12 distinct 280x380 RGBA transparent-background painted hero cards (6 Friendly + 6 Enemy)
            hero_specs = [
                (1, "Abrams", (185, 55, 65), (240, 215, 190), "horns"),
                (4, "Lady Geist", (85, 185, 145), (235, 225, 240), "hat"),
                (77, "Apollo", (45, 45, 75), (230, 225, 250), "tophat"),
                (15, "Bebop", (195, 125, 55), (85, 225, 215), "visor"),
                (6, "Infernus", (215, 75, 45), (255, 220, 80), "flame"),
                (31, "Dynamo", (85, 145, 195), (245, 235, 165), "dome"),
                (80, "Silver", (175, 195, 215), (65, 85, 125), "wolf"),
                (64, "Drifter", (75, 55, 95), (215, 95, 95), "hood"),
                (11, "Vindicta", (115, 125, 225), (235, 240, 255), "crown"),
                (20, "Ivy", (115, 135, 95), (215, 195, 145), "ears"),
                (86, "Violet", (195, 45, 75), (245, 235, 235), "beret"),
                (85, "Solomon", (225, 220, 210), (75, 145, 185), "beard"),
            ]
            hero_card_paths: dict[int, str] = {}
            card_imgs: dict[int, Image.Image] = {}
            for hid, hname, c1, c2, motif in hero_specs:
                assets["heroes_by_id"][hid] = {
                    "id": hid,
                    "name": hname,
                    "disabled": False,
                    "in_development": False,
                    "player_selectable": True,
                }
                assets["heroes_by_name"][hname.lower()] = assets["heroes_by_id"][hid]

                im = Image.new("RGBA", (280, 380), (0, 0, 0, 0))
                dr = ImageDraw.Draw(im)
                # Central head/shoulders cutout leaving transparent upper corners (`alpha == 0`)
                dr.ellipse((78, 82, 202, 230), fill=(*c1, 255))
                dr.rounded_rectangle((62, 215, 218, 350), radius=28, fill=(*c2, 255))
                if motif == "horns":
                    dr.polygon([(95, 90), (75, 35), (125, 85)], fill=(*c2, 255))
                    dr.polygon([(185, 90), (205, 35), (155, 85)], fill=(*c2, 255))
                elif motif == "hat":
                    dr.rectangle((70, 50, 210, 96), fill=(*c2, 255))
                    dr.ellipse((110, 125, 170, 180), fill=(30, 35, 55, 255))
                elif motif == "tophat":
                    dr.rectangle((98, 22, 182, 95), fill=(25, 25, 35, 255))
                    dr.rectangle((72, 85, 208, 106), fill=(245, 210, 60, 255))
                    dr.polygon([(78, 110), (202, 210), (78, 210)], fill=(25, 195, 215, 255))
                    dr.rectangle((108, 145, 172, 165), fill=(25, 25, 30, 255))
                elif motif == "visor":
                    dr.rectangle((86, 118, 194, 152), fill=(*c2, 255))
                    dr.ellipse((125, 122, 155, 148), fill=(255, 60, 40, 255))
                elif motif == "flame":
                    dr.polygon([(140, 25), (185, 105), (95, 105)], fill=(*c2, 255))
                    dr.ellipse((100, 130, 180, 195), fill=(40, 20, 20, 255))
                elif motif == "dome":
                    dr.pieslice((76, 40, 204, 170), 180, 360, fill=(*c2, 255))
                    dr.rectangle((95, 150, 185, 195), fill=(40, 55, 70, 255))
                elif motif == "wolf":
                    dr.polygon([(82, 105), (96, 38), (132, 95)], fill=(*c2, 255))
                    dr.polygon([(198, 105), (184, 38), (148, 95)], fill=(*c2, 255))
                    dr.rectangle((115, 140, 165, 190), fill=(250, 250, 250, 255))
                elif motif == "hood":
                    dr.polygon([(140, 30), (212, 175), (68, 175)], fill=(*c1, 255))
                    dr.ellipse((105, 115, 175, 185), fill=(*c2, 255))
                elif motif == "crown":
                    dr.polygon([(92, 90), (105, 42), (140, 75), (175, 42), (188, 90)], fill=(*c2, 255))
                    dr.rectangle((100, 155, 180, 180), fill=(45, 50, 120, 255))
                elif motif == "ears":
                    dr.polygon([(78, 130), (42, 90), (96, 110)], fill=(*c2, 255))
                    dr.polygon([(202, 130), (238, 90), (184, 110)], fill=(*c2, 255))
                    dr.ellipse((112, 128, 168, 182), fill=(55, 85, 45, 255))
                elif motif == "beret":
                    dr.ellipse((68, 42, 198, 104), fill=(*c1, 255))
                    dr.rectangle((95, 135, 185, 175), fill=(*c2, 255))
                else:
                    dr.rectangle((86, 160, 194, 245), fill=(*c1, 255))
                    dr.ellipse((102, 95, 178, 165), fill=(*c2, 255))
                p = card_dir / f"hero_card_{hid}.png"
                im.save(p, format="PNG")
                hero_card_paths[hid] = str(p)
                card_imgs[hid] = im

            assets["hero_card_paths"] = hero_card_paths
            matcher = IconCatalogMatcher(hero_card_paths=hero_card_paths)

            f_cxs = [960.0 + off for off in (-585.5, -497.5, -409.5, -321.5, -233.5, -145.5)]
            e_cxs = [960.0 + off for off in (145.5, 233.5, 321.5, 409.5, 497.5, 585.5)]

            def _render_topbar_frame(
                *,
                team_rgb: tuple[int, int, int],
                local_slot: int | None,
                lane_partner_slot: int | None = 3,
                bg_wall: tuple[int, int, int] = (72, 48, 34),
            ) -> Image.Image:
                canvas = Image.new("RGBA", (1920, 1080), (*bg_wall, 255))
                dr = ImageDraw.Draw(canvas, "RGBA")
                # Draw Friendly 6 slots following Valve VPK `CitadelHeroBadge` + `coin_background_selected.svg`
                for idx, (cx, (hid, *_)) in enumerate(zip(f_cxs, hero_specs[:6])):
                    x0, x1 = int(round(cx - 35)), int(round(cx + 35))
                    if idx == local_slot:
                        # `.LocalPlayer .HeroContentsCoinBackground { brightness: 3; opacity: 1 }`
                        dr.rectangle((x0, 0, x1, 52), fill=(*team_rgb, 255))
                        dr.ellipse((x0, 16, x1, 86), fill=(*team_rgb, 255))
                    elif idx == lane_partner_slot:
                        # `.IsInLocalPlayerLane .HeroContentsCoinBackground { opacity: 0.5 }` blended over wall
                        lp_rgb = tuple(int(round(0.45 * t + 0.55 * b)) for t, b in zip(team_rgb, bg_wall))
                        dr.rectangle((x0, 0, x1, 52), fill=(*lp_rgb, 255))
                        dr.ellipse((x0, 16, x1, 86), fill=(*team_rgb, 255))
                    else:
                        # Regular teammate: circular `70x70` HeroImageBackground only (0% upper banner)
                        dr.ellipse((x0, 16, x1, 86), fill=(*team_rgb, 230))
                    sub = card_imgs[hid].crop((0, int(round(380 * 0.05)), 280, int(round(380 * 0.85)))).resize(
                        (70, 81), Image.Resampling.BILINEAR
                    )
                    canvas.alpha_composite(sub, (x0, 3))
                # Draw Enemy 6 slots
                enemy_rgb = (88, 134, 212) if team_rgb[0] > team_rgb[2] else (210, 138, 22)
                for cx, (hid, *_) in zip(e_cxs, hero_specs[6:]):
                    x0, x1 = int(round(cx - 35)), int(round(cx + 35))
                    dr.ellipse((x0, 16, x1, 86), fill=(*enemy_rgb, 230))
                    sub = card_imgs[hid].crop((0, int(round(380 * 0.05)), 280, int(round(380 * 0.85)))).resize(
                        (70, 81), Image.Resampling.BILINEAR
                    )
                    canvas.alpha_composite(sub, (x0, 3))
                return canvas.convert("RGB")

            ocr_calls = 0

            def _never_call_ocr(_im: Image.Image) -> OcrResult:
                nonlocal ocr_calls
                ocr_calls += 1
                return OcrResult("", [], [])

            reader = LocalOcrReader(ocr_fn=_never_call_ocr)

            # 1. Amber Hand (gold) & Sapphire Flame (blue): detects Slot 2 Apollo with ZERO OCR calls!
            for team_col in ((228, 146, 28), (72, 160, 250)):
                frame = _render_topbar_frame(team_rgb=team_col, local_slot=2)
                det = detect_self_hero(
                    frame,
                    assets,
                    ocr_reader=reader,
                    self_persona_names=set(),
                    matcher=matcher,
                )
                self.assertEqual(det, (77, "Apollo"))
                self.assertEqual(ocr_calls, 0)

                col_cx = locate_self_scoreboard_column(frame, None, matcher=matcher)
                self.assertIsNotNone(col_cx)
                assert col_cx is not None
                self.assertAlmostEqual(col_cx, 550.5 / 1920.0, delta=0.01)

                enemies = matcher.scan_top_bar_enemies(frame, assets["heroes_by_id"])
                self.assertEqual({e.hero_id for e in enemies}, {80, 64, 11, 20, 86, 85})

            # 2. Uniform bright blue sky behind ALL slots with no `.LocalPlayer` banner -> no false positive!
            sky_frame = _render_topbar_frame(
                team_rgb=(220, 140, 28),
                local_slot=None,
                lane_partner_slot=None,
                bg_wall=(125, 195, 250),
            )
            self.assertEqual(
                detect_self_hero(
                    sky_frame,
                    assets,
                    ocr_reader=reader,
                    self_persona_names=set(),
                    precomputed_self_ocr=OcrResult("", [], []),
                    precomputed_board_ocr=OcrResult("", [], []),
                    matcher=matcher,
                ),
                (None, None),
            )

            # 3. Dead / Spectating (`is_spectating=True`): `.SpectatorTarget` highlights a teammate,
            #    so boldest-slot detection MUST be skipped and never adopt the spectated teammate!
            spec_frame = _render_topbar_frame(team_rgb=(228, 146, 28), local_slot=2)
            self.assertEqual(
                detect_self_hero(
                    spec_frame,
                    assets,
                    ocr_reader=reader,
                    self_persona_names=set(),
                    precomputed_self_ocr=OcrResult("", [], []),
                    precomputed_board_ocr=OcrResult("", [], []),
                    matcher=matcher,
                    is_spectating=True,
                ),
                (None, None),
            )

    def test_get_hero_card_path_and_live_in_dev_selectable_heroes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_png = b"\x89PNG\r\n\x1a\nCARDPNG"
            session = MagicMock()

            def _fake_req(_method, url, **_kw):
                resp = MagicMock()
                resp.status_code = 200
                if url.endswith("/v1/assets/heroes"):
                    resp.json.return_value = [
                        {
                            "id": 60,
                            "name": "Sinclair",
                            "disabled": False,
                            "in_development": False,
                            "player_selectable": True,
                            "images": {
                                "icon_image_small": "https://assets-bucket.deadlock-api.com/magician_sm.png",
                                "icon_hero_card": "https://assets-bucket.deadlock-api.com/magician_card.png",
                            },
                        },
                        {
                            "id": 86,
                            "name": "Violet",
                            "disabled": False,
                            "in_development": True,
                            "player_selectable": True,
                            "images": {
                                "icon_hero_card": "https://assets-bucket.deadlock-api.com/artist_card.png",
                            },
                        },
                        {
                            "id": 99,
                            "name": "InternalDev",
                            "in_development": True,
                        },
                    ]
                elif url.endswith("/v1/assets/items") or url.endswith("/v1/assets/ranks"):
                    resp.json.return_value = []
                else:
                    resp.json.return_value = {}
                return resp

            get_resp = MagicMock()
            get_resp.status_code = 200
            get_resp.content = fake_png
            session.request.side_effect = _fake_req
            session.get.return_value = get_resp

            client = DeadlockAPIClient(cache_dir=Path(tmp), session=session)
            assets = client.get_assets()
            playable_names = [h["name"] for h in get_playable_heroes(assets)]
            self.assertEqual(playable_names, ["Sinclair", "Violet"])

            card_path = client.get_hero_card_path(60)
            self.assertIsNotNone(card_path)
            assert card_path is not None
            self.assertEqual(card_path.name, "hero_card_60.png")
            self.assertEqual(card_path.read_bytes(), fake_png)
            self.assertIn("magician_card.png", session.get.call_args[0][0])
            self.assertIn(60, client.get_assets()["hero_card_paths"])

            # Repeat call hits disk cache with zero additional GET calls
            calls_before = session.get.call_count
            self.assertEqual(client.get_hero_card_path(60), card_path)
            self.assertEqual(session.get.call_count, calls_before)

    def test_early_game_recommends_unowned_component_before_expensive_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            # Add a Tier-4 upgrade (`Escalating Exposure`) built from Tier-2 `Mystic Vulnerability` (1009)
            esc_item = {
                "id": 1015,
                "class_name": "upgrade_escalating_exposure",
                "name": "Escalating Exposure",
                "type": "upgrade",
                "item_slot_type": "spirit",
                "item_tier": 4,
                "cost": 6400,
                "is_active_item": False,
                "component_items": ["upgrade_mystic_vulnerability"],
                "description": {"desc": "Applying spirit damage stacks Spirit Amp on the target."},
                "properties": {},
            }
            assets["items_by_id"][1015] = esc_item
            assets["items_by_class"]["upgrade_escalating_exposure"] = esc_item
            catalog = build_shop_catalog(assets)

            # 1. Early game (6m, 0 owned): Tankbuster (T3, 3200) has overwhelming patch stats,
            #    but player does NOT own its Tier-1 component Mystic Burst (1001, 800) yet!
            early_stats = {
                1002: {"matches": 20000, "wins": 12400, "avg_buy_time_s": 420.0},
                1001: {"matches": 800, "wins": 400, "avg_buy_time_s": 240.0},
                1009: {"matches": 1500, "wins": 760, "avg_buy_time_s": 600.0},
                1006: {"matches": 1200, "wins": 600, "avg_buy_time_s": 600.0},
            }
            for bank in (1200, 3000):
                st_early = LiveHudState(
                    hero_id=83,
                    hero_name="Apollo",
                    unspent_souls=bank,
                    match_time_s=360.0,
                    owned_item_ids=set(),
                    incoming_weapon_pct=50.0,
                    incoming_spirit_pct=50.0,
                )
                rec = recommend_items(st_early, assets, hero_item_stats=early_stats, catalog=catalog)
                self.assertEqual(rec.buy_now.item_id, 1001)
                self.assertEqual(rec.buy_now.builds_into_name, "Tankbuster")
                self.assertIn("Buy first for Tankbuster", rec.buy_now.why)
                self.assertNotIn(1002, [o.item_id for o in rec.options[:3]])

                # Rendered 1:1 card must keep every pill optically centered <= 2.0 px
                lay: dict = {}
                card = render_live_hud_card(rec, assets, out_layout=lay)
                self.assertEqual(card.size, CARD_SIZE)
                for pill in lay.get("pills", []):
                    bx0, by0, bx1, by1 = pill["box"]
                    ix0, iy0, ix1, iy1 = pill["ink_box"]
                    self.assertLessEqual(abs((ix0 + ix1) / 2.0 - (bx0 + bx1) / 2.0), 2.0)
                    self.assertLessEqual(abs((iy0 + iy1) / 2.0 - (by0 + by1) / 2.0), 2.0)

            # 2. Once Mystic Burst (1001) IS owned, Tankbuster (1002, 2,400 net) unlocks immediately as #1!
            st_owned_comp = LiveHudState(
                hero_id=83,
                hero_name="Apollo",
                unspent_souls=2600,
                match_time_s=420.0,
                owned_item_ids={1001},
                incoming_weapon_pct=50.0,
                incoming_spirit_pct=50.0,
            )
            rec_up = recommend_items(st_owned_comp, assets, hero_item_stats=early_stats, catalog=catalog)
            self.assertEqual(rec_up.buy_now.item_id, 1002)
            self.assertEqual(rec_up.buy_now.effective_cost, 2400)
            self.assertEqual(rec_up.buy_now.upgrades_from_name, "Mystic Burst")

            # 3. Mid-game (`block_t1_late == True`: 15m, 4 owned): strictly zero standalone Tier-1 filler,
            #    while stepping unaffordable T4 Escalating Exposure (1015) down to T2 Mystic Vulnerability (1009)
            #    and unaffordable T3 Tankbuster (1002) down to affordable T1 component Mystic Burst (1001)!
            mid_stats = {
                1015: {"matches": 25000, "wins": 16000, "avg_buy_time_s": 900.0},
                1002: {"matches": 18000, "wins": 10000, "avg_buy_time_s": 900.0},
                1009: {"matches": 1500, "wins": 760, "avg_buy_time_s": 780.0},
                1006: {"matches": 1500, "wins": 760, "avg_buy_time_s": 780.0},
            }
            st_mid = LiveHudState(
                hero_id=83,
                hero_name="Apollo",
                unspent_souls=1800,
                match_time_s=900.0,
                owned_item_ids={1003, 1005, 1006, 1008},
                incoming_weapon_pct=50.0,
                incoming_spirit_pct=50.0,
            )
            rec_mid = recommend_items(st_mid, assets, hero_item_stats=mid_stats, catalog=catalog)
            self.assertTrue(all(o.tier >= 2 or o.builds_into_name is not None for o in rec_mid.options))
            opt_by_id = {o.item_id: o for o in rec_mid.options[:3]}
            self.assertIn(1009, opt_by_id)
            self.assertEqual(opt_by_id[1009].builds_into_name, "Escalating Exposure")
            self.assertIn(1001, opt_by_id)
            self.assertEqual(opt_by_id[1001].builds_into_name, "Tankbuster")
            self.assertNotIn(1015, opt_by_id)
            self.assertNotIn(1002, opt_by_id)

    def test_empty_monochrome_hud_slots_do_not_trigger_phantom_owned_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            # 1920x1080 dark HUD frame with 1 real colored item (1001) + 11 empty dark-grey slots
            # separated by dark cross-gaps + 3 monochrome grey padlocks (matches real Deadlock shop HUD)
            frame = Image.new("RGB", (1920, 1080), (12, 13, 15))
            draw = ImageDraw.Draw(frame)

            slot_sz = 54
            gap = 6
            start_x, start_y = 27, 892
            for row in range(2):
                for col in range(6):
                    sx = start_x + col * (slot_sz + gap)
                    sy = start_y + row * (slot_sz + gap)
                    idx = row * 6 + col
                    if idx == 0:
                        with Image.open(assets["item_icon_paths"][1001]) as raw_ic:
                            frame.paste(
                                raw_ic.convert("RGB").resize((slot_sz, slot_sz), Image.Resampling.BILINEAR),
                                (sx, sy),
                            )
                    else:
                        draw.rectangle(
                            (sx, sy, sx + slot_sz - 1, sy + slot_sz - 1),
                            fill=(52, 54, 58),
                            outline=(26, 28, 30),
                            width=2,
                        )
                        # Draw monochrome padlocks in the last 3 slots (row 0 col 5, row 1 cols 4-5)
                        if (row == 0 and col == 5) or (row == 1 and col >= 4):
                            cx, cy = sx + slot_sz // 2, sy + slot_sz // 2
                            draw.arc(
                                (cx - 8, cy - 14, cx + 8, cy),
                                start=180,
                                end=0,
                                fill=(92, 95, 100),
                                width=3,
                            )
                            draw.rectangle(
                                (cx - 10, cy - 4, cx + 10, cy + 12),
                                fill=(92, 95, 100),
                            )

            detected = matcher.scan_lower_left_items(frame)
            self.assertEqual(detected, {1001})

    def test_debug_session_recorder_composites_overlays_and_builds_audit_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = _make_synthetic_assets(root / "icons")
            catalog = build_shop_catalog(assets)
            session_dir = root / "debug_sess"
            recorder = DebugSessionRecorder(session_dir)

            base_bg = (14, 16, 18)
            frame = Image.new("RGB", (1920, 1080), base_bg)

            st1 = LiveHudState(
                hero_id=83,
                hero_name="Apollo",
                unspent_souls=1200,
                match_time_s=360.0,
                owned_item_ids=set(),
                incoming_weapon_pct=50.0,
                incoming_spirit_pct=50.0,
            )
            rec1 = recommend_items(st1, assets, catalog=catalog)
            card1 = render_live_hud_card(rec1, assets)

            # Deduplication check for TAB snapshots
            self.assertTrue(recorder.should_record_tab(st1, rec1, 100.0))
            self.assertFalse(recorder.should_record_tab(st1, rec1, 105.0))
            self.assertTrue(recorder.should_record_tab(st1, rec1, 125.0))

            r_tab = recorder.record_snapshot(
                event="tab",
                frame=frame,
                state=st1,
                rec=rec1,
                catalog=catalog,
                card_img=card1,
                monitor_rect=(0, 0, 1920, 1080),
            )

            # Shop snapshot after buying 1001 with rendered ShopGuideOverlay reticle
            st2 = LiveHudState(
                hero_id=83,
                hero_name="Apollo",
                unspent_souls=2400,
                match_time_s=480.0,
                owned_item_ids={1001},
                incoming_weapon_pct=50.0,
                incoming_spirit_pct=50.0,
            )
            rec2 = recommend_items(st2, assets, catalog=catalog)
            primary_box = (720, 560, 796, 674)
            shop_plan = ShopGuidePlan(
                mode="items",
                primary_item=rec2.buy_now,
                secondary_item=rec2.next_up,
                primary_rank=1,
                secondary_rank=2,
                item_boxes={rec2.buy_now.item_id: primary_box},
            )
            sg_tuple = render_shop_guide_overlay(shop_plan, monitor_rect=(0, 0, 1920, 1080))
            self.assertIsNotNone(sg_tuple)
            self.assertTrue(recorder.should_record_shop(shop_plan, "spirit", {1001}, 200.0))
            self.assertFalse(recorder.should_record_shop(shop_plan, "spirit", {1001}, 200.5))

            r_shop = recorder.record_snapshot(
                event="shop",
                frame=frame,
                state=st2,
                rec=rec2,
                catalog=catalog,
                shop_overlay_tuple=sg_tuple,
                monitor_rect=(0, 0, 1920, 1080),
                shop_plan=shop_plan,
                shop_active_tab="spirit",
            )

            # Manual F10 flagged snapshot with both card + shop overlay
            r_flag = recorder.record_snapshot(
                event="flagged",
                frame=frame,
                state=st2,
                rec=rec2,
                catalog=catalog,
                card_img=card1,
                shop_overlay_tuple=sg_tuple,
                monitor_rect=(0, 0, 1920, 1080),
                shop_plan=shop_plan,
                shop_active_tab="spirit",
                flagged=True,
                note="Flagged via F10",
            )
            recorder.finalize()

            # Verify all 3 composite JPEGs exist and actually contain composited overlay + watermark pixels
            for rec_out in (r_tab, r_shop, r_flag):
                p_jpg = Path(rec_out["image_path"])
                self.assertTrue(p_jpg.is_file(), f"Missing composite JPEG: {p_jpg}")
                with Image.open(p_jpg) as im_jpg:
                    arr = np.asarray(im_jpg.convert("RGB"), dtype=np.int16)
                    # Top-left watermark pill region differs from bare dark background
                    wm_diff = np.abs(arr[14:40, 14:260] - np.array(base_bg, dtype=np.int16)).max()
                    self.assertGreater(int(wm_diff), 30)

            with Image.open(r_tab["image_path"]) as im_tab:
                from deadlock.live_overlay import shop_left_card_screen_rect

                arr_tab = np.asarray(im_tab.convert("RGB"), dtype=np.int16)
                lx0, ly0, lx1, ly1 = shop_left_card_screen_rect((0, 0, 1920, 1080), CARD_SIZE)
                card_diff = np.abs(arr_tab[ly0:ly1, lx0:lx1] - np.array(base_bg)).max()
                self.assertGreater(int(card_diff), 40)

            with Image.open(r_shop["image_path"]) as im_shop:
                arr_shop = np.asarray(im_shop.convert("RGB"), dtype=np.int16)
                shop_diff = np.abs(arr_shop[520:690, 700:830] - np.array(base_bg)).max()
                self.assertGreater(int(shop_diff), 40)

            # Verify events.jsonl has 3 valid JSON lines and CLI `--audit-session` regenerates summary.md cleanly
            jsonl_lines = [
                json.loads(line)
                for line in (session_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(jsonl_lines), 3)
            self.assertTrue(jsonl_lines[2]["flagged"])

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                rc = cli.main(["live-hud", "--audit-session", str(session_dir)])
            self.assertEqual(rc, 0)

            summary_md = (session_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("## Chronological Audit", summary_md)
            self.assertIn("## Purchase Timeline", summary_md)
            self.assertIn("F10 Bookmarks", summary_md)
            self.assertIn(rec1.buy_now.name, summary_md)
            self.assertIn(rec2.buy_now.name, summary_md)
            self.assertIn("Mystic Burst", summary_md)
            self.assertIn(r_flag["image"], summary_md)
            self.assertIn("Debug Session Audit:", stdout_buf.getvalue())

    def test_mid_late_game_steps_unaffordable_upgrade_to_affordable_component_all_phases(self) -> None:
        from deadlock.item_recommender import merge_session_owned_items

        assets = _make_synthetic_assets()
        # Add a standalone Tier-1 filler item (1016 Extra Regen, 800, upgrades into nothing)
        # plus 3 additional catalog upgrades (1013..1015) for full 12-slot cap testing
        extra_items = [
            {
                "id": 1013,
                "class_name": "upgrade_reactive_barrier",
                "name": "Reactive Barrier",
                "type": "upgrade",
                "item_slot_type": "vitality",
                "item_tier": 2,
                "cost": 1600,
                "is_active_item": False,
                "description": {"desc": "Gain shields when stunned."},
                "properties": {},
            },
            {
                "id": 1014,
                "class_name": "upgrade_superior_cooldown",
                "name": "Superior Cooldown",
                "type": "upgrade",
                "item_slot_type": "spirit",
                "item_tier": 3,
                "cost": 3200,
                "is_active_item": False,
                "description": {"desc": "Reduces ability cooldowns."},
                "properties": {},
            },
            {
                "id": 1015,
                "class_name": "upgrade_escalating_exposure",
                "name": "Escalating Exposure",
                "type": "upgrade",
                "item_slot_type": "spirit",
                "item_tier": 4,
                "cost": 6400,
                "is_active_item": False,
                "component_items": ["upgrade_mystic_vulnerability"],
                "description": {"desc": "Stacking spirit amp."},
                "properties": {},
            },
            {
                "id": 1016,
                "class_name": "upgrade_extra_regen_filler",
                "name": "Extra Regen",
                "type": "upgrade",
                "item_slot_type": "vitality",
                "item_tier": 1,
                "cost": 800,
                "is_active_item": False,
                "description": {"desc": "Bonus health regeneration."},
                "properties": {},
            },
        ]
        for ex in extra_items:
            assets["items_by_id"][ex["id"]] = ex
        catalog = build_shop_catalog(assets)
        late_stats = {
            1002: {"matches": 30000, "wins": 18000, "avg_buy_time_s": 1400.0},  # Tankbuster (3200, from Mystic Burst 1001)
            1015: {"matches": 12000, "wins": 6800, "avg_buy_time_s": 1650.0},   # Escalating Exposure (6400, from 1009)
            1016: {"matches": 28000, "wins": 16000, "avg_buy_time_s": 300.0},   # Extra Regen (800, standalone T1 filler!)
            1006: {"matches": 10000, "wins": 5300, "avg_buy_time_s": 1000.0},   # Healbane (1600)
        }

        # 1. Both 24:24 (1,242 bank) and 30:46 (1,596 bank) with 7 owned items (< 11):
        #    unaffordable Tankbuster (3,200) MUST step down to affordable Mystic Burst (800),
        #    while standalone T1 filler (1016 Extra Regen) remains strictly excluded!
        for match_s, bank in ((24 * 60 + 24.0, 1242), (30 * 60 + 46.0, 1596)):
            st = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=bank,
                match_time_s=match_s,
                owned_item_ids={1003, 1004, 1006, 1007, 1008, 1010, 1011},
                kda_parsed=False,
            )
            rec = recommend_items(st, assets, hero_item_stats=late_stats, catalog=catalog)
            self.assertEqual(rec.buy_now.item_id, 1001)
            self.assertEqual(rec.buy_now.builds_into_name, "Tankbuster")
            self.assertTrue(rec.buy_now.affordable_now)
            self.assertNotIn(1002, [o.item_id for o in rec.options[:3]])
            self.assertNotIn(1016, [o.item_id for o in rec.options[:3]])
            # Unparsed KDA must NOT print fake `(0/0/0)` in game pulse
            self.assertNotIn("(0/0/0)", rec.pulse)

        # Parsed KDA IS shown in game pulse
        st_kda = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=1242,
            match_time_s=24 * 60 + 24.0,
            kills=3,
            deaths=5,
            assists=9,
            kda_parsed=True,
            owned_item_ids={1003, 1004, 1006, 1007, 1008, 1010, 1011},
        )
        rec_kda = recommend_items(st_kda, assets, hero_item_stats=late_stats, catalog=catalog)
        self.assertIn("(3/5/9)", rec_kda.pulse)

        # 2. Full 11-slot inventory does NOT step down to Tier-1 components
        st_full = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=1242,
            match_time_s=30 * 60 + 46.0,
            owned_item_ids={1003, 1004, 1006, 1007, 1008, 1010, 1011, 1012, 1013, 1014, 1015},
        )
        rec_full = recommend_items(st_full, assets, hero_item_stats=late_stats, catalog=catalog)
        self.assertNotIn(1001, [o.item_id for o in rec_full.options[:3]])

        # 3. merge_session_owned_items enforces Deadlock's physical 12-slot inventory cap
        prior_12 = {1002, 1003, 1004, 1006, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014}
        merged_cap = merge_session_owned_items(prior_12, {1015}, catalog)
        self.assertLessEqual(len(merged_cap), 12)
        self.assertIn(1015, merged_cap)

    def test_flame_anchored_souls_ocr_ignores_max_hp_and_to_next_and_brawl(self) -> None:
        from deadlock.tab_vision import (
            _clean_souls_ocr_text,
            extract_unspent_souls_from_hud,
            parse_unspent_souls,
        )

        # Text cleaning rejects Max HP / TO NEXT and handles OCR period thousands cleanly
        self.assertEqual(_clean_souls_ocr_text("1.651"), 1651)
        self.assertEqual(_clean_souls_ocr_text("4,500"), 4500)
        self.assertEqual(_clean_souls_ocr_text("457"), 457)
        self.assertEqual(_clean_souls_ocr_text("0"), 0)
        self.assertIsNone(_clean_souls_ocr_text("1,058 TO NEXT"))
        self.assertIsNone(_clean_souls_ocr_text("2515 HP"))
        self.assertEqual(parse_unspent_souls("2914 HP\n1,058 TO NEXT\n1,242"), 1242)

        # Frame without a teal soul flame (e.g. Street Brawl / dead-no-HUD) returns None with ZERO OCR calls!
        ocr_calls = 0

        def _counting_ocr(_im: Image.Image) -> OcrResult:
            nonlocal ocr_calls
            ocr_calls += 1
            return OcrResult("1,242", ["1,242"], [])

        reader = LocalOcrReader(ocr_fn=_counting_ocr)
        brawl_frame = Image.new("RGB", (1920, 1080), (16, 18, 22))
        self.assertIsNone(extract_unspent_souls_from_hud(brawl_frame, reader))
        self.assertEqual(ocr_calls, 0)

        # Frame WITH a teal Deadlock Soul-Flame cluster invokes OCR and parses $1,242 cleanly
        shop_frame = Image.new("RGB", (1920, 1080), (16, 18, 22))
        ImageDraw.Draw(shop_frame).rectangle((60, 840, 74, 864), fill=(92, 232, 200))
        self.assertEqual(extract_unspent_souls_from_hud(shop_frame, reader), 1242)
        self.assertGreaterEqual(ocr_calls, 1)

    def test_clock_reset_rejects_midgame_29m_glitch_and_auto_switches_hero_on_new_match(self) -> None:
        from deadlock import live_overlay

        assets = _make_synthetic_assets()
        catalog = build_shop_catalog(assets)
        tracker = MatchStateTracker()

        # 1. Establish late-game match at 29:10 with 4 owned items and 29k median lobby souls
        st_29 = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=1825,
            match_time_s=29 * 60 + 10.0,
            clock_parsed=True,
            souls_parsed=True,
            lobby_median_souls=29000,
            owned_item_ids={1002, 1003, 1006, 1008},
        )
        s0, reset0 = tracker.apply_scan(st_29, catalog, now_monotonic=100.0)
        self.assertFalse(reset0)
        self.assertEqual(s0.owned_item_ids, {1002, 1003, 1006, 1008})

        # Two consecutive 29:32 -> 20:32 / 20:34 OCR glitches (even if 3rd frame misses lobby souls):
        # MUST NOT wipe owned_item_ids or reset the clock!
        for idx, (clk_s, med_souls, ts) in enumerate(
            ((20 * 60 + 32.0, 29200, 122.0), (20 * 60 + 34.0, 29400, 124.0), (20 * 60 + 36.0, None, 126.0))
        ):
            glitch = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1825,
                match_time_s=clk_s,
                clock_parsed=True,
                souls_parsed=True,
                lobby_median_souls=med_souls,
                owned_item_ids=set(),
            )
            sg, rg = tracker.apply_scan(glitch, catalog, now_monotonic=ts)
            self.assertFalse(rg, f"False clock reset on glitch frame {idx}")
            self.assertEqual(sg.owned_item_ids, {1002, 1003, 1006, 1008})
            self.assertGreaterEqual(sg.match_time_s, 29 * 60 + 10.0)

        # Genuine new match at 00:11 with low souls resets immediately!
        new_match = LiveHudState(
            hero_id=77,
            hero_name="Apollo",
            unspent_souls=0,
            match_time_s=11.0,
            clock_parsed=True,
            souls_parsed=True,
            lobby_median_souls=1200,
            owned_item_ids=set(),
        )
        sn, rn = tracker.apply_scan(new_match, catalog, now_monotonic=150.0)
        self.assertTrue(rn)
        self.assertEqual(sn.match_time_s, 11.0)
        self.assertEqual(sn.owned_item_ids, set())

        # 2. run_live_hud auto-switches hero + resets owned items when bold top-bar hero changes across matches
        with tempfile.TemporaryDirectory() as tmp:
            assets2 = _make_synthetic_assets(Path(tmp) / "icons")
            stats2 = _make_hero_stats()
            real_sleep = time.sleep
            blank_f = Image.new("RGB", (1920, 1080), (18, 20, 24))

            class _ApiSw:
                def get_assets(self):
                    return assets2

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats2, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            scan_idx = {"n": 0, "f8": False, "sent_second": False, "ticks": 0}
            seen_heroes: list[tuple[int | None, str, set[int]]] = []

            class _OcrSw:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    scan_idx["n"] += 1
                    if on_pending is not None:
                        on_pending()
                    if scan_idx["n"] == 1:
                        # Match 1 (Street Brawl): no clock, hero Silver (80)
                        out = [
                            OcrResult("", [], []),
                            OcrResult("1,200", ["1,200"], []),
                            OcrResult("Silver 2/1/3", ["Silver 2/1/3"], []),
                            OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                        ]
                    else:
                        # Match 2 (6v6): 00:11 clock, hero switched to Apollo (77)!
                        out = [
                            OcrResult("00:11", ["00:11"], []),
                            OcrResult("0", ["0"], []),
                            OcrResult("Apollo 0/0/0", ["Apollo 0/0/0"], []),
                            OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                        ]
                    if len(imgs) > 4:
                        out.append(OcrResult("Silver" if scan_idx["n"] == 1 else "Apollo", [], []))
                    return out

                def close(self) -> None:
                    pass

            class _OvSw:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False
                    self.show_count = 0

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True
                    self.show_count += 1

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            ov_sw = _OvSw()
            real_rec = live_overlay.recommend_items

            def _spy_rec_sw(st: LiveHudState, *a, **kw):
                seen_heroes.append((st.hero_id, st.hero_name, set(st.owned_item_ids)))
                return real_rec(st, *a, **kw)

            def _fake_topbar(self_m, _img, _pmap):
                if scan_idx["n"] <= 1:
                    return (80, "Silver", 0.30, 0.91)
                return (77, "Apollo", 0.33, 0.90)

            def _fake_ll(self_m, _img, **_kw):
                return {1006} if scan_idx["n"] <= 1 else set()

            def _key_sw(vk: int) -> bool:
                if vk == 0x09:
                    return True
                if vk == 0x77:
                    return scan_idx["f8"]
                return False

            def _sleep_sw(_s: float) -> None:
                scan_idx["ticks"] += 1
                if len(seen_heroes) == 1 and not scan_idx["sent_second"]:
                    scan_idx["sent_second"] = True
                    scan_idx["f8"] = True
                elif scan_idx["f8"]:
                    scan_idx["f8"] = False
                if len(seen_heroes) >= 2 or scan_idx["ticks"] >= 60:
                    raise KeyboardInterrupt()
                real_sleep(0.01)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=ov_sw),
                patch.object(live_overlay, "FastScreenGrabber", return_value=MagicMock(grab=lambda **_k: blank_f)),
                patch.object(live_overlay, "LocalOcrReader", return_value=_OcrSw()),
                patch.object(IconCatalogMatcher, "detect_local_topbar_hero", _fake_topbar),
                patch.object(IconCatalogMatcher, "scan_lower_left_items", _fake_ll),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_rec_sw),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=_key_sw),
                patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_sw),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(hero_arg=None, hold_ms=0, cooldown_s=0.0, shop_guide=False, api_client=_ApiSw())

            self.assertEqual(len(seen_heroes), 2)
            self.assertEqual(seen_heroes[0], (80, "Silver", {1006}))
            self.assertEqual(seen_heroes[1], (77, "Apollo", set()))

    def test_shop_guide_simultaneous_rank1_tab_callout_and_hover_blur_suppression(self) -> None:
        from PIL import ImageFilter
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])
            opt1_spirit = RecommendedItem(
                item_id=1002,
                name="Tankbuster",
                slot_type="spirit",
                tier=3,
                base_cost=3200,
                effective_cost=2400,
                is_active=False,
                upgrades_from_name="Mystic Burst",
                why="Big burst.",
                score=94.0,
                affordable_now=False,
                buy_prob_pct=48.0,
                patch_win_rate_pct=55.0,
                option_tag="SAVE +800",
            )
            opt2_vit = RecommendedItem(
                item_id=1006,
                name="Healbane",
                slot_type="vitality",
                tier=2,
                base_cost=1600,
                effective_cost=1600,
                is_active=False,
                upgrades_from_name=None,
                why="Anti-heal.",
                score=86.0,
                affordable_now=True,
                buy_prob_pct=31.0,
                patch_win_rate_pct=52.0,
                option_tag="SPEND NOW",
            )
            st_shop = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1600,
                match_time_s=18 * 60.0,
                incoming_weapon_pct=52.0,
                incoming_spirit_pct=48.0,
                owned_item_ids={1001},
            )
            rec = LiveRecommendation(
                state=st_shop,
                buy_now=opt1_spirit,
                next_up=opt2_vit,
                pulse="Mid · Bank 1,600",
                spend_now=opt2_vit,
                options=[opt1_spirit, opt2_vit],
                model_source="Patch ML",
            )
            tab_boxes = {
                "weapon": (575, 394, 635, 469),
                "vitality": (575, 477, 635, 677),
                "spirit": (575, 685, 635, 760),
            }
            det_vit = live_overlay.ShopUiDetection(
                is_open=True,
                tab_boxes=tab_boxes,
                active_tab="vitality",
                grid_box=(637, 18, 1772, 1010),
                h_scale=1.0,
            )

            # 1. Sharp GREEN tab with #2 Healbane visible -> simultaneously highlights #2 card + #1 PURPLE bookmark tab!
            sharp_f = Image.new("RGB", (1920, 1080), (16, 20, 22))
            with Image.open(assets["item_icon_paths"][1006]) as ic_hb:
                sharp_f.paste(ic_hb.convert("RGB").resize((70, 70), Image.Resampling.BILINEAR), (1160, 160))
            plan = live_overlay.plan_shop_guide(det_vit, rec, matcher, sharp_f, pinned_option_index=0)
            self.assertEqual(plan.mode, "items")
            self.assertIsNotNone(plan.alt_tab_item)
            assert plan.alt_tab_item is not None
            self.assertEqual(plan.alt_tab_item.item_id, 1002)
            self.assertEqual(plan.alt_tab_box, tab_boxes["spirit"])

            lay: dict = {}
            rend = live_overlay.render_shop_guide_overlay(plan, monitor_rect=(0, 0, 1920, 1080), out_layout=lay)
            self.assertIsNotNone(rend)
            pill_by_id = {p["id"]: p for p in lay["pills"]}
            self.assertIn("shop_item_primary", pill_by_id)
            self.assertIn("shop_alt_tab", pill_by_id)
            self.assertIn("BUY #2", pill_by_id["shop_item_primary"]["text"])
            self.assertIn("CLICK PURPLE", pill_by_id["shop_alt_tab"]["text"])
            self.assertIn("#1 Tankbuster", pill_by_id["shop_alt_tab"]["text"])
            for p in lay["pills"]:
                bx0, by0, bx1, by1 = p["box"]
                ix0, iy0, ix1, iy1 = p["ink_box"]
                self.assertLessEqual(abs((ix0 + ix1) / 2.0 - (bx0 + bx1) / 2.0), 2.0)
                self.assertLessEqual(abs((iy0 + iy1) / 2.0 - (by0 + by1) / 2.0), 2.0)

            # 2. Gaussian-blurred tab-hover preview (`0027` style): detected cleanly, redirects cross-tab to `mode="tab"`
            #    and suppresses bogus same-tab `tier_hint`!
            blur_hdr = Image.new("RGB", (1920, 1080), (42, 46, 52))
            bd = ImageDraw.Draw(blur_hdr)
            for x_bar in range(660, 1140, 48):
                bd.rectangle((x_bar, 32, x_bar + 20, 130), fill=(120, 128, 136))
            blur_hdr = blur_hdr.filter(ImageFilter.GaussianBlur(radius=10))
            self.assertTrue(live_overlay._is_shop_header_hover_blurred(blur_hdr, det_vit.grid_box, 1.0))

            plan_blur_cross = live_overlay.plan_shop_guide(det_vit, rec, matcher, blur_hdr, pinned_option_index=0)
            self.assertEqual(plan_blur_cross.mode, "tab")
            self.assertEqual(plan_blur_cross.tab_box, tab_boxes["spirit"])

            det_spirit = live_overlay.ShopUiDetection(
                is_open=True,
                tab_boxes=tab_boxes,
                active_tab="spirit",
                grid_box=(637, 18, 1772, 1010),
                h_scale=1.0,
            )
            plan_blur_same = live_overlay.plan_shop_guide(det_spirit, rec, matcher, blur_hdr, pinned_option_index=0)
            self.assertEqual(plan_blur_same.mode, "none")

    def test_peak_flame_ignores_to_next_arc_own_ghost_hud_and_sold_item_reconciliation(self) -> None:
        from deadlock.tab_vision import _extract_souls_flame_digit_crops

        # 1. Peak-column Soul-Flame anchor ignores 8px-tall `TO NEXT` teal text at x=50..88, y=863
        #    and locks onto the 28px-tall `$` Soul-Flame at x=92..106, y=890 (zero `$` prefix bleed!)
        f_flame = Image.new("RGB", (1920, 1080), (18, 20, 22))
        df = ImageDraw.Draw(f_flame)
        # Simulated 8px-tall `1,907 TO NEXT` teal text at x=50..88, y=860..867
        df.rectangle((50, 860, 88, 867), fill=(92, 232, 200))
        # Simulated 28px-tall `$` Soul-Flame at x=92..106, y=876..903
        df.rectangle((92, 876, 106, 903), fill=(92, 232, 200))
        # Place bright marker pixels strictly inside digits region (x=118..126, y=886..896)
        df.rectangle((118, 886, 126, 896), fill=(92, 232, 200))
        crops = _extract_souls_flame_digit_crops(f_flame)
        self.assertIsNotNone(crops)
        assert crops is not None
        bin_im, raw_im = crops
        # Verify the `$` flame (x<=106) and `TO NEXT` (y<=867) were excluded from raw_im:
        # bin_im has only the digit marker ink (around x=118..126), NOT the 15x28 flame block!
        bin_arr = np.asarray(bin_im, dtype=np.uint8)
        dark_px = int((bin_arr < 128).sum())
        # Marker is 9x11 = 99 src px -> ~891 at 3x; flame would have added 15*28*9 = 3780+ dark px!
        self.assertGreater(dark_px, 400)
        self.assertLess(dark_px, 1600)
        # Raw crop height is ~40*3 = 120px (fy_med - 19 .. fy_med + 21 -> excludes y=863!)
        self.assertLessEqual(raw_im.height, 132)

        # 2. Closed-shop dead/spectating frame (`Respawn in:` at bottom-center, even WITH teammate's
        #    `$SOULS` flame visible as in `0057_24m43s_tab.jpg`) sets `own_hud_visible=False` and
        #    ignores teammate `#LowerLeft` items; open-shop dead frame (top-left `.gShopOpen`
        #    `Respawn in:` banner) sets `shop_open_hud=True` & `own_hud_visible=True` and reads own
        #    `#LowerLeft` + live `$SOULS`!
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            catalog = build_shop_catalog(assets)
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            dead_shop_f = Image.new("RGB", (1920, 1080), (18, 20, 22))
            ds = ImageDraw.Draw(dead_shop_f)
            ds.rectangle((20, 20, 220, 75), fill=(255, 86, 86))  # Top-left `.gShopOpen` `Respawn in:` banner
            ds.rectangle((92, 876, 106, 903), fill=(92, 232, 200))  # Own `$SOULS` teal flame visible!
            with Image.open(assets["item_icon_paths"][1006]) as ic_hb:
                dead_shop_f.paste(ic_hb.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (25, 906))

            ocr_shop_dead = LocalOcrReader(
                ocr_fn=lambda _im: OcrResult("18:43\n1,695\nApollo 5/7/1\nWeapon 80% Spirit 20%", [], [])
            )
            st_shop_dead = extract_hud_state(
                dead_shop_f,
                assets,
                fallback_hero_id=77,
                fallback_hero_name="Apollo",
                matcher=matcher,
                ocr_reader=ocr_shop_dead,
            )
            self.assertTrue(st_shop_dead.is_spectating)
            self.assertTrue(st_shop_dead.shop_open_hud)
            self.assertTrue(st_shop_dead.own_hud_visible)
            self.assertEqual(st_shop_dead.owned_item_ids, {1006})
            self.assertEqual(st_shop_dead.unspent_souls, 1695)

            spec_f = Image.new("RGB", (1920, 1080), (18, 20, 22))
            dsp = ImageDraw.Draw(spec_f)
            dsp.rectangle((760, 865, 960, 915), fill=(255, 86, 86))  # Bottom-center `Respawn in:` banner
            dsp.rectangle((92, 876, 106, 903), fill=(92, 232, 200))  # Spectated teammate's `$SOULS` flame!
            with Image.open(assets["item_icon_paths"][1004]) as ic_tm:
                spec_f.paste(ic_tm.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (25, 947))
            ocr_spec = LocalOcrReader(
                ocr_fn=lambda _im: OcrResult("24:43\n2,658\nWeapon 50% Spirit 50%", [], [])
            )
            st_spec = extract_hud_state(
                spec_f,
                assets,
                fallback_hero_id=77,
                fallback_hero_name="Apollo",
                matcher=matcher,
                ocr_reader=ocr_spec,
            )
            self.assertTrue(st_spec.is_spectating)
            self.assertFalse(st_spec.shop_open_hud)
            self.assertFalse(st_spec.own_hud_visible)
            self.assertEqual(st_spec.owned_item_ids, set())

            # 3. MatchStateTracker preserves an item across 1 missed scan (cooldown occlusion), then drops
            #    sold / dead-phantom items cleanly on the 2nd consecutive authoritative alive `#LowerLeft` miss!
            tracker = MatchStateTracker()
            s1 = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1000,
                match_time_s=1200.0,
                owned_item_ids={1003, 1006, 1008},
                own_hud_visible=True,
            )
            out1, _ = tracker.apply_scan(s1, catalog, now_monotonic=100.0)
            self.assertEqual(out1.owned_item_ids, {1003, 1006, 1008})

            # 1st miss of 1008 (e.g. active cooldown occlusion) -> still preserved!
            s2 = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1100,
                match_time_s=1210.0,
                owned_item_ids={1003, 1006},
                own_hud_visible=True,
            )
            out2, _ = tracker.apply_scan(s2, catalog, now_monotonic=110.0)
            self.assertEqual(out2.owned_item_ids, {1003, 1006, 1008})

            # 2nd consecutive authoritative miss of 1008 (sold!) -> evicted cleanly!
            s3 = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=2700,
                match_time_s=1220.0,
                owned_item_ids={1003, 1006},
                own_hud_visible=True,
            )
            out3, _ = tracker.apply_scan(s3, catalog, now_monotonic=120.0)
            self.assertEqual(out3.owned_item_ids, {1003, 1006})

    def test_cooldown_semicircle_item_recognition_and_occupied_slot_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            catalog = build_shop_catalog(assets)
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            frame = Image.new("RGB", (1920, 1080), (18, 20, 22))
            draw = ImageDraw.Draw(frame)

            cols = (52, 116, 177, 238, 302, 362)
            rows = (974, 1035)
            # Draw empty dark-grey boxes across all 12 lattice slots
            for ry in rows:
                for cx in cols:
                    draw.rectangle((cx - 27, ry - 27, cx + 27, ry + 27), fill=(32, 34, 38), outline=(48, 50, 56))

            # Paste 4 distinct synthetic items with 70%-alpha dark radial cooldown wedges (0.30x brightness)
            # covering 20%, 45%, 65% remaining from 12 o'clock + an arbitrary 180-deg half-circle.
            cd_specs = [
                (1001, cols[0], rows[0], 288.0, 360.0),
                (1005, cols[1], rows[0], 198.0, 360.0),
                (1007, cols[2], rows[0], 126.0, 360.0),
                (1011, cols[3], rows[0], 90.0, 270.0),
            ]
            yy, xx = np.mgrid[0:54, 0:54]
            ang = (np.degrees(np.arctan2(xx - 26.5, -(yy - 26.5))) + 360.0) % 360.0

            for iid, cx, cy, t0, t1 in cd_specs:
                with Image.open(assets["item_icon_paths"][iid]) as raw:
                    arr = np.asarray(raw.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), dtype=np.float32)
                in_wedge = (ang >= t0) & (ang <= t1)
                arr[in_wedge] *= 0.30
                frame.paste(Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)), (cx - 27, cy - 27))

            slot_info: dict[str, int] = {}
            found = matcher.scan_lower_left_items(frame, out_slot_info=slot_info)
            self.assertEqual(found, {1001, 1005, 1007, 1011})
            self.assertEqual(slot_info.get("occupied_slots"), 4)

            # Occupied-slot guard: if 1 of 4 physical slots is temporarily unreadable (e.g. VFX flash),
            # tracker must NOT evict the missing tracked item across 4 consecutive scans.
            tracker = MatchStateTracker()
            tracker.reconcile_owned_items(
                {1001, 1005, 1007, 1011},
                catalog,
                authoritative_full_tray=True,
                max_misses=2,
                occupied_slots=4,
            )
            for _ in range(4):
                kept = tracker.reconcile_owned_items(
                    {1001, 1005, 1007},
                    catalog,
                    authoritative_full_tray=True,
                    max_misses=2,
                    occupied_slots=4,
                )
                self.assertEqual(kept, {1001, 1005, 1007, 1011})

            # Once the player genuinely sells 1011 (physical occupied slots drop from 4 -> 3),
            # 2 authoritative scans evict it cleanly.
            tracker.reconcile_owned_items(
                {1001, 1005, 1007},
                catalog,
                authoritative_full_tray=True,
                max_misses=2,
                occupied_slots=3,
            )
            after_sell = tracker.reconcile_owned_items(
                {1001, 1005, 1007},
                catalog,
                authoritative_full_tray=True,
                max_misses=2,
                occupied_slots=3,
            )
            self.assertEqual(after_sell, {1001, 1005, 1007})

            # Minor mid-match backward clock OCR glitch (`26:03 -> 23:24`) must stay monotonic.
            st_fwd = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1200,
                match_time_s=26 * 60 + 3.0,
                owned_item_ids={1001, 1003, 1006},
                clock_parsed=True,
            )
            out_fwd, _ = tracker.apply_scan(st_fwd, catalog, now_monotonic=500.0)
            self.assertEqual(out_fwd.match_time_s, 26 * 60 + 3.0)

            st_back = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=1250,
                match_time_s=23 * 60 + 24.0,
                owned_item_ids={1001, 1003, 1006},
                clock_parsed=True,
            )
            out_back, reset_flag = tracker.apply_scan(st_back, catalog, now_monotonic=521.0)
            self.assertFalse(reset_flag)
            self.assertGreaterEqual(out_back.match_time_s, 26 * 60 + 24.0)

    def test_levelup_vfx_does_not_hijack_locked_hero_and_coral_spend_flash_souls(self) -> None:
        from deadlock import live_overlay
        from deadlock.tab_vision import (
            _FRIENDLY_TOPBAR_OFFSETS_1080,
            _extract_souls_flame_digit_crops,
            _reconcile_flame_souls_reads,
        )

        # 1. Coral-red spend-flash `#FF5656` `$SOULS` digits (`#0113` regression) + suffix recovery (`#0114`)
        f_red = Image.new("RGB", (1920, 1080), (18, 20, 22))
        dr = ImageDraw.Draw(f_red)
        # 28px teal `$` Soul-Flame at x=92..106, y=876..903 + faint 1px anti-aliased edge at x=107
        dr.rectangle((92, 876, 106, 903), fill=(92, 232, 200))
        dr.rectangle((107, 882, 107, 898), fill=(55, 130, 120))
        # Coral-red `#FF5656` spend-flash digit block at x=116..126, y=884..896
        dr.rectangle((116, 884, 126, 896), fill=(245, 86, 86))
        crops_red = _extract_souls_flame_digit_crops(f_red)
        self.assertIsNotNone(crops_red)
        assert crops_red is not None
        bin_arr = np.asarray(crops_red[0], dtype=np.uint8)
        dark_px = int((bin_arr < 128).sum())
        # Coral-red 11x13 block -> ~1287 dark px at 3x; teal flame edge excluded cleanly
        self.assertGreater(dark_px, 600)
        self.assertLess(dark_px, 2200)
        self.assertEqual(_reconcile_flame_souls_reads(564, 7564), 7564)
        self.assertEqual(_reconcile_flame_souls_reads(7562, 17562), 7562)
        self.assertEqual(_reconcile_flame_souls_reads(None, 7562), 7562)

        # 2. `is_hero_on_friendly_topbar` detects a hero portrait on friendly Top Bar and rejects absent heroes
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            hdir = Path(tmp) / "hero_cards"
            hdir.mkdir()
            h_paths: dict[int, str] = {}
            for hid, bg, fg in ((77, (220, 60, 50), (245, 220, 70)), (7, (50, 80, 220), (80, 230, 210))):
                card = Image.new("RGBA", (64, 64), (*bg, 255))
                dc = ImageDraw.Draw(card)
                if hid == 77:
                    dc.polygon([(8, 56), (32, 8), (56, 56)], fill=(*fg, 255))
                else:
                    dc.ellipse((10, 10, 54, 54), fill=(*fg, 255))
                p = hdir / f"{hid}.png"
                card.save(p)
                h_paths[hid] = str(p)
            assets["heroes_by_id"][7] = {"id": 7, "name": "Wraith", "in_development": False, "disabled": False}
            assets["heroes_by_name"]["wraith"] = assets["heroes_by_id"][7]
            assets["hero_icon_paths"] = dict(h_paths)
            assets["hero_card_paths"] = dict(h_paths)

            matcher = IconCatalogMatcher(
                item_icon_paths=assets["item_icon_paths"],
                hero_icon_paths=h_paths,
                hero_card_paths=h_paths,
            )
            playable_map = {77: "Apollo", 7: "Wraith"}
            tb_frame = Image.new("RGB", (1920, 1080), (20, 22, 26))
            cx_slot4 = int(round(960.0 + _FRIENDLY_TOPBAR_OFFSETS_1080[4]))
            with Image.open(h_paths[77]) as h77:
                tb_frame.paste(h77.convert("RGB").resize((70, 81), Image.Resampling.BILINEAR), (cx_slot4 - 35, 3))
            self.assertTrue(matcher.is_hero_on_friendly_topbar(tb_frame, 77, playable_map))
            self.assertFalse(matcher.is_hero_on_friendly_topbar(tb_frame, 7, playable_map))

            # 3. Mid-match level-up golden VFX lighting up teammate Wraith at 03:33 (<240s) MUST NOT
            #    hijack locked Apollo (77) while Apollo is still on the friendly Top Bar (`#0019` regression)!
            real_sleep = time.sleep
            stats_ok = {1001: {"matches": 120, "wins": 67}, 1006: {"matches": 100, "wins": 54}}
            scan_state = {"n": 0, "f8": False, "sent_second": False, "ticks": 0}
            seen_heroes: list[tuple[int | None, str]] = []

            class _ApiKeep:
                def get_assets(self, **_kw):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_patch_model_data(self, _hid, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats_ok, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _OcrKeep:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    scan_state["n"] += 1
                    if on_pending is not None:
                        on_pending()
                    clk_s = "02:32" if scan_state["n"] == 1 else "03:33"
                    out = [
                        OcrResult(f"{clk_s} 11.0k 11.0k", [f"{clk_s} 11.0k 11.0k"], []),
                        OcrResult("510", ["510"], []),
                        OcrResult("Apollo 0/0/0", ["Apollo 0/0/0"], []),
                        OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                    ]
                    if len(imgs) > 4:
                        out.append(OcrResult("Apollo", ["Apollo"], []))
                    return out

                def close(self) -> None:
                    pass

            class _OvKeep:
                visible = False
                is_animating = False
                is_fading_out = False

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            real_rec = live_overlay.recommend_items

            def _spy_rec_keep(st: LiveHudState, *a, **kw):
                seen_heroes.append((st.hero_id, st.hero_name))
                return real_rec(st, *a, **kw)

            def _fake_topbar_vfx(self_m, _img, _pmap):
                if scan_state["n"] <= 1:
                    return (77, "Apollo", 0.378, 0.90)
                # Level-up golden beam flashes behind adjacent teammate Wraith!
                return (7, "Wraith", 0.333, 0.91)

            def _key_keep(vk: int) -> bool:
                if vk == 0x09:
                    return True
                if vk == 0x77:
                    return scan_state["f8"]
                return False

            def _sleep_keep(_s: float) -> None:
                scan_state["ticks"] += 1
                if len(seen_heroes) == 1 and not scan_state["sent_second"]:
                    scan_state["sent_second"] = True
                    scan_state["f8"] = True
                elif scan_state["f8"]:
                    scan_state["f8"] = False
                if len(seen_heroes) >= 2 or scan_state["ticks"] >= 60:
                    raise KeyboardInterrupt()
                real_sleep(0.01)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=_OvKeep()),
                patch.object(live_overlay, "FastScreenGrabber", return_value=MagicMock(grab=lambda **_k: tb_frame)),
                patch.object(live_overlay, "LocalOcrReader", return_value=_OcrKeep()),
                patch.object(IconCatalogMatcher, "detect_local_topbar_hero", _fake_topbar_vfx),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_rec_keep),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=_key_keep),
                patch.object(live_overlay, "_is_os_cursor_visible", return_value=(True, 0, 0)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_keep),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(hero_arg=None, hold_ms=0, cooldown_s=0.0, shop_guide=False, api_client=_ApiKeep())

            self.assertEqual(len(seen_heroes), 2)
            self.assertEqual(seen_heroes[0], (77, "Apollo"))
            self.assertEqual(seen_heroes[1], (77, "Apollo"))

    def test_combat_mini_pill_optical_centering_and_shop_guide_avoid_rect(self) -> None:
        from deadlock import cli, live_overlay
        from deadlock.live_overlay import (
            CARD_SIZE,
            MINI_PILL_SIZE,
            ShopGuidePlan,
            combat_mini_pill_screen_pos,
            render_combat_mini_pill,
            render_shop_guide_overlay,
            shop_left_card_screen_rect,
        )

        # CLI `--no-combat-pill` default & opt-out
        p_def = cli.build_parser().parse_args(["live-hud"])
        self.assertFalse(p_def.no_combat_pill)
        p_off = cli.build_parser().parse_args(["live-hud", "--no-combat-pill"])
        self.assertTrue(p_off.no_combat_pill)

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            catalog = build_shop_catalog(assets)
            stats = _make_hero_stats()

            # 1. Combat Mini-Pill in SAVE +X and BUY NOW states (+ pinned option #2) with <= 2.0 px optical lint
            st_save = LiveHudState(hero_id=77, hero_name="Apollo", unspent_souls=400, match_time_s=600.0)
            rec_save = recommend_items(st_save, assets, hero_item_stats=stats, catalog=catalog)
            st_buy = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=max(3600, rec_save.buy_now.effective_cost + 400),
                match_time_s=620.0,
            )
            rec_buy = recommend_items(st_buy, assets, hero_item_stats=stats, catalog=catalog)

            for rec, pin_idx, exp_prefix in (
                (rec_save, 0, "SAVE +"),
                (rec_buy, 0, "BUY NOW"),
                (rec_buy, 1, "BUY NOW"),
            ):
                lay: dict = {}
                pill_img = render_combat_mini_pill(
                    rec, assets, pinned_option_index=pin_idx, out_layout=lay
                )
                self.assertEqual(pill_img.size, MINI_PILL_SIZE)
                self.assertTrue(str(lay["status_text"]).startswith(exp_prefix))
                self.assertGreaterEqual(len(lay["pills"]), 1)
                self.assertTrue(any(p["id"] == "mini_status" for p in lay["pills"]))
                for pinfo in lay["pills"]:
                    bx0, by0, bx1, by1 = pinfo["box"]
                    ix0, iy0, ix1, iy1 = pinfo["ink_box"]
                    dx = abs(0.5 * (ix0 + ix1) - 0.5 * (bx0 + bx1))
                    dy = abs(0.5 * (iy0 + iy1) - 0.5 * (by0 + by1))
                    self.assertLessEqual(dx, 2.0, f"Horizontal optical drift {dx:.2f}px > 2px for {pinfo['id']}")
                    self.assertLessEqual(dy, 2.0, f"Vertical optical drift {dy:.2f}px > 2px for {pinfo['id']}")

            # Verify screen placement helpers stay clear of top-bar portraits & shop tabs on 1080p
            mon = (0, 0, 1920, 1080)
            px, py = combat_mini_pill_screen_pos(mon)
            self.assertLessEqual(px + MINI_PILL_SIZE[0], 340)
            self.assertLessEqual(py + MINI_PILL_SIZE[1], 88)
            left_rect = shop_left_card_screen_rect(mon, CARD_SIZE)
            self.assertEqual(left_rect, (16, 114, 316, 308))
            wide_avoid = (20, 114, 476, 490)

            # 2. Collision-free render_shop_guide_overlay with both compact left_rect & wider avoid_rect
            opt0 = rec_buy.options[0]
            opt1 = rec_buy.options[1] if len(rec_buy.options) > 1 else rec_buy.buy_now
            for tab_box in ((575, 266, 635, 341), (575, 349, 635, 424)):
                # Mode A ("tab"): zero intersection with compact left_rect and wide_avoid
                plan_a = ShopGuidePlan(
                    mode="tab",
                    primary_item=opt0,
                    secondary_item=opt1,
                    primary_rank=1,
                    secondary_rank=2,
                    tab_box=tab_box,
                )
                for av_box in (left_rect, wide_avoid):
                    lay_a: dict = {}
                    res_a = render_shop_guide_overlay(plan_a, monitor_rect=mon, avoid_rect=av_box, out_layout=lay_a)
                    self.assertIsNotNone(res_a)
                    img_a, ax, ay = res_a
                    ov_box_a = (ax, ay, ax + img_a.width, ay + img_a.height)
                    self.assertFalse(
                        live_overlay._rects_overlap(ov_box_a, av_box, pad=0),
                        f"Mode A overlay {ov_box_a} overlapped avoid_rect {av_box}",
                    )

                # Mode B ("items") with simultaneous #1 alt_tab_item: zero overlap with compact left_rect,
                # and vertical deflection below wide_avoid[3] when a wide box intersects the tab callout
                plan_b = ShopGuidePlan(
                    mode="items",
                    primary_item=opt1,
                    primary_rank=2,
                    item_boxes={opt1.item_id: (720, 290, 815, 395)},
                    alt_tab_item=opt0,
                    alt_tab_box=tab_box,
                )
                for av_box, expect_deflect in ((left_rect, False), (wide_avoid, True)):
                    lay_b: dict = {}
                    res_b = render_shop_guide_overlay(plan_b, monitor_rect=mon, avoid_rect=av_box, out_layout=lay_b)
                    self.assertIsNotNone(res_b)
                    alt_pills = [p for p in lay_b["pills"] if p["id"] == "shop_alt_tab"]
                    self.assertEqual(len(alt_pills), 1)
                    _img_b, bx, by = res_b
                    pbx0, pby0, pbx1, pby1 = alt_pills[0]["box"]
                    alt_screen = (int(bx + pbx0), int(by + pby0), int(bx + pbx1), int(by + pby1))
                    self.assertFalse(
                        live_overlay._rects_overlap(alt_screen, av_box, pad=0),
                        f"Mode B alt pill {alt_screen} overlapped avoid_rect {av_box}",
                    )
                    if expect_deflect:
                        self.assertGreaterEqual(alt_screen[1], av_box[3])

    def test_combat_souls_strip_poll_accuracy_short_circuit_and_dead_guard(self) -> None:
        from deadlock.tab_vision import combat_souls_capture_region, extract_combat_souls_poll

        mon = (0, 0, 1920, 1080)
        cap = combat_souls_capture_region(mon)
        self.assertEqual(cap, (40, 812, 1156, 152))

        def _make_combat_frame(tag_x: int = 124, *, dead_banner: bool = False) -> Image.Image:
            im = Image.new("RGB", (1920, 1080), (16, 18, 20))
            dr = ImageDraw.Draw(im)
            # Draw teal Soul-Flame glyph at x=90..102, y=858..886 (tall 29px column)
            dr.rectangle((90, 858, 102, 886), fill=(60, 232, 202))
            # Draw distinct white digit bars so changing tag_x changes the 48x16 signature
            dr.rectangle((tag_x, 862, tag_x + 42, 882), fill=(235, 240, 238))
            if dead_banner:
                # Draw coral-red `#FF5656` bottom-center `#respawn_timer` banner (0.38..0.62, 0.77..0.89)
                dr.rectangle((820, 860, 1080, 930), fill=(255, 86, 86))
            return im

        ocr_calls = {"n": 0, "val": "1,450"}

        class _CountOcr:
            available = True

            def read_images(self, imgs, *, on_pending=None):
                ocr_calls["n"] += 1
                if on_pending is not None:
                    on_pending()
                return [OcrResult(ocr_calls["val"], [ocr_calls["val"]], []) for _ in imgs]

        ocr = _CountOcr()

        # 1. Exact sub-strip poll reads 1,450 with 1 OCR batch
        f1 = _make_combat_frame(tag_x=124)
        strip1 = f1.crop((cap[0], cap[1], cap[0] + cap[2], cap[1] + cap[3]))
        v1, sig1, dead1 = extract_combat_souls_poll(strip1, mon, ocr)
        self.assertFalse(dead1)
        self.assertEqual(v1, 1450)
        self.assertIsNotNone(sig1)
        self.assertEqual(ocr_calls["n"], 1)

        # 2. Unchanged pixels short-circuit with ZERO OCR calls
        v2, sig2, dead2 = extract_combat_souls_poll(strip1, mon, ocr, prev_sig=sig1, prev_souls=v1)
        self.assertFalse(dead2)
        self.assertEqual(v2, 1450)
        self.assertEqual(ocr_calls["n"], 1)

        # 3. Full-monitor frame auto-crops cleanly & triggers OCR when digits change
        ocr_calls["val"] = "3,250"
        f2 = _make_combat_frame(tag_x=180)
        v3, sig3, dead3 = extract_combat_souls_poll(f2, mon, ocr, prev_sig=sig2, prev_souls=v2)
        self.assertFalse(dead3)
        self.assertEqual(v3, 3250)
        self.assertEqual(ocr_calls["n"], 2)

        # 4. Dead/spectating coral-red `#respawn_timer` banner rejects teammate souls with 0 OCR calls
        ocr_calls["val"] = "9,999"
        f_dead = _make_combat_frame(tag_x=210, dead_banner=True)
        strip_dead = f_dead.crop((cap[0], cap[1], cap[0] + cap[2], cap[1] + cap[3]))
        vd, sigd, is_dead = extract_combat_souls_poll(strip_dead, mon, ocr, prev_sig=sig3, prev_souls=v3)
        self.assertTrue(is_dead)
        self.assertIsNone(vd)
        self.assertEqual(ocr_calls["n"], 2)

    def test_smart_dock_shop_left_and_combat_mini_pill_end_to_end_lifecycle(self) -> None:
        from deadlock import live_overlay

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            real_sleep = time.sleep

            # Combat frames with teal Soul-Flame + distinct digit shapes (400 vs 3,600)
            def _make_frame(*, shop_open: bool, digit_x: int) -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (18, 20, 22))
                dr = ImageDraw.Draw(im)
                dr.rectangle((90, 858, 102, 886), fill=(60, 232, 202))
                dr.rectangle((digit_x, 862, digit_x + 48, 882), fill=(235, 240, 238))
                if shop_open:
                    dr.rectangle((560, 140, 625, 215), fill=(228, 178, 12))
                    dr.rectangle((560, 223, 625, 298), fill=(165, 206, 60))
                    dr.rectangle((560, 306, 625, 381), fill=(184, 102, 222))
                return im

            f_combat_low = _make_frame(shop_open=False, digit_x=122)
            f_combat_rich = _make_frame(shop_open=False, digit_x=184)
            f_shop_rich = _make_frame(shop_open=True, digit_x=184)

            class _ApiSmart:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            sim = {
                "stage": "tab_initial",
                "tab": True,
                "cursor": False,
                "f9": False,
                "fg": True,
                "souls_txt": "400",
                "ticks": 0,
            }

            class _OcrSmart:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    if len(imgs) == 2:
                        # Combat or shop flame `$SOULS` pair
                        return [
                            OcrResult(sim["souls_txt"], [sim["souls_txt"]], []),
                            OcrResult(sim["souls_txt"], [sim["souls_txt"]], []),
                        ]
                    return [
                        OcrResult("12:00 72.0k 70.0k", ["12:00 72.0k 70.0k"], []),
                        OcrResult(sim["souls_txt"], [sim["souls_txt"]], []),
                        OcrResult("Apollo 3/1/4", ["Apollo 3/1/4"], []),
                        OcrResult("Weapon 60% Spirit 40%", ["Weapon 60% Spirit 40%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _GrabSmart:
                def __init__(self) -> None:
                    self.regions: list[tuple | None] = []

                def grab(self, *, region=None):
                    self.regions.append(region)
                    if sim["stage"] in ("shop_open",):
                        return f_shop_rich
                    if sim["souls_txt"] == "3,600":
                        if region is not None and region[3] < 300:
                            return f_combat_rich.crop(
                                (region[0], region[1], region[0] + region[2], region[1] + region[3])
                            )
                        return f_combat_rich
                    return f_combat_low

                def close(self) -> None:
                    pass

            class _CardSmart:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False
                    self.anchor = "shop_left"
                    self.anchor_history: list[str] = []
                    self.show_anchors: list[str] = []

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def set_anchor(self, anchor: str) -> None:
                    self.anchor = anchor
                    self.anchor_history.append(anchor)

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True
                    self.show_anchors.append(self.anchor)

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _ShopSmart:
                def __init__(self) -> None:
                    self.visible = False
                    self.show_calls: list[tuple[int, int, tuple | None]] = []

                def show_at(self, _img: Image.Image, x: int, y: int, *, signature=None) -> None:
                    self.visible = True
                    self.show_calls.append((x, y, signature))

                def hide(self) -> None:
                    self.visible = False

                def close(self) -> None:
                    pass

            class _PillSmart:
                def __init__(self) -> None:
                    self.visible = False
                    self._last_sig = None
                    self.show_events: list[tuple[int, int, tuple | None]] = []
                    self.hide_count = 0
                    self.closed = False

                def show_at(self, _img: Image.Image, x: int, y: int, *, signature=None) -> None:
                    if signature is not None and self.visible and signature == self._last_sig:
                        return
                    self.visible = True
                    self._last_sig = signature
                    self.show_events.append((x, y, signature))

                def hide(self) -> None:
                    if self.visible:
                        self.hide_count += 1
                    self.visible = False
                    self._last_sig = None

                def close(self) -> None:
                    self.closed = True

            card_ov = _CardSmart()
            shop_ov = _ShopSmart()
            pill_ov = _PillSmart()
            grabber = _GrabSmart()
            checked = {
                "combat_save_pill": False,
                "combat_buy_pill": False,
                "shop_left_dock": False,
                "shop_closed_restored_pill": False,
                "f9_muted_pill": False,
            }

            def _key_smart(vk: int) -> bool:
                if vk == 0x09:
                    return sim["tab"]
                if vk == 0x78:  # F9
                    return sim["f9"]
                return False

            def _sleep_smart(_s: float) -> None:
                sim["ticks"] += 1
                st = sim["stage"]
                if st == "tab_initial" and len(card_ov.show_anchors) >= 1:
                    # Release TAB -> enters combat with 400 souls -> SAVE pill must appear!
                    sim["tab"] = False
                    sim["stage"] = "combat_save"
                elif st == "combat_save" and pill_ov.visible and len(pill_ov.show_events) >= 1:
                    # Verify SAVE pill (signature[1] == affordable_now == False), then farm to 3,600!
                    sig = pill_ov.show_events[-1][2]
                    if sig is not None and sig[1] is False:
                        checked["combat_save_pill"] = True
                        sim["souls_txt"] = "3,600"
                        sim["stage"] = "combat_poll_rich"
                elif st == "combat_poll_rich" and pill_ov.visible:
                    sig = pill_ov.show_events[-1][2]
                    if sig is not None and sig[1] is True:
                        checked["combat_buy_pill"] = True
                        # Open Shop -> full card docks at "shop_left", pill hides!
                        sim["cursor"] = True
                        sim["stage"] = "shop_open"
                elif st == "shop_open" and shop_ov.visible and card_ov.visible and card_ov.anchor == "shop_left":
                    if not pill_ov.visible:
                        checked["shop_left_dock"] = True
                        # Close Shop -> left card hides in 0ms, unified-left anchor stays "shop_left", pill returns!
                        sim["cursor"] = False
                        sim["stage"] = "shop_closed"
                elif st == "shop_closed" and (not card_ov.visible) and card_ov.anchor == "top_left" and pill_ov.visible:
                    checked["shop_closed_restored_pill"] = True
                    # Press F9 -> hides & mutes pill
                    sim["f9"] = True
                    sim["stage"] = "f9_pressed"
                elif st == "f9_pressed":
                    sim["f9"] = False
                    sim["stage"] = "f9_wait"
                elif st == "f9_wait" and not pill_ov.visible:
                    checked["f9_muted_pill"] = True
                    # Alt-Tab away and exit cleanly
                    sim["fg"] = False
                    raise KeyboardInterrupt()
                if sim["ticks"] >= 220:
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=card_ov),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=shop_ov),
                patch.object(live_overlay, "CombatPillOverlay", return_value=pill_ov),
                patch.object(live_overlay, "FastScreenGrabber", return_value=grabber),
                patch.object(live_overlay, "LocalOcrReader", return_value=_OcrSmart()),
                patch.object(live_overlay, "_is_deadlock_foreground", side_effect=lambda: sim["fg"]),
                patch.object(live_overlay, "_is_key_down", side_effect=_key_smart),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim["cursor"], 500, 500)),
                patch.object(live_overlay, "_get_target_monitor_rect", return_value=(0, 0, 1920, 1080)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_smart),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo",
                    hold_ms=0,
                    cooldown_s=0.0,
                    shop_guide=True,
                    combat_pill=True,
                    combat_poll_s=0.05,
                    api_client=_ApiSmart(),
                )

            self.assertEqual(card_ov.show_anchors[0], "top_left")
            self.assertIn("shop_left", card_ov.show_anchors)
            self.assertTrue(checked["combat_save_pill"], "Combat SAVE mini-pill did not appear after TAB release")
            self.assertTrue(checked["combat_buy_pill"], "Combat ROI poll did not flip mini-pill SAVE -> BUY NOW")
            self.assertTrue(checked["shop_left_dock"], "Shop open did not left-dock full card and hide mini-pill")
            self.assertTrue(checked["shop_closed_restored_pill"], "Shop close did not hide left card and restore pill")
            self.assertTrue(checked["f9_muted_pill"], "F9 did not mute & hide mini-pill")
            self.assertTrue(pill_ov.closed)
            # Confirm combat poll grabbed the compact 152px bottom strip instead of full 1080p!
            self.assertTrue(any(r is not None and r == (40, 812, 1156, 152) for r in grabber.regions))

    def test_session_034942_fixes_clock_minimap_cooldown_hover_zoom_kda_and_respawn(self) -> None:
        from deadlock import live_overlay
        from deadlock.tab_vision import _parse_isolated_clock_ocr

        # 1. Clock AM/PM rejection (`Updated ... 9:18 PM`), lookalike recovery, and early-lane fallback
        self.assertIsNone(parse_match_clock_s("Updated: Monday, December 7, 2026 9:18 PM"))
        self.assertIsNone(parse_match_clock_s("Build updated 11:45 am"))
        self.assertEqual(parse_match_clock_s("0:12"), 12.0)
        self.assertEqual(_parse_isolated_clock_ocr("24:i7"), 24 * 60 + 17.0)
        self.assertEqual(_parse_isolated_clock_ocr("28:s3"), 28 * 60 + 53.0)

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            catalog = build_shop_catalog(assets)
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            # Early-lane unparsed clock fallback infers early lane (~90s) instead of 12:00 mid-game
            tr_early = MatchStateTracker()
            st_early = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=600,
                match_time_s=720.0,
                clock_parsed=False,
                souls_parsed=True,
                owned_item_ids=set(),
            )
            st_early, _ = tr_early.apply_scan(st_early, catalog, now_monotonic=10.0)
            self.assertLessEqual(st_early.match_time_s, 120.0)

            tr_med = MatchStateTracker()
            st_med = LiveHudState(
                hero_id=77,
                hero_name="Apollo",
                unspent_souls=800,
                match_time_s=720.0,
                clock_parsed=False,
                lobby_median_souls=1500,
            )
            st_med, _ = tr_med.apply_scan(st_med, catalog, now_monotonic=10.0)
            self.assertAlmostEqual(st_med.match_time_s, 90.0, delta=1.0)

            # 2. Minimap orange lanes (`y = 0.62..0.85`) must NEVER pollute Incoming Damage split
            im_map = Image.new("RGB", (1920, 1080), (18, 20, 22))
            ImageDraw.Draw(im_map).rectangle((1550, 680, 1880, 920), fill=(229, 139, 58))
            wp_m, sp_m, px_m = extract_incoming_damage_split(im_map)
            self.assertEqual((wp_m, sp_m, px_m), (50.0, 50.0, 0))

            # 3. Cooldown-protected reconciliation: physically occupied slot never expires across 35 polls,
            #    then evicts cleanly in 3 polls once the player sells the item (`occupied_slots` drops).
            tr_cd = MatchStateTracker()
            tr_cd.reconcile_owned_items(
                {1001, 1005, 1007, 1011},
                catalog,
                authoritative_full_tray=True,
                max_misses=3,
                occupied_slots=4,
            )
            for _ in range(35):
                kept = tr_cd.reconcile_owned_items(
                    {1001, 1005, 1007},
                    catalog,
                    authoritative_full_tray=True,
                    max_misses=3,
                    occupied_slots=4,
                )
                self.assertIn(1011, kept)
            for step in range(3):
                after = tr_cd.reconcile_owned_items(
                    {1001, 1005, 1007},
                    catalog,
                    authoritative_full_tray=True,
                    max_misses=3,
                    occupied_slots=3,
                )
                if step < 2:
                    self.assertIn(1011, after)
            self.assertEqual(after, {1001, 1005, 1007})

            # 4. Hover-zoomed shop item card (`~92px`, ~1.25x scale) matches via locate_shop_items!
            shop_hover = Image.new("RGB", (1920, 1080), (22, 22, 24))
            with Image.open(assets["item_icon_paths"][1006]) as ic_h:
                shop_hover.paste(ic_h.convert("RGB").resize((92, 92), Image.Resampling.BILINEAR), (960, 260))
            found_z = matcher.locate_shop_items(
                shop_hover, [1006], (635, 30, 1780, 1010), h_scale=1.0
            )
            self.assertIn(1006, found_z)
            zx0, zy0, zx1, zy1, zsim = found_z[1006]
            self.assertGreaterEqual(zsim, 0.88)
            self.assertTrue(zx0 <= 1006 <= zx1 and zy0 <= 306 <= zy1)

            # 5. KDA staleness expiry after 90s + live in-shop respawn clearing `is_spectating`
            tr_kda = MatchStateTracker()
            st_k1 = LiveHudState(
                hero_id=77, hero_name="Apollo", unspent_souls=1600, kills=6, deaths=5, assists=2, kda_parsed=True, match_time_s=900.0, clock_parsed=True
            )
            st_k1, _ = tr_kda.apply_scan(st_k1, catalog, now_monotonic=100.0)
            self.assertEqual((st_k1.kills, st_k1.deaths, st_k1.assists), (6, 5, 2))

            st_k2 = LiveHudState(hero_id=77, hero_name="Apollo", unspent_souls=1600, kda_parsed=False, match_time_s=945.0, clock_parsed=True)
            st_k2, _ = tr_kda.apply_scan(st_k2, catalog, now_monotonic=145.0)
            self.assertEqual((st_k2.kills, st_k2.deaths, st_k2.assists), (6, 5, 2))

            st_k3 = LiveHudState(hero_id=77, hero_name="Apollo", unspent_souls=1600, kda_parsed=False, match_time_s=1100.0, clock_parsed=True)
            st_k3, _ = tr_kda.apply_scan(st_k3, catalog, now_monotonic=250.0)
            self.assertEqual((st_k3.kills, st_k3.deaths, st_k3.assists), (0, 0, 0))
            self.assertFalse(st_k3.kda_parsed)

            # Verify live in-shop respawn flips `is_spectating` from True -> False when Respawn banner vanishes
            def _make_shop(*, dead_banner: bool) -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (16, 20, 22))
                d = ImageDraw.Draw(im)
                d.rectangle((575, 394, 635, 469), fill=(200, 150, 10))
                d.rectangle((575, 477, 635, 677), fill=(184, 102, 222))
                d.rectangle((575, 685, 635, 760), fill=(138, 176, 38))
                if dead_banner:
                    d.rectangle((20, 15, 220, 65), fill=(245, 86, 86))
                with Image.open(assets["item_icon_paths"][1001]) as ic1:
                    im.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (25, 906))
                return im

            f_tab_dead = Image.new("RGB", (1920, 1080), (20, 22, 24))
            ImageDraw.Draw(f_tab_dead).rectangle((760, 840, 1140, 930), fill=(245, 86, 86))
            f_shop_dead = _make_shop(dead_banner=True)
            f_shop_alive = _make_shop(dead_banner=False)
            stats = _make_hero_stats()
            real_sleep = time.sleep
            sim_r = {"stage": "tab_dead", "tab": True, "cursor": False, "ticks": 0, "alive_seen": False}
            spec_trace: list[bool] = []
            real_rec = live_overlay.recommend_items

            def _spy_r(st: LiveHudState, *a, **kw):
                spec_trace.append(bool(st.is_spectating))
                return real_rec(st, *a, **kw)

            class _ApiR:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _OcrR:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [
                        OcrResult("17:29", ["17:29"], []),
                        OcrResult("2,400", ["2,400"], []),
                        OcrResult("RESPAWNING IN 10s", ["RESPAWNING IN 10s"], []),
                        OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _GrabR:
                def grab(self, **_kw):
                    if sim_r["stage"] == "tab_dead":
                        return f_tab_dead
                    if sim_r["stage"] == "shop_dead":
                        return f_shop_dead
                    return f_shop_alive

                def close(self) -> None:
                    pass

            class _CardR:
                visible = False
                is_animating = False
                is_fading_out = False

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def set_anchor(self, _a: str) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _ShopR:
                visible = False
                shows = 0

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True
                    self.shows += 1

                def hide(self) -> None:
                    self.visible = False

                def close(self) -> None:
                    pass

            s_ov_r = _ShopR()

            def _sleep_r(_s: float) -> None:
                sim_r["ticks"] += 1
                if sim_r["stage"] == "tab_dead" and len(spec_trace) >= 1:
                    sim_r["tab"] = False
                    sim_r["cursor"] = True
                    sim_r["stage"] = "shop_dead"
                elif sim_r["stage"] == "shop_dead" and s_ov_r.shows >= 1:
                    sim_r["stage"] = "shop_alive"
                    # Trigger a state rebuild via F6 mark-owned after respawn poll clears is_spectating
                elif sim_r["stage"] == "shop_alive" and s_ov_r.shows >= 2:
                    sim_r["alive_seen"] = True
                    raise KeyboardInterrupt()
                if sim_r["ticks"] >= 140:
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            # Use a second shop_alive frame that buys item 1005 so recommend_items is invoked after respawn!
            f_shop_alive_buy = _make_shop(dead_banner=False)
            with Image.open(assets["item_icon_paths"][1005]) as ic5:
                f_shop_alive_buy.paste(ic5.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (89, 906))
            f_shop_alive = f_shop_alive_buy

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=_CardR()),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=s_ov_r),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_GrabR()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_OcrR()),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_r),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and sim_r["tab"]),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim_r["cursor"], 500, 500)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_r),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo",
                    hold_ms=0,
                    cooldown_s=0.0,
                    shop_guide=True,
                    combat_pill=False,
                    api_client=_ApiR(),
                )

            self.assertTrue(spec_trace[0], "Initial dead TAB scan must set is_spectating=True")
            self.assertFalse(spec_trace[-1], "Respawning while Shop is open must clear is_spectating=False")

    def test_session_035944_pregame_lights_hero_switch_coat_phantom_and_badge_t4(self) -> None:
        from deadlock import live_overlay
        from deadlock.tab_vision import (
            extract_hud_state,
            extract_incoming_damage_split,
            has_souls_flame_hud,
        )

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            catalog = build_shop_catalog(assets)
            matcher = IconCatalogMatcher(item_icon_paths=assets["item_icon_paths"])

            # 1a. Pre-game lobby (`GAME STARTING...` / `BANNED HEROES` / `0 KILLS 0`) & starting-600
            #     queue hideout default to opening-lane 30s (NOT 720s mid-game) and clear 1-slot phantoms.
            im_pre = Image.new("RGB", (1920, 1080), (18, 20, 24))
            with Image.open(assets["item_icon_paths"][1001]) as ic1:
                im_pre.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))

            class _PreOcr:
                available = True

                def __init__(self, top_txt: str, board_txt: str) -> None:
                    self._top = top_txt
                    self._board = board_txt

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    return [
                        OcrResult(self._top, [self._top], []),
                        OcrResult("", [], []),
                        OcrResult(self._board, [self._board], []),
                        OcrResult("", [], []),
                    ]

                def close(self) -> None:
                    pass

            st_pre = extract_hud_state(
                im_pre,
                assets,
                fallback_hero_id=77,
                fallback_hero_name="Apollo",
                matcher=matcher,
                ocr_reader=_PreOcr("0 KILLS 0", "GAME STARTING... BANNED HEROES"),
            )
            self.assertFalse(st_pre.clock_parsed)
            self.assertEqual(st_pre.match_time_s, 30.0)
            self.assertEqual(st_pre.owned_item_ids, set())
            st_pre_tr, _ = MatchStateTracker().apply_scan(st_pre, catalog, now_monotonic=10.0)
            self.assertEqual(st_pre_tr.match_time_s, 30.0)

            st_hideout = extract_hud_state(
                im_pre,
                assets,
                fallback_hero_id=77,
                fallback_hero_name="Apollo",
                matcher=matcher,
                ocr_reader=_PreOcr("600 Infernus 600 Abrams", "600 Infernus 600 Abrams"),
            )
            self.assertEqual(st_hideout.match_time_s, 30.0)
            self.assertEqual(st_hideout.owned_item_ids, set())

            # 1b. Switching heroes (`hero 77 -> hero 15`) in run_live_hud resets MatchStateTracker so
            #     prior-match/queue owned items and damage split NEVER carry over to the new hero.
            #     Also verifies Fix 3: live teal `$SOULS` flame suppresses hero-coat legacy scans!
            rng = np.random.default_rng(42)
            # 2. 3D world warm-orange Christmas lights at `x = 0.67..0.79` on a noisy real-like scene
            #    must return neutral (50, 50, 0), whereas real far-right horizontal bars (`x >= 0.83`)
            #    must still be detected accurately.
            noisy = rng.integers(18, 46, size=(1080, 1920, 3), dtype=np.uint8)
            im_lights = Image.fromarray(noisy, mode="RGB")
            ImageDraw.Draw(im_lights).rectangle((1290, 220, 1520, 420), fill=(245, 130, 35))
            self.assertEqual(extract_incoming_damage_split(im_lights), (50.0, 50.0, 0))

            im_bars = im_lights.copy()
            d_bars = ImageDraw.Draw(im_bars)
            d_bars.rectangle((1600, 280, 1860, 315), fill=(235, 130, 40))  # 35 rows orange bar
            d_bars.rectangle((1600, 325, 1820, 345), fill=(155, 85, 225))  # 20 rows purple bar
            wp_b, sp_b, px_b = extract_incoming_damage_split(im_bars)
            self.assertGreater(px_b, 1000)
            self.assertGreater(wp_b, 60.0)
            self.assertAlmostEqual(wp_b + sp_b, 100.0, places=1)

            # 3. Live open-shop frame with bottom-left teal `$SOULS` flame (`#46EBC6`) must suppress
            #    legacy `(0.185..0.325, 0.675..0.885)` hero-coat icon scanning (zero phantom items!).
            im_coat = Image.new("RGB", (1920, 1080), (16, 20, 22))
            d_coat = ImageDraw.Draw(im_coat)
            d_coat.rectangle((575, 394, 635, 469), fill=(200, 150, 10))
            d_coat.rectangle((575, 477, 635, 677), fill=(184, 102, 222))
            d_coat.rectangle((575, 685, 635, 760), fill=(138, 176, 38))
            # Paint authentic teal `$` Soul-Flame anchor at (88..104, 848..878)
            d_coat.rectangle((92, 848, 100, 878), fill=(70, 235, 198))
            # Paste a phantom item directly over the hero-coat region `(450, 760)` while LowerLeft is empty
            with Image.open(assets["item_icon_paths"][1006]) as ic_coat:
                im_coat.paste(ic_coat.convert("RGB").resize((45, 45), Image.Resampling.BILINEAR), (450, 760))
            self.assertTrue(has_souls_flame_hud(im_coat))

            # Verify both hero-switch state reset AND hero-coat suppression end-to-end inside run_live_hud
            im_tab_h1 = Image.new("RGB", (1920, 1080), (18, 20, 24))
            with Image.open(assets["item_icon_paths"][1001]) as ic1:
                im_tab_h1.paste(ic1.convert("RGB").resize((54, 54), Image.Resampling.BILINEAR), (27, 892))
            im_tab_h2 = Image.new("RGB", (1920, 1080), (18, 20, 24))

            stats = {
                1001: {"matches": 4000, "wins": 2120, "win_rate": 0.53, "pick_rate": 0.60},
                1005: {"matches": 4000, "wins": 2200, "win_rate": 0.55, "pick_rate": 0.70},
                1006: {"matches": 4000, "wins": 2080, "win_rate": 0.52, "pick_rate": 0.45},
            }
            sim_s = {"stage": "tab_h1", "tab": True, "cursor": False, "ticks": 0, "shop_polls": 0}
            seen_states: list[tuple[int | None, set[int], float]] = []
            real_rec_s = live_overlay.recommend_items

            def _spy_s(st: LiveHudState, *a, **kw):
                seen_states.append((st.hero_id, set(st.owned_item_ids), float(st.incoming_weapon_pct)))
                return real_rec_s(st, *a, **kw)

            class _ApiS:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _OcrS:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_image(self, _img):
                    return OcrResult("", [], [])

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    if len(imgs) == 2:
                        # Live shop `$SOULS` flame OCR read
                        return [OcrResult("802", ["802"], []), OcrResult("802", ["802"], [])]
                    if sim_s["stage"] == "tab_h1":
                        res = [
                            OcrResult("", [], []),
                            OcrResult("1,600", ["1,600"], []),
                            OcrResult("Apollo 2/0/1", ["Apollo 2/0/1"], []),
                            OcrResult("Weapon 92% Spirit 8%", ["Weapon 92% Spirit 8%"], []),
                        ]
                    else:
                        res = [
                            OcrResult("0 KILLS 0", ["0 KILLS 0"], []),
                            OcrResult("", [], []),
                            OcrResult("GAME STARTING... BANNED HEROES", ["GAME STARTING..."], []),
                            OcrResult("", [], []),
                        ]
                    while len(res) < len(imgs):
                        res.append(OcrResult("", [], []))
                    return res

                def close(self) -> None:
                    pass

            class _GrabS:
                def grab(self, **_kw):
                    if sim_s["stage"] == "tab_h1":
                        return im_tab_h1
                    if sim_s["stage"] == "tab_h2":
                        return im_tab_h2
                    sim_s["shop_polls"] += 1
                    return im_coat

                def close(self) -> None:
                    pass

            class _CardS:
                visible = False
                is_animating = False
                is_fading_out = False

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, _i: bool) -> None:
                    pass

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def set_anchor(self, _a: str) -> None:
                    pass

                def pop_clicks(self):
                    return []

                def get_hovered_local_pos(self):
                    return None

                def show_card(self, _img: Image.Image, **_kw) -> None:
                    self.visible = True

                def update_content(self, _img: Image.Image) -> None:
                    pass

                def hide_card(self, **_kw) -> None:
                    self.visible = False

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _ShopS:
                visible = False

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True

                def hide(self) -> None:
                    self.visible = False

                def close(self) -> None:
                    pass

            real_sleep = time.sleep

            def _sleep_s(_sec: float) -> None:
                sim_s["ticks"] += 1
                if sim_s["stage"] == "tab_h1" and len(seen_states) >= 1:
                    sim_s["tab"] = False
                    sim_s["stage"] = "gap"
                elif sim_s["stage"] == "gap":
                    sim_s["stage"] = "tab_h2"
                    sim_s["tab"] = True
                elif sim_s["stage"] == "tab_h2" and len(seen_states) >= 2:
                    sim_s["tab"] = False
                    sim_s["cursor"] = True
                    sim_s["stage"] = "shop_coat"
                elif sim_s["stage"] == "shop_coat" and sim_s["shop_polls"] >= 2:
                    raise KeyboardInterrupt()
                if sim_s["ticks"] >= 160:
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            def _fake_bold(self_m, img_arg, playable_map):
                if sim_s["stage"] == "tab_h1":
                    return (77, "Apollo", 0.24, 0.96)
                return (15, "Bebop", 0.30, 0.96)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=_CardS()),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=_ShopS()),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_GrabS()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_OcrS()),
                patch.object(live_overlay, "recommend_items", side_effect=_spy_s),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and sim_s["tab"]),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim_s["cursor"], 500, 500)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_s),
                patch.object(IconCatalogMatcher, "detect_local_topbar_hero", _fake_bold),
                patch.object(IconCatalogMatcher, "is_hero_on_friendly_topbar", return_value=False),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg=None,
                    hold_ms=0,
                    cooldown_s=0.0,
                    shop_guide=True,
                    combat_pill=False,
                    api_client=_ApiS(),
                )

            self.assertGreaterEqual(len(seen_states), 2)
            # First TAB scan on Apollo had {1001} owned and 92% weapon damage
            self.assertEqual(seen_states[0][0], 77)
            self.assertEqual(seen_states[0][1], {1001})
            self.assertGreater(seen_states[0][2], 85.0)
            # Switching to Wraith in pre-game lobby MUST wipe prior owned items & damage split (0 items, 50%W)
            # AND subsequent open-shop poll with hero-coat phantom 1006 MUST keep owned_item_ids empty!
            wraith_states = [s for s in seen_states[1:] if s[0] == 15]
            self.assertGreaterEqual(len(wraith_states), 1)
            for _hid, owned_s, wp_s in wraith_states:
                self.assertEqual(owned_s, set(), f"Hero switch or coat phantom leaked owned items: {owned_s}")
                self.assertAlmostEqual(wp_s, 50.0, delta=1.0)

            # 4. Badge-safe fallback locates a dimmed Tier-4 card covered by BOTH a green top-right
            #    `UPGRADE` ribbon AND a bottom `IMBUE` pill simultaneously!
            p_t4 = Path(tmp) / "icons" / "1099.png"
            im_t4_src = Image.new("RGBA", (64, 64), (22, 18, 28, 255))
            d_t4 = ImageDraw.Draw(im_t4_src)
            d_t4.rectangle((8, 14, 46, 26), fill=(235, 75, 165, 255))
            d_t4.rectangle((10, 26, 24, 44), fill=(80, 225, 245, 255))
            im_t4_src.save(p_t4, format="PNG")
            matcher_badge = IconCatalogMatcher(
                item_icon_paths={**assets["item_icon_paths"], 1099: str(p_t4)}
            )

            shop_badge = Image.new("RGB", (1920, 1080), (20, 18, 22))
            with Image.open(p_t4) as ic_t4:
                card72 = np.asarray(ic_t4.convert("RGB").resize((72, 72), Image.Resampling.BILINEAR), dtype=np.float32)
            # Apply Deadlock's dimmed unaffordable reddish wash (`opacity: 0.55` + `#e70023` tint)
            card72[:, :, 0] = np.clip(card72[:, :, 0] * 0.62 + 18.0, 0, 255)
            card72[:, :, 1] = np.clip(card72[:, :, 1] * 0.42 + 8.0, 0, 255)
            card72[:, :, 2] = np.clip(card72[:, :, 2] * 0.46 + 10.0, 0, 255)
            card_im = Image.fromarray(card72.astype(np.uint8), mode="RGB")
            d_card = ImageDraw.Draw(card_im)
            # Wide diagonal top-right green `UPGRADE` ribbon + solid bottom `IMBUE` pill
            d_card.polygon([(28, 0), (72, 0), (72, 44)], fill=(78, 220, 118))
            d_card.rectangle((4, 51, 68, 70), fill=(235, 225, 245))
            shop_badge.paste(card_im, (1442, 690))
            found_b = matcher_badge.locate_shop_items(
                shop_badge, [1099], (651, 18, 1786, 1010), h_scale=1.0
            )
            self.assertIn(1099, found_b, "Badge-safe fallback must locate UPGRADE+IMBUE dimmed T4 card")
            bx0, by0, bx1, by1, bsim = found_b[1099]
            self.assertGreaterEqual(bsim, 0.85)
            self.assertTrue(bx0 <= 1478 <= bx1 and by0 <= 726 <= by1)

    def test_compact_unified_left_3pick_card_item_icons_and_per_tier_emblems(self) -> None:
        from deadlock.live_overlay import (
            CARD_SIZE,
            _render_tier_emblem,
            shop_left_card_screen_rect,
        )

        # 1. Exact compact dimensions clear Friendly Scoreboard Column 1 (`x = 333`) with >= 16px margin
        self.assertEqual(CARD_SIZE, (300, 194))
        lx0, ly0, lx1, ly1 = shop_left_card_screen_rect((0, 0, 1920, 1080), CARD_SIZE)
        self.assertEqual((lx0, ly0, lx1, ly1), (16, 114, 316, 308))
        self.assertLessEqual(lx1, 317, "Compact Unified-Left card must stay clear of Friendly Col 1 (x=333)")

        # 2. All 4 Tier emblems (`1..4`) are pairwise distinct and optically centered <= 2.0 px
        emblem_arrs: dict[int, np.ndarray] = {}
        for t in (1, 2, 3, 4):
            em_img, (ix0, iy0, ix1, iy1) = _render_tier_emblem(t, size=18)
            self.assertEqual(em_img.size, (18, 18))
            emblem_arrs[t] = np.asarray(em_img, dtype=np.int16)
            dx = abs(0.5 * (ix0 + ix1) - 9.0)
            dy = abs(0.5 * (iy0 + iy1) - 9.0)
            self.assertLessEqual(dx, 2.0, f"Tier {t} emblem horizontal drift {dx:.2f}px > 2px")
            self.assertLessEqual(dy, 2.0, f"Tier {t} emblem vertical drift {dy:.2f}px > 2px")
        for t_a in (1, 2, 3, 4):
            for t_b in range(t_a + 1, 5):
                diff = float(np.abs(emblem_arrs[t_a] - emblem_arrs[t_b]).mean())
                self.assertGreater(diff, 8.0, f"Tier {t_a} and Tier {t_b} emblems are not visually distinct")

        # 3. Compact 3-pick card renders official item icons + Tier emblems + optically centered pills across all 3 rows
        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            opts = [
                RecommendedItem(
                    item_id=1001, name="Mystic Burst", slot_type="spirit", tier=1,
                    base_cost=800, effective_cost=800, is_active=False, upgrades_from_name=None,
                    why="T1", score=92.0, affordable_now=True, buy_prob_pct=51.0,
                ),
                RecommendedItem(
                    item_id=1006, name="Healbane", slot_type="vitality", tier=2,
                    base_cost=1600, effective_cost=1600, is_active=False, upgrades_from_name=None,
                    why="T2", score=86.0, affordable_now=False, buy_prob_pct=29.0,
                ),
                RecommendedItem(
                    item_id=1002, name="Tankbuster", slot_type="weapon", tier=4,
                    base_cost=6400, effective_cost=6400, is_active=False, upgrades_from_name=None,
                    why="T4", score=80.0, affordable_now=False, buy_prob_pct=20.0,
                ),
            ]
            st = LiveHudState(
                hero_id=77, hero_name="Apollo", unspent_souls=1100, match_time_s=900.0,
                incoming_weapon_pct=74.0, incoming_spirit_pct=26.0,
            )
            rec = LiveRecommendation(
                state=st, buy_now=opts[0], next_up=opts[1], options=opts, pulse="Heavy gun", latency_ms=9.0
            )
            lay: dict = {}
            card = render_live_hud_card(rec, assets, out_layout=lay, pinned_option_index=1)
            self.assertEqual(card.size, CARD_SIZE)
            self.assertEqual(len(lay["icon_boxes"]), 3)
            self.assertEqual([tb["tier"] for tb in lay["tier_badges"]], [1, 2, 4])

            # Confirm all 3 row item icon slots contain real non-uniform artwork pixels
            for ic in lay["icon_boxes"]:
                ix0, iy0, ix1, iy1 = ic["box"]
                patch_arr = np.asarray(card.crop((ix0 + 3, iy0 + 3, ix1 - 3, iy1 - 3)), dtype=np.float32)
                self.assertGreater(float(patch_arr[:, :, :3].std()), 15.0, f"Row icon {ic['id']} appears blank")

            # Confirm every tier badge & pill passes <= 2.0 px optical centering lint
            for tb in lay["tier_badges"]:
                bx0, by0, bx1, by1 = tb["box"]
                tx0, ty0, tx1, ty1 = tb["ink_box"]
                self.assertLessEqual(abs(0.5 * (tx0 + tx1) - 0.5 * (bx0 + bx1)), 2.0)
                self.assertLessEqual(abs(0.5 * (ty0 + ty1) - 0.5 * (by0 + by1)), 2.0)
            for p in lay["pills"]:
                bx0, by0, bx1, by1 = p["box"]
                px0, py0, px1, py1 = p["ink_box"]
                self.assertLessEqual(abs(0.5 * (px0 + px1) - 0.5 * (bx0 + bx1)), 2.0)
                self.assertLessEqual(abs(0.5 * (py0 + py1) - 0.5 * (by0 + by1)), 2.0)

    def test_direct_hover_and_click_row_pinning_on_tab_and_shop_card(self) -> None:
        from deadlock import live_overlay
        from deadlock.live_overlay import hit_test_tactical_card_row

        # 1. Exact row hit-testing (rows #1/#2/#3 vs gaps, footer, and outer margins)
        self.assertEqual(hit_test_tactical_card_row(120, 30, 3), 0)
        self.assertEqual(hit_test_tactical_card_row(120, 90, 3), 1)
        self.assertEqual(hit_test_tactical_card_row(120, 140, 3), 2)
        self.assertIsNone(hit_test_tactical_card_row(120, 64, 3))   # gap between Row #1 and Row #2
        self.assertIsNone(hit_test_tactical_card_row(120, 182, 3))  # footer
        self.assertIsNone(hit_test_tactical_card_row(4, 30, 3))     # left outer margin
        self.assertIsNone(hit_test_tactical_card_row(120, 140, 2))  # 3rd row absent when only 2 options

        with tempfile.TemporaryDirectory() as tmp:
            assets = _make_synthetic_assets(Path(tmp) / "icons")
            stats = _make_hero_stats()
            catalog = build_shop_catalog(assets)
            real_sleep = time.sleep

            # 2. Hover state produces crisp distinct border highlight on Row #2 without moving Row #1 pin
            st0 = LiveHudState(hero_id=77, hero_name="Apollo", unspent_souls=1200, match_time_s=900.0)
            rec0 = recommend_items(st0, assets, hero_item_stats=stats, catalog=catalog)
            self.assertGreaterEqual(len(rec0.options), 3)
            lay_base: dict = {}
            lay_hov: dict = {}
            img_base = render_live_hud_card(rec0, assets, out_layout=lay_base, pinned_option_index=0, hovered_option_index=None)
            img_hov = render_live_hud_card(rec0, assets, out_layout=lay_hov, pinned_option_index=0, hovered_option_index=1)
            self.assertEqual(len(lay_hov["row_boxes"]), 3)
            self.assertEqual(lay_hov["hovered_option_index"], 1)
            r1_x0, r1_y0, r1_x1, r1_y1 = lay_hov["row_boxes"][1]["box"]
            self.assertGreater(
                int(np.abs(
                    np.asarray(img_hov.crop((r1_x0, r1_y0, r1_x1, r1_y1)), dtype=np.int16)
                    - np.asarray(img_base.crop((r1_x0, r1_y0, r1_x1, r1_y1)), dtype=np.int16)
                ).max()),
                20,
                "Hovering Row #2 must visibly brighten Row #2 border/surface",
            )

            # 3. End-to-end run_live_hud:
            #    - Cursor outside card -> strictly click-through (`interactive == False`)
            #    - Hover & click Row #2 while TAB held -> `interactive` flips True, pins `#2`,
            #      and releasing TAB into combat hides cursor (`interactive == False`) + Mini-Pill tracks `#2`!
            #    - Opening Shop & clicking Row #3 -> ShopGuideOverlay immediately retargets `#3`!
            def _make_frame(*, shop_open: bool) -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (18, 20, 22))
                dr = ImageDraw.Draw(im)
                dr.rectangle((90, 858, 102, 886), fill=(60, 232, 202))
                dr.rectangle((122, 862, 170, 882), fill=(235, 240, 238))
                if shop_open:
                    dr.rectangle((560, 140, 625, 215), fill=(228, 178, 12))
                    dr.rectangle((560, 223, 625, 298), fill=(165, 206, 60))
                    dr.rectangle((560, 306, 625, 381), fill=(184, 102, 222))
                return im

            f_tab = _make_frame(shop_open=False)
            f_shop = _make_frame(shop_open=True)
            sim_hc = {
                "stage": "tab_outside",
                "tab": True,
                "cursor": True,
                "hover_local": None,
                "ticks": 0,
            }
            checks = {
                "outside_clickthrough": False,
                "tab_hover_interactive": False,
                "combat_pill_tracks_opt2": False,
                "shop_click_retargets_opt3": False,
            }

            class _ApiHC:
                def get_assets(self):
                    return assets

                def peek_cached_match_history(self, _aid, **_kw):
                    return ([], True)

                def peek_cached_steam_profiles(self, _aids, **_kw):
                    return ({}, True)

                def peek_cached_hero_analytics(self, _hid, **_kw):
                    return (stats, {}, True)

                def get_item_icon_path(self, _iid, **_kw):
                    return None

                def get_hero_icon_path(self, _hid, **_kw):
                    return None

            class _OcrHC:
                available = True

                def warmup(self, _n: int = 5) -> None:
                    pass

                def read_images(self, imgs, *, on_pending=None):
                    if on_pending is not None:
                        on_pending()
                    if len(imgs) == 2:
                        return [OcrResult("1,200", ["1,200"], []), OcrResult("1,200", ["1,200"], [])]
                    return [
                        OcrResult("15:00 72.0k 70.0k", ["15:00 72.0k 70.0k"], []),
                        OcrResult("1,200", ["1,200"], []),
                        OcrResult("Apollo 3/1/4", ["Apollo 3/1/4"], []),
                        OcrResult("Weapon 50% Spirit 50%", ["Weapon 50% Spirit 50%"], []),
                    ]

                def close(self) -> None:
                    pass

            class _GrabHC:
                def grab(self, **_kw):
                    return f_shop if sim_hc["stage"].startswith("shop") else f_tab

                def close(self) -> None:
                    pass

            class _CardHC:
                def __init__(self) -> None:
                    self.visible = False
                    self.is_animating = False
                    self.is_fading_out = False
                    self.interactive = False
                    self.clicks: list[tuple[int, int]] = []
                    self.updates = 0

                def pump_messages(self) -> None:
                    pass

                def set_interactive(self, interactive: bool) -> None:
                    self.interactive = bool(interactive)

                def set_monitor_rect(self, *_a) -> None:
                    pass

                def set_anchor(self, _a: str) -> None:
                    pass

                def pop_clicks(self):
                    out = list(self.clicks)
                    self.clicks.clear()
                    return out

                def get_hovered_local_pos(self):
                    return sim_hc["hover_local"] if sim_hc["cursor"] else None

                def show_card(self, _img: Image.Image, *, interactive: bool = False, **_kw) -> None:
                    self.visible = True
                    self.interactive = bool(interactive)

                def update_content(self, _img: Image.Image) -> None:
                    self.updates += 1

                def hide_card(self, **_kw) -> None:
                    self.visible = False
                    self.interactive = False
                    self.clicks.clear()

                def tick_animation(self, _now=None) -> bool:
                    return False

                def close(self) -> None:
                    pass

            class _ShopHC:
                def __init__(self) -> None:
                    self.visible = False
                    self.sigs: list[tuple] = []

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True
                    if signature is not None:
                        self.sigs.append(signature)

                def hide(self) -> None:
                    self.visible = False

                def close(self) -> None:
                    pass

            class _PillHC:
                def __init__(self) -> None:
                    self.visible = False
                    self.sigs: list[tuple] = []

                def show_at(self, _img: Image.Image, _x: int, _y: int, *, signature=None) -> None:
                    self.visible = True
                    if signature is not None:
                        self.sigs.append(signature)

                def hide(self) -> None:
                    self.visible = False

                def close(self) -> None:
                    pass

            c_hc = _CardHC()
            s_hc = _ShopHC()
            p_hc = _PillHC()
            opt2_id = rec0.options[1].item_id
            opt3_id = rec0.options[2].item_id

            def _sleep_hc(_s: float) -> None:
                sim_hc["ticks"] += 1
                st = sim_hc["stage"]
                if st == "tab_outside" and c_hc.visible:
                    # Cursor outside card -> strictly click-through!
                    if not c_hc.interactive:
                        checks["outside_clickthrough"] = True
                        sim_hc["hover_local"] = (120, 90)  # Row #2
                        sim_hc["stage"] = "tab_hover_row2"
                elif st == "tab_hover_row2" and c_hc.interactive:
                    checks["tab_hover_interactive"] = True
                    c_hc.clicks.append((120, 90))  # Click Row #2!
                    sim_hc["stage"] = "tab_clicked_row2"
                elif st == "tab_clicked_row2" and not c_hc.clicks:
                    # Release TAB into FPS combat (cursor hidden -> must restore click-through & track #2 in pill!)
                    sim_hc["tab"] = False
                    sim_hc["cursor"] = False
                    sim_hc["hover_local"] = None
                    sim_hc["stage"] = "combat_pill"
                elif st == "combat_pill" and p_hc.visible and p_hc.sigs:
                    if (not c_hc.interactive) and p_hc.sigs[-1][0] == opt2_id:
                        checks["combat_pill_tracks_opt2"] = True
                        # Open Shop & hover/click Row #3 directly on left-docked card!
                        sim_hc["cursor"] = True
                        sim_hc["stage"] = "shop_wait_open"
                elif st == "shop_wait_open" and s_hc.visible and c_hc.visible:
                    sim_hc["hover_local"] = (120, 140)  # Row #3
                    c_hc.clicks.append((120, 140))
                    sim_hc["stage"] = "shop_clicked_row3"
                elif st == "shop_clicked_row3" and any(sig[1] == opt3_id and sig[3] == 3 for sig in s_hc.sigs):
                    checks["shop_click_retargets_opt3"] = True
                    raise KeyboardInterrupt()
                if sim_hc["ticks"] >= 180:
                    raise KeyboardInterrupt()
                real_sleep(0.012)

            with (
                patch.object(live_overlay, "enable_per_monitor_dpi_awareness"),
                patch.object(live_overlay, "_set_below_normal_priority"),
                patch.object(live_overlay, "LayeredCardOverlay", return_value=c_hc),
                patch.object(live_overlay, "ShopGuideOverlay", return_value=s_hc),
                patch.object(live_overlay, "CombatPillOverlay", return_value=p_hc),
                patch.object(live_overlay, "FastScreenGrabber", return_value=_GrabHC()),
                patch.object(live_overlay, "LocalOcrReader", return_value=_OcrHC()),
                patch.object(live_overlay, "_is_deadlock_foreground", return_value=True),
                patch.object(live_overlay, "_is_key_down", side_effect=lambda vk: vk == 0x09 and sim_hc["tab"]),
                patch.object(live_overlay, "_is_os_cursor_visible", side_effect=lambda: (sim_hc["cursor"], 500, 500)),
                patch.object(live_overlay, "_get_target_monitor_rect", return_value=(0, 0, 1920, 1080)),
                patch.object(live_overlay.time, "sleep", side_effect=_sleep_hc),
                patch("sys.stdout", io.StringIO()),
            ):
                live_overlay.run_live_hud(
                    hero_arg="Apollo",
                    hold_ms=0,
                    cooldown_s=0.0,
                    shop_guide=True,
                    combat_pill=True,
                    combat_poll_s=5.0,
                    api_client=_ApiHC(),
                )

            self.assertTrue(checks["outside_clickthrough"], "Card must stay click-through when cursor is outside")
            self.assertTrue(checks["tab_hover_interactive"], "Hovering a row must enable click interactivity")
            self.assertTrue(checks["combat_pill_tracks_opt2"], "Clicking Row #2 on TAB must pin #2 in Combat Mini-Pill")
            self.assertTrue(checks["shop_click_retargets_opt3"], "Clicking Row #3 in Shop must retarget Shop Guide to #3")


if __name__ == "__main__":
    unittest.main()
