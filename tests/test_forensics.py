"""Fast deterministic unit tests for Phase 2 `.meta` and `.dem` forensics."""

from __future__ import annotations

import json
import re
import unittest
from typing import Any

from deadlock.contracts import (
    DEFAULT_ACCOUNT_ID,
    DEMO_TICK_RATE,
    account_to_steam64,
    curtime_for_tick,
    world_from_cell,
)
from deadlock.demo_forensics import FORBIDDEN_UNICAST_TABLES, analyze_demo
from deadlock.meta_forensics import analyze_meta, analyze_player_trends


def _make_handle(entindex: int, serial: int = 123) -> int:
    return (serial << 14) | (entindex & 0x3FFF)


def _encode_le8(val: int) -> bytes:
    return int(val).to_bytes(8, "little", signed=False)


def _sample_assets() -> dict[str, Any]:
    heroes = {
        19: {
            "id": 19,
            "class_name": "hero_shiv",
            "name": "Shiv",
            "items": {
                "signature1": "citadel_ability_shiv_dagger",
                "signature2": "citadel_ability_shiv_dash",
                "signature3": "citadel_ability_shiv_defer_damage",
                "signature4": "citadel_ability_shiv_killing_blow",
            },
        },
        13: {
            "id": 13,
            "class_name": "hero_haze",
            "name": "Haze",
            "items": {
                "signature1": "ability_sleep_dagger",
                "signature2": "ability_smoke_bomb",
                "signature3": "ability_stacking_damage",
                "signature4": "ability_bullet_flurry",
            },
        },
        25: {"id": 25, "class_name": "hero_warden", "name": "Warden", "items": {}},
        15: {"id": 15, "class_name": "hero_bebop", "name": "Bebop", "items": {}},
        7: {"id": 7, "class_name": "hero_seven", "name": "Seven", "items": {}},
        60: {"id": 60, "class_name": "hero_pocket", "name": "Pocket", "items": {}},
    }
    items_list = [
        {
            "id": 1001,
            "type": "upgrade",
            "class_name": "upgrade_warp_stone",
            "name": "Warp Stone",
            "item_slot_type": "vitality",
            "item_tier": 3,
            "is_active_item": True,
            "cost": 3200,
            "properties": {"AbilityCooldown": {"value": "16.0"}},
        },
        {
            "id": 1002,
            "type": "upgrade",
            "class_name": "upgrade_self_bubble",
            "name": "Ethereal Shift",
            "item_slot_type": "spirit",
            "item_tier": 4,
            "is_active_item": True,
            "cost": 6400,
            "properties": {"AbilityCooldown": {"value": "37.0"}},
        },
        {
            "id": 1003,
            "type": "upgrade",
            "class_name": "upgrade_rupture",
            "name": "Decay",
            "item_slot_type": "spirit",
            "item_tier": 3,
            "is_active_item": True,
            "cost": 3200,
            "properties": {"AbilityCooldown": {"value": "30.0"}},
        },
        {
            "id": 1004,
            "type": "upgrade",
            "class_name": "upgrade_tech_purge",
            "name": "Spirit Resilience",
            "item_slot_type": "vitality",
            "item_tier": 3,
            "is_active_item": False,
            "cost": 3200,
            "properties": {},
        },
        {
            "id": 1005,
            "type": "upgrade",
            "class_name": "upgrade_rapid_rounds",
            "name": "Rapid Rounds",
            "item_slot_type": "weapon",
            "item_tier": 1,
            "is_active_item": False,
            "cost": 800,
            "properties": {},
        },
        {
            "id": 1006,
            "type": "upgrade",
            "class_name": "upgrade_divine_barrier",
            "name": "Divine Barrier",
            "item_slot_type": "vitality",
            "item_tier": 4,
            "is_active_item": True,
            "cost": 6400,
            "properties": {"AbilityCooldown": {"value": "30.0"}},
        },
        {
            "id": 1007,
            "type": "upgrade",
            "class_name": "upgrade_escalating_exposure",
            "name": "Escalating Exposure",
            "item_slot_type": "spirit",
            "item_tier": 4,
            "is_active_item": False,
            "cost": 6400,
            "properties": {},
        },
        {
            "id": 2001,
            "type": "ability",
            "class_name": "citadel_ability_shiv_dash",
            "name": "Slice and Dice",
            "properties": {"AbilityCooldown": {"value": "16.0"}},
        },
        {
            "id": 2002,
            "type": "ability",
            "class_name": "citadel_ability_shiv_killing_blow",
            "name": "Killing Blow",
            "properties": {"AbilityCooldown": {"value": "145.0"}},
        },
        {
            "id": 2003,
            "type": "ability",
            "class_name": "citadel_ability_shiv_dagger",
            "name": "Serrated Knives",
            "properties": {"AbilityCooldown": {"value": "18.0"}},
        },
        {
            "id": 2004,
            "type": "ability",
            "class_name": "citadel_ability_shiv_defer_damage",
            "name": "Bloodletting",
            "properties": {"AbilityCooldown": {"value": "45.0"}},
        },
        {
            "id": 2010,
            "type": "ability",
            "class_name": "ability_smoke_bomb",
            "name": "Smoke Bomb",
            "properties": {"AbilityCooldown": {"value": "35.0"}},
        },
    ]
    items_by_id = {it["id"]: it for it in items_list}
    items_by_class = {it["class_name"]: it for it in items_list}
    active_items_by_id = {it["id"]: it for it in items_list if it.get("is_active_item")}
    return {
        "heroes_by_id": heroes,
        "items_by_id": items_by_id,
        "items_by_class": items_by_class,
        "active_items_by_id": active_items_by_id,
    }


def _sample_standard_metadata() -> dict[str, Any]:
    return {
        "match_id": 153502247,
        "game_mode": 1,
        "winning_team": 0,
        "duration_s": 1800,
        "objectives": [
            {"team": 1, "destroyed_time_s": 500},
            {"team": 1, "destroyed_time_s": 950},
            {"team": 0, "destroyed_time_s": 620},
        ],
        "mid_boss": [{"team_killed": 0, "team_claimed": 0, "destroyed_time_s": 1620}],
        "damage_matrix": {
            "sample_time_s": [540, 1800],
            "source_details": {
                "stat_type": [0, 0, 0, 0, 0, 0, 6, 7],
                "source_name": [
                    "Bullet",
                    "Ability",
                    "Melee",
                    "citadel_weapon_warden_set",
                    "citadel_ability_bebop_laser_beam",
                    "citadel_ability_melee_warden",
                    "Citadel_Graph_CrowdControl_Stun",
                    "Citadel_Graph_Mitigation_SpiritResist",
                ],
            },
            "damage_dealers": [
                {
                    "dealer_player_slot": 7,
                    "damage_sources": [
                        {"source_details_index": 0, "damage_to_players": [{"target_player_slot": 6, "damage": [1200, 4000]}]},
                        {"source_details_index": 2, "damage_to_players": [{"target_player_slot": 6, "damage": [200, 1000]}]},
                        {"source_details_index": 3, "damage_to_players": [{"target_player_slot": 6, "damage": [1200, 4000]}]},
                        {"source_details_index": 5, "damage_to_players": [{"target_player_slot": 6, "damage": [200, 1000]}]},
                        {"source_details_index": 6, "damage_to_players": [{"target_player_slot": 6, "damage": [5000, 25000]}]},
                    ],
                },
                {
                    "dealer_player_slot": 8,
                    "damage_sources": [
                        {"source_details_index": 1, "damage_to_players": [{"target_player_slot": 6, "damage": [3000, 15000]}]},
                        {"source_details_index": 4, "damage_to_players": [{"target_player_slot": 6, "damage": [3000, 15000]}]},
                        {"source_details_index": 7, "damage_to_players": [{"target_player_slot": 6, "damage": [1000, 4500]}]},
                    ],
                },
            ],
        },
        "players": [
            {
                "account_id": DEFAULT_ACCOUNT_ID,
                "player_slot": 6,
                "team": 0,
                "hero_id": 19,
                "assigned_lane": 1,
                "level": 24,
                "kills": 6,
                "deaths": 8,
                "assists": 10,
                "net_worth": 38500,
                "last_hits": 140,
                "denies": 4,
                "player_match_outcome": 1,
                "death_details": [
                    {
                        "game_time_s": 540,
                        "time_to_kill_s": 6.5,
                        "killer_player_slot": 7,
                        "death_pos": {"x": 1000.0, "y": -500.0, "z": 256.0},
                        "death_duration_s": 22,
                    },
                    {
                        "game_time_s": 1100,
                        "time_to_kill_s": 4.2,
                        "killer_player_slot": 8,
                        "death_pos": {"x": -1200.0, "y": 800.0, "z": 256.0},
                        "death_duration_s": 42,
                    },
                ],
                "items": [
                    {"game_time_s": 120, "item_id": 1005, "sold_time_s": 0, "imbued_ability_id": 0},
                    {"game_time_s": 400, "item_id": 1001, "sold_time_s": 0, "imbued_ability_id": 2001},
                    {"game_time_s": 450, "item_id": 1003, "sold_time_s": 0, "imbued_ability_id": 0},
                    {"game_time_s": 1300, "item_id": 1002, "sold_time_s": 0, "imbued_ability_id": 0},
                    {"game_time_s": 1400, "item_id": 1004, "sold_time_s": 0, "imbued_ability_id": 0},
                ],
                "stats": [
                    {
                        "time_stamp_s": 540,
                        "net_worth": 6200,
                        "gold_lane_creep": 3200,
                        "gold_lane_creep_orbs": 1800,
                        "gold_neutral_creep": 400,
                        "gold_neutral_creep_orbs": 0,
                        "gold_player": 500,
                        "gold_player_orbs": 0,
                        "gold_boss": 0,
                        "gold_boss_orb": 0,
                        "gold_denied": 300,
                        "gold_treasure": 0,
                        "gold_death_loss": 0,
                        "creep_kills": 32,
                        "possible_creeps": 60,
                        "neutral_kills": 2,
                        "denies": 3,
                        "kills": 1,
                        "deaths": 1,
                        "assists": 1,
                        "player_damage": 3500,
                        "player_damage_taken": 4200,
                        "boss_damage": 800,
                    },
                    {
                        "time_stamp_s": 900,
                        "net_worth": 15200,
                        "gold_lane_creep": 6000,
                        "gold_lane_creep_orbs": 3000,
                        "gold_neutral_creep": 2200,
                        "gold_neutral_creep_orbs": 300,
                        "gold_player": 2200,
                        "gold_player_orbs": 300,
                        "gold_boss": 600,
                        "gold_boss_orb": 0,
                        "gold_denied": 400,
                        "gold_treasure": 200,
                        "gold_death_loss": 0,
                        "creep_kills": 70,
                        "possible_creeps": 110,
                        "neutral_kills": 12,
                        "denies": 4,
                        "kills": 3,
                        "deaths": 3,
                        "assists": 4,
                        "player_damage": 12000,
                        "player_damage_taken": 11000,
                        "boss_damage": 1500,
                    },
                    {
                        "time_stamp_s": 1500,
                        "net_worth": 30100,
                        "gold_lane_creep": 10000,
                        "gold_lane_creep_orbs": 5000,
                        "gold_neutral_creep": 5000,
                        "gold_neutral_creep_orbs": 500,
                        "gold_player": 5000,
                        "gold_player_orbs": 600,
                        "gold_boss": 2200,
                        "gold_boss_orb": 300,
                        "gold_denied": 400,
                        "gold_treasure": 500,
                        "gold_death_loss": 0,
                        "creep_kills": 115,
                        "possible_creeps": 180,
                        "neutral_kills": 24,
                        "denies": 4,
                        "kills": 5,
                        "deaths": 6,
                        "assists": 8,
                        "player_damage": 24000,
                        "player_damage_taken": 17000,
                        "boss_damage": 2200,
                    },
                    {
                        "time_stamp_s": 1800,
                        "net_worth": 38500,
                        "gold_lane_creep": 12000,
                        "gold_lane_creep_orbs": 6000,
                        "gold_neutral_creep": 6500,
                        "gold_neutral_creep_orbs": 500,
                        "gold_player": 7500,
                        "gold_player_orbs": 800,
                        "gold_boss": 3200,
                        "gold_boss_orb": 400,
                        "gold_denied": 400,
                        "gold_treasure": 600,
                        "gold_death_loss": 0,
                        "creep_kills": 140,
                        "possible_creeps": 210,
                        "neutral_kills": 30,
                        "denies": 4,
                        "kills": 6,
                        "deaths": 8,
                        "assists": 10,
                        "player_damage": 31000,
                        "player_damage_taken": 20000,
                        "boss_damage": 2500,
                        "damage_mitigated": 14000,
                        "shots_hit": 600,
                        "shots_missed": 400,
                        "hero_bullets_hit": 100,
                        "hero_bullets_hit_crit": 25,
                    },
                ],
            },
            {
                "account_id": 222222,
                "player_slot": 2,
                "team": 0,
                "hero_id": 7,
                "assigned_lane": 1,
                "kills": 9,
                "deaths": 4,
                "assists": 12,
                "net_worth": 42000,
                "stats": [
                    {"time_stamp_s": 540, "net_worth": 7000, "gold_lane_creep": 3000, "gold_lane_creep_orbs": 1900, "gold_denied": 200, "creep_kills": 45, "denies": 8, "kills": 2, "deaths": 0},
                    {"time_stamp_s": 1800, "net_worth": 42000, "boss_damage": 28000},
                ],
            },
            {
                "account_id": 333333,
                "player_slot": 7,
                "team": 1,
                "hero_id": 25,
                "assigned_lane": 1,
                "kills": 10,
                "deaths": 5,
                "assists": 8,
                "net_worth": 40000,
                "stats": [
                    {"time_stamp_s": 540, "net_worth": 7600, "gold_lane_creep": 3100, "gold_lane_creep_orbs": 2000, "gold_denied": 250, "creep_kills": 50, "denies": 10, "kills": 2, "deaths": 0},
                    {"time_stamp_s": 1800, "net_worth": 40000, "boss_damage": 12000},
                ],
            },
            {
                "account_id": 444444,
                "player_slot": 8,
                "team": 1,
                "hero_id": 15,
                "assigned_lane": 1,
                "kills": 8,
                "deaths": 6,
                "assists": 9,
                "net_worth": 37000,
                "stats": [
                    {"time_stamp_s": 540, "net_worth": 7200, "gold_lane_creep": 2900, "gold_lane_creep_orbs": 1900, "gold_denied": 150, "creep_kills": 42, "denies": 6, "kills": 1, "deaths": 1},
                    {"time_stamp_s": 1800, "net_worth": 37000, "boss_damage": 10000},
                ],
            },
        ],
    }


