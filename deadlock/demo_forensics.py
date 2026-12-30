"""Phase 2 64 Hz `.dem` tick-level forensics engine over Deadlock DataFusion SQL.

Strictly follows verified Source 2 Deadlock & DataFusion SQL rules:
- Checks `client.get_demo_schema(match_id)` before generating every SQL query.
- Table names are ALWAYS unquoted (`FROM CCitadelPlayerPawn`).
- Mixed-case column names are ALWAYS double-quoted (`"m_iHealth"`).
- Never uses mixed-type bitwise `&` in DataFusion SQL; entity handles are masked
  in Python via `entity_index_from_handle(h)` (`h & 0x3FFF`).
- Decodes 8-byte little-endian enum bytes columns via `decode_le_int()`.
- Never queries empty SourceTV unicast tables (`StaminaConsumedEvent`,
  `BulletHitEvent`, `DeathReplayDataEvent`, `MeleeHitEvent`,
  `AbilityLateFailureEvent`, `STeamFOWEntity`).
- Caps execution at <= 2 tight batched `run_demo_queries` calls (each <= 14 queries).
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
import math
import re
from statistics import mean, median
from typing import Any

from deadlock.contracts import (
    DEFAULT_ACCOUNT_ID,
    DEMO_TICK_RATE,
    STEAM_ID64_BASE,
    DamageChunk,
    DemoForensicsSummary,
    FightWindowTelemetry,
    KeyMoment,
    PlayerActorSnapshot,
    PlayerRosterEntry,
    account_to_steam64,
    curtime_for_tick,
    decode_le_int,
    entity_index_from_handle,
    world_from_cell,
)

INVALID_ENTITY_INDEX = 0x3FFF
MAX_BATCH_QUERIES = 14
MAX_COOLDOWN_TABLES = 8
MINIMAP_ALLY_REVEAL_RADIUS = 2200.0
MINIMAP_WARN_THRESHOLD_S = 4.0

# Empty SourceTV unicast tables — NEVER query these.
FORBIDDEN_UNICAST_TABLES = frozenset(
    {
        "StaminaConsumedEvent",
        "BulletHitEvent",
        "DeathReplayDataEvent",
        "MeleeHitEvent",
        "AbilityLateFailureEvent",
        "STeamFOWEntity",
    }
)

# Verified 1-to-1 active-item class_name -> Source 2 entity table aliases
_ACTIVE_ITEM_TABLE_ALIASES: dict[str, tuple[str, ...]] = {
    "upgrade_self_bubble": ("CCitadel_Item_Bubble",),
    "upgrade_warp_stone": ("CCitadel_Item_WarpStone",),
    "upgrade_arctic_blast": ("CCitadel_Item_ArcticBlast",),
    "upgrade_cold_front": ("CCitadel_Item_ColdFront",),
    "upgrade_divine_barrier": ("CCitadel_Item_DivineBarrier",),
    "upgrade_phantom_strike": ("CCitadel_Item_PhantomStrike",),
    "upgrade_refresher": ("CCitadel_Item_Refresher",),
    "upgrade_rescue_beam": ("CCitadel_Item_RescueBeam",),
    "upgrade_reduce_debuff_duration": (
        "CCitadel_ArmorUpgrade_DebuffReducer",
        "CCitadel_ArmorUpgrade_AutoCleanse",
        "CCitadel_UtilityUpgrade_DebuffImmunity",
    ),
    "upgrade_cloaking_device_active": ("CCitadel_ArmorUpgrade_CloakingDeviceActive",),
    "upgrade_non_player_bonus_sacrifice": ("CCitadel_WeaponUpgrade_CultistSacrifice",),
    "upgrade_metal_skin": ("CCitadel_ArmorUpgrade_MetalSkin",),
    "upgrade_return_fire": ("CCitadel_ArmorUpgrade_ReturnFire",),
    "upgrade_colossus": ("CCitadel_ArmorUpgrade_Colossus",),
    "upgrade_health_nova": ("CCitadel_UtilityUpgrade_HealthNova",),
    "upgrade_magic_carpet": ("CCitadel_Upgrade_MagicCarpet",),
    "upgrade_fleetfoot_boots": ("CItem_FleetfootBoots",),
    "upgrade_restorative_locket": ("CItem_RestorativeLocket",),
    "upgrade_silence_glyph": ("CItemSilenceGlyph",),
    "upgrade_withering_whip": ("CItem_WitheringWhip",),
    "upgrade_fury_trance": ("CCitadel_WeaponUpgrade_FuryTrance",),
    "upgrade_infuser": ("CCitadel_TechUpgrade_Infuser",),
    "upgrade_cheat_death": ("CCitadel_Item_CheatDeath",),
    "upgrade_guardian_ward": ("CCitadel_Item_GuardianWard",),
    "upgrade_stasis_bomb": ("CCitadel_Item_Stasis_Bomb",),
    "upgrade_focus_lens": ("CCitadel_Item_FocusLens",),
    "upgrade_spirit_sap": ("CCitadel_Item_SpiritSap",),
    "upgrade_aoe_root": ("CCitadel_Item_AOERoot",),
    "upgrade_disarm": ("CCitadel_Item_Disarm",),
    "upgrade_power_shard": ("CCitadel_Item_PowerShard",),
}

_ITEM_TABLE_PREFIXES = (
    "CCitadel_Item_",
    "CCitadel_ArmorUpgrade_",
    "CCitadel_WeaponUpgrade_",
    "CCitadel_TechUpgrade_",
    "CCitadel_UtilityUpgrade_",
    "CCitadel_Upgrade_",
    "CItem_",
    "CItem",
)

_ABILITY_TABLE_PREFIXES = (
    "CCitadel_Ability_",
    "CAbility_",
)


def _quote_col(col: str) -> str:
    """Double-quote mixed-case column identifiers for DataFusion SQL."""
    if any(ch.isupper() for ch in col):
        return f'"{col}"'
    return col


def _select_existing_cols(
    schema: dict[str, dict[str, str]],
    table: str,
    desired_cols: list[str],
) -> list[str]:
    """Return only columns confirmed present in `schema[table]`."""
    if table in FORBIDDEN_UNICAST_TABLES:
        return []
    table_cols = schema.get(table)
    if not isinstance(table_cols, dict) or not table_cols:
        return []
    return [c for c in desired_cols if c in table_cols]


def _build_select_sql(
    schema: dict[str, dict[str, str]],
    table: str,
    desired_cols: list[str],
    *,
    where: str | None = None,
    order_by: str | None = None,
    limit: int | None = None,
    distinct: bool = False,
) -> str | None:
    """Construct a DataFusion-safe SQL query with unquoted table & quoted mixed-case cols."""
    cols = _select_existing_cols(schema, table, desired_cols)
    if not cols:
        return None
    col_sql = ", ".join(_quote_col(c) for c in cols)
    distinct_kw = "DISTINCT " if distinct else ""
    sql = f"SELECT {distinct_kw}{col_sql} FROM {table}"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return sql


def _normalize_token(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    if isinstance(val, (bytes, bytearray, memoryview)):
        return decode_le_int(val)
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        f = float(val)
        return default if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return default


def _as_int_list(val: Any) -> list[int]:
    if val is None:
        return []
    if isinstance(val, (list, tuple, set)):
        out: list[int] = []
        for x in val:
            if x is not None:
                out.append(_safe_int(x))
        return out
    if hasattr(val, "tolist"):
        return _as_int_list(val.tolist())
    return [_safe_int(val)]


def _valid_pawn_index(handle: Any) -> int | None:
    if handle is None:
        return None
    idx = entity_index_from_handle(_safe_int(handle, INVALID_ENTITY_INDEX))
    if idx <= 0 or idx >= INVALID_ENTITY_INDEX:
        return None
    return idx


def _lookup_asset(mapping: dict[Any, Any], key: int | str) -> dict[str, Any] | None:
    if not mapping:
        return None
    if key in mapping and isinstance(mapping[key], dict):
        return mapping[key]
    if isinstance(key, int) and str(key) in mapping and isinstance(mapping[str(key)], dict):
        return mapping[str(key)]
    return None


def _hero_name(assets: dict[str, Any], hero_id: int) -> str:
    entry = _lookup_asset(assets.get("heroes_by_id") or {}, hero_id)
    if entry and entry.get("name"):
        return str(entry["name"])
    return f"Hero {hero_id}" if hero_id else "Unknown"


def _item_info(assets: dict[str, Any], item_id: int) -> dict[str, Any] | None:
    return _lookup_asset(assets.get("items_by_id") or {}, item_id)


def _item_cooldown_s(item_info: dict[str, Any] | None) -> float:
    if not isinstance(item_info, dict):
        return 0.0
    props = item_info.get("properties")
    if isinstance(props, dict):
        cd_prop = props.get("AbilityCooldown")
        if isinstance(cd_prop, dict):
            return _safe_float(cd_prop.get("value"), 0.0)
        if cd_prop is not None:
            return _safe_float(cd_prop, 0.0)
    return 0.0


def _format_mmss(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _classify_damage_type(
    citadel_type: int,
    ability_id: int,
    assets: dict[str, Any],
) -> str:
    """Classify a DamageEvent into `'weapon'`, `'spirit'`, or `'other'`."""
    # Source 2 ECitadelDamageType: 1=Bullet, 2=Ability(Spirit), 3=Melee, 4=Env, 5=Poison, 6=Weakpoint
    if citadel_type in (1, 3, 6):
        return "weapon"
    if citadel_type == 2:
        return "spirit"
    if citadel_type == 0 and ability_id:
        info = _item_info(assets, ability_id)
        if info:
            itype = str(info.get("type") or "").lower()
            cname = str(info.get("class_name") or "").lower()
            slot = str(info.get("item_slot_type") or "").lower()
            if itype == "weapon" or "weapon" in cname or "melee" in cname:
                return "weapon"
            if itype == "ability" or slot == "spirit":
                return "spirit"
    return "other"


def _match_schema_table_for_item(
    class_name: str,
    display_name: str,
    schema: dict[str, dict[str, str]],
) -> str | None:
    """Find a unique 1-to-1 Source 2 entity table for an active item in `schema`."""
    if class_name in _ACTIVE_ITEM_TABLE_ALIASES:
        for cand in _ACTIVE_ITEM_TABLE_ALIASES[class_name]:
            if cand in schema and cand not in FORBIDDEN_UNICAST_TABLES:
                return cand

    # Build normalized suffixes for item tables in schema
    item_tables = [
        t
        for t in schema
        if t not in FORBIDDEN_UNICAST_TABLES
        and any(t.startswith(pref) for pref in _ITEM_TABLE_PREFIXES)
        and "m_hOwnerEntity" in schema[t]
        and ("m_flCooldownEnd" in schema[t] or "m_iRemainingCharges" in schema[t])
    ]

    stripped_cls = re.sub(r"^(upgrade_|citadel_item_|item_)", "", class_name.lower())
    target_norms = {n for n in (_normalize_token(stripped_cls), _normalize_token(display_name)) if len(n) >= 5}
    if not target_norms:
        return None

    matches: list[str] = []
    for tbl in item_tables:
        suffix = tbl
        for pref in _ITEM_TABLE_PREFIXES:
            if suffix.startswith(pref):
                suffix = suffix[len(pref) :]
                break
        if _normalize_token(suffix) in target_norms:
            matches.append(tbl)

    return matches[0] if len(matches) == 1 else None


def _match_schema_table_for_ability(
    class_name: str,
    schema: dict[str, dict[str, str]],
) -> str | None:
    """Find a Source 2 entity table for a hero signature ability in `schema`."""
    if not class_name:
        return None
    norm_full = _normalize_token(class_name)
    norm_stripped = _normalize_token(
        re.sub(r"^(citadel_ability_|ability_|citadel_)", "", class_name.lower())
    )
    if not norm_stripped:
        return None

    ability_tables = [
        t
        for t in schema
        if t not in FORBIDDEN_UNICAST_TABLES
        and any(t.startswith(pref) for pref in _ABILITY_TABLE_PREFIXES)
        and "m_hOwnerEntity" in schema[t]
        and ("m_flCooldownEnd" in schema[t] or "m_iRemainingCharges" in schema[t])
    ]

    exact: list[str] = []
    for tbl in ability_tables:
        tnorm = _normalize_token(tbl)
        suffix = tbl
        for pref in _ABILITY_TABLE_PREFIXES:
            if suffix.startswith(pref):
                suffix = suffix[len(pref) :]
                break
        snorm = _normalize_token(suffix)
        if snorm == norm_stripped or tnorm.lstrip("c") == norm_full:
            exact.append(tbl)
    if exact:
        return exact[0]
    return None


def _compute_tick_offset(
    demo_target_death_ticks: list[int],
    meta_target_death_times: list[float],
    all_demo_kills: list[dict[str, Any]],
    meta_players: list[dict[str, Any]],
    pawn_to_account: dict[int, int],
) -> int:
    """Compute median `HeroKilledEvent.tick - meta_death.game_time_s * 64`."""

    def _median_pair_offset(d_ticks: list[int], m_times: list[float]) -> int | None:
        if not d_ticks or not m_times:
            return None
        d_sorted = sorted(d_ticks)
        m_sorted = sorted(m_times)
        if len(d_sorted) == len(m_sorted):
            diffs = [dt - int(round(mt * DEMO_TICK_RATE)) for dt, mt in zip(d_sorted, m_sorted)]
            return int(round(median(diffs)))

        # Robust cluster alignment when counts differ slightly
        candidates: list[int] = []
        for dt in d_sorted:
            for mt in m_sorted:
                candidates.append(dt - int(round(mt * DEMO_TICK_RATE)))
        if not candidates:
            return None
        best_cluster: list[int] = []
        for c in candidates:
            cluster = [x for x in candidates if abs(x - c) <= 256]
            if len(cluster) > len(best_cluster):
                best_cluster = cluster
        return int(round(median(best_cluster))) if best_cluster else 0

    target_offset = _median_pair_offset(demo_target_death_ticks, meta_target_death_times)
    if target_offset is not None:
        return target_offset

    # Fallback for 0-death games: align across all players' deaths
    demo_by_acc: dict[int, list[int]] = defaultdict(list)
    for ev in all_demo_kills:
        victim = _safe_int(ev.get("entindex_victim"), -1)
        acc = pawn_to_account.get(victim)
        if acc is not None:
            demo_by_acc[acc].append(_safe_int(ev.get("tick")))

    all_offsets: list[int] = []
    for p in meta_players:
        acc = _safe_int(p.get("account_id"), -1)
        m_times = [
            _safe_float(dd.get("game_time_s"))
            for dd in (p.get("death_details") or [])
            if dd.get("game_time_s") is not None
        ]
        d_ticks = demo_by_acc.get(acc, [])
        if m_times and d_ticks and len(m_times) == len(d_ticks):
            for dt, mt in zip(sorted(d_ticks), sorted(m_times)):
                all_offsets.append(dt - int(round(mt * DEMO_TICK_RATE)))

    if all_offsets:
        return int(round(median(all_offsets)))
    return 0


def _merge_tick_windows(windows: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or contiguous `[start_tick, end_tick]` intervals."""
    if not windows:
        return []
    ordered = sorted((max(0, int(s)), max(0, int(e))) for s, e in windows)
    merged: list[tuple[int, int]] = [ordered[0]]
    for s, e in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 16:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def _build_window_or_clause(windows: list[tuple[int, int]]) -> str:
    return " OR ".join(f"(tick BETWEEN {s} AND {e})" for s, e in windows)