def _sample_brawl_metadata() -> dict[str, Any]:
    return {
        "match_id": 153467453,
        "game_mode": 4,
        "winning_team": 0,
        "duration_s": 720,
        "street_brawl_rounds": [
            {"round_duration_s": 90, "winning_team": 0},
            {"round_duration_s": 180, "winning_team": 1},
            {"round_duration_s": 210, "winning_team": 0},
        ],
        "damage_matrix": {
            "source_details": {
                "stat_type": [0, 0],
                "source_name": ["Bullet", "Ability"],
            },
            "damage_dealers": [
                {
                    "dealer_player_slot": 5,
                    "damage_sources": [
                        {"source_details_index": 0, "damage_to_players": [{"target_player_slot": 4, "damage": [9000]}]},
                        {"source_details_index": 1, "damage_to_players": [{"target_player_slot": 4, "damage": [3000]}]},
                    ],
                }
            ],
        },
        "players": [
            {
                "account_id": DEFAULT_ACCOUNT_ID,
                "player_slot": 4,
                "team": 0,
                "hero_id": 13,
                "kills": 5,
                "deaths": 4,
                "assists": 7,
                "net_worth": 32000,
                "last_hits": 40,
                "denies": 0,
                "player_match_outcome": 1,
                "items": [
                    {"game_time_s": 20, "item_id": 1005, "sold_time_s": 0, "imbued_ability_id": 0},
                    {"game_time_s": 160, "item_id": 1001, "sold_time_s": 0, "imbued_ability_id": 0},
                    {"game_time_s": 420, "item_id": 1006, "sold_time_s": 0, "imbued_ability_id": 0},
                ],
                "death_details": [
                    {"game_time_s": 60, "time_to_kill_s": 4.5, "killer_player_slot": 5, "death_duration_s": 20},
                    {"game_time_s": 210, "time_to_kill_s": 5.1, "killer_player_slot": 5, "death_duration_s": 25},
                    {"game_time_s": 310, "time_to_kill_s": 8.0, "killer_player_slot": 6, "death_duration_s": 25},
                    {"game_time_s": 500, "time_to_kill_s": 6.2, "killer_player_slot": 5, "death_duration_s": 25},
                ],
                "stats": [
                    {"time_stamp_s": 360, "net_worth": 18000, "kills": 2, "deaths": 3, "assists": 3, "player_damage": 12000, "player_damage_taken": 7000},
                    {"time_stamp_s": 720, "net_worth": 32000, "kills": 5, "deaths": 4, "assists": 7, "player_damage": 26000, "player_damage_taken": 12000},
                ],
            },
            {
                "account_id": 9001,
                "player_slot": 1,
                "team": 0,
                "hero_id": 7,
                "kills": 6,
                "deaths": 2,
                "assists": 6,
                "net_worth": 31000,
                "items": [{"game_time_s": 22, "item_id": 1005, "sold_time_s": 0}],
                "death_details": [
                    {"game_time_s": 250, "time_to_kill_s": 10.0, "killer_player_slot": 5, "death_duration_s": 25},
                    {"game_time_s": 540, "time_to_kill_s": 9.0, "killer_player_slot": 6, "death_duration_s": 25},
                ],
                "stats": [{"time_stamp_s": 720, "net_worth": 31000, "player_damage": 24000}],
            },
            {
                "account_id": 9002,
                "player_slot": 5,
                "team": 1,
                "hero_id": 25,
                "kills": 7,
                "deaths": 4,
                "assists": 4,
                "net_worth": 33000,
                "items": [{"game_time_s": 162, "item_id": 1005, "sold_time_s": 0}],
                "death_details": [
                    {"game_time_s": 85, "time_to_kill_s": 7.0, "killer_player_slot": 4, "death_duration_s": 20},
                    {"game_time_s": 580, "time_to_kill_s": 12.0, "killer_player_slot": 1, "death_duration_s": 25},
                ],
                "stats": [{"time_stamp_s": 720, "net_worth": 33000, "player_damage": 25000}],
            },
            {
                "account_id": 9003,
                "player_slot": 6,
                "team": 1,
                "hero_id": 15,
                "kills": 4,
                "deaths": 5,
                "assists": 6,
                "net_worth": 29000,
                "items": [{"game_time_s": 422, "item_id": 1005, "sold_time_s": 0}],
                "death_details": [
                    {"game_time_s": 75, "time_to_kill_s": 6.0, "killer_player_slot": 1, "death_duration_s": 20},
                ],
                "stats": [{"time_stamp_s": 720, "net_worth": 29000, "player_damage": 20000}],
            },
        ],
    }


class MockDeadlockClient:
    """In-memory mock DeadlockAPIClient recording all SQL queries for strict linting."""

    def __init__(
        self,
        schema: dict[str, dict[str, str]],
        handlers: dict[str, Any],
        history: list[dict[str, Any]] | None = None,
        assets: dict[str, Any] | None = None,
    ) -> None:
        self.schema = schema
        self.handlers = handlers
        self.history = history or []
        self.assets = assets or _sample_assets()
        self.batches: list[list[str]] = []

    def get_match_history(self, account_id: int = DEFAULT_ACCOUNT_ID) -> list[dict[str, Any]]:
        return list(self.history)

    def get_assets(self) -> dict[str, Any]:
        return self.assets

    def get_demo_schema(self, match_id: int) -> dict[str, dict[str, str]]:
        return self.schema

    def run_demo_queries(self, match_id: int, queries: list[str]) -> tuple[list[list[dict[str, Any]]], int]:
        self.batches.append(list(queries))
        results: list[list[dict[str, Any]]] = []
        for q in queries:
            m = re.search(r"\bFROM\s+([A-Za-z0-9_\"`]+)", q)
            table = m.group(1) if m else ""
            rows = self.handlers(table, q) if callable(self.handlers) else self.handlers.get(table, [])
            results.append(rows)
        return (results, len(queries) * 2)