def _extract_brawl_round_starts(match_info: dict[str, Any]) -> list[tuple[float, float, bool]]:
    """Return rough `(start_s, end_s, won_round)` windows for Street Brawl prioritization."""
    rounds = match_info.get("street_brawl_rounds") or []
    if not rounds:
        return []
    duration_s = _safe_float(match_info.get("duration_s"), 0.0)
    total_r = sum(_safe_float(r.get("round_duration_s")) for r in rounds)
    overhead = max(0.0, duration_s - total_r) / len(rounds)
    out: list[tuple[float, float, int]] = []
    cursor = 0.0
    for r in rounds:
        dur = _safe_float(r.get("round_duration_s"))
        start = cursor + overhead
        end = start + dur
        out.append((start, end, _safe_int(r.get("winning_team"), -1)))
        cursor = end
    return out


def _dedupe_melee_events(
    rows: list[dict[str, Any]],
    kind: str,
    pawn_to_roster: dict[int, PlayerRosterEntry],
    tick_offset: int,
    game_start_curtime: float,
) -> list[dict[str, Any]]:
    """Collapse multi-tick channel/cooldown updates into discrete melee or parry actions."""
    ordered_rows = sorted(rows, key=lambda r: _safe_int(r.get("tick")))
    owner_by_entity: dict[int, int] = {}
    by_owner: dict[int, list[dict[str, Any]]] = defaultdict(list)

    for row in ordered_rows:
        eidx = _safe_int(row.get("entity_index"), -1)
        owner_idx = _valid_pawn_index(row.get("m_hOwnerEntity"))
        if owner_idx is not None and eidx >= 0:
            owner_by_entity[eidx] = owner_idx
        elif owner_idx is None and eidx >= 0:
            owner_idx = owner_by_entity.get(eidx)
        if owner_idx is None:
            continue
        by_owner[owner_idx].append(row)

    events: list[dict[str, Any]] = []
    for owner_idx, owner_rows in by_owner.items():
        owner_rows.sort(key=lambda r: _safe_int(r.get("tick")))
        roster_entry = pawn_to_roster.get(owner_idx)
        last_emitted_tick = -999999
        last_cd_start = -1.0

        for r in owner_rows:
            tick = _safe_int(r.get("tick"))
            cd_start = _safe_float(r.get("m_flCooldownStart"), 0.0)
            cd_end = _safe_float(r.get("m_flCooldownEnd"), 0.0)
            channeling = bool(r.get("m_bChanneling"))
            cast_delay = bool(r.get("m_bInCastDelay"))

            is_new_cd = cd_start > 0.0 and abs(cd_start - last_cd_start) > 0.25
            is_new_channel = (channeling or cast_delay) and (tick - last_emitted_tick > 48)
            if not (is_new_cd or is_new_channel):
                continue

            if tick - last_emitted_tick <= 24 and not is_new_cd:
                continue

            last_emitted_tick = tick
            if cd_start > 0.0:
                last_cd_start = cd_start

            match_t = (tick - tick_offset) / DEMO_TICK_RATE
            events.append(
                {
                    "kind": kind,
                    "tick": tick,
                    "match_time_s": round(match_t, 2),
                    "curtime": round(curtime_for_tick(tick, game_start_curtime), 2),
                    "owner_entindex": owner_idx,
                    "hero_name": roster_entry.hero_name if roster_entry else f"Ent {owner_idx}",
                    "team": roster_entry.team if roster_entry else -1,
                    "is_target": roster_entry.is_target if roster_entry else False,
                    "cooldown_start": round(cd_start, 2),
                    "cooldown_end": round(cd_end, 2),
                    "channeling": channeling,
                    "in_cast_delay": cast_delay,
                }
            )

    events.sort(key=lambda e: e["tick"])
    return events


def _parse_pings(
    map_ping_rows: list[dict[str, Any]],
    ability_ping_rows: list[dict[str, Any]],
    slot_to_roster: dict[int, PlayerRosterEntry],
    assets: dict[str, Any],
    tick_offset: int,
) -> list[dict[str, Any]]:
    pings: list[dict[str, Any]] = []

    def _extract_ping_data(raw: Any) -> tuple[int | None, tuple[float, float, float] | None]:
        if not isinstance(raw, dict):
            return (None, None)
        slot_val = raw.get("sender_player_slot")
        slot = _safe_int(slot_val) if slot_val is not None else None
        loc = raw.get("ping_location")
        pos = None
        if isinstance(loc, dict) and "x" in loc and "y" in loc:
            pos = (
                round(_safe_float(loc.get("x")), 1),
                round(_safe_float(loc.get("y")), 1),
                round(_safe_float(loc.get("z")), 1),
            )
        return (slot, pos)

    for r in map_ping_rows:
        tick = _safe_int(r.get("tick"))
        slot, pos = _extract_ping_data(r.get("ping_data"))
        sender = slot_to_roster.get(slot) if slot is not None else None
        pings.append(
            {
                "kind": "map_ping",
                "tick": tick,
                "match_time_s": round((tick - tick_offset) / DEMO_TICK_RATE, 2),
                "sender_slot": slot,
                "sender_hero": sender.hero_name if sender else "",
                "team": sender.team if sender else -1,
                "is_target": sender.is_target if sender else False,
                "event_type": _safe_int(r.get("event_type"), 0),
                "is_minimap_ping": bool(r.get("is_minimap_ping")),
                "pinged_hero_name": str(r.get("pinged_hero_name") or ""),
                "pos_xyz": pos,
            }
        )

    for r in ability_ping_rows:
        tick = _safe_int(r.get("tick"))
        slot, pos = _extract_ping_data(r.get("ping_data"))
        sender = slot_to_roster.get(slot) if slot is not None else None
        aid = _safe_int(r.get("ability_id"), 0)
        info = _item_info(assets, aid) if aid else None
        pings.append(
            {
                "kind": "ability_ping",
                "tick": tick,
                "match_time_s": round((tick - tick_offset) / DEMO_TICK_RATE, 2),
                "sender_slot": slot,
                "sender_hero": sender.hero_name if sender else "",
                "team": sender.team if sender else -1,
                "is_target": sender.is_target if sender else False,
                "ability_id": aid,
                "ability_name": str(info.get("name")) if info and info.get("name") else "",
                "ability_cooldown": round(_safe_float(r.get("ability_cooldown"), 0.0), 1),
                "pos_xyz": pos,
            }
        )

    pings.sort(key=lambda p: p["tick"])
    return pings


def _distance_xy(a: PlayerActorSnapshot, b: PlayerActorSnapshot) -> float:
    return math.hypot(a.x - b.x, a.y - b.y)


def analyze_demo(
    client: Any,
    match_id: int,
    metadata: dict[str, Any],
    assets: dict[str, Any],
    account_id: int = DEFAULT_ACCOUNT_ID,
    max_moments: int = 6,
) -> DemoForensicsSummary:
    """Run tick-level 64 Hz `.dem` forensics in <= 2 batched DataFusion SQL calls."""
    mid = int(match_id)
    match_info = metadata.get("match_info", metadata) if isinstance(metadata, dict) else {}
    meta_players = match_info.get("players") or []
    game_mode = _safe_int(match_info.get("game_mode"), 1)
    is_brawl = game_mode == 4
    target_steam64 = account_to_steam64(int(account_id))

    schema = client.get_demo_schema(mid) or {}

    # ------------------------------------------------------------------
    # BATCH 1: Match-wide discovery, clock anchor, kills, economy, events
    # ------------------------------------------------------------------
    batch1_specs: list[tuple[str, str]] = []

    def _add_b1(tag: str, sql: str | None) -> None:
        if sql and len(batch1_specs) < MAX_BATCH_QUERIES:
            batch1_specs.append((tag, sql))

    # 1. Controller create rows (initial roster)
    _add_b1(
        "roster_create",
        _build_select_sql(
            schema,
            "CCitadelPlayerController",
            [
                "tick",
                "entity_index",
                "m_steamID",
                "m_iszPlayerName",
                "m_iTeamNum",
                "m_unLobbyPlayerSlot",
                "m_hHeroPawn",
                "m_PlayerDataGlobal__m_nHeroID",
            ],
            where='"m_steamID" IS NOT NULL AND delta_type = \'create\''
            if "m_steamID" in (schema.get("CCitadelPlayerController") or {})
            and "delta_type" in (schema.get("CCitadelPlayerController") or {})
            else ('"m_steamID" IS NOT NULL' if "m_steamID" in (schema.get("CCitadelPlayerController") or {}) else None),
        ),
    )

    # 2. GameRules clock anchor
    gr_cols = schema.get("CCitadelGameRulesProxy") or {}
    if "m_pGameRules__m_flGameStartTime" in gr_cols:
        _add_b1(
            "clock_anchor",
            _build_select_sql(
                schema,
                "CCitadelGameRulesProxy",
                ["tick", "m_pGameRules__m_flGameStartTime", "m_pGameRules__m_eGameState"],
                where='"m_pGameRules__m_flGameStartTime" IS NOT NULL AND "m_pGameRules__m_flGameStartTime" > 0.0',
                order_by="tick",
                limit=10,
            ),
        )

    # 3. All HeroKilledEvent rows
    _add_b1(
        "hero_kills",
        _build_select_sql(
            schema,
            "HeroKilledEvent",
            [
                "tick",
                "entindex_victim",
                "entindex_attacker",
                "entindex_assisters",
                "killer_ability_id",
                "first_blood",
            ],
            order_by="tick",
        ),
    )

    # 4. Sampled economy every 6s (tick % 384 = 0) + live pawn handles & ult cooldowns
    _add_b1(
        "economy_sampled",
        _build_select_sql(
            schema,
            "CCitadelPlayerController",
            [
                "tick",
                "entity_index",
                "m_steamID",
                "m_iszPlayerName",
                "m_iTeamNum",
                "m_unLobbyPlayerSlot",
                "m_hHeroPawn",
                "m_PlayerDataGlobal__m_nHeroID",
                "m_PlayerDataGlobal__m_iGold",
                "m_PlayerDataGlobal__m_iGoldNetWorth",
                "m_PlayerDataGlobal__m_flUltimateCooldownStart",
                "m_PlayerDataGlobal__m_flUltimateCooldownEnd",
            ],
            where="tick % 384 = 0",
            order_by="tick",
        ),
    )

    # 6. ImportantAbilityUsedEvent
    _add_b1(
        "important_abilities",
        _build_select_sql(
            schema,
            "ImportantAbilityUsedEvent",
            ["tick", "player", "caster", "ability_name"],
            order_by="tick",
        ),
    )

    # 7. ItemPurchaseNotificationEvent
    _add_b1(
        "item_purchases",
        _build_select_sql(
            schema,
            "ItemPurchaseNotificationEvent",
            ["tick", "userid", "ability_id", "sell"],
            order_by="tick",
        ),
    )

    # 8. CCitadel_Ability_HoldMelee
    hm_cols = schema.get("CCitadel_Ability_HoldMelee") or {}
    if hm_cols:
        hm_pred_parts: list[str] = []
        if "delta_type" in hm_cols:
            hm_pred_parts.append("delta_type = 'create'")
        if "m_bChanneling" in hm_cols:
            hm_pred_parts.append('"m_bChanneling" = true')
        if "m_bInCastDelay" in hm_cols:
            hm_pred_parts.append('"m_bInCastDelay" = true')
        if "m_flCooldownEnd" in hm_cols:
            hm_pred_parts.append('"m_flCooldownEnd" > 0.0')
        _add_b1(
            "hold_melee",
            _build_select_sql(
                schema,
                "CCitadel_Ability_HoldMelee",
                [
                    "tick",
                    "entity_index",
                    "m_hOwnerEntity",
                    "m_flCooldownStart",
                    "m_flCooldownEnd",
                    "m_bChanneling",
                    "m_bInCastDelay",
                ],
                where=" OR ".join(hm_pred_parts) if hm_pred_parts else None,
            ),
        )

    # 9. CCitadel_Ability_MeleeParry
    mp_cols = schema.get("CCitadel_Ability_MeleeParry") or {}
    if mp_cols:
        mp_pred_parts: list[str] = []
        if "delta_type" in mp_cols:
            mp_pred_parts.append("delta_type = 'create'")
        if "m_bChanneling" in mp_cols:
            mp_pred_parts.append('"m_bChanneling" = true')
        if "m_bInCastDelay" in mp_cols:
            mp_pred_parts.append('"m_bInCastDelay" = true')
        if "m_flCooldownEnd" in mp_cols:
            mp_pred_parts.append('"m_flCooldownEnd" > 0.0')
        _add_b1(
            "melee_parry",
            _build_select_sql(
                schema,
                "CCitadel_Ability_MeleeParry",
                [
                    "tick",
                    "entity_index",
                    "m_hOwnerEntity",
                    "m_flCooldownStart",
                    "m_flCooldownEnd",
                    "m_bChanneling",
                    "m_bInCastDelay",
                ],
                where=" OR ".join(mp_pred_parts) if mp_pred_parts else None,
            ),
        )

    # 10. MapPingEvent (schema-inspected)
    if "MapPingEvent" in schema:
        _add_b1(
            "map_pings",
            _build_select_sql(
                schema,
                "MapPingEvent",
                ["tick", "ping_data", "event_type", "is_minimap_ping", "pinged_hero_name"],
                order_by="tick",
            ),
        )

    # 11. AbilityPingEvent (schema-inspected)
    if "AbilityPingEvent" in schema:
        _add_b1(
            "ability_pings",
            _build_select_sql(
                schema,
                "AbilityPingEvent",
                ["tick", "ping_data", "ability_id", "ability_cooldown"],
                order_by="tick",
            ),
        )

    total_cost_units = 0
    total_query_count = len(batch1_specs)
    b1_results: dict[str, list[dict[str, Any]]] = {}
    if batch1_specs:
        b1_rows_list, b1_cost = client.run_demo_queries(mid, [sql for _, sql in batch1_specs])
        total_cost_units += _safe_int(b1_cost, 0)
        for (tag, _), rows in zip(batch1_specs, b1_rows_list):
            b1_results[tag] = rows or []

    # ------------------------------------------------------------------
    # Resolve roster, pawn/controller entity indices, and team mapping
    # ------------------------------------------------------------------
    meta_by_account: dict[int, dict[str, Any]] = {
        _safe_int(p.get("account_id")): p for p in meta_players if p.get("account_id") is not None
    }
    meta_by_slot: dict[int, dict[str, Any]] = {
        _safe_int(p.get("player_slot")): p for p in meta_players if p.get("player_slot") is not None
    }

    ctrl_state: dict[int, dict[str, Any]] = {}
    ctrl_pawn_candidates: dict[int, list[int]] = defaultdict(list)

    def _merge_ctrl_row(row: dict[str, Any]) -> None:
        cidx = _safe_int(row.get("entity_index"), -1)
        if cidx < 0:
            return
        st = ctrl_state.setdefault(
            cidx,
            {
                "controller_entindex": cidx,
                "steam_id64": 0,
                "account_id": 0,
                "name": "",
                "raw_team": None,
                "player_slot": None,
                "hero_id": 0,
                "pawn_entindex": None,
            },
        )
        sid = _safe_int(row.get("m_steamID"), 0)
        if sid > 0:
            st["steam_id64"] = sid
            st["account_id"] = sid - STEAM_ID64_BASE if sid >= STEAM_ID64_BASE else sid
        if row.get("m_iszPlayerName"):
            st["name"] = str(row["m_iszPlayerName"])
        if row.get("m_iTeamNum") is not None:
            rt = decode_le_int(row.get("m_iTeamNum"))
            if rt in (0, 1, 2, 3):
                st["raw_team"] = rt
        if row.get("m_unLobbyPlayerSlot") is not None:
            st["player_slot"] = _safe_int(row.get("m_unLobbyPlayerSlot"))
        hid = _safe_int(row.get("m_PlayerDataGlobal__m_nHeroID"), 0)
        if hid > 0:
            st["hero_id"] = hid
        pidx = _valid_pawn_index(row.get("m_hHeroPawn"))
        if pidx is not None:
            st["pawn_entindex"] = pidx
            ctrl_pawn_candidates[cidx].append(pidx)

    for row in b1_results.get("roster_create", []):
        _merge_ctrl_row(row)
    for row in b1_results.get("economy_sampled", []):
        _merge_ctrl_row(row)

    # Infer raw demo team -> normalized meta team (0 / 1)
    raw_team_to_meta: dict[int, int] = {}
    for st in ctrl_state.values():
        mp = meta_by_account.get(st["account_id"])
        if mp is None and st["player_slot"] is not None:
            mp = meta_by_slot.get(st["player_slot"])
        if mp is not None and st["raw_team"] is not None and mp.get("team") is not None:
            raw_team_to_meta[st["raw_team"]] = _safe_int(mp["team"])
    if not raw_team_to_meta:
        raw_team_to_meta = {2: 0, 3: 1, 0: 0, 1: 1}
    else:
        raw_team_to_meta.setdefault(2, 0)
        raw_team_to_meta.setdefault(3, 1)

    roster: list[PlayerRosterEntry] = []
    pawn_to_roster: dict[int, PlayerRosterEntry] = {}
    ctrl_to_roster: dict[int, PlayerRosterEntry] = {}
    slot_to_roster: dict[int, PlayerRosterEntry] = {}
    pawn_to_account: dict[int, int] = {}
    target_entry: PlayerRosterEntry | None = None

    for cidx, st in sorted(ctrl_state.items()):
        if st["account_id"] == 0 and st["pawn_entindex"] is None and not st["name"]:
            continue
        mp = meta_by_account.get(st["account_id"])
        if mp is None and st["player_slot"] is not None:
            mp = meta_by_slot.get(st["player_slot"])

        acc = st["account_id"] or (_safe_int(mp.get("account_id")) if mp else 0)
        sid64 = st["steam_id64"] or (account_to_steam64(acc) if acc else 0)
        hid = st["hero_id"] or (_safe_int(mp.get("hero_id")) if mp else 0)
        pslot = st["player_slot"] if st["player_slot"] is not None else (_safe_int(mp.get("player_slot")) if mp else None)
        if mp is not None and mp.get("team") is not None:
            team = _safe_int(mp["team"])
        elif st["raw_team"] is not None:
            team = raw_team_to_meta.get(st["raw_team"], st["raw_team"])
        else:
            team = 0

        # Choose most frequent valid pawn index observed for this controller
        cands = ctrl_pawn_candidates.get(cidx) or []
        pawn_idx = Counter(cands).most_common(1)[0][0] if cands else st["pawn_entindex"]

        is_target = acc == int(account_id) or sid64 == target_steam64
        pname = st["name"] or f"Player {acc}"
        entry = PlayerRosterEntry(
            account_id=acc,
            steam_id64=sid64,
            name=pname,
            team=team,
            hero_id=hid,
            hero_name=_hero_name(assets, hid),
            pawn_entindex=pawn_idx,
            controller_entindex=cidx,
            player_slot=pslot,
            is_target=is_target,
        )
        roster.append(entry)
        ctrl_to_roster[cidx] = entry
        if pslot is not None:
            slot_to_roster[pslot] = entry
        for cand_pidx in set(cands) | ({pawn_idx} if pawn_idx is not None else set()):
            pawn_to_roster[cand_pidx] = entry
            if acc:
                pawn_to_account[cand_pidx] = acc
        if is_target:
            target_entry = entry

    target_meta = meta_by_account.get(int(account_id)) or {}
    if target_entry is None and target_meta:
        target_entry = PlayerRosterEntry(
            account_id=int(account_id),
            steam_id64=target_steam64,
            name=f"Player {account_id}",
            team=_safe_int(target_meta.get("team"), 0),
            hero_id=_safe_int(target_meta.get("hero_id"), 0),
            hero_name=_hero_name(assets, _safe_int(target_meta.get("hero_id"), 0)),
            player_slot=_safe_int(target_meta.get("player_slot")),
            is_target=True,
        )
        roster.append(target_entry)

    target_pawn = target_entry.pawn_entindex if target_entry else None
    target_ctrl = target_entry.controller_entindex if target_entry else None
    target_team = target_entry.team if target_entry else 0
    target_hero_id = target_entry.hero_id if target_entry else _safe_int(target_meta.get("hero_id"), 0)

    # ------------------------------------------------------------------
    # Clock anchor (`game_start_curtime`) & `tick_offset`
    # ------------------------------------------------------------------
    game_start_curtime = 0.0
    for row in b1_results.get("clock_anchor", []):
        gst = _safe_float(row.get("m_pGameRules__m_flGameStartTime"), 0.0)
        if gst > 0.0:
            game_start_curtime = gst
            break

    hero_kills = b1_results.get("hero_kills", [])
    target_death_events = [
        ev
        for ev in hero_kills
        if target_pawn is not None and _safe_int(ev.get("entindex_victim"), -1) == target_pawn
    ]
    meta_death_details = sorted(
        target_meta.get("death_details") or [],
        key=lambda d: _safe_float(d.get("game_time_s"), 0.0),
    )

    tick_offset = _compute_tick_offset(
        [_safe_int(ev.get("tick")) for ev in target_death_events],
        [_safe_float(d.get("game_time_s")) for d in meta_death_details],
        hero_kills,
        meta_players,
        pawn_to_account,
    )

    def _match_time(tick: int) -> float:
        return (float(tick) - float(tick_offset)) / DEMO_TICK_RATE

    # ------------------------------------------------------------------
    # Team net-worth curve & sampled unspent souls from Batch 1 (with carry-forward)
    # ------------------------------------------------------------------
    econ_by_tick: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in b1_results.get("economy_sampled", []):
        econ_by_tick[_safe_int(row.get("tick"))].append(row)

    ctrl_nw_state: dict[int, int] = {}
    ctrl_gold_state: dict[int, int] = {}
    ctrl_team_state: dict[int, int] = {cidx: entry.team for cidx, entry in ctrl_to_roster.items()}
    target_ult_start_state = 0.0
    target_ult_end_state = 0.0
    target_sampled_econ: list[tuple[int, int, int, float, float]] = []
    all_ctrl_gold_ticks: dict[int, list[int]] = defaultdict(list)
    all_ctrl_gold_vals: dict[int, list[int]] = defaultdict(list)

    net_worth_timeline: list[dict[str, Any]] = []
    for tk in sorted(econ_by_tick):
        for row in econ_by_tick[tk]:
            cidx = _safe_int(row.get("entity_index"), -1)
            if cidx < 0:
                continue
            if row.get("m_PlayerDataGlobal__m_iGoldNetWorth") is not None:
                ctrl_nw_state[cidx] = _safe_int(row.get("m_PlayerDataGlobal__m_iGoldNetWorth"), 0)
            if row.get("m_PlayerDataGlobal__m_iGold") is not None:
                ctrl_gold_state[cidx] = _safe_int(row.get("m_PlayerDataGlobal__m_iGold"), 0)
            if cidx not in ctrl_team_state and row.get("m_iTeamNum") is not None:
                raw_t = decode_le_int(row.get("m_iTeamNum"))
                ctrl_team_state[cidx] = raw_team_to_meta.get(raw_t, raw_t)
            if target_ctrl is not None and cidx == target_ctrl:
                if row.get("m_PlayerDataGlobal__m_flUltimateCooldownStart") is not None:
                    target_ult_start_state = _safe_float(
                        row.get("m_PlayerDataGlobal__m_flUltimateCooldownStart"), 0.0
                    )
                if row.get("m_PlayerDataGlobal__m_flUltimateCooldownEnd") is not None:
                    target_ult_end_state = _safe_float(
                        row.get("m_PlayerDataGlobal__m_flUltimateCooldownEnd"), 0.0
                    )

        for cidx, gval in ctrl_gold_state.items():
            all_ctrl_gold_ticks[cidx].append(tk)
            all_ctrl_gold_vals[cidx].append(gval)

        team_nw = 0
        enemy_nw = 0
        for cidx, nw in ctrl_nw_state.items():
            rteam = ctrl_team_state.get(cidx, 0)
            if rteam == target_team:
                team_nw += nw
            else:
                enemy_nw += nw

        t_nw = ctrl_nw_state.get(target_ctrl, 0) if target_ctrl is not None else 0
        t_gold = ctrl_gold_state.get(target_ctrl, 0) if target_ctrl is not None else 0
        if target_ctrl is not None and target_ctrl in ctrl_nw_state:
            target_sampled_econ.append(
                (tk, t_gold, t_nw, target_ult_start_state, target_ult_end_state)
            )

        net_worth_timeline.append(
            {
                "tick": tk,
                "match_time_s": round(_match_time(tk), 1),
                "team_net_worth": team_nw,
                "enemy_net_worth": enemy_nw,
                "lead": team_nw - enemy_nw,
                "target_net_worth": t_nw,
                "target_unspent_souls": 0 if is_brawl else t_gold,
            }
        )

    def _approx_unspent_at_tick(tk: int) -> int:
        best = 0
        for s_tk, gold, _, _, _ in target_sampled_econ:
            if s_tk <= tk:
                best = gold
            else:
                break
        return best

    def _nw_swing_around(t_s: float) -> int:
        if not net_worth_timeline:
            return 0
        before = [p for p in net_worth_timeline if p["match_time_s"] <= t_s - 5.0]
        after = [p for p in net_worth_timeline if p["match_time_s"] >= t_s + 25.0]
        if not before or not after:
            return 0
        return int(after[0]["lead"] - before[-1]["lead"])

    # ------------------------------------------------------------------
    # Parse Batch 1 melee/parry, pings, important abilities
    # ------------------------------------------------------------------
    hold_melee_events = _dedupe_melee_events(
        b1_results.get("hold_melee", []), "heavy_melee", pawn_to_roster, tick_offset, game_start_curtime
    )
    parry_events = _dedupe_melee_events(
        b1_results.get("melee_parry", []), "parry", pawn_to_roster, tick_offset, game_start_curtime
    )
    all_melee_parry = sorted(hold_melee_events + parry_events, key=lambda e: e["tick"])

    all_pings = _parse_pings(
        b1_results.get("map_pings", []),
        b1_results.get("ability_pings", []),
        slot_to_roster,
        assets,
        tick_offset,
    )

    important_casts: list[dict[str, Any]] = []
    for r in b1_results.get("important_abilities", []):
        tk = _safe_int(r.get("tick"))
        caster_idx = _valid_pawn_index(r.get("caster"))
        if caster_idx is None:
            caster_idx = _valid_pawn_index(r.get("player"))
        caster_entry = pawn_to_roster.get(caster_idx) if caster_idx is not None else None
        important_casts.append(
            {
                "tick": tk,
                "match_time_s": round(_match_time(tk), 2),
                "caster_entindex": caster_idx,
                "caster_hero": caster_entry.hero_name if caster_entry else "",
                "team": caster_entry.team if caster_entry else -1,
                "is_target": caster_entry.is_target if caster_entry else False,
                "ability_name": str(r.get("ability_name") or ""),
            }
        )

    # ------------------------------------------------------------------
    # Select top `max_moments` highest-leverage KeyMoments [t-15s, t+5s]
    # ------------------------------------------------------------------
    brawl_round_bounds = _extract_brawl_round_starts(match_info) if game_mode == 4 else []

    def _pair_meta_death(t_s: float) -> dict[str, Any] | None:
        if not meta_death_details:
            return None
        nearest = min(meta_death_details, key=lambda d: abs(_safe_float(d.get("game_time_s")) - t_s))
        if abs(_safe_float(nearest.get("game_time_s")) - t_s) <= 15.0:
            return nearest
        return None

    def _resolve_killer(
        ev: dict[str, Any],
        mdd: dict[str, Any] | None,
    ) -> tuple[str, int]:
        """Resolve `(killer_hero_name, killer_pawn_entindex)` with `.meta` fallback."""
        att_idx = _safe_int(ev.get("entindex_attacker"), -1)
        att_entry = pawn_to_roster.get(att_idx) or ctrl_to_roster.get(att_idx)
        if att_entry is not None:
            resolved_pawn = att_entry.pawn_entindex if att_entry.pawn_entindex is not None else att_idx
            return (att_entry.hero_name, resolved_pawn)

        if isinstance(mdd, dict) and mdd.get("killer_player_slot") is not None:
            kslot = _safe_int(mdd.get("killer_player_slot"), 0)
            if kslot == 0:
                return ("Objective / NPC", -1)
            slot_entry = slot_to_roster.get(kslot)
            if slot_entry is not None:
                resolved_pawn = slot_entry.pawn_entindex if slot_entry.pawn_entindex is not None else -1
                return (slot_entry.hero_name, resolved_pawn)
            meta_k = meta_by_slot.get(kslot)
            if meta_k is not None:
                return (_hero_name(assets, _safe_int(meta_k.get("hero_id"), 0)), -1)

        return ("Objective / NPC", -1)

    # Pre-index team deaths per Brawl round for opening-pick scoring
    brawl_first_team_death_ticks: set[int] = set()
    if brawl_round_bounds:
        for r_start, r_end, _ in brawl_round_bounds:
            round_team_deaths = [
                ev
                for ev in hero_kills
                if r_start - 5.0 <= _match_time(_safe_int(ev.get("tick"))) <= r_end + 5.0
                and (
                    pawn_to_roster.get(_safe_int(ev.get("entindex_victim"), -1)) is not None
                    and pawn_to_roster[_safe_int(ev.get("entindex_victim"))].team == target_team
                )
            ]
            if round_team_deaths:
                brawl_first_team_death_ticks.add(_safe_int(round_team_deaths[0].get("tick")))

    candidate_moments: list[dict[str, Any]] = []
    for death_num, ev in enumerate(target_death_events, start=1):
        tk = _safe_int(ev.get("tick"))
        t_s = _match_time(tk)
        mdd = _pair_meta_death(t_s)
        approx_gold = 0 if is_brawl else _approx_unspent_at_tick(tk)
        death_dur_s = _safe_float((mdd or {}).get("death_duration_s"), 15.0)
        ttk_meta = _safe_float((mdd or {}).get("time_to_kill_s"), 0.0)
        nw_swing = _nw_swing_around(t_s)

        killer_hero, killer_pawn_idx = _resolve_killer(ev, mdd)
        assisters = [a for a in _as_int_list(ev.get("entindex_assisters")) if a > 0]

        severity = 50.0
        if not is_brawl:
            severity += min(35.0, approx_gold / 100.0)
            if approx_gold >= 3200:
                severity += 20.0
            elif approx_gold >= 1600:
                severity += 10.0
        severity += min(30.0, death_dur_s * 0.6)
        severity += min(20.0, max(0.0, t_s) / 180.0)
        severity += min(20.0, max(0.0, -float(nw_swing)) / 250.0)
        if bool(ev.get("first_blood")):
            severity += 15.0
        if tk in brawl_first_team_death_ticks:
            severity += 25.0
        if brawl_round_bounds:
            for r_start, r_end, win_team in brawl_round_bounds:
                if r_start - 5.0 <= t_s <= r_end + 5.0 and win_team != target_team:
                    severity += 10.0
                    break

        meta_pos = (mdd or {}).get("death_pos")
        pos_fallback = (
            (
                _safe_float(meta_pos.get("x")),
                _safe_float(meta_pos.get("y")),
                _safe_float(meta_pos.get("z")),
            )
            if isinstance(meta_pos, dict)
            else (0.0, 0.0, 0.0)
        )

        candidate_moments.append(
            {
                "kind": "death",
                "death_num": death_num,
                "tick": tk,
                "match_time_s": round(t_s, 2),
                "severity_score": round(severity, 2),
                "killer_hero": killer_hero,
                "attacker_entindex": killer_pawn_idx,
                "assisters": assisters,
                "approx_gold": approx_gold,
                "meta_ttk_s": round(ttk_meta, 2) if ttk_meta > 0 else None,
                "pos_fallback": pos_fallback,
                "is_opening_pick": tk in brawl_first_team_death_ticks,
            }
        )

    # Supplement with up to 1-2 major non-death teamfight swings if fewer than max_moments deaths
    if len(candidate_moments) < max_moments and hero_kills:
        selected_death_ticks = [c["tick"] for c in candidate_moments]
        # Cluster hero kills within 15s windows
        clusters: list[list[dict[str, Any]]] = []
        for ev in hero_kills:
            tk = _safe_int(ev.get("tick"))
            if not clusters or tk - _safe_int(clusters[-1][-1].get("tick")) > int(12 * DEMO_TICK_RATE):
                clusters.append([ev])
            else:
                clusters[-1].append(ev)

        teamfight_cands: list[dict[str, Any]] = []
        for cl in clusters:
            if len(cl) < 2:
                continue
            mid_ev = cl[len(cl) // 2]
            tk = _safe_int(mid_ev.get("tick"))
            if any(abs(tk - dtk) < int(25 * DEMO_TICK_RATE) for dtk in selected_death_ticks):
                continue
            target_involved = any(
                target_pawn is not None
                and (
                    _safe_int(e.get("entindex_attacker"), -1) == target_pawn
                    or target_pawn in _as_int_list(e.get("entindex_assisters"))
                )
                for e in cl
            )
            t_s = _match_time(tk)
            nw_swing = _nw_swing_around(t_s)
            score = 20.0 + len(cl) * 10.0 + (15.0 if target_involved else 0.0) + min(15.0, abs(nw_swing) / 300.0)
            teamfight_cands.append(
                {
                    "kind": "teamfight_swing",
                    "death_num": 0,
                    "tick": tk,
                    "match_time_s": round(t_s, 2),
                    "severity_score": round(score, 2),
                    "killer_hero": "",
                    "attacker_entindex": -1,
                    "assisters": [],
                    "approx_gold": _approx_unspent_at_tick(tk),
                    "meta_ttk_s": None,
                    "pos_fallback": (0.0, 0.0, 0.0),
                    "kill_count": len(cl),
                    "target_involved": target_involved,
                }
            )
        teamfight_cands.sort(key=lambda c: -c["severity_score"])
        needed = min(2, max_moments - len(candidate_moments))
        candidate_moments.extend(teamfight_cands[:needed])

    candidate_moments.sort(key=lambda c: (-c["severity_score"], c["tick"]))
    selected_raw = candidate_moments[: max(0, int(max_moments))]

    # Assign moment IDs and exact window bounds [t - 15s, t + 5s]
    pre_ticks = int(15 * DEMO_TICK_RATE)
    post_ticks = int(5 * DEMO_TICK_RATE)
    for idx, cm in enumerate(selected_raw, start=1):
        cm["moment_id"] = f"moment_{idx}"
        cm["start_tick"] = max(0, cm["tick"] - pre_ticks)
        cm["end_tick"] = cm["tick"] + post_ticks
        cm["start_time_s"] = round(_match_time(cm["start_tick"]), 2)
        cm["end_time_s"] = round(_match_time(cm["end_tick"]), 2)

    # ------------------------------------------------------------------
    # Identify target's owned active items & signature abilities for Batch 2
    # ------------------------------------------------------------------
    active_items_by_id = assets.get("active_items_by_id") or {}
    owned_actives: list[dict[str, Any]] = []
    seen_active_ids: set[int] = set()
    for it in target_meta.get("items") or []:
        iid = _safe_int(it.get("item_id"), 0)
        if iid <= 0 or iid in seen_active_ids:
            continue
        info = _lookup_asset(active_items_by_id, iid) or _item_info(assets, iid)
        if not info or not (bool(info.get("is_active_item")) or _lookup_asset(active_items_by_id, iid)):
            continue
        seen_active_ids.add(iid)
        cname = str(info.get("class_name") or "")
        name = str(info.get("name") or cname or f"Item {iid}")
        table = _match_schema_table_for_item(cname, name, schema)
        owned_actives.append(
            {
                "item_id": iid,
                "name": name,
                "class_name": cname,
                "purchase_time_s": _safe_float(it.get("game_time_s"), 0.0),
                "sold_time_s": _safe_float(it.get("sold_time_s"), 0.0),
                "base_cooldown_s": _item_cooldown_s(info),
                "schema_table": table,
            }
        )

    hero_asset = _lookup_asset(assets.get("heroes_by_id") or {}, target_hero_id) or {}
    hero_items_map = hero_asset.get("items") if isinstance(hero_asset.get("items"), dict) else {}
    items_by_class = assets.get("items_by_class") or {}
    hero_abilities: list[dict[str, Any]] = []
    # Prioritize signature4 (ultimate), signature2/3 (escape/defensive), signature1
    for slot_key in ("signature4", "signature2", "signature3", "signature1"):
        cname = hero_items_map.get(slot_key)
        if not isinstance(cname, str) or not cname:
            continue
        ainfo = items_by_class.get(cname) if isinstance(items_by_class, dict) else None
        base_cd = _item_cooldown_s(ainfo)
        table = _match_schema_table_for_ability(cname, schema)
        # Skip pure passive abilities (no table AND zero cooldown)
        if table is None and base_cd <= 0.0 and slot_key != "signature4":
            continue
        hero_abilities.append(
            {
                "slot_key": slot_key,
                "is_ultimate": slot_key == "signature4",
                "name": str((ainfo or {}).get("name") or cname),
                "class_name": cname,
                "base_cooldown_s": base_cd,
                "schema_table": table,
            }
        )

    # Select up to MAX_COOLDOWN_TABLES (8) distinct schema tables (actives first, then hero abilities)
    cooldown_table_specs: list[tuple[str, str, str]] = []  # (tag, table_name, display_name)
    scheduled_tables: set[str] = set()
    for act in owned_actives:
        tbl = act["schema_table"]
        if tbl and tbl not in scheduled_tables and len(cooldown_table_specs) < 5:
            scheduled_tables.add(tbl)
            cooldown_table_specs.append((f"cd_active::{act['class_name']}", tbl, act["name"]))
    for ab in hero_abilities:
        tbl = ab["schema_table"]
        if tbl and tbl not in scheduled_tables and len(cooldown_table_specs) < MAX_COOLDOWN_TABLES:
            scheduled_tables.add(tbl)
            cooldown_table_specs.append((f"cd_ability::{ab['class_name']}", tbl, ab["name"]))
    # Fill remaining slots with any additional owned actives if >5 existed
    for act in owned_actives:
        tbl = act["schema_table"]
        if tbl and tbl not in scheduled_tables and len(cooldown_table_specs) < MAX_COOLDOWN_TABLES:
            scheduled_tables.add(tbl)
            cooldown_table_specs.append((f"cd_active::{act['class_name']}", tbl, act["name"]))

    # ------------------------------------------------------------------
    # BATCH 2: Window-scoped 4 Hz trajectories, exact death souls, DamageEvent, cooldowns
    # ------------------------------------------------------------------
    batch2_specs: list[tuple[str, str]] = []

    def _add_b2(tag: str, sql: str | None) -> None:
        if sql and len(batch2_specs) < MAX_BATCH_QUERIES:
            batch2_specs.append((tag, sql))

    # 1. Window-scoped 4 Hz CCitadelPlayerPawn trajectories + exact moment ticks
    if selected_raw and "CCitadelPlayerPawn" in schema:
        merged_windows = _merge_tick_windows([(m["start_tick"], m["end_tick"]) for m in selected_raw])
        win_clause = _build_window_or_clause(merged_windows)
        event_ticks = sorted({int(m["tick"]) for m in selected_raw})
        ticks_csv = ", ".join(str(t) for t in event_ticks)
        pawn_where = f"({win_clause}) AND (tick % 16 = 0 OR tick IN ({ticks_csv}))"
        _add_b2(
            "pawn_trajectories",
            _build_select_sql(
                schema,
                "CCitadelPlayerPawn",
                [
                    "tick",
                    "entity_index",
                    "CBodyComponent__m_cellX",
                    "CBodyComponent__m_cellY",
                    "CBodyComponent__m_cellZ",
                    "CBodyComponent__m_vecX",
                    "CBodyComponent__m_vecY",
                    "CBodyComponent__m_vecZ",
                    "m_iHealth",
                    "m_iMaxHealth",
                    "m_angEyeAngles__y",
                    "m_iEnemyPlayerAimTargetBitVec",
                    "m_tLastPlayerRevealTime",
                    "m_bInItemShopZone",
                ],
                where=pawn_where,
                order_by="tick",
            ),
        )

    # 2. Exact target unspent souls & ultimate cooldown in 2s before every death
    all_death_ticks = sorted({_safe_int(ev.get("tick")) for ev in target_death_events})
    if all_death_ticks and target_ctrl is not None and "CCitadelPlayerController" in schema:
        death_2s_windows = _merge_tick_windows([(max(0, d - 128), d) for d in all_death_ticks])
        d_clause = _build_window_or_clause(death_2s_windows)
        _add_b2(
            "death_unspent_souls",
            _build_select_sql(
                schema,
                "CCitadelPlayerController",
                [
                    "tick",
                    "entity_index",
                    "m_PlayerDataGlobal__m_iGold",
                    "m_PlayerDataGlobal__m_iGoldNetWorth",
                    "m_PlayerDataGlobal__m_flUltimateCooldownStart",
                    "m_PlayerDataGlobal__m_flUltimateCooldownEnd",
                ],
                where=f"entity_index = {int(target_ctrl)} AND ({d_clause})",
                order_by="tick",
            ),
        )

    # 3. DamageEvent involving target pawn
    if target_pawn is not None and "DamageEvent" in schema:
        _add_b2(
            "damage_events",
            _build_select_sql(
                schema,
                "DamageEvent",
                [
                    "tick",
                    "damage",
                    "damage_absorbed",
                    "citadel_type",
                    "crit_damage",
                    "hitgroup_id",
                    "entindex_attacker",
                    "entindex_victim",
                    "ability_id",
                    "victim_health_new",
                    "victim_health_max",
                ],
                where=f"entindex_victim = {int(target_pawn)} OR entindex_attacker = {int(target_pawn)}",
                order_by="tick",
            ),
        )

    # 4..11. Active-item & hero-ability cooldown entity tables
    for tag, tbl, _ in cooldown_table_specs:
        _add_b2(
            tag,
            _build_select_sql(
                schema,
                tbl,
                [
                    "tick",
                    "entity_index",
                    "m_hOwnerEntity",
                    "m_flCooldownStart",
                    "m_flCooldownEnd",
                    "m_iRemainingCharges",
                ],
                order_by="tick",
            ),
        )

    b2_results: dict[str, list[dict[str, Any]]] = {}
    if batch2_specs:
        total_query_count += len(batch2_specs)
        b2_rows_list, b2_cost = client.run_demo_queries(mid, [sql for _, sql in batch2_specs])
        total_cost_units += _safe_int(b2_cost, 0)
        for (tag, _), rows in zip(batch2_specs, b2_rows_list):
            b2_results[tag] = rows or []

    # ------------------------------------------------------------------
    # Index Batch 2 results: exact death souls, DamageEvents, cooldown rows
    # ------------------------------------------------------------------
    death_ctrl_rows = sorted(b2_results.get("death_unspent_souls", []), key=lambda r: _safe_int(r.get("tick")))

    def _exact_ctrl_at_death(d_tick: int) -> tuple[int, float | None, float | None]:
        matched_gold: int | None = None
        ult_start: float | None = None
        ult_end: float | None = None
        for r in death_ctrl_rows:
            rtk = _safe_int(r.get("tick"))
            if d_tick - 128 <= rtk <= d_tick:
                if r.get("m_PlayerDataGlobal__m_iGold") is not None:
                    matched_gold = _safe_int(r.get("m_PlayerDataGlobal__m_iGold"))
                if r.get("m_PlayerDataGlobal__m_flUltimateCooldownStart") is not None:
                    ult_start = _safe_float(r.get("m_PlayerDataGlobal__m_flUltimateCooldownStart"))
                if r.get("m_PlayerDataGlobal__m_flUltimateCooldownEnd") is not None:
                    ult_end = _safe_float(r.get("m_PlayerDataGlobal__m_flUltimateCooldownEnd"))
        if matched_gold is None:
            matched_gold = _approx_unspent_at_tick(d_tick)
        if ult_end is None:
            for s_tk, _, _, s_us, s_ue in target_sampled_econ:
                if s_tk <= d_tick:
                    ult_start = s_us
                    ult_end = s_ue
                else:
                    break
        return (matched_gold, ult_start, ult_end)

    # Index target-owned cooldown entity rows by tag (carrying forward owner & cooldown state per entity_index)
    owned_cd_rows_by_tag: dict[str, list[dict[str, Any]]] = {}
    for tag, _, _ in cooldown_table_specs:
        raw_cd_rows = sorted(b2_results.get(tag, []), key=lambda r: _safe_int(r.get("tick")))
        owner_by_eidx: dict[int, int] = {}
        state_by_eidx: dict[int, dict[str, Any]] = {}
        filtered: list[dict[str, Any]] = []
        for r in raw_cd_rows:
            eidx = _safe_int(r.get("entity_index"), -1)
            owner = _valid_pawn_index(r.get("m_hOwnerEntity"))
            if owner is not None and eidx >= 0:
                owner_by_eidx[eidx] = owner
            elif owner is None and eidx >= 0:
                owner = owner_by_eidx.get(eidx)

            st = state_by_eidx.setdefault(
                eidx,
                {
                    "m_flCooldownStart": 0.0,
                    "m_flCooldownEnd": 0.0,
                    "m_iRemainingCharges": None,
                },
            )
            if r.get("m_flCooldownStart") is not None:
                st["m_flCooldownStart"] = _safe_float(r.get("m_flCooldownStart"), 0.0)
            if r.get("m_flCooldownEnd") is not None:
                st["m_flCooldownEnd"] = _safe_float(r.get("m_flCooldownEnd"), 0.0)
            if r.get("m_iRemainingCharges") is not None:
                st["m_iRemainingCharges"] = _safe_int(r.get("m_iRemainingCharges"))

            if target_pawn is not None and owner == target_pawn:
                filtered.append(
                    {
                        "tick": _safe_int(r.get("tick")),
                        "entity_index": eidx,
                        "m_flCooldownStart": st["m_flCooldownStart"],
                        "m_flCooldownEnd": st["m_flCooldownEnd"],
                        "m_iRemainingCharges": st["m_iRemainingCharges"],
                    }
                )
        owned_cd_rows_by_tag[tag] = filtered

    # Target ImportantAbilityUsedEvent ticks indexed by both exact and normalized name
    target_casts_by_name: dict[str, list[int]] = defaultdict(list)
    for c in important_casts:
        if c["is_target"] and c["ability_name"]:
            target_casts_by_name[c["ability_name"]].append(c["tick"])
            target_casts_by_name[_normalize_token(c["ability_name"])].append(c["tick"])

    def _cast_ticks_for(class_name: str, display_name: str = "") -> list[int]:
        ticks = set(target_casts_by_name.get(class_name, []))
        ticks.update(target_casts_by_name.get(_normalize_token(class_name), []))
        if display_name:
            ticks.update(target_casts_by_name.get(_normalize_token(display_name), []))
        return sorted(ticks)

    def _evaluate_unused_at_death(d_tick: int) -> tuple[list[str], list[str]]:
        death_ct = curtime_for_tick(d_tick, game_start_curtime)
        death_mt = _match_time(d_tick)
        unused_actives: list[str] = []
        unused_abilities: list[str] = []

        # 1. Active items owned at death_mt
        for act in owned_actives:
            if act["purchase_time_s"] > death_mt - 3.0:
                continue
            if act["sold_time_s"] > 0 and act["sold_time_s"] <= death_mt:
                continue
            tag = f"cd_active::{act['class_name']}"
            rows = owned_cd_rows_by_tag.get(tag, [])
            act_casts = _cast_ticks_for(act["class_name"], act["name"])
            recent_cast = any(
                d_tick - int(4.0 * DEMO_TICK_RATE) <= ct <= d_tick for ct in act_casts
            )
            if recent_cast:
                continue

            if rows:
                latest = None
                for r in rows:
                    if _safe_int(r.get("tick")) <= d_tick:
                        latest = r
                    else:
                        break
                if latest is not None:
                    cd_start = _safe_float(latest.get("m_flCooldownStart"), 0.0)
                    cd_end = _safe_float(latest.get("m_flCooldownEnd"), 0.0)
                    charges = latest.get("m_iRemainingCharges")
                    used_recently = cd_start > 0.0 and 0.0 <= (death_ct - cd_start) <= 4.0
                    is_ready = (cd_end <= death_ct + 0.25) or (charges is not None and _safe_int(charges) > 0)
                    if is_ready and not used_recently:
                        unused_actives.append(act["name"])
                    continue

            # Fallback to ImportantAbilityUsedEvent cooldown inference
            cast_ticks = [ct for ct in act_casts if ct <= d_tick]
            base_cd = act["base_cooldown_s"]
            if not cast_ticks:
                if base_cd > 0.0 or act["purchase_time_s"] <= death_mt - 10.0:
                    unused_actives.append(act["name"])
            else:
                since_last_s = (d_tick - cast_ticks[-1]) / DEMO_TICK_RATE
                if since_last_s >= max(5.0, base_cd):
                    unused_actives.append(act["name"])

        # 2. Hero signature abilities (including Ultimate)
        _, ctrl_ult_start, ctrl_ult_end = _exact_ctrl_at_death(d_tick)
        for ab in hero_abilities:
            tag = f"cd_ability::{ab['class_name']}"
            rows = owned_cd_rows_by_tag.get(tag, [])
            ab_casts = _cast_ticks_for(ab["class_name"], ab["name"])
            recent_cast = any(
                d_tick - int(4.0 * DEMO_TICK_RATE) <= ct <= d_tick for ct in ab_casts
            )
            if recent_cast:
                continue

            if rows:
                latest = None
                for r in rows:
                    if _safe_int(r.get("tick")) <= d_tick:
                        latest = r
                    else:
                        break
                if latest is not None:
                    cd_start = _safe_float(latest.get("m_flCooldownStart"), 0.0)
                    cd_end = _safe_float(latest.get("m_flCooldownEnd"), 0.0)
                    charges = latest.get("m_iRemainingCharges")
                    # Skip unlocked-not-yet-learned ultimate early in match if cd never initialized and <240s
                    if ab["is_ultimate"] and death_mt < 240.0 and cd_start == 0.0 and cd_end == 0.0:
                        continue
                    used_recently = cd_start > 0.0 and 0.0 <= (death_ct - cd_start) <= 4.0
                    is_ready = (cd_end <= death_ct + 0.25) or (charges is not None and _safe_int(charges) > 0)
                    if is_ready and not used_recently:
                        unused_abilities.append(ab["name"])
                    continue

            if ab["is_ultimate"] and ctrl_ult_end is not None and death_mt >= 240.0:
                used_recently = (
                    ctrl_ult_start is not None
                    and ctrl_ult_start > 0.0
                    and 0.0 <= (death_ct - ctrl_ult_start) <= 4.0
                )
                if ctrl_ult_end <= death_ct + 0.25 and not used_recently:
                    unused_abilities.append(ab["name"])
                continue

            # Fallback via ImportantAbilityUsedEvent if ability appeared in casts
            cast_ticks = [ct for ct in ab_casts if ct <= d_tick]
            if cast_ticks and ab["base_cooldown_s"] > 0.0:
                since_last_s = (d_tick - cast_ticks[-1]) / DEMO_TICK_RATE
                if since_last_s >= max(5.0, ab["base_cooldown_s"]):
                    unused_abilities.append(ab["name"])

        return (unused_actives, unused_abilities)

    # Parse all DamageEvents involving target + index ground-truth victim_health_max
    damage_chunks: list[DamageChunk] = []
    damage_max_hp_by_ent: dict[int, list[tuple[int, int]]] = defaultdict(list)
    dmg_taken_weapon = 0.0
    dmg_taken_spirit = 0.0
    dmg_taken_other = 0.0
    dmg_absorbed_total = 0.0
    dmg_dealt_weapon = 0.0
    dmg_dealt_spirit = 0.0
    dmg_dealt_other = 0.0
    weapon_hits_dealt = 0
    crit_hits_dealt = 0
    weapon_hits_taken = 0
    crit_hits_taken = 0
    melee_dmg_taken = 0.0
    melee_dmg_dealt = 0.0

    for row in b2_results.get("damage_events", []):
        tk = _safe_int(row.get("tick"))
        dmg = _safe_float(row.get("damage"), 0.0)
        absorbed = _safe_float(row.get("damage_absorbed"), 0.0)
        ctype = _safe_int(row.get("citadel_type"), 0)
        crit = _safe_float(row.get("crit_damage"), 0.0)
        hitgroup = _safe_int(row.get("hitgroup_id"), 0)
        att = _safe_int(row.get("entindex_attacker"), -1)
        vic = _safe_int(row.get("entindex_victim"), -1)
        aid = _safe_int(row.get("ability_id"), 0)
        vic_max_hp = _safe_int(row.get("victim_health_max"), 0)
        if vic >= 0 and vic_max_hp > 0:
            damage_max_hp_by_ent[vic].append((tk, vic_max_hp))
        ainfo = _item_info(assets, aid) if aid else None
        aname = str(ainfo.get("name")) if ainfo and ainfo.get("name") else ""

        att_entry = pawn_to_roster.get(att)
        vic_entry = pawn_to_roster.get(vic)
        chunk = DamageChunk(
            tick=tk,
            match_time_s=round(_match_time(tk), 2),
            attacker_entindex=att,
            victim_entindex=vic,
            attacker_name=att_entry.hero_name if att_entry else f"Ent {att}",
            victim_name=vic_entry.hero_name if vic_entry else f"Ent {vic}",
            damage=round(dmg, 1),
            damage_absorbed=round(absorbed, 1),
            citadel_type=ctype,
            crit_damage=round(crit, 1),
            hitgroup_id=hitgroup,
            ability_id=aid,
            ability_name=aname,
        )
        damage_chunks.append(chunk)

        bucket = _classify_damage_type(ctype, aid, assets)
        is_crit = crit > 0.0 or hitgroup == 1
        if target_pawn is not None and vic == target_pawn:
            dmg_absorbed_total += absorbed
            if bucket == "weapon":
                dmg_taken_weapon += dmg
                if ctype == 1:
                    weapon_hits_taken += 1
                    if is_crit:
                        crit_hits_taken += 1
                if ctype == 3:
                    melee_dmg_taken += dmg
            elif bucket == "spirit":
                dmg_taken_spirit += dmg
            else:
                dmg_taken_other += dmg
        elif target_pawn is not None and att == target_pawn:
            if bucket == "weapon":
                dmg_dealt_weapon += dmg
                if ctype == 1:
                    weapon_hits_dealt += 1
                    if is_crit:
                        crit_hits_dealt += 1
                if ctype == 3:
                    melee_dmg_dealt += dmg
            elif bucket == "spirit":
                dmg_dealt_spirit += dmg
            else:
                dmg_dealt_other += dmg

    # Prepare sorted DamageEvent & `.meta` max_health lookups for backfilling sparse m_iMaxHealth
    dmg_max_hp_ticks: dict[int, list[int]] = {}
    dmg_max_hp_vals: dict[int, list[int]] = {}
    for ent_id, pairs in damage_max_hp_by_ent.items():
        pairs.sort(key=lambda item: item[0])
        dmg_max_hp_ticks[ent_id] = [p[0] for p in pairs]
        dmg_max_hp_vals[ent_id] = [p[1] for p in pairs]

    meta_max_hp_by_acc: dict[int, list[tuple[float, int]]] = {}
    for mp in meta_players:
        acc_id = _safe_int(mp.get("account_id"), -1)
        if acc_id < 0:
            continue
        pts = [
            (_safe_float(s.get("time_stamp_s"), 0.0), _safe_int(s.get("max_health"), 0))
            for s in (mp.get("stats") or [])
            if _safe_int(s.get("max_health"), 0) > 0
        ]
        if pts:
            pts.sort(key=lambda item: item[0])
            meta_max_hp_by_acc[acc_id] = pts

    def _nearest_damage_max_hp(ent_id: int, tk: int) -> tuple[int, int] | None:
        ticks_arr = dmg_max_hp_ticks.get(ent_id)
        if not ticks_arr:
            return None
        vals_arr = dmg_max_hp_vals[ent_id]
        pos = bisect_left(ticks_arr, tk)
        best: tuple[int, int] | None = None
        for idx in (pos - 1, pos):
            if 0 <= idx < len(ticks_arr):
                dist = abs(ticks_arr[idx] - tk)
                if best is None or dist < best[0]:
                    best = (dist, vals_arr[idx])
        return best

    def _nearest_meta_max_hp(acc_id: int, match_t: float) -> int:
        pts = meta_max_hp_by_acc.get(acc_id)
        if not pts:
            return 0
        # Prefer nearest timestamp; interpolate or take closest within 240s
        nearest = min(pts, key=lambda item: abs(item[0] - match_t))
        if abs(nearest[0] - match_t) <= 240.0:
            return nearest[1]
        return 0

    # ------------------------------------------------------------------
    # Build PlayerActorSnapshots from Batch 2 pawn trajectories (with sparse-delta carry-forward)
    # ------------------------------------------------------------------
    all_snapshots: list[PlayerActorSnapshot] = []
    pawn_carry: dict[int, dict[str, Any]] = {}
    pawn_rows_sorted = sorted(
        b2_results.get("pawn_trajectories", []), key=lambda r: _safe_int(r.get("tick"))
    )
    # Pre-scan local peak m_iHealth per (pidx, coarse 30s bucket) since Source 2
    # CCitadelPlayerPawn.m_iMaxHealth only stores base hero HP, not level/item bonuses.
    local_peak_hp: dict[tuple[int, int], int] = defaultdict(int)
    for row in pawn_rows_sorted:
        pidx = _safe_int(row.get("entity_index"), -1)
        hp_v = _safe_int(row.get("m_iHealth"), 0)
        if pidx >= 0 and hp_v > 0:
            bucket = _safe_int(row.get("tick")) // 1920
            key = (pidx, bucket)
            if hp_v > local_peak_hp[key]:
                local_peak_hp[key] = hp_v

    for row in pawn_rows_sorted:
        pidx = _safe_int(row.get("entity_index"), -1)
        entry = pawn_to_roster.get(pidx)
        if entry is None:
            continue
        tk = _safe_int(row.get("tick"))
        st = pawn_carry.setdefault(pidx, {})
        for col_key in (
            "CBodyComponent__m_cellX",
            "CBodyComponent__m_cellY",
            "CBodyComponent__m_cellZ",
            "CBodyComponent__m_vecX",
            "CBodyComponent__m_vecY",
            "CBodyComponent__m_vecZ",
            "m_iHealth",
            "m_iMaxHealth",
            "m_angEyeAngles__y",
            "m_iEnemyPlayerAimTargetBitVec",
            "m_tLastPlayerRevealTime",
            "m_bInItemShopZone",
        ):
            if row.get(col_key) is not None:
                st[col_key] = row.get(col_key)

        cx = st.get("CBodyComponent__m_cellX")
        cy = st.get("CBodyComponent__m_cellY")
        cz = st.get("CBodyComponent__m_cellZ")
        if cx is None or cy is None:
            continue

        x = world_from_cell(_safe_int(cx), _safe_float(st.get("CBodyComponent__m_vecX"), 0.0))
        y = world_from_cell(_safe_int(cy), _safe_float(st.get("CBodyComponent__m_vecY"), 0.0))
        z = world_from_cell(
            _safe_int(cz, 64),
            _safe_float(st.get("CBodyComponent__m_vecZ"), 0.0),
        )
        raw_reveal = st.get("m_tLastPlayerRevealTime")
        reveal_ct = _safe_float(raw_reveal) if raw_reveal is not None else None
        if reveal_ct is not None and reveal_ct <= 0.0:
            reveal_ct = None

        health = _safe_int(st.get("m_iHealth"), 0)
        base_max_health = _safe_int(st.get("m_iMaxHealth"), 0)
        mt = _match_time(tk)

        # Resolve true modded max_health (Source 2 CCitadelPlayerPawn.m_iMaxHealth is base HP only):
        # 1. Exact DamageEvent.victim_health_max within +-30s (authoritative live modded max HP)
        # 2. Nearest `.meta` stats[].max_health (modded max HP for all players)
        # 3. Local window peak m_iHealth & current health floor (never health > max_health)
        dmg_near = _nearest_damage_max_hp(pidx, tk)
        dmg_max_hp = dmg_near[1] if (dmg_near is not None and dmg_near[0] <= 1920) else 0
        meta_max_hp = _nearest_meta_max_hp(entry.account_id, mt)
        bucket = tk // 1920
        win_peak_hp = max(
            local_peak_hp.get((pidx, bucket), 0),
            local_peak_hp.get((pidx, bucket - 1), 0) if (tk % 1920) < 640 else 0,
            local_peak_hp.get((pidx, bucket + 1), 0) if (tk % 1920) > 1280 else 0,
        )

        if dmg_max_hp > 0:
            max_health = max(dmg_max_hp, health, win_peak_hp)
        elif meta_max_hp > 0:
            max_health = max(meta_max_hp, base_max_health, health, win_peak_hp)
        else:
            max_health = max(base_max_health, health, win_peak_hp)

        all_snapshots.append(
            PlayerActorSnapshot(
                tick=tk,
                match_time_s=round(mt, 2),
                entity_index=pidx,
                hero_id=entry.hero_id,
                hero_name=entry.hero_name,
                team=entry.team,
                is_target=entry.is_target,
                x=round(x, 2),
                y=round(y, 2),
                z=round(z, 2),
                health=health,
                max_health=max_health,
                yaw_deg=round(_safe_float(st.get("m_angEyeAngles__y"), 0.0), 2),
                aim_target_bitvec=_safe_int(st.get("m_iEnemyPlayerAimTargetBitVec"), 0),
                last_reveal_curtime=round(reveal_ct, 2) if reveal_ct is not None else None,
                in_shop=bool(st.get("m_bInItemShopZone")),
                revealed_to_target_team=False,
            )
        )

    # Annotate `revealed_to_target_team` per frame via `m_tLastPlayerRevealTime` OR < 2200u ally proximity
    snaps_by_tick: dict[int, list[PlayerActorSnapshot]] = defaultdict(list)
    for snap in all_snapshots:
        snaps_by_tick[snap.tick].append(snap)

    for tk, frame in snaps_by_tick.items():
        frame_ct = curtime_for_tick(tk, game_start_curtime)
        alive_allies = [s for s in frame if s.team == target_team and s.health > 0]
        for snap in frame:
            if snap.team == target_team:
                continue
            by_reveal = (
                snap.last_reveal_curtime is not None
                and 0.0 <= (frame_ct - snap.last_reveal_curtime) <= 2.5
            )
            by_ally_prox = any(
                _distance_xy(snap, ally) < MINIMAP_ALLY_REVEAL_RADIUS for ally in alive_allies
            )
            snap.revealed_to_target_team = bool(by_reveal or by_ally_prox)

    # ------------------------------------------------------------------
    # Match-wide death scorecard (unspent souls & unused actives across ALL deaths)
    # ------------------------------------------------------------------
    unspent_souls_at_deaths: list[dict[str, Any]] = []
    unused_actives_by_item: Counter[str] = Counter()
    unused_abilities_by_name: Counter[str] = Counter()
    unused_per_death: list[dict[str, Any]] = []
    deaths_with_unused_active = 0
    deaths_with_unused_ability = 0

    for d_idx, ev in enumerate(target_death_events, start=1):
        d_tick = _safe_int(ev.get("tick"))
        d_time = round(_match_time(d_tick), 1)
        if not is_brawl:
            exact_gold, _, _ = _exact_ctrl_at_death(d_tick)
            mdd = _pair_meta_death(_match_time(d_tick))
            killer_h, _ = _resolve_killer(ev, mdd)
            sev_flag = "critical" if exact_gold >= 3200 else ("warning" if exact_gold >= 1600 else "ok")
            unspent_souls_at_deaths.append(
                {
                    "death_index": d_idx,
                    "tick": d_tick,
                    "match_time_s": d_time,
                    "unspent_souls": exact_gold,
                    "severity_flag": sev_flag,
                    "killer_hero": killer_h,
                }
            )

        u_act, u_ab = _evaluate_unused_at_death(d_tick)
        if u_act:
            deaths_with_unused_active += 1
            unused_actives_by_item.update(u_act)
        if u_ab:
            deaths_with_unused_ability += 1
            unused_abilities_by_name.update(u_ab)
        unused_per_death.append(
            {
                "death_index": d_idx,
                "tick": d_tick,
                "match_time_s": d_time,
                "unused_actives": u_act,
                "unused_abilities": u_ab,
            }
        )

    # ------------------------------------------------------------------
    # Build final KeyMoments & FightWindowTelemetry
    # ------------------------------------------------------------------
    moments: list[KeyMoment] = []
    window_telemetry: dict[str, FightWindowTelemetry] = {}
    minimap_per_death: list[dict[str, Any]] = []

    for cm in selected_raw:
        mid_str = cm["moment_id"]
        tk = cm["tick"]
        s_tk = cm["start_tick"]
        e_tk = cm["end_tick"]
        t_s = cm["match_time_s"]

        # Window-scoped slices
        win_frames: dict[int, list[PlayerActorSnapshot]] = {}
        win_snaps: list[PlayerActorSnapshot] = []
        for ftk in sorted(snaps_by_tick):
            if s_tk <= ftk <= e_tk:
                frame = snaps_by_tick[ftk]
                win_frames[ftk] = frame
                win_snaps.extend(frame)

        win_damage = [dc for dc in damage_chunks if s_tk <= dc.tick <= e_tk]
        win_casts = [c for c in important_casts if s_tk <= c["tick"] <= e_tk]
        win_melee = [m for m in all_melee_parry if s_tk <= m["tick"] <= e_tk]
        win_pings = [p for p in all_pings if s_tk <= p["tick"] <= e_tk]

        # Exact target position at moment tick (nearest target snapshot within window, else meta fallback)
        target_snaps = [s for s in win_snaps if s.is_target]
        if target_snaps:
            nearest_ts = min(target_snaps, key=lambda s: abs(s.tick - tk))
            pos_xyz = (nearest_ts.x, nearest_ts.y, nearest_ts.z)
        else:
            pos_xyz = cm["pos_fallback"]

        # Window combat breakdown
        w_taken_weapon = 0.0
        w_taken_spirit = 0.0
        w_taken_other = 0.0
        w_dealt_total = 0.0
        w_dealt_bullet_hits = 0
        w_dealt_crit_hits = 0
        incoming_enemy_chunks: list[DamageChunk] = []

        for dc in win_damage:
            bucket = _classify_damage_type(dc.citadel_type, dc.ability_id, assets)
            if target_pawn is not None and dc.victim_entindex == target_pawn:
                if bucket == "weapon":
                    w_taken_weapon += dc.damage
                elif bucket == "spirit":
                    w_taken_spirit += dc.damage
                else:
                    w_taken_other += dc.damage
                if dc.tick <= tk and dc.attacker_entindex in pawn_to_roster:
                    if pawn_to_roster[dc.attacker_entindex].team != target_team:
                        incoming_enemy_chunks.append(dc)
            elif target_pawn is not None and dc.attacker_entindex == target_pawn:
                w_dealt_total += dc.damage
                if dc.citadel_type == 1:
                    w_dealt_bullet_hits += 1
                    if dc.crit_damage > 0.0 or dc.hitgroup_id == 1:
                        w_dealt_crit_hits += 1

        hs_crit_rate = (
            round((w_dealt_crit_hits / w_dealt_bullet_hits) * 100.0, 1)
            if w_dealt_bullet_hits > 0
            else None
        )

        # Compute combat engagement tick & TTK for death moments
        ttk_s = cm["meta_ttk_s"]
        engage_tick = tk
        if cm["kind"] == "death" and incoming_enemy_chunks:
            incoming_enemy_chunks.sort(key=lambda d: d.tick)
            # Walk back from death tick while consecutive hits are within <= 4.0s
            burst_start = incoming_enemy_chunks[-1].tick
            for prev_dc in reversed(incoming_enemy_chunks[:-1]):
                if (burst_start - prev_dc.tick) <= int(4.0 * DEMO_TICK_RATE):
                    burst_start = prev_dc.tick
                else:
                    break
            engage_tick = burst_start
            demo_ttk = max(0.0, (tk - burst_start) / DEMO_TICK_RATE)
            if demo_ttk > 0.0:
                ttk_s = round(demo_ttk, 2)

        # Exact unspent souls, unused actives/abilities, and minimap warning for death moments
        unspent_souls = 0 if is_brawl else cm["approx_gold"]
        unused_actives: list[str] = []
        unused_abilities: list[str] = []
        minimap_warning_s: float | None = None

        if cm["kind"] == "death":
            if not is_brawl:
                unspent_souls, _, _ = _exact_ctrl_at_death(tk)
            else:
                unspent_souls = 0
            unused_actives, unused_abilities = _evaluate_unused_at_death(tk)

            # Pre-gank minimap warning in [t - 12s, t - 2s]
            threat_pawns: set[int] = set()
            if cm["attacker_entindex"] in pawn_to_roster and pawn_to_roster[cm["attacker_entindex"]].team != target_team:
                threat_pawns.add(cm["attacker_entindex"])
            for assister in cm.get("assisters", []):
                if assister in pawn_to_roster and pawn_to_roster[assister].team != target_team:
                    threat_pawns.add(assister)
            for dc in incoming_enemy_chunks:
                threat_pawns.add(dc.attacker_entindex)

            pre_start_tk = tk - int(12.0 * DEMO_TICK_RATE)
            pre_end_tk = tk - int(2.0 * DEMO_TICK_RATE)
            death_ct = curtime_for_tick(tk, game_start_curtime)
            engage_t_s = _match_time(engage_tick)

            earliest_reveal_t: float | None = None
            for ftk in sorted(win_frames):
                if not (pre_start_tk <= ftk <= pre_end_tk):
                    continue
                for snap in win_frames[ftk]:
                    if snap.entity_index not in threat_pawns:
                        continue
                    if snap.revealed_to_target_team:
                        rt = snap.match_time_s
                        if earliest_reveal_t is None or rt < earliest_reveal_t:
                            earliest_reveal_t = rt
                    elif snap.last_reveal_curtime is not None:
                        delta_to_death = death_ct - snap.last_reveal_curtime
                        if 2.0 <= delta_to_death <= 12.0:
                            rt = t_s - delta_to_death
                            if earliest_reveal_t is None or rt < earliest_reveal_t:
                                earliest_reveal_t = rt

            # Also inspect threat reveal curtime at/near death tick if still inside [2s, 12s]
            for ftk in sorted(win_frames):
                if ftk > tk:
                    break
                for snap in win_frames[ftk]:
                    if snap.entity_index not in threat_pawns or snap.last_reveal_curtime is None:
                        continue
                    delta_to_death = death_ct - snap.last_reveal_curtime
                    if 2.0 <= delta_to_death <= 12.0:
                        rt = t_s - delta_to_death
                        if earliest_reveal_t is None or rt < earliest_reveal_t:
                            earliest_reveal_t = rt

            if earliest_reveal_t is not None:
                # Measure warning lead time before combat engagement (or before death if instant)
                if earliest_reveal_t < engage_t_s:
                    lead_s = engage_t_s - earliest_reveal_t
                else:
                    lead_s = max(0.0, t_s - earliest_reveal_t)
                minimap_warning_s = round(max(0.0, lead_s), 2)
            else:
                minimap_warning_s = 0.0

            minimap_per_death.append(
                {
                    "moment_id": mid_str,
                    "death_index": cm["death_num"],
                    "match_time_s": round(t_s, 1),
                    "killer_hero": cm["killer_hero"],
                    "minimap_warning_s": minimap_warning_s,
                    "warned": minimap_warning_s >= MINIMAP_WARN_THRESHOLD_S,
                }
            )

        # Melee / parry notes inside this fight window
        melee_notes: list[str] = []
        t_melees = [m for m in win_melee if m["is_target"] and m["kind"] == "heavy_melee"]
        t_parries = [m for m in win_melee if m["is_target"] and m["kind"] == "parry"]
        e_melees = [m for m in win_melee if not m["is_target"] and m["team"] != target_team and m["kind"] == "heavy_melee"]
        e_parries = [m for m in win_melee if not m["is_target"] and m["team"] != target_team and m["kind"] == "parry"]
        for tm in t_melees:
            matching_ep = [ep for ep in e_parries if -0.8 <= (ep["match_time_s"] - tm["match_time_s"]) <= 1.5]
            if matching_ep:
                melee_notes.append(
                    f"Heavy melee at {_format_mmss(tm['match_time_s'])} met by {matching_ep[0]['hero_name']} Parry"
                )
        for tp in t_parries:
            matching_em = [em for em in e_melees if -1.5 <= (tp["match_time_s"] - em["match_time_s"]) <= 0.8]
            if matching_em:
                melee_notes.append(
                    f"Parried {matching_em[0]['hero_name']} heavy melee at {_format_mmss(tp['match_time_s'])}"
                )
            else:
                melee_notes.append(f"Parry cast at {_format_mmss(tp['match_time_s'])} (no enemy heavy melee)")
        if not melee_notes and e_melees and not t_parries:
            melee_notes.append(
                f"Enemy {e_melees[0]['hero_name']} used heavy melee at {_format_mmss(e_melees[0]['match_time_s'])} with no parry"
            )

        ally_pings_pre = sum(
            1 for p in win_pings if p["team"] == target_team and p["tick"] <= tk
        )

        # Headline
        mmss = _format_mmss(t_s)
        if cm["kind"] == "death":
            ttk_part = f" (TTK {ttk_s:.1f}s)" if ttk_s is not None else ""
            headline = f"DEATH #{cm['death_num']} @ {mmss} — Killed by {cm['killer_hero']}{ttk_part}"
        else:
            kcount = cm.get("kill_count", 2)
            headline = f"TEAMFIGHT SWING @ {mmss} — {kcount}-kill skirmish"

        moment = KeyMoment(
            moment_id=mid_str,
            kind=cm["kind"],
            match_time_s=round(t_s, 2),
            start_time_s=cm["start_time_s"],
            end_time_s=cm["end_time_s"],
            tick=tk,
            start_tick=s_tk,
            end_tick=e_tk,
            severity_score=cm["severity_score"],
            headline=headline,
            pos_xyz=pos_xyz,
            unspent_souls=unspent_souls,
            unused_actives=unused_actives,
            unused_abilities=unused_abilities,
            minimap_warning_s=minimap_warning_s,
            melee_parry_notes=melee_notes,
            damage_taken_weapon=round(w_taken_weapon, 1),
            damage_taken_spirit=round(w_taken_spirit, 1),
            damage_taken_other=round(w_taken_other, 1),
            damage_dealt_total=round(w_dealt_total, 1),
            headshot_crit_rate=hs_crit_rate,
            ttk_s=ttk_s,
            killer_hero=cm["killer_hero"],
            ally_pings_pre_window=ally_pings_pre,
        )
        moments.append(moment)
        window_telemetry[mid_str] = FightWindowTelemetry(
            moment_id=mid_str,
            frames_by_tick=win_frames,
            snapshots=win_snaps,
            damage_events=win_damage,
            ability_casts=win_casts,
            melee_parry_events=win_melee,
            pings=win_pings,
        )

    # ------------------------------------------------------------------
    # Aggregate match-wide demo summaries
    # ------------------------------------------------------------------
    total_unused_active_inst = sum(unused_actives_by_item.values())
    total_unused_ability_inst = sum(unused_abilities_by_name.values())
    deaths_with_any_unused = sum(
        1 for d in unused_per_death if d["unused_actives"] or d["unused_abilities"]
    )
    unused_actives_summary = {
        "deaths_analyzed": len(target_death_events),
        "deaths_with_unused": deaths_with_any_unused,
        "deaths_with_unused_active": deaths_with_unused_active,
        "deaths_with_unused_ability": deaths_with_unused_ability,
        "total_unused_instances": total_unused_active_inst + total_unused_ability_inst,
        "total_unused_active_instances": total_unused_active_inst,
        "total_unused_ability_instances": total_unused_ability_inst,
        "by_item": dict(unused_actives_by_item.most_common()),
        "by_ability": dict(unused_abilities_by_name.most_common()),
        "per_death": unused_per_death,
    }

    warned_count = sum(1 for d in minimap_per_death if d["warned"])
    blind_count = len(minimap_per_death) - warned_count
    warn_vals = [d["minimap_warning_s"] for d in minimap_per_death if d["minimap_warning_s"] is not None]
    minimap_awareness_summary = {
        "total_deaths": len(minimap_per_death),
        "deaths_analyzed": len(minimap_per_death),
        "warned_deaths": warned_count,
        "warned_deaths_ge_4s": warned_count,
        "blind_flank_deaths_lt_4s": blind_count,
        "awareness_ratio_pct": round((warned_count / len(minimap_per_death)) * 100.0, 1)
        if minimap_per_death
        else 0.0,
        "avg_warning_s": round(mean(warn_vals), 2) if warn_vals else None,
        "per_death": minimap_per_death,
    }

    dmg_taken_total = dmg_taken_weapon + dmg_taken_spirit + dmg_taken_other
    dmg_dealt_total = dmg_dealt_weapon + dmg_dealt_spirit + dmg_dealt_other
    hs_crit_pct = (
        round((crit_hits_dealt / weapon_hits_dealt) * 100.0, 1)
        if weapon_hits_dealt > 0
        else None
    )
    combat_micro_summary = {
        "damage_taken_weapon": round(dmg_taken_weapon, 1),
        "damage_taken_spirit": round(dmg_taken_spirit, 1),
        "damage_taken_other": round(dmg_taken_other, 1),
        "damage_taken_total": round(dmg_taken_total, 1),
        "damage_taken_weapon_pct": round((dmg_taken_weapon / dmg_taken_total) * 100.0, 1)
        if dmg_taken_total > 0
        else 0.0,
        "damage_taken_spirit_pct": round((dmg_taken_spirit / dmg_taken_total) * 100.0, 1)
        if dmg_taken_total > 0
        else 0.0,
        "damage_absorbed_total": round(dmg_absorbed_total, 1),
        "damage_dealt_weapon": round(dmg_dealt_weapon, 1),
        "damage_dealt_spirit": round(dmg_dealt_spirit, 1),
        "damage_dealt_other": round(dmg_dealt_other, 1),
        "damage_dealt_total": round(dmg_dealt_total, 1),
        "hits_dealt_weapon": weapon_hits_dealt,
        "crit_hits_dealt": crit_hits_dealt,
        "headshot_crit_rate": hs_crit_pct,
        "headshot_crit_rate_pct": hs_crit_pct,
        "incoming_crit_rate_pct": round((crit_hits_taken / weapon_hits_taken) * 100.0, 1)
        if weapon_hits_taken > 0
        else None,
    }

    # Match-wide melee/parry summary
    target_hm = [e for e in hold_melee_events if e["is_target"]]
    target_pr = [e for e in parry_events if e["is_target"]]
    enemy_hm = [e for e in hold_melee_events if not e["is_target"] and e["team"] != target_team]
    enemy_pr = [e for e in parry_events if not e["is_target"] and e["team"] != target_team]

    parried_melees = 0
    counter_parries = 0
    notable_exchanges: list[str] = []
    for tm in target_hm:
        hits = [ep for ep in enemy_pr if -0.8 <= (ep["match_time_s"] - tm["match_time_s"]) <= 1.5]
        if hits:
            parried_melees += 1
            if len(notable_exchanges) < 6:
                notable_exchanges.append(
                    f"{_format_mmss(tm['match_time_s'])}: Target heavy melee met by {hits[0]['hero_name']} parry"
                )
    for tp in target_pr:
        hits = [em for em in enemy_hm if -1.5 <= (tp["match_time_s"] - em["match_time_s"]) <= 0.8]
        if hits:
            counter_parries += 1
            if len(notable_exchanges) < 6:
                notable_exchanges.append(
                    f"{_format_mmss(tp['match_time_s'])}: Target parried {hits[0]['hero_name']} heavy melee"
                )

    melee_parry_summary = {
        "target_heavy_melees": len(target_hm),
        "target_parries": len(target_pr),
        "potential_parried_melees": parried_melees,
        "successful_counter_parries": counter_parries,
        "melee_damage_taken": round(melee_dmg_taken, 1),
        "melee_damage_dealt": round(melee_dmg_dealt, 1),
        "notable_exchanges": notable_exchanges,
    }

    ping_summary = {
        "total_pings": len(all_pings),
        "target_pings": sum(1 for p in all_pings if p["is_target"]),
        "ally_pings": sum(1 for p in all_pings if p["team"] == target_team),
        "enemy_pings": sum(1 for p in all_pings if p["team"] not in (-1, target_team)),
        "map_pings": sum(1 for p in all_pings if p["kind"] == "map_ping"),
        "ability_pings": sum(1 for p in all_pings if p["kind"] == "ability_ping"),
        "ally_pings_before_deaths": sum(m.ally_pings_pre_window for m in moments if m.kind == "death"),
    }

    lobby_unspent_benchmark: dict[str, Any] = {}
    if not is_brawl and hero_kills and all_ctrl_gold_ticks:
        def _ctrl_gold_at_tick(cidx: int, death_tk: int) -> int:
            ticks = all_ctrl_gold_ticks.get(cidx)
            if not ticks:
                return 0
            pos = bisect_left(ticks, death_tk)
            if pos < len(ticks) and ticks[pos] == death_tk:
                return all_ctrl_gold_vals[cidx][pos]
            if pos > 0:
                return all_ctrl_gold_vals[cidx][pos - 1]
            return all_ctrl_gold_vals[cidx][0]

        deaths_gold_by_pawn: dict[int, list[int]] = defaultdict(list)
        for ev in hero_kills:
            vpawn = _safe_int(ev.get("entindex_victim"), -1)
            entry = pawn_to_roster.get(vpawn)
            if entry is None or entry.controller_entindex is None:
                continue
            g = _ctrl_gold_at_tick(entry.controller_entindex, _safe_int(ev.get("tick")))
            deaths_gold_by_pawn[vpawn].append(g)

        # Prefer exact Batch 2 death-tick values for the target player when available
        if target_pawn is not None and unspent_souls_at_deaths:
            deaths_gold_by_pawn[target_pawn] = [
                _safe_int(r.get("unspent_souls"), 0) for r in unspent_souls_at_deaths
            ]

        per_player_unspent: list[dict[str, Any]] = []
        for entry in roster:
            if entry.pawn_entindex is None:
                continue
            golds = deaths_gold_by_pawn.get(entry.pawn_entindex) or []
            if not golds:
                continue
            per_player_unspent.append(
                {
                    "account_id": entry.account_id,
                    "hero_name": entry.hero_name,
                    "team": entry.team,
                    "is_target": entry.is_target,
                    "deaths": len(golds),
                    "avg_unspent_at_death": round(mean(golds), 1),
                    "max_unspent_at_death": max(golds),
                    "deaths_ge_3200": sum(1 for g in golds if g >= 3200),
                }
            )

        target_row = next((r for r in per_player_unspent if r["is_target"]), None)
        if target_row is not None and per_player_unspent:
            per_player_unspent.sort(key=lambda r: r["avg_unspent_at_death"])
            all_avgs = [r["avg_unspent_at_death"] for r in per_player_unspent]
            other_avgs = [r["avg_unspent_at_death"] for r in per_player_unspent if not r["is_target"]]
            ally_avgs = [r["avg_unspent_at_death"] for r in per_player_unspent if r["team"] == target_team]
            enemy_avgs = [r["avg_unspent_at_death"] for r in per_player_unspent if r["team"] != target_team]
            t_avg = target_row["avg_unspent_at_death"]
            discipline_rank = sum(1 for v in all_avgs if v < t_avg - 1e-6) + 1
            lobby_avg = round(mean(all_avgs), 1)
            lobby_med = round(float(median(all_avgs)), 1)
            other_avg = round(mean(other_avgs), 1) if other_avgs else lobby_avg
            lobby_unspent_benchmark = {
                "players_compared": len(per_player_unspent),
                "target_avg_unspent_at_death": t_avg,
                "target_max_unspent_at_death": target_row["max_unspent_at_death"],
                "lobby_avg_unspent_at_death": lobby_avg,
                "other_players_avg_unspent_at_death": other_avg,
                "lobby_median_unspent_at_death": lobby_med,
                "ally_avg_unspent_at_death": round(mean(ally_avgs), 1) if ally_avgs else lobby_avg,
                "enemy_avg_unspent_at_death": round(mean(enemy_avgs), 1) if enemy_avgs else lobby_avg,
                "delta_vs_lobby_pct": (
                    round(((t_avg - lobby_avg) / lobby_avg) * 100.0, 1) if lobby_avg > 0 else 0.0
                ),
                "discipline_rank": discipline_rank,
                "players": per_player_unspent,
            }

    return DemoForensicsSummary(
        match_id=mid,
        game_start_curtime=round(game_start_curtime, 3),
        tick_offset=tick_offset,
        cost_units=total_cost_units,
        query_count=total_query_count,
        roster=roster,
        net_worth_timeline=net_worth_timeline,
        unspent_souls_at_deaths=unspent_souls_at_deaths,
        unused_actives_summary=unused_actives_summary,
        minimap_awareness_summary=minimap_awareness_summary,
        combat_micro_summary=combat_micro_summary,
        melee_parry_summary=melee_parry_summary,
        ping_summary=ping_summary,
        lobby_unspent_benchmark=lobby_unspent_benchmark,
        moments=moments,
        window_telemetry=window_telemetry,
    )