def _full_demo_schema() -> dict[str, dict[str, str]]:
    return {
        "CCitadelPlayerController": {
            "tick": "Int32",
            "entity_index": "Int32",
            "delta_type": "Utf8",
            "m_steamID": "UInt64",
            "m_iszPlayerName": "Utf8",
            "m_iTeamNum": "UInt64",
            "m_unLobbyPlayerSlot": "UInt64",
            "m_hHeroPawn": "UInt32",
            "m_PlayerDataGlobal__m_nHeroID": "Int64",
            "m_PlayerDataGlobal__m_iGold": "Int64",
            "m_PlayerDataGlobal__m_iGoldNetWorth": "Int64",
            "m_PlayerDataGlobal__m_flUltimateCooldownStart": "Float32",
            "m_PlayerDataGlobal__m_flUltimateCooldownEnd": "Float32",
        },
        "CCitadelGameRulesProxy": {
            "tick": "Int32",
            "entity_index": "Int32",
            "m_pGameRules__m_flGameStartTime": "Float32",
            "m_pGameRules__m_eGameState": "Binary",
        },
        "HeroKilledEvent": {
            "tick": "Int32",
            "entindex_victim": "Int32",
            "entindex_attacker": "Int32",
            "entindex_assisters": "List",
            "killer_ability_id": "Int32",
            "first_blood": "Boolean",
        },
        "ImportantAbilityUsedEvent": {
            "tick": "Int32",
            "player": "UInt32",
            "caster": "UInt32",
            "ability_name": "Utf8",
        },
        "ItemPurchaseNotificationEvent": {
            "tick": "Int32",
            "userid": "Int32",
            "ability_id": "UInt32",
            "sell": "Boolean",
        },
        "CCitadel_Ability_HoldMelee": {
            "tick": "Int32",
            "entity_index": "Int32",
            "delta_type": "Utf8",
            "m_hOwnerEntity": "UInt32",
            "m_flCooldownStart": "Float32",
            "m_flCooldownEnd": "Float32",
            "m_bChanneling": "Boolean",
            "m_bInCastDelay": "Boolean",
        },
        "CCitadel_Ability_MeleeParry": {
            "tick": "Int32",
            "entity_index": "Int32",
            "delta_type": "Utf8",
            "m_hOwnerEntity": "UInt32",
            "m_flCooldownStart": "Float32",
            "m_flCooldownEnd": "Float32",
            "m_bChanneling": "Boolean",
            "m_bInCastDelay": "Boolean",
        },
        "MapPingEvent": {
            "tick": "Int32",
            "ping_data": "Struct",
            "event_type": "Int32",
            "is_minimap_ping": "Boolean",
            "pinged_hero_name": "Utf8",
        },
        "AbilityPingEvent": {
            "tick": "Int32",
            "ping_data": "Struct",
            "ability_id": "UInt32",
            "ability_cooldown": "Float32",
        },
        "CCitadelPlayerPawn": {
            "tick": "Int32",
            "entity_index": "Int32",
            "CBodyComponent__m_cellX": "UInt64",
            "CBodyComponent__m_cellY": "UInt64",
            "CBodyComponent__m_cellZ": "UInt64",
            "CBodyComponent__m_vecX": "Float32",
            "CBodyComponent__m_vecY": "Float32",
            "CBodyComponent__m_vecZ": "Float32",
            "m_iHealth": "Int64",
            "m_iMaxHealth": "Int64",
            "m_angEyeAngles__y": "Float32",
            "m_iEnemyPlayerAimTargetBitVec": "UInt64",
            "m_tLastPlayerRevealTime": "Float32",
            "m_bInItemShopZone": "Boolean",
        },
        "DamageEvent": {
            "tick": "Int32",
            "damage": "Int32",
            "damage_absorbed": "Int32",
            "citadel_type": "Int32",
            "crit_damage": "Int32",
            "hitgroup_id": "Int32",
            "entindex_attacker": "Int32",
            "entindex_victim": "Int32",
            "ability_id": "Int32",
            "victim_health_new": "Int32",
            "victim_health_max": "Int32",
        },
        "CCitadel_Item_WarpStone": {
            "tick": "Int32",
            "entity_index": "Int32",
            "m_hOwnerEntity": "UInt32",
            "m_flCooldownStart": "Float32",
            "m_flCooldownEnd": "Float32",
            "m_iRemainingCharges": "Int32",
        },
        "CCitadel_Item_Bubble": {
            "tick": "Int32",
            "entity_index": "Int32",
            "m_hOwnerEntity": "UInt32",
            "m_flCooldownStart": "Float32",
            "m_flCooldownEnd": "Float32",
            "m_iRemainingCharges": "Int32",
        },
        "CCitadel_Ability_ShivDash": {
            "tick": "Int32",
            "entity_index": "Int32",
            "m_hOwnerEntity": "UInt32",
            "m_flCooldownStart": "Float32",
            "m_flCooldownEnd": "Float32",
            "m_iRemainingCharges": "Int32",
        },
        "CCitadel_Ability_Shiv_KillingBlow": {
            "tick": "Int32",
            "entity_index": "Int32",
            "m_hOwnerEntity": "UInt32",
            "m_flCooldownStart": "Float32",
            "m_flCooldownEnd": "Float32",
            "m_iRemainingCharges": "Int32",
        },
        # Include forbidden tables in schema to verify demo_forensics NEVER queries them!
        "StaminaConsumedEvent": {"tick": "Int32"},
        "BulletHitEvent": {"tick": "Int32"},
        "DeathReplayDataEvent": {"tick": "Int32"},
        "MeleeHitEvent": {"tick": "Int32"},
        "AbilityLateFailureEvent": {"tick": "Int32"},
        "STeamFOWEntity": {"tick": "Int32"},
    }


class TestMetaForensics(unittest.TestCase):
    def test_standard_6v6_macro_lane_economy_build_and_damage_matrix(self) -> None:
        assets = _sample_assets()
        metadata = _sample_standard_metadata()
        patch_analytics = {
            "hero_build_stats": [
                {"hero_id": 19, "hero_build_id": 500, "matches": 10000, "wins": 5400},
            ],
            "item_wpa_stats": [
                {"item_id": 1001, "bucket": 0, "wpa": 1.15, "grade": "clearly_better", "purchases": 50000},
                {"item_id": 1007, "bucket": 0, "wpa": 1.85, "grade": "clearly_better", "purchases": 42000},
                {"item_id": 1005, "bucket": 0, "wpa": -0.75, "grade": "worse", "purchases": 12000},
            ],
            "hero_counter_stats": [
                {"hero_id": 19, "enemy_hero_id": 25, "matches_played": 2000, "wins": 920, "kills": 12000, "deaths": 13000},
            ],
        }

        summary = analyze_meta(metadata, assets, patch_analytics, account_id=DEFAULT_ACCOUNT_ID)
        self.assertEqual(summary.match_id, 153502247)
        self.assertEqual(summary.game_mode, 1)
        self.assertEqual(summary.game_mode_label, "6v6 Standard")
        self.assertTrue(summary.won)
        self.assertEqual(summary.brawl_rounds, [])

        # Lane summary at 9m vs lane opponents (Warden 7600, Bebop 7200 -> avg 7400 vs target 6200 = -1200)
        self.assertTrue(summary.lane_summary["applicable"])
        self.assertEqual(summary.lane_summary["last_hits_9m"], 32)
        self.assertEqual(summary.lane_summary["denies_9m"], 3)
        self.assertAlmostEqual(summary.lane_summary["lane_net_worth_diff_9m"], -1200.0)
        self.assertEqual(summary.lane_summary["lane_status"], "behind")
        self.assertEqual(summary.lane_summary["objectives"]["mid_boss_kills_team"], 1)
        self.assertAlmostEqual(summary.lane_summary["objectives"]["boss_damage_share_pct"], 8.2, places=1)

        # Economy snapshots at 9m, 15m, 25m, End
        labels = [s["label"] for s in summary.economy_snapshots]
        self.assertEqual(labels, ["9m", "15m", "25m", "End"])
        self.assertEqual(summary.economy_snapshots[0]["soul_sources"]["lane_total"], 5000)

        # Enemy damage profile MUST NOT double-count aggregates + individual sources
        edp = summary.enemy_damage_profile
        self.assertEqual(edp["total_damage_taken"], 20000)
        self.assertEqual(edp["bullet_damage"], 4000)
        self.assertEqual(edp["melee_damage"], 1000)
        self.assertEqual(edp["spirit_damage"], 15000)
        self.assertEqual(edp["dominant_threat_type"], "spirit")
        self.assertEqual(edp["cc_received_ms"]["Stun"], 25000)

        # Build audit: imbue, late spirit defense note (1400s > 1200s), patch WPA benchmarks
        self.assertEqual(len(summary.build_audit["imbues"]), 1)
        self.assertEqual(summary.build_audit["imbues"][0]["imbued_ability_name"], "Slice and Dice")
        self.assertTrue(any("late" in note.lower() for note in summary.build_audit["defense_audit_notes"]))
        self.assertEqual(summary.build_audit["missed_high_wpa_items"][0]["name"], "Escalating Exposure")
        self.assertEqual(len(summary.patch_benchmarks["enemy_matchups"]), 1)

        # JSON-safe serialization
        parsed = json.loads(summary.to_json())
        self.assertEqual(parsed["game_mode"], 1)

    def test_duo_lane_low_last_hits_not_flagged_when_wave_souls_captured(self) -> None:
        assets = _sample_assets()

        # Case A: Low literal last hits (14/37 = 37.8%) in a 2v2 duo lane,
        # but high proximity/orb wave capture (3,974 vs partner 3,378) and +11 orb deny swing.
        meta_good = _sample_standard_metadata()
        p_me, p_ally, p_opp1, p_opp2 = meta_good["players"]
        p_me["stats"][0].update(
            {
                "net_worth": 5913,
                "gold_lane_creep": 2018,
                "gold_lane_creep_orbs": 1956,
                "gold_denied": 309,
                "creep_kills": 14,
                "possible_creeps": 37,
                "denies": 11,
            }
        )
        p_ally["stats"][0].update(
            {
                "net_worth": 5118,
                "gold_lane_creep": 1699,
                "gold_lane_creep_orbs": 1679,
                "gold_denied": 254,
                "creep_kills": 18,
                "denies": 0,
            }
        )
        p_opp1["stats"][0].update(
            {
                "net_worth": 5968,
                "gold_lane_creep": 2455,
                "gold_lane_creep_orbs": 1324,
                "gold_denied": 0,
                "denies": 0,
            }
        )
        p_opp2["stats"][0].update(
            {
                "net_worth": 5058,
                "gold_lane_creep": 1957,
                "gold_lane_creep_orbs": 1259,
                "gold_denied": 0,
                "denies": 0,
            }
        )

        good = analyze_meta(meta_good, assets, {}, account_id=DEFAULT_ACCOUNT_ID)
        good_leak_ids = {lk["id"] for lk in good.key_leaks}
        self.assertEqual(good.lane_summary["wave_souls_9m"], 3974)
        self.assertAlmostEqual(good.lane_summary["wave_souls_diff_vs_ally_9m"], 596.0)
        self.assertEqual(good.lane_summary["net_orb_deny_swing_9m"], 11)
        self.assertNotIn("low_lane_cs_efficiency", good_leak_ids)
        self.assertNotIn("low_lane_wave_soul_capture", good_leak_ids)
        self.assertNotIn("negative_lane_orb_deny_swing", good_leak_ids)
        self.assertIn("wave_souls_9m", good.lobby_benchmarks["metrics"])
        self.assertNotIn("last_hits_9m", good.lobby_benchmarks["metrics"])

        # Case B: Missed waves out of 42m/18m range (2,732 vs partner 4,248 = -1,516)
        # AND enemy duo won floating-orb deny war (5 vs 10 = -5 swing).
        meta_bad = _sample_standard_metadata()
        b_me, b_ally, b_opp1, b_opp2 = meta_bad["players"]
        b_me["stats"][0].update(
            {
                "net_worth": 4790,
                "gold_lane_creep": 1520,
                "gold_lane_creep_orbs": 1212,
                "gold_denied": 162,
                "creep_kills": 8,
                "possible_creeps": 11,
                "denies": 5,
            }
        )
        b_ally["stats"][0].update(
            {
                "net_worth": 5920,
                "gold_lane_creep": 2327,
                "gold_lane_creep_orbs": 1921,
                "gold_denied": 107,
                "denies": 0,
            }
        )
        b_opp1["stats"][0].update(
            {
                "net_worth": 5743,
                "gold_lane_creep": 2066,
                "gold_lane_creep_orbs": 901,
                "gold_denied": 234,
                "denies": 9,
            }
        )
        b_opp2["stats"][0].update(
            {
                "net_worth": 6634,
                "gold_lane_creep": 2806,
                "gold_lane_creep_orbs": 1222,
                "gold_denied": 288,
                "denies": 1,
            }
        )

        bad = analyze_meta(meta_bad, assets, {}, account_id=DEFAULT_ACCOUNT_ID)
        bad_leak_ids = {lk["id"] for lk in bad.key_leaks}
        self.assertAlmostEqual(bad.lane_summary["wave_souls_diff_vs_ally_9m"], -1516.0)
        self.assertEqual(bad.lane_summary["net_orb_deny_swing_9m"], -5)
        self.assertIn("low_lane_wave_soul_capture", bad_leak_ids)
        self.assertIn("negative_lane_orb_deny_swing", bad_leak_ids)
        self.assertNotIn("low_lane_cs_efficiency", bad_leak_ids)

    def test_street_brawl_4v4_rounds_opening_picks_and_drafts(self) -> None:
        assets = _sample_assets()
        metadata = _sample_brawl_metadata()

        summary = analyze_meta(metadata, assets, {}, account_id=DEFAULT_ACCOUNT_ID)
        self.assertEqual(summary.game_mode, 4)
        self.assertEqual(summary.game_mode_label, "4v4 Street Brawl")
        self.assertTrue(summary.won)
        self.assertFalse(summary.lane_summary["applicable"])
        self.assertEqual(len(summary.brawl_rounds), 3)

        # Round 1: target drafted Rapid Rounds at 20s and died at 60s (opening pick on team 0)
        r1 = summary.brawl_rounds[0]
        self.assertTrue(r1["won_round"])
        self.assertTrue(r1["target_was_opening_pick"])
        self.assertEqual([it["name"] for it in r1["drafted_items"]], ["Rapid Rounds"])

        # Round 2: lost round, drafted Warp Stone at 160s, died twice (first team 0 death at 210s)
        r2 = summary.brawl_rounds[1]
        self.assertFalse(r2["won_round"])
        self.assertEqual(r2["target_deaths_count"], 2)
        self.assertTrue(r2["target_was_opening_pick"])
        self.assertEqual([it["name"] for it in r2["drafted_items"]], ["Warp Stone"])

        # Round 3: won round, drafted Divine Barrier at 420s, first team 0 death at 500s
        r3 = summary.brawl_rounds[2]
        self.assertTrue(r3["won_round"])
        self.assertEqual(summary.lane_summary["opening_pick_deaths_count"], 3)
        self.assertAlmostEqual(summary.lane_summary["target_damage_share_pct"], 52.0, places=1)
        self.assertTrue(any(lk["id"] == "brawl_opening_picks" for lk in summary.key_leaks))

    def test_analyze_player_trends_splits_modes_and_finds_leaks(self) -> None:
        history = [
            # 3 Standard 6v6 games (1 win, 2 losses with high deaths/10m & low denies)
            {
                "match_id": 101,
                "start_time": 1700000300,
                "game_mode": 1,
                "hero_id": 19,
                "player_team": 0,
                "match_result": 0,
                "player_match_outcome": 1,
                "match_duration_s": 1800,
                "player_kills": 10,
                "player_deaths": 3,
                "player_assists": 11,
                "last_hits": 180,
                "denies": 3,
                "net_worth": 36000,
            },
            {
                "match_id": 102,
                "start_time": 1700000200,
                "game_mode": 1,
                "hero_id": 19,
                "player_team": 0,
                "match_result": 1,
                "player_match_outcome": 2,
                "match_duration_s": 1800,
                "player_kills": 4,
                "player_deaths": 10,
                "player_assists": 5,
                "last_hits": 110,
                "denies": 2,
                "net_worth": 24000,
            },
            {
                "match_id": 103,
                "start_time": 1700000100,
                "game_mode": 1,
                "hero_id": 19,
                "player_team": 1,
                "match_result": 0,
                "player_match_outcome": 2,
                "match_duration_s": 1800,
                "player_kills": 3,
                "player_deaths": 11,
                "player_assists": 4,
                "last_hits": 105,
                "denies": 1,
                "net_worth": 23000,
            },
            # 2 Street Brawl 4v4 games
            {
                "match_id": 201,
                "start_time": 1700000400,
                "game_mode": 4,
                "hero_id": 13,
                "player_team": 0,
                "match_result": 0,
                "player_match_outcome": 1,
                "match_duration_s": 1200,
                "player_kills": 8,
                "player_deaths": 9,
                "player_assists": 10,
                "last_hits": 50,
                "denies": 0,
                "net_worth": 42000,
                "brawl_score_team0": 3,
                "brawl_score_team1": 1,
                "brawl_avg_round_time_s": 210,
            },
            {
                "match_id": 202,
                "start_time": 1700000350,
                "game_mode": 4,
                "hero_id": 13,
                "player_team": 0,
                "match_result": 1,
                "player_match_outcome": 2,
                "match_duration_s": 1000,
                "player_kills": 4,
                "player_deaths": 8,
                "player_assists": 5,
                "last_hits": 35,
                "denies": 0,
                "net_worth": 30000,
                "brawl_score_team0": 1,
                "brawl_score_team1": 3,
                "brawl_avg_round_time_s": 180,
            },
        ]
        client = MockDeadlockClient(schema={}, handlers={}, history=history)
        trends = analyze_player_trends(client, account_id=DEFAULT_ACCOUNT_ID, limit=29)

        self.assertEqual(trends["total_matches_analyzed"], 5)
        std = trends["modes"]["standard_6v6"]
        brawl = trends["modes"]["street_brawl_4v4"]
        self.assertEqual(std["matches"], 3)
        self.assertEqual(std["wins"], 1)
        self.assertEqual(std["heroes"][0]["hero_name"], "Shiv")
        self.assertEqual(brawl["matches"], 2)
        self.assertEqual(brawl["wins"], 1)
        self.assertEqual(brawl["heroes"][0]["hero_name"], "Haze")
        self.assertEqual(brawl["avg_brawl_round_time_s"], 195.0)

        leak_ids = {lk["id"] for lk in trends["recurring_leaks"]}
        self.assertIn("loss_death_spike", leak_ids)
        self.assertIn("loss_farm_dropoff", leak_ids)
        self.assertIn("low_denies_standard", leak_ids)

    def test_lobby_and_rank_benchmarks_and_inverse_death_ranking(self) -> None:
        metadata = _sample_standard_metadata()
        assets = _sample_assets()
        player_ranks = {
            DEFAULT_ACCOUNT_ID: {"account_id": DEFAULT_ACCOUNT_ID, "badge": 0, "rank": 0, "subrank": 0},
            222222: {"account_id": 222222, "badge": 33, "rank": 3, "subrank": 3},
            333333: {"account_id": 333333, "badge": 43, "rank": 4, "subrank": 3},
        }
        rank_hero_bench = {
            "hero_id": 19,
            "matches": 12000,
            "winrate_pct": 49.5,
            "avg_kills": 7.5,
            "avg_deaths": 8.0,
            "avg_assists": 10.0,
            "avg_kda": 2.19,
            "avg_net_worth": 38000.0,
            "avg_last_hits": 160.0,
            "avg_denies": 5.0,
            "avg_player_damage": 35000.0,
            "avg_boss_damage": 5000.0,
            "avg_accuracy_pct": 52.0,
            "min_badge": 31,
            "max_badge": 46,
            "duration_window_s": [1500, 2100],
        }
        summary = analyze_meta(
            metadata,
            assets,
            patch_analytics={},
            account_id=DEFAULT_ACCOUNT_ID,
            player_ranks=player_ranks,
            rank_hero_benchmark=rank_hero_bench,
        )
        lb = summary.lobby_benchmarks
        self.assertEqual(lb["ranked_peers_count"], 2)
        self.assertEqual(lb["bracket_source"], "lobby_peer_ranks")
        self.assertIn("Acolyte 3", lb["bracket_label"])
        self.assertIn("souls_per_min", lb["metrics"])
        self.assertIn("deaths_per_10m", lb["metrics"])
        self.assertFalse(lb["metrics"]["deaths_per_10m"]["higher_is_better"])
        # Verify rank is 1..N
        self.assertGreaterEqual(lb["metrics"]["deaths_per_10m"]["rank"], 1)
        self.assertLessEqual(lb["metrics"]["deaths_per_10m"]["rank"], lb["lobby_size"])

        rb = summary.rank_benchmarks
        self.assertEqual(rb["matches"], 12000)
        self.assertIn("net_worth", rb["metrics"])
        self.assertIn("deaths", rb["metrics"])
        self.assertFalse(rb["metrics"]["deaths"]["higher_is_better"])
        # Verify roster carries peer ranks
        by_acc = {r.account_id: r for r in summary.roster}
        self.assertEqual(by_acc[222222].rank_name, "Acolyte 3")
        self.assertEqual(by_acc[333333].rank_name, "Sentinel 3")


class TestDemoForensics(unittest.TestCase):
    def _build_mock_demo_client(self) -> MockDeadlockClient:
        schema = _full_demo_schema()
        tick_offset = 640  # 10s demo pre-roll
        game_start_curtime = 45.0

        # Death 1 @ match_time=540s -> tick = 540*64 + 640 = 35200
        # Death 2 @ match_time=1100s -> tick = 1100*64 + 640 = 71040
        d1_tick = 540 * 64 + tick_offset
        d2_tick = 1100 * 64 + tick_offset
        d1_ct = curtime_for_tick(d1_tick, game_start_curtime)
        d2_ct = curtime_for_tick(d2_tick, game_start_curtime)

        # Entity indices:
        # Target (Shiv): ctrl=1, pawn=101
        # Ally (Seven): ctrl=2, pawn=102
        # Enemy 1 (Warden): ctrl=3, pawn=103
        # Enemy 2 (Bebop): ctrl=4, pawn=104
        target_sid64 = account_to_steam64(DEFAULT_ACCOUNT_ID)

        def handler(table: str, sql: str) -> list[dict[str, Any]]:
            if table == "CCitadelPlayerController":
                if "delta_type = 'create'" in sql:
                    return [
                        {
                            "tick": 0,
                            "entity_index": 1,
                            "m_steamID": target_sid64,
                            "m_iszPlayerName": "NessDan",
                            "m_iTeamNum": _encode_le8(2),
                            "m_unLobbyPlayerSlot": 6,
                            "m_hHeroPawn": _make_handle(101),
                            "m_PlayerDataGlobal__m_nHeroID": 19,
                        },
                        {
                            "tick": 0,
                            "entity_index": 2,
                            "m_steamID": account_to_steam64(222222),
                            "m_iszPlayerName": "AllySeven",
                            "m_iTeamNum": _encode_le8(2),
                            "m_unLobbyPlayerSlot": 2,
                            "m_hHeroPawn": _make_handle(102),
                            "m_PlayerDataGlobal__m_nHeroID": 7,
                        },
                        {
                            "tick": 0,
                            "entity_index": 3,
                            "m_steamID": account_to_steam64(333333),
                            "m_iszPlayerName": "EnemyWarden",
                            "m_iTeamNum": _encode_le8(3),
                            "m_unLobbyPlayerSlot": 7,
                            "m_hHeroPawn": _make_handle(103),
                            "m_PlayerDataGlobal__m_nHeroID": 25,
                        },
                        {
                            "tick": 0,
                            "entity_index": 4,
                            "m_steamID": account_to_steam64(444444),
                            "m_iszPlayerName": "EnemyBebop",
                            "m_iTeamNum": _encode_le8(3),
                            "m_unLobbyPlayerSlot": 8,
                            "m_hHeroPawn": _make_handle(104),
                            "m_PlayerDataGlobal__m_nHeroID": 15,
                        },
                    ]
                if "DISTINCT" in sql:
                    return [
                        {"entity_index": 1, "m_hHeroPawn": _make_handle(101), "m_PlayerDataGlobal__m_nHeroID": 19},
                        {"entity_index": 2, "m_hHeroPawn": _make_handle(102), "m_PlayerDataGlobal__m_nHeroID": 7},
                        {"entity_index": 3, "m_hHeroPawn": _make_handle(103), "m_PlayerDataGlobal__m_nHeroID": 25},
                        {"entity_index": 4, "m_hHeroPawn": _make_handle(104), "m_PlayerDataGlobal__m_nHeroID": 15},
                    ]
                if "tick % 384 = 0" in sql:
                    return [
                        {"tick": 34944, "entity_index": 1, "m_iTeamNum": _encode_le8(2), "m_PlayerDataGlobal__m_iGold": 1900, "m_PlayerDataGlobal__m_iGoldNetWorth": 6200},
                        {"tick": 34944, "entity_index": 2, "m_iTeamNum": _encode_le8(2), "m_PlayerDataGlobal__m_iGold": 500, "m_PlayerDataGlobal__m_iGoldNetWorth": 7000},
                        {"tick": 34944, "entity_index": 3, "m_iTeamNum": _encode_le8(3), "m_PlayerDataGlobal__m_iGold": 400, "m_PlayerDataGlobal__m_iGoldNetWorth": 7600},
                        {"tick": 34944, "entity_index": 4, "m_iTeamNum": _encode_le8(3), "m_PlayerDataGlobal__m_iGold": 600, "m_PlayerDataGlobal__m_iGoldNetWorth": 7200},
                        {"tick": 70656, "entity_index": 1, "m_iTeamNum": _encode_le8(2), "m_PlayerDataGlobal__m_iGold": 3400, "m_PlayerDataGlobal__m_iGoldNetWorth": 24000},
                        {"tick": 70656, "entity_index": 2, "m_iTeamNum": _encode_le8(2), "m_PlayerDataGlobal__m_iGold": 900, "m_PlayerDataGlobal__m_iGoldNetWorth": 26000},
                        {"tick": 70656, "entity_index": 3, "m_iTeamNum": _encode_le8(3), "m_PlayerDataGlobal__m_iGold": 700, "m_PlayerDataGlobal__m_iGoldNetWorth": 25000},
                        {"tick": 70656, "entity_index": 4, "m_iTeamNum": _encode_le8(3), "m_PlayerDataGlobal__m_iGold": 800, "m_PlayerDataGlobal__m_iGoldNetWorth": 23000},
                    ]
                # Batch 2 exact death-tick unspent souls + ult cooldown
                return [
                    {
                        "tick": d1_tick - 16,
                        "entity_index": 1,
                        "m_PlayerDataGlobal__m_iGold": 2150,  # >= 1600 warning
                        "m_PlayerDataGlobal__m_iGoldNetWorth": 6350,
                        "m_PlayerDataGlobal__m_flUltimateCooldownStart": d1_ct - 1.5,  # used right before death
                        "m_PlayerDataGlobal__m_flUltimateCooldownEnd": d1_ct + 143.5,
                    },
                    {
                        "tick": d2_tick - 16,
                        "entity_index": 1,
                        "m_PlayerDataGlobal__m_iGold": 3850,  # >= 3200 critical
                        "m_PlayerDataGlobal__m_iGoldNetWorth": 24500,
                        "m_PlayerDataGlobal__m_flUltimateCooldownStart": d2_ct - 200.0,
                        "m_PlayerDataGlobal__m_flUltimateCooldownEnd": d2_ct - 55.0,  # off cooldown!
                    },
                ]

            if table == "CCitadelGameRulesProxy":
                return [
                    {
                        "tick": 64,
                        "m_pGameRules__m_flGameStartTime": game_start_curtime,
                        "m_pGameRules__m_eGameState": _encode_le8(7),
                    }
                ]

            if table == "HeroKilledEvent":
                return [
                    {
                        "tick": d1_tick,
                        "entindex_victim": 101,
                        "entindex_attacker": 103,
                        "entindex_assisters": [104],
                        "killer_ability_id": 0,
                        "first_blood": True,
                    },
                    {
                        "tick": d2_tick,
                        "entindex_victim": 101,
                        "entindex_attacker": 104,
                        "entindex_assisters": [],
                        "killer_ability_id": 0,
                        "first_blood": False,
                    },
                ]

            if table == "ImportantAbilityUsedEvent":
                return [
                    # Decay (upgrade_rupture) cast way earlier at t=460s (cd=30s -> off-CD by d1=540s and d2=1100s)
                    {
                        "tick": 460 * 64 + tick_offset,
                        "player": _make_handle(101),
                        "caster": _make_handle(101),
                        "ability_name": "upgrade_rupture",
                    },
                ]

            if table == "ItemPurchaseNotificationEvent":
                return []

            if table == "CCitadel_Ability_HoldMelee":
                return [
                    {"tick": 0, "entity_index": 501, "m_hOwnerEntity": _make_handle(101), "m_flCooldownStart": 0.0, "m_flCooldownEnd": 0.0, "m_bChanneling": False, "m_bInCastDelay": False},
                    # Target heavy melee 3s before death 1 (sparse row without m_hOwnerEntity!)
                    {"tick": d1_tick - 192, "entity_index": 501, "m_hOwnerEntity": None, "m_flCooldownStart": d1_ct - 3.0, "m_flCooldownEnd": d1_ct - 1.5, "m_bChanneling": True, "m_bInCastDelay": False},
                ]

            if table == "CCitadel_Ability_MeleeParry":
                return [
                    {"tick": 0, "entity_index": 603, "m_hOwnerEntity": _make_handle(103), "m_flCooldownStart": 0.0, "m_flCooldownEnd": 0.0, "m_bChanneling": False, "m_bInCastDelay": False},
                    # Enemy Warden parries 0.4s after target heavy melee!
                    {"tick": d1_tick - 166, "entity_index": 603, "m_hOwnerEntity": None, "m_flCooldownStart": d1_ct - 2.6, "m_flCooldownEnd": d1_ct + 2.4, "m_bChanneling": False, "m_bInCastDelay": True},
                ]

            if table == "MapPingEvent":
                return [
                    {
                        "tick": d1_tick - 320,  # 5s before death 1
                        "ping_data": {"sender_player_slot": 2, "ping_location": {"x": 900.0, "y": -400.0, "z": 256.0}},
                        "event_type": 1,
                        "is_minimap_ping": True,
                        "pinged_hero_name": "Warden",
                    }
                ]

            if table == "AbilityPingEvent":
                return []

            if table == "CCitadelPlayerPawn":
                rows: list[dict[str, Any]] = []
                # Death 1 window: Warden (103) is revealed at t-9s via m_tLastPlayerRevealTime AND ally proximity (< 2200u)
                # Combat starts at d1_tick - 128 (t - 2s) -> minimap warning = 7.0s!
                for dt_s in (-10.0, -9.0, -6.0, -2.0, 0.0):
                    tk = d1_tick + int(dt_s * DEMO_TICK_RATE)
                    ct = curtime_for_tick(tk, game_start_curtime)
                    # Target at cell (66, 63) -> x=+1024, y=-512
                    rows.append(
                        {
                            "tick": tk,
                            "entity_index": 101,
                            "CBodyComponent__m_cellX": 66,
                            "CBodyComponent__m_cellY": 63,
                            "CBodyComponent__m_cellZ": 64,
                            "CBodyComponent__m_vecX": 0.0,
                            "CBodyComponent__m_vecY": 0.0,
                            "CBodyComponent__m_vecZ": 256.0,
                            "m_iHealth": 0 if dt_s == 0.0 else 900,
                            "m_iMaxHealth": 1200,
                            "m_angEyeAngles__y": 90.0,
                            "m_iEnemyPlayerAimTargetBitVec": 0,
                            "m_tLastPlayerRevealTime": 0.0,
                            "m_bInItemShopZone": False,
                        }
                    )
                    # Ally Seven near Warden at t=-9s
                    rows.append(
                        {
                            "tick": tk,
                            "entity_index": 102,
                            "CBodyComponent__m_cellX": 68,
                            "CBodyComponent__m_cellY": 63,
                            "CBodyComponent__m_cellZ": 64,
                            "CBodyComponent__m_vecX": 0.0,
                            "CBodyComponent__m_vecY": 0.0,
                            "CBodyComponent__m_vecZ": 256.0,
                            "m_iHealth": 1100,
                            "m_iMaxHealth": 1100,
                            "m_angEyeAngles__y": 180.0,
                            "m_iEnemyPlayerAimTargetBitVec": 0,
                            "m_tLastPlayerRevealTime": 0.0,
                            "m_bInItemShopZone": False,
                        }
                    )
                    # Enemy Warden revealed at t=-9s (ct)
                    rows.append(
                        {
                            "tick": tk,
                            "entity_index": 103,
                            "CBodyComponent__m_cellX": 69,
                            "CBodyComponent__m_cellY": 63,
                            "CBodyComponent__m_cellZ": 64,
                            "CBodyComponent__m_vecX": 100.0,
                            "CBodyComponent__m_vecY": 0.0,
                            "CBodyComponent__m_vecZ": 256.0,
                            "m_iHealth": 1000,
                            "m_iMaxHealth": 1200,
                            "m_angEyeAngles__y": 180.0,
                            "m_iEnemyPlayerAimTargetBitVec": 1,
                            "m_tLastPlayerRevealTime": ct if dt_s >= -9.0 else 0.0,
                            "m_bInItemShopZone": False,
                        }
                    )

                # Death 2 window: Enemy Bebop (104) is a BLIND FLANK (far > 2200u from allies, reveal=0 until death)
                for dt_s in (-10.0, -6.0, -3.0, 0.0):
                    tk = d2_tick + int(dt_s * DEMO_TICK_RATE)
                    rows.append(
                        {
                            "tick": tk,
                            "entity_index": 101,
                            "CBodyComponent__m_cellX": 62,
                            "CBodyComponent__m_cellY": 65,
                            "CBodyComponent__m_cellZ": 64,
                            "CBodyComponent__m_vecX": 0.0,
                            "CBodyComponent__m_vecY": 0.0,
                            "CBodyComponent__m_vecZ": 256.0,
                            "m_iHealth": 0 if dt_s == 0.0 else 1500,
                            "m_iMaxHealth": 1800,
                            "m_angEyeAngles__y": 0.0,
                            "m_iEnemyPlayerAimTargetBitVec": 0,
                            "m_tLastPlayerRevealTime": 0.0,
                            "m_bInItemShopZone": False,
                        }
                    )
                    rows.append(
                        {
                            "tick": tk,
                            "entity_index": 104,
                            "CBodyComponent__m_cellX": 54 if dt_s < 0.0 else 61,  # 4096u away until strike
                            "CBodyComponent__m_cellY": 65,
                            "CBodyComponent__m_cellZ": 64,
                            "CBodyComponent__m_vecX": 0.0,
                            "CBodyComponent__m_vecY": 0.0,
                            "CBodyComponent__m_vecZ": 256.0,
                            "m_iHealth": 1600,
                            "m_iMaxHealth": 1600,
                            "m_angEyeAngles__y": 0.0,
                            "m_iEnemyPlayerAimTargetBitVec": 1,
                            "m_tLastPlayerRevealTime": 0.0,
                            "m_bInItemShopZone": False,
                        }
                    )
                return rows

            if table == "DamageEvent":
                return [
                    # Death 1 burst starts at d1_tick - 128 (2s TTK): 300 weapon + 600 spirit
                    {
                        "tick": d1_tick - 128,
                        "damage": 300,
                        "damage_absorbed": 50,
                        "citadel_type": 1,
                        "crit_damage": 100,
                        "hitgroup_id": 1,
                        "entindex_attacker": 103,
                        "entindex_victim": 101,
                        "ability_id": 0,
                        "victim_health_new": 600,
                        "victim_health_max": 1200,
                    },
                    {
                        "tick": d1_tick - 32,
                        "damage": 600,
                        "damage_absorbed": 100,
                        "citadel_type": 2,
                        "crit_damage": 0,
                        "hitgroup_id": 0,
                        "entindex_attacker": 103,
                        "entindex_victim": 101,
                        "ability_id": 0,
                        "victim_health_new": 0,
                        "victim_health_max": 1200,
                    },
                    # Target dealt 2 weapon shots (1 headshot crit -> 50% HS rate)
                    {
                        "tick": d1_tick - 96,
                        "damage": 120,
                        "damage_absorbed": 0,
                        "citadel_type": 1,
                        "crit_damage": 60,
                        "hitgroup_id": 1,
                        "entindex_attacker": 101,
                        "entindex_victim": 103,
                        "ability_id": 0,
                        "victim_health_new": 1080,
                        "victim_health_max": 1200,
                    },
                    {
                        "tick": d1_tick - 64,
                        "damage": 80,
                        "damage_absorbed": 0,
                        "citadel_type": 1,
                        "crit_damage": 0,
                        "hitgroup_id": 2,
                        "entindex_attacker": 101,
                        "entindex_victim": 103,
                        "ability_id": 0,
                        "victim_health_new": 1000,
                        "victim_health_max": 1200,
                    },
                    # Death 2: Bebop spirit laser burst at d2_tick - 64 (1s TTK)
                    {
                        "tick": d2_tick - 64,
                        "damage": 1500,
                        "damage_absorbed": 200,
                        "citadel_type": 2,
                        "crit_damage": 0,
                        "hitgroup_id": 0,
                        "entindex_attacker": 104,
                        "entindex_victim": 101,
                        "ability_id": 0,
                        "victim_health_new": 0,
                        "victim_health_max": 1800,
                    },
                ]

            if table == "CCitadel_Item_WarpStone":
                return [
                    # Owned by target (101), off-CD at BOTH deaths!
                    {
                        "tick": 400 * 64 + tick_offset,
                        "entity_index": 701,
                        "m_hOwnerEntity": _make_handle(101),
                        "m_flCooldownStart": 0.0,
                        "m_flCooldownEnd": 0.0,
                        "m_iRemainingCharges": 1,
                    }
                ]

            if table == "CCitadel_Item_Bubble":
                return [
                    # Ethereal Shift purchased at 900s: ON cooldown at Death 2 (cd_end = d2_ct + 15s) -> NOT unused!
                    {
                        "tick": 900 * 64 + tick_offset,
                        "entity_index": 702,
                        "m_hOwnerEntity": _make_handle(101),
                        "m_flCooldownStart": 0.0,
                        "m_flCooldownEnd": 0.0,
                        "m_iRemainingCharges": 0,
                    },
                    {
                        "tick": d2_tick - 1408,  # 22s before death 2 (37s cd -> still 15s left)
                        "entity_index": 702,
                        "m_hOwnerEntity": None,  # sparse delta row!
                        "m_flCooldownStart": d2_ct - 22.0,
                        "m_flCooldownEnd": d2_ct + 15.0,
                        "m_iRemainingCharges": 0,
                    },
                ]

            if table == "CCitadel_Ability_ShivDash":
                return [
                    {"tick": 0, "entity_index": 801, "m_hOwnerEntity": _make_handle(101), "m_flCooldownStart": 0.0, "m_flCooldownEnd": 0.0, "m_iRemainingCharges": 1},
                    # Off cooldown at Death 1, used 1s before Death 2
                    {"tick": d2_tick - 64, "entity_index": 801, "m_hOwnerEntity": None, "m_flCooldownStart": d2_ct - 1.0, "m_flCooldownEnd": d2_ct + 15.0, "m_iRemainingCharges": 0},
                ]

            if table == "CCitadel_Ability_Shiv_KillingBlow":
                return [
                    {"tick": 0, "entity_index": 802, "m_hOwnerEntity": _make_handle(101), "m_flCooldownStart": 0.0, "m_flCooldownEnd": 0.0, "m_iRemainingCharges": 1},
                    # Used 1.5s before Death 1 (NOT unused), off-CD at Death 2 (unused!)
                    {"tick": d1_tick - 96, "entity_index": 802, "m_hOwnerEntity": None, "m_flCooldownStart": d1_ct - 1.5, "m_flCooldownEnd": d1_ct + 143.5, "m_iRemainingCharges": 0},
                ]

            return []

        return MockDeadlockClient(schema=schema, handlers=handler)

    def test_demo_forensics_sql_rules_and_all_signals(self) -> None:
        client = self._build_mock_demo_client()
        assets = _sample_assets()
        metadata = _sample_standard_metadata()
        # Ensure Ethereal Shift was purchased at 900s (before Death 2 at 1100s) for demo cooldown test
        metadata["players"][0]["items"][3]["game_time_s"] = 900

        summary = analyze_demo(
            client,
            match_id=153502247,
            metadata=metadata,
            assets=assets,
            account_id=DEFAULT_ACCOUNT_ID,
            max_moments=6,
        )

        # --- DataFusion SQL & batching safety assertions ---
        self.assertLessEqual(len(client.batches), 2)
        all_queries = [q for batch in client.batches for q in batch]
        for batch in client.batches:
            self.assertLessEqual(len(batch), 14)

        for sql in all_queries:
            # 1. Table names MUST be unquoted
            self.assertIsNone(re.search(r'\bFROM\s+"', sql), f"Quoted table name in SQL: {sql}")
            # 2. NEVER bitwise & in DataFusion SQL
            self.assertNotIn("&", sql, f"Bitwise & found in SQL: {sql}")
            # 3. NEVER query forbidden empty SourceTV unicast tables
            for bad_tbl in FORBIDDEN_UNICAST_TABLES:
                self.assertNotIn(bad_tbl, sql, f"Forbidden unicast table queried: {bad_tbl}")
            # 4. Mixed-case Source 2 columns MUST be double-quoted
            for unquoted_mc in re.findall(r'(?<!")\bm_[A-Za-z0-9_]+(?!")', sql):
                self.fail(f"Unquoted mixed-case column {unquoted_mc} in SQL: {sql}")

        # --- Clock sync & roster ---
        self.assertEqual(summary.game_start_curtime, 45.0)
        self.assertEqual(summary.tick_offset, 640)
        self.assertEqual(len(summary.roster), 4)
        target_r = [r for r in summary.roster if r.is_target][0]
        self.assertEqual(target_r.pawn_entindex, 101)
        self.assertEqual(target_r.controller_entindex, 1)

        # --- Exact death-tick unspent souls ---
        self.assertEqual(len(summary.unspent_souls_at_deaths), 2)
        self.assertEqual(summary.unspent_souls_at_deaths[0]["unspent_souls"], 2150)
        self.assertEqual(summary.unspent_souls_at_deaths[0]["severity_flag"], "warning")
        self.assertEqual(summary.unspent_souls_at_deaths[1]["unspent_souls"], 3850)
        self.assertEqual(summary.unspent_souls_at_deaths[1]["severity_flag"], "critical")

        # --- KeyMoments ranked by severity (Death 2 with 3850g & late respawn should rank #1) ---
        self.assertEqual(len(summary.moments), 2)
        by_time = {round(m.match_time_s): m for m in summary.moments}
        m_d1 = by_time[540]
        m_d2 = by_time[1100]

        # Death 1: Warp Stone (entity table) + Decay (ImportantAbilityUsedEvent fallback) unused;
        # Slice and Dice unused; Killing Blow used 1.5s prior -> NOT unused.
        self.assertIn("Warp Stone", m_d1.unused_actives)
        self.assertIn("Decay", m_d1.unused_actives)
        self.assertNotIn("Ethereal Shift", m_d1.unused_actives)  # not purchased yet at 540s
        self.assertIn("Slice and Dice", m_d1.unused_abilities)
        self.assertNotIn("Killing Blow", m_d1.unused_abilities)

        # Death 2: Warp Stone + Decay unused; Ethereal Shift ON cooldown -> NOT unused;
        # Killing Blow off-CD -> unused; Slice and Dice used 1s prior -> NOT unused.
        self.assertIn("Warp Stone", m_d2.unused_actives)
        self.assertIn("Decay", m_d2.unused_actives)
        self.assertNotIn("Ethereal Shift", m_d2.unused_actives)
        self.assertIn("Killing Blow", m_d2.unused_abilities)
        self.assertNotIn("Slice and Dice", m_d2.unused_abilities)

        # --- Pre-gank minimap warning lead time ---
        self.assertIsNotNone(m_d1.minimap_warning_s)
        self.assertGreaterEqual(m_d1.minimap_warning_s or 0.0, 6.5)  # revealed at t-9s, engaged at t-2s -> 7.0s
        self.assertEqual(m_d2.minimap_warning_s, 0.0)  # blind flank!
        self.assertEqual(summary.minimap_awareness_summary["warned_deaths_ge_4s"], 1)
        self.assertEqual(summary.minimap_awareness_summary["blind_flank_deaths_lt_4s"], 1)
        self.assertAlmostEqual(summary.minimap_awareness_summary["awareness_ratio_pct"], 50.0)

        # --- Exact world coordinates from cell+vec ---
        self.assertEqual(m_d1.pos_xyz, (world_from_cell(66, 0.0), world_from_cell(63, 0.0), world_from_cell(64, 256.0)))

        # --- Combat micro, melee/parry, pings ---
        self.assertEqual(summary.combat_micro_summary["damage_taken_weapon"], 300.0)
        self.assertEqual(summary.combat_micro_summary["damage_taken_spirit"], 2100.0)
        self.assertEqual(summary.combat_micro_summary["damage_absorbed_total"], 350.0)
        self.assertAlmostEqual(summary.combat_micro_summary["headshot_crit_rate_pct"], 50.0)
        self.assertEqual(summary.melee_parry_summary["target_heavy_melees"], 1)
        self.assertEqual(summary.melee_parry_summary["potential_parried_melees"], 1)
        self.assertTrue(any("Parry" in n for n in m_d1.melee_parry_notes))
        self.assertEqual(m_d1.ally_pings_pre_window, 1)
        self.assertEqual(summary.ping_summary["ally_pings"], 1)

        # --- Telemetry windows & JSON serialization ---
        self.assertIn(m_d1.moment_id, summary.window_telemetry)
        self.assertGreater(len(summary.window_telemetry[m_d1.moment_id].frames_by_tick), 0)
        parsed = json.loads(summary.to_json())
        self.assertEqual(parsed["match_id"], 153502247)

    def test_zero_death_game_selects_teamfight_swing(self) -> None:
        schema = _full_demo_schema()
        target_sid64 = account_to_steam64(DEFAULT_ACCOUNT_ID)

        def handler(table: str, sql: str) -> list[dict[str, Any]]:
            if table == "CCitadelPlayerController" and "delta_type = 'create'" in sql:
                return [
                    {"tick": 0, "entity_index": 1, "m_steamID": target_sid64, "m_iszPlayerName": "NessDan", "m_iTeamNum": _encode_le8(2), "m_unLobbyPlayerSlot": 1, "m_hHeroPawn": _make_handle(101), "m_PlayerDataGlobal__m_nHeroID": 13},
                    {"tick": 0, "entity_index": 2, "m_steamID": account_to_steam64(9002), "m_iszPlayerName": "Enemy1", "m_iTeamNum": _encode_le8(3), "m_unLobbyPlayerSlot": 5, "m_hHeroPawn": _make_handle(102), "m_PlayerDataGlobal__m_nHeroID": 25},
                    {"tick": 0, "entity_index": 3, "m_steamID": account_to_steam64(9003), "m_iszPlayerName": "Enemy2", "m_iTeamNum": _encode_le8(3), "m_unLobbyPlayerSlot": 6, "m_hHeroPawn": _make_handle(103), "m_PlayerDataGlobal__m_nHeroID": 15},
                ]
            if table == "CCitadelGameRulesProxy":
                return [{"tick": 0, "m_pGameRules__m_flGameStartTime": 30.0, "m_pGameRules__m_eGameState": _encode_le8(7)}]
            if table == "HeroKilledEvent":
                # 2 enemy deaths within 4s with target as attacker (0 target deaths!)
                return [
                    {"tick": 20000, "entindex_victim": 102, "entindex_attacker": 101, "entindex_assisters": [], "killer_ability_id": 0, "first_blood": False},
                    {"tick": 20200, "entindex_victim": 103, "entindex_attacker": 101, "entindex_assisters": [], "killer_ability_id": 0, "first_blood": False},
                ]
            return []

        metadata = {
            "match_id": 999999,
            "game_mode": 4,
            "winning_team": 0,
            "duration_s": 600,
            "players": [
                {"account_id": DEFAULT_ACCOUNT_ID, "player_slot": 1, "team": 0, "hero_id": 13, "death_details": [], "items": []},
                {"account_id": 9002, "player_slot": 5, "team": 1, "hero_id": 25, "death_details": [], "items": []},
                {"account_id": 9003, "player_slot": 6, "team": 1, "hero_id": 15, "death_details": [], "items": []},
            ],
        }
        client = MockDeadlockClient(schema=schema, handlers=handler)
        summary = analyze_demo(client, 999999, metadata, _sample_assets(), account_id=DEFAULT_ACCOUNT_ID, max_moments=4)
        self.assertEqual(len(summary.moments), 1)
        self.assertEqual(summary.moments[0].kind, "teamfight_swing")
        self.assertIn("2-kill", summary.moments[0].headline)

    def test_street_brawl_demo_and_sparse_pawn_carry_forward(self) -> None:
        # Minimal schema without optional melee/ping/item tables -> must still run cleanly!
        minimal_schema = {
            k: v
            for k, v in _full_demo_schema().items()
            if k
            in (
                "CCitadelPlayerController",
                "CCitadelGameRulesProxy",
                "HeroKilledEvent",
                "CCitadelPlayerPawn",
                "DamageEvent",
                "ImportantAbilityUsedEvent",
            )
        }
        target_sid64 = account_to_steam64(DEFAULT_ACCOUNT_ID)
        d1_tick = 60 * 64

        def handler(table: str, sql: str) -> list[dict[str, Any]]:
            if table == "CCitadelPlayerController" and "delta_type = 'create'" in sql:
                return [
                    {"tick": 0, "entity_index": 1, "m_steamID": target_sid64, "m_iszPlayerName": "NessDan", "m_iTeamNum": _encode_le8(2), "m_unLobbyPlayerSlot": 4, "m_hHeroPawn": _make_handle(101), "m_PlayerDataGlobal__m_nHeroID": 13},
                    {"tick": 0, "entity_index": 2, "m_steamID": account_to_steam64(9002), "m_iszPlayerName": "WardenEnemy", "m_iTeamNum": _encode_le8(3), "m_unLobbyPlayerSlot": 5, "m_hHeroPawn": _make_handle(102), "m_PlayerDataGlobal__m_nHeroID": 25},
                ]
            if table == "CCitadelGameRulesProxy":
                return [{"tick": 0, "m_pGameRules__m_flGameStartTime": 20.0, "m_pGameRules__m_eGameState": _encode_le8(7)}]
            if table == "HeroKilledEvent":
                return [{"tick": d1_tick, "entindex_victim": 101, "entindex_attacker": 102, "entindex_assisters": [], "killer_ability_id": 0, "first_blood": False}]
            if table == "CCitadelPlayerPawn":
                return [
                    # First row has full coordinates
                    {"tick": d1_tick - 64, "entity_index": 101, "CBodyComponent__m_cellX": 65, "CBodyComponent__m_cellY": 65, "CBodyComponent__m_cellZ": 64, "CBodyComponent__m_vecX": 10.0, "CBodyComponent__m_vecY": 20.0, "CBodyComponent__m_vecZ": 100.0, "m_iHealth": 800, "m_iMaxHealth": 1000, "m_angEyeAngles__y": 45.0, "m_tLastPlayerRevealTime": 0.0, "m_bInItemShopZone": False},
                    # Second row at death tick is sparse (NULL cell coords -> must carry forward!)
                    {"tick": d1_tick, "entity_index": 101, "CBodyComponent__m_cellX": None, "CBodyComponent__m_cellY": None, "CBodyComponent__m_cellZ": None, "CBodyComponent__m_vecX": None, "CBodyComponent__m_vecY": None, "CBodyComponent__m_vecZ": None, "m_iHealth": 0, "m_iMaxHealth": None, "m_angEyeAngles__y": None, "m_tLastPlayerRevealTime": None, "m_bInItemShopZone": False},
                ]
            return []

        client = MockDeadlockClient(schema=minimal_schema, handlers=handler)
        summary = analyze_demo(
            client,
            153467453,
            _sample_brawl_metadata(),
            _sample_assets(),
            account_id=DEFAULT_ACCOUNT_ID,
            max_moments=4,
        )
        self.assertEqual(len(summary.moments), 1)
        m0 = summary.moments[0]
        # Carried-forward coordinates from d1_tick - 64!
        self.assertEqual(m0.pos_xyz, (world_from_cell(65, 10.0), world_from_cell(65, 20.0), world_from_cell(64, 100.0)))
        # Both snapshots present in window telemetry despite sparse NULL coords
        self.assertEqual(len(summary.window_telemetry[m0.moment_id].snapshots), 2)
        self.assertEqual(summary.window_telemetry[m0.moment_id].snapshots[-1].health, 0)

    def test_street_brawl_suppresses_unspent_souls_and_backfills_max_health_and_killer(self) -> None:
        minimal_schema = {
            k: v
            for k, v in _full_demo_schema().items()
            if k
            in (
                "CCitadelPlayerController",
                "CCitadelGameRulesProxy",
                "HeroKilledEvent",
                "CCitadelPlayerPawn",
                "DamageEvent",
                "ImportantAbilityUsedEvent",
            )
        }
        target_sid64 = account_to_steam64(DEFAULT_ACCOUNT_ID)
        d1_tick = 60 * 64   # Round 1 death (60s)
        d2_tick = 210 * 64  # Round 2 death (210s) — attacker non-hero entity (fallback to meta slot 5 = Warden!)
        d3_tick = 500 * 64  # Round 3 death (500s) — stale R1 m_iMaxHealth=695 carried forward, DamageEvent has 1850!

        metadata = _sample_brawl_metadata()
        # Add an Objective/NPC death (killer_player_slot=0) in Round 2 at 310s
        metadata["players"][0]["death_details"][2]["killer_player_slot"] = 0
        d4_tick = 310 * 64

        def handler(table: str, sql: str) -> list[dict[str, Any]]:
            if table == "CCitadelPlayerController":
                if "delta_type = 'create'" in sql:
                    return [
                        {"tick": 0, "entity_index": 1, "m_steamID": target_sid64, "m_iszPlayerName": "NessDan", "m_iTeamNum": _encode_le8(2), "m_unLobbyPlayerSlot": 4, "m_hHeroPawn": _make_handle(101), "m_PlayerDataGlobal__m_nHeroID": 13},
                        {"tick": 0, "entity_index": 2, "m_steamID": account_to_steam64(9002), "m_iszPlayerName": "WardenEnemy", "m_iTeamNum": _encode_le8(3), "m_unLobbyPlayerSlot": 5, "m_hHeroPawn": _make_handle(102), "m_PlayerDataGlobal__m_nHeroID": 25},
                        {"tick": 0, "entity_index": 3, "m_steamID": account_to_steam64(9003), "m_iszPlayerName": "BebopEnemy", "m_iTeamNum": _encode_le8(3), "m_unLobbyPlayerSlot": 6, "m_hHeroPawn": _make_handle(103), "m_PlayerDataGlobal__m_nHeroID": 15},
                    ]
                if "tick % 384 = 0" in sql:
                    # Source 2 Street Brawl mirrors cumulative drafted Net Worth in m_iGold!
                    return [
                        {"tick": 3456, "entity_index": 1, "m_iTeamNum": _encode_le8(2), "m_PlayerDataGlobal__m_iGold": 5600, "m_PlayerDataGlobal__m_iGoldNetWorth": 5600},
                        {"tick": 31872, "entity_index": 1, "m_iTeamNum": _encode_le8(2), "m_PlayerDataGlobal__m_iGold": 48600, "m_PlayerDataGlobal__m_iGoldNetWorth": 48600},
                    ]
                # Batch 2 death controller query also mirrors Brawl net worth
                return [
                    {"tick": d1_tick - 16, "entity_index": 1, "m_PlayerDataGlobal__m_iGold": 5600, "m_PlayerDataGlobal__m_iGoldNetWorth": 5600},
                    {"tick": d2_tick - 16, "entity_index": 1, "m_PlayerDataGlobal__m_iGold": 22000, "m_PlayerDataGlobal__m_iGoldNetWorth": 22000},
                    {"tick": d4_tick - 16, "entity_index": 1, "m_PlayerDataGlobal__m_iGold": 34000, "m_PlayerDataGlobal__m_iGoldNetWorth": 34000},
                    {"tick": d3_tick - 16, "entity_index": 1, "m_PlayerDataGlobal__m_iGold": 48600, "m_PlayerDataGlobal__m_iGoldNetWorth": 48600},
                ]
            if table == "CCitadelGameRulesProxy":
                return [{"tick": 0, "m_pGameRules__m_flGameStartTime": 20.0, "m_pGameRules__m_eGameState": _encode_le8(7)}]
            if table == "HeroKilledEvent":
                return [
                    {"tick": d1_tick, "entindex_victim": 101, "entindex_attacker": 102, "entindex_assisters": [], "killer_ability_id": 0, "first_blood": False},
                    # Non-hero attacker entity (e.g. turret/summon 999) -> must fall back to meta killer_player_slot=5 (Warden)
                    {"tick": d2_tick, "entindex_victim": 101, "entindex_attacker": 999, "entindex_assisters": [], "killer_ability_id": 0, "first_blood": False},
                    # Non-hero attacker entity + meta killer_player_slot=0 -> must resolve to "Objective / NPC"
                    {"tick": d4_tick, "entindex_victim": 101, "entindex_attacker": 0, "entindex_assisters": [], "killer_ability_id": 0, "first_blood": False},
                    {"tick": d3_tick, "entindex_victim": 101, "entindex_attacker": 102, "entindex_assisters": [], "killer_ability_id": 0, "first_blood": False},
                ]
            if table == "DamageEvent":
                return [
                    # Ground-truth R3 victim_health_max = 1850 near d3_tick!
                    {
                        "tick": d3_tick - 64,
                        "damage": 350,
                        "damage_absorbed": 0,
                        "citadel_type": 2,
                        "crit_damage": 0,
                        "hitgroup_id": 0,
                        "entindex_attacker": 102,
                        "entindex_victim": 101,
                        "ability_id": 0,
                        "victim_health_new": 1045,
                        "victim_health_max": 1850,
                    },
                ]
            if table == "CCitadelPlayerPawn":
                return [
                    # Early R1 row emits m_iMaxHealth = 695
                    {"tick": d1_tick - 64, "entity_index": 101, "CBodyComponent__m_cellX": 65, "CBodyComponent__m_cellY": 65, "CBodyComponent__m_cellZ": 64, "CBodyComponent__m_vecX": 0.0, "CBodyComponent__m_vecY": 0.0, "CBodyComponent__m_vecZ": 100.0, "m_iHealth": 650, "m_iMaxHealth": 695, "m_angEyeAngles__y": 0.0},
                    # Late R3 row has sparse NULL m_iMaxHealth while m_iHealth = 1045 (must backfill 1850, NOT stale 695!)
                    {"tick": d3_tick - 128, "entity_index": 101, "CBodyComponent__m_cellX": 66, "CBodyComponent__m_cellY": 66, "CBodyComponent__m_cellZ": 64, "CBodyComponent__m_vecX": 0.0, "CBodyComponent__m_vecY": 0.0, "CBodyComponent__m_vecZ": 100.0, "m_iHealth": 1045, "m_iMaxHealth": None, "m_angEyeAngles__y": 45.0},
                    # Row with stale/lagging fresh m_iMaxHealth < health (e.g. 4083 vs 4296 -> must floor max_health >= health!)
                    {"tick": d2_tick - 64, "entity_index": 101, "CBodyComponent__m_cellX": 65, "CBodyComponent__m_cellY": 66, "CBodyComponent__m_cellZ": 64, "CBodyComponent__m_vecX": 0.0, "CBodyComponent__m_vecY": 0.0, "CBodyComponent__m_vecZ": 100.0, "m_iHealth": 4296, "m_iMaxHealth": 4083, "m_angEyeAngles__y": 90.0},
                ]
            return []

        client = MockDeadlockClient(schema=minimal_schema, handlers=handler)
        summary = analyze_demo(
            client,
            153467453,
            metadata,
            _sample_assets(),
            account_id=DEFAULT_ACCOUNT_ID,
            max_moments=4,
        )

        # 1. Street Brawl suppresses bogus unspent souls everywhere
        self.assertEqual(summary.unspent_souls_at_deaths, [])
        for m in summary.moments:
            self.assertEqual(m.unspent_souls, 0)
            # Severity must NOT include +55 unspent-souls inflation
            self.assertLess(m.severity_score, 125.0)
        for pt in summary.net_worth_timeline:
            self.assertEqual(pt["target_unspent_souls"], 0)

        # 2. Killer fallback from .meta killer_player_slot & Objective / NPC
        by_time = {round(m.match_time_s): m for m in summary.moments}
        self.assertEqual(by_time[210].killer_hero, "Warden")
        self.assertEqual(by_time[310].killer_hero, "Objective / NPC")
        self.assertNotIn("Unknown", by_time[210].headline)
        self.assertNotIn("Entity", by_time[210].headline)

        # 3. Stale sparse m_iMaxHealth backfilled from DamageEvent.victim_health_max & never < health
        m_r3 = by_time[500]
        r3_snaps = [s for s in summary.window_telemetry[m_r3.moment_id].snapshots if s.is_target]
        self.assertEqual(len(r3_snaps), 1)
        self.assertEqual(r3_snaps[0].health, 1045)
        self.assertEqual(r3_snaps[0].max_health, 1850)

        m_r2 = by_time[210]
        r2_snaps = [s for s in summary.window_telemetry[m_r2.moment_id].snapshots if s.is_target]
        self.assertEqual(len(r2_snaps), 1)
        self.assertEqual(r2_snaps[0].health, 4296)
        self.assertGreaterEqual(r2_snaps[0].max_health, r2_snaps[0].health)


if __name__ == "__main__":
    unittest.main()
