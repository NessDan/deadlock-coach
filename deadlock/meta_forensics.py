"""Phase 2 `.meta` macro forensics and cross-match player trend analyzer.

Cleanly branches on Deadlock `game_mode`:
- `game_mode == 1`: 12-player 6v6 Standard Midtown (0-9m lane efficiency, soul-source
  snapshots at 9m/15m/25m/end, counter-item & imbue audit vs enemy damage matrix and
  live patch analytics, objective participation).
- `game_mode == 4`: 8-player 4v4 Street Brawl (round-by-round breakdown from
  `street_brawl_rounds`, per-round item drafts vs enemy comp, opening-pick deaths,
  damage focus & TTK).
"""

from __future__ import annotations

from collections import defaultdict
from statistics import mean, median
from typing import Any

from deadlock.api_client import DEFAULT_RANKS_BY_TIER, format_rank_badge, median_rank_badge
from deadlock.contracts import (
    DEFAULT_ACCOUNT_ID,
    MetaForensicsSummary,
    PlayerRosterEntry,
    account_to_steam64,
)

GAME_MODE_STANDARD = 1
GAME_MODE_STREET_BRAWL = 4

GAME_MODE_LABELS: dict[int, str] = {
    GAME_MODE_STANDARD: "6v6 Standard",
    GAME_MODE_STREET_BRAWL: "4v4 Street Brawl",
}

_AGGREGATE_DAMAGE_SOURCES = {"Bullet", "Ability", "Melee", "Misc"}

_SPIRIT_DEFENSE_KEYWORDS = (
    "spirit_resil",
    "spellbreaker",
    "magic_shield",
    "enchanter",
    "tech_purge",
    "spirit_armor",
    "spirit_shield",
    "witchmail",
    "counterspell",
    "self_bubble",
    "ethereal_shift",
    "reduce_debuff",
    "dispel",
    "debuff_remover",
    "divine_barrier",
    "spirit_barrier",
)

_WEAPON_DEFENSE_KEYWORDS = (
    "bullet_armor",
    "bullet_resil",
    "plated_armor",
    "battle_vest",
    "regenerating_bullet_shield",
    "metal_skin",
    "return_fire",
    "juggernaut",
    "warp_stone",
    "reactive_barrier",
    "bullet_shield",
    "colossus",
    "inhibitor",
)

_CC_DEFENSE_KEYWORDS = (
    "reduce_debuff",
    "dispel",
    "debuff_remover",
    "unstoppable",
    "self_bubble",
    "ethereal_shift",
    "reactive_barrier",
    "counterspell",
    "divine_barrier",
)


def _lookup_by_id(mapping: dict[Any, Any], key: int | str) -> dict[str, Any] | None:
    """Resolve an asset entry whether dictionary keys are int or str."""
    if not mapping:
        return None
    if key in mapping:
        return mapping[key]
    if isinstance(key, int) and str(key) in mapping:
        return mapping[str(key)]
    if isinstance(key, str):
        try:
            int_key = int(key)
            if int_key in mapping:
                return mapping[int_key]
        except ValueError:
            pass
    return None


def _hero_name(assets: dict[str, Any], hero_id: int) -> str:
    heroes_by_id = assets.get("heroes_by_id") or {}
    entry = _lookup_by_id(heroes_by_id, hero_id)
    if isinstance(entry, dict) and entry.get("name"):
        return str(entry["name"])
    return f"Hero {hero_id}"


def _item_info(assets: dict[str, Any], item_id: int) -> dict[str, Any] | None:
    items_by_id = assets.get("items_by_id") or {}
    entry = _lookup_by_id(items_by_id, item_id)
    return entry if isinstance(entry, dict) else None


def _safe_div(num: float, den: float, default: float = 0.0) -> float:
    return float(num) / float(den) if den else default


def _pct(num: float, den: float) -> float:
    return round(_safe_div(num * 100.0, den, 0.0), 1)


def _game_mode_label(game_mode: int) -> str:
    return GAME_MODE_LABELS.get(int(game_mode), f"Mode {game_mode}")


def _resolve_match_won(match_info: dict[str, Any], target_raw: dict[str, Any]) -> bool:
    outcome = target_raw.get("player_match_outcome")
    if outcome is not None:
        return int(outcome) == 1
    winning_team = match_info.get("winning_team")
    target_team = target_raw.get("team")
    if winning_team is not None and target_team is not None:
        return int(winning_team) == int(target_team)
    return False


def _nearest_stat(stats: list[dict[str, Any]], target_s: float) -> dict[str, Any] | None:
    if not stats:
        return None
    return min(stats, key=lambda st: abs(float(st.get("time_stamp_s", 0)) - target_s))


def _stat_at_or_before(stats: list[dict[str, Any]], target_s: float) -> dict[str, Any] | None:
    if not stats:
        return None
    eligible = [st for st in stats if float(st.get("time_stamp_s", 0)) <= target_s + 60.0]
    if not eligible:
        return stats[0]
    return min(eligible, key=lambda st: abs(float(st.get("time_stamp_s", 0)) - target_s))


def _extract_soul_sources(stat: dict[str, Any]) -> dict[str, Any]:
    lane_creeps = int(stat.get("gold_lane_creep") or 0)
    lane_orbs = int(stat.get("gold_lane_creep_orbs") or 0)
    neutrals = int(stat.get("gold_neutral_creep") or 0) + int(
        stat.get("gold_neutral_creep_orbs") or 0
    )
    player_kills = int(stat.get("gold_player") or 0) + int(stat.get("gold_player_orbs") or 0)
    objectives_boss = int(stat.get("gold_boss") or 0) + int(stat.get("gold_boss_orb") or 0)
    denies = int(stat.get("gold_denied") or 0)
    treasure = int(stat.get("gold_treasure") or 0)
    death_loss = int(stat.get("gold_death_loss") or 0)
    net_worth = int(stat.get("net_worth") or 0)

    positive_tracked = (
        lane_creeps + lane_orbs + neutrals + player_kills + objectives_boss + denies + treasure
    )
    other = max(0, net_worth - positive_tracked)
    denom = max(1, net_worth or positive_tracked)

    return {
        "lane_creeps": lane_creeps,
        "lane_orbs": lane_orbs,
        "lane_total": lane_creeps + lane_orbs,
        "neutrals": neutrals,
        "player_kills": player_kills,
        "objectives_boss": objectives_boss,
        "denies": denies,
        "treasure": treasure,
        "death_loss": death_loss,
        "other": other,
        "shares_pct": {
            "lane_total": _pct(lane_creeps + lane_orbs, denom),
            "neutrals": _pct(neutrals, denom),
            "player_kills": _pct(player_kills, denom),
            "objectives_boss": _pct(objectives_boss, denom),
            "denies": _pct(denies, denom),
            "treasure": _pct(treasure, denom),
        },
    }


def _analyze_enemy_damage_profile(
    match_info: dict[str, Any],
    target_slot: int,
    target_team: int,
    roster_by_slot: dict[int, PlayerRosterEntry],
) -> dict[str, Any]:
    dm = match_info.get("damage_matrix")
    if not isinstance(dm, dict):
        return {
            "total_damage_taken": 0,
            "weapon_damage": 0,
            "bullet_damage": 0,
            "melee_damage": 0,
            "spirit_damage": 0,
            "misc_damage": 0,
            "weapon_share_pct": 0.0,
            "spirit_share_pct": 0.0,
            "misc_share_pct": 0.0,
            "dominant_threat_type": "unknown",
            "top_enemy_dealers": [],
            "top_damage_sources": [],
            "cc_received_ms": {},
            "mitigation_breakdown": {},
        }

    source_details = dm.get("source_details") or {}
    sd_types = source_details.get("stat_type") or []
    sd_names = source_details.get("source_name") or []

    agg_buckets: dict[str, int] = defaultdict(int)
    individual_sources: dict[str, int] = defaultdict(int)
    dealer_agg_totals: dict[int, int] = defaultdict(int)
    dealer_non_agg_totals: dict[int, int] = defaultdict(int)
    cc_received: dict[str, int] = defaultdict(int)
    mitigation: dict[str, int] = defaultdict(int)

    for dealer in dm.get("damage_dealers") or []:
        dealer_slot = dealer.get("dealer_player_slot")
        if dealer_slot is None:
            continue
        dealer_entry = roster_by_slot.get(int(dealer_slot))
        is_enemy = dealer_entry is not None and dealer_entry.team != target_team
        if not is_enemy:
            continue

        for src in dealer.get("damage_sources") or []:
            idx = src.get("source_details_index")
            if idx is None or not (0 <= int(idx) < len(sd_types)) or not (0 <= int(idx) < len(sd_names)):
                continue
            stat_type = int(sd_types[int(idx)])
            source_name = str(sd_names[int(idx)])

            for tp in src.get("damage_to_players") or []:
                if int(tp.get("target_player_slot", -1)) != target_slot:
                    continue
                samples = tp.get("damage") or []
                if not samples:
                    continue
                final_val = int(samples[-1] or 0)
                if final_val <= 0:
                    continue

                if stat_type == 0:
                    if source_name in _AGGREGATE_DAMAGE_SOURCES:
                        agg_buckets[source_name] += final_val
                        dealer_agg_totals[int(dealer_slot)] += final_val
                    else:
                        individual_sources[source_name] += final_val
                        dealer_non_agg_totals[int(dealer_slot)] += final_val
                elif stat_type == 6:
                    clean_cc = source_name.replace("Citadel_Graph_CrowdControl_", "")
                    cc_received[clean_cc] += final_val
                elif stat_type == 7:
                    clean_mit = source_name.replace("Citadel_Graph_Mitigation_", "")
                    mitigation[clean_mit] += final_val

    if agg_buckets:
        bullet_dmg = int(agg_buckets.get("Bullet", 0))
        melee_dmg = int(agg_buckets.get("Melee", 0))
        weapon_dmg = bullet_dmg + melee_dmg
        spirit_dmg = int(agg_buckets.get("Ability", 0))
        misc_dmg = int(agg_buckets.get("Misc", 0))
        total_dmg = weapon_dmg + spirit_dmg + misc_dmg
        dealer_totals = dealer_agg_totals
    else:
        # Fallback if aggregate rows are absent (e.g., synthetic fixtures)
        bullet_dmg = 0
        melee_dmg = 0
        spirit_dmg = 0
        misc_dmg = 0
        for sname, val in individual_sources.items():
            low = sname.lower()
            if "melee" in low:
                melee_dmg += val
            elif "weapon" in low or "bullet" in low:
                bullet_dmg += val
            elif "ability" in low or "upgrade" in low:
                spirit_dmg += val
            else:
                misc_dmg += val
        weapon_dmg = bullet_dmg + melee_dmg
        total_dmg = weapon_dmg + spirit_dmg + misc_dmg
        dealer_totals = dealer_non_agg_totals

    weapon_share = _pct(weapon_dmg, total_dmg)
    spirit_share = _pct(spirit_dmg, total_dmg)
    misc_share = _pct(misc_dmg, total_dmg)

    # Compare weapon vs spirit excluding Misc/self-deferral when classifying threat skew
    core_dmg = weapon_dmg + spirit_dmg
    weapon_core_pct = _pct(weapon_dmg, core_dmg)
    spirit_core_pct = _pct(spirit_dmg, core_dmg)
    if core_dmg == 0:
        dominant = "unknown"
    elif spirit_core_pct >= 58.0:
        dominant = "spirit"
    elif weapon_core_pct >= 58.0:
        dominant = "weapon"
    else:
        dominant = "mixed"

    top_dealers: list[dict[str, Any]] = []
    for slot, dmg in sorted(dealer_totals.items(), key=lambda kv: -kv[1]):
        entry = roster_by_slot.get(slot)
        top_dealers.append(
            {
                "player_slot": slot,
                "hero_id": entry.hero_id if entry else 0,
                "hero_name": entry.hero_name if entry else f"Slot {slot}",
                "total_damage": int(dmg),
                "share_pct": _pct(dmg, total_dmg),
            }
        )

    top_sources: list[dict[str, Any]] = [
        {
            "source_name": sname,
            "damage": int(val),
            "share_pct": _pct(val, total_dmg),
        }
        for sname, val in sorted(individual_sources.items(), key=lambda kv: -kv[1])[:10]
    ]

    return {
        "total_damage_taken": int(total_dmg),
        "weapon_damage": int(weapon_dmg),
        "bullet_damage": int(bullet_dmg),
        "melee_damage": int(melee_dmg),
        "spirit_damage": int(spirit_dmg),
        "misc_damage": int(misc_dmg),
        "weapon_share_pct": weapon_share,
        "spirit_share_pct": spirit_share,
        "misc_share_pct": misc_share,
        "weapon_vs_spirit_pct": {"weapon": weapon_core_pct, "spirit": spirit_core_pct},
        "dominant_threat_type": dominant,
        "top_enemy_dealers": top_dealers,
        "top_damage_sources": top_sources,
        "cc_received_ms": dict(sorted(cc_received.items(), key=lambda kv: -kv[1])),
        "mitigation_breakdown": dict(sorted(mitigation.items(), key=lambda kv: -kv[1])),
    }


def _extract_patch_benchmarks(
    patch_analytics: dict[str, Any] | None,
    assets: dict[str, Any],
    target_hero_id: int,
    enemy_hero_ids: list[int],
    purchased_item_ids: set[int],
) -> dict[str, Any]:
    if not isinstance(patch_analytics, dict) or not patch_analytics:
        return {
            "available": False,
            "top_hero_builds": [],
            "purchased_item_wpa": [],
            "missed_high_wpa_items": [],
            "enemy_matchups": [],
        }

    # Hero build stats
    raw_builds = (
        patch_analytics.get("hero_build_stats")
        or patch_analytics.get("builds")
        or []
    )
    top_builds: list[dict[str, Any]] = []
    if isinstance(raw_builds, list):
        valid_builds = [b for b in raw_builds if isinstance(b, dict) and (b.get("matches") or 0) > 0]
        valid_builds.sort(key=lambda b: int(b.get("matches", 0)), reverse=True)
        for b in valid_builds[:5]:
            matches = int(b.get("matches") or 0)
            wins = int(b.get("wins") or 0)
            top_builds.append(
                {
                    "hero_build_id": b.get("hero_build_id"),
                    "matches": matches,
                    "wins": wins,
                    "winrate_pct": _pct(wins, matches),
                }
            )

    # Item WPA stats
    raw_wpa = (
        patch_analytics.get("item_wpa_stats")
        or patch_analytics.get("item_wpa")
        or []
    )
    wpa_by_item: dict[int, dict[str, Any]] = {}
    if isinstance(raw_wpa, list):
        for row in raw_wpa:
            if not isinstance(row, dict) or row.get("item_id") is None:
                continue
            iid = int(row["item_id"])
            # Prefer bucket 0 (overall) if multiple buckets exist
            existing = wpa_by_item.get(iid)
            if existing is None or int(row.get("bucket", 99)) == 0:
                wpa_by_item[iid] = row

    purchased_wpa: list[dict[str, Any]] = []
    for iid in sorted(purchased_item_ids):
        row = wpa_by_item.get(iid)
        if not row:
            continue
        info = _item_info(assets, iid) or {}
        purchased_wpa.append(
            {
                "item_id": iid,
                "name": str(info.get("name") or f"Item {iid}"),
                "wpa": round(float(row.get("wpa", 0.0)), 3),
                "grade": str(row.get("grade") or ""),
                "purchases": int(row.get("purchases") or 0),
            }
        )
    purchased_wpa.sort(key=lambda r: r["wpa"], reverse=True)

    missed_high_wpa: list[dict[str, Any]] = []
    for iid, row in wpa_by_item.items():
        if iid in purchased_item_ids:
            continue
        wpa_val = float(row.get("wpa") or 0.0)
        purchases = int(row.get("purchases") or 0)
        if wpa_val <= 0.35 or purchases < 500:
            continue
        info = _item_info(assets, iid) or {}
        if info and info.get("type") not in (None, "upgrade"):
            continue
        missed_high_wpa.append(
            {
                "item_id": iid,
                "name": str(info.get("name") or f"Item {iid}"),
                "slot_type": str(info.get("item_slot_type") or ""),
                "tier": int(info.get("item_tier") or 0),
                "wpa": round(wpa_val, 3),
                "grade": str(row.get("grade") or ""),
                "purchases": purchases,
            }
        )
    missed_high_wpa.sort(key=lambda r: r["wpa"], reverse=True)
    missed_high_wpa = missed_high_wpa[:6]

    # Hero counter stats
    raw_counters = (
        patch_analytics.get("hero_counter_stats")
        or patch_analytics.get("counter_stats")
        or []
    )
    enemy_set = set(enemy_hero_ids)
    enemy_matchups: list[dict[str, Any]] = []
    if isinstance(raw_counters, list):
        for row in raw_counters:
            if not isinstance(row, dict):
                continue
            if int(row.get("hero_id", -1)) != target_hero_id:
                continue
            ehid = int(row.get("enemy_hero_id", -1))
            if ehid not in enemy_set:
                continue
            mp = int(row.get("matches_played") or 0)
            wins = int(row.get("wins") or 0)
            if mp <= 0:
                continue
            enemy_matchups.append(
                {
                    "enemy_hero_id": ehid,
                    "enemy_hero_name": _hero_name(assets, ehid),
                    "matches_played": mp,
                    "winrate_pct": _pct(wins, mp),
                    "avg_kills": round(_safe_div(row.get("kills", 0), mp), 2),
                    "avg_deaths": round(_safe_div(row.get("deaths", 0), mp), 2),
                }
            )
    enemy_matchups.sort(key=lambda m: m["winrate_pct"])

    return {
        "available": bool(top_builds or purchased_wpa or missed_high_wpa or enemy_matchups),
        "top_hero_builds": top_builds,
        "purchased_item_wpa": purchased_wpa,
        "missed_high_wpa_items": missed_high_wpa,
        "enemy_matchups": enemy_matchups,
    }


def _analyze_build_audit(
    target_raw: dict[str, Any],
    assets: dict[str, Any],
    enemy_damage_profile: dict[str, Any],
    patch_benchmarks: dict[str, Any],
    duration_s: float = 0.0,
) -> dict[str, Any]:
    raw_items = target_raw.get("items") or []
    purchases: list[dict[str, Any]] = []
    imbues: list[dict[str, Any]] = []
    tier_counts: dict[str, int] = {"T1": 0, "T2": 0, "T3": 0, "T4": 0}
    slot_counts: dict[str, int] = {"weapon": 0, "vitality": 0, "spirit": 0}

    seen_upgrade_events: set[tuple[int, int]] = set()
    for it in raw_items:
        iid = int(it.get("item_id") or 0)
        if iid <= 0:
            continue
        info = _item_info(assets, iid)
        if info is None or info.get("type") != "upgrade":
            continue
        game_time_s = int(it.get("game_time_s") or 0)
        key = (iid, game_time_s)
        if key in seen_upgrade_events:
            continue
        seen_upgrade_events.add(key)

        sold_time_s = int(it.get("sold_time_s") or 0)
        imbued_id = int(it.get("imbued_ability_id") or 0)
        imbued_name = ""
        if imbued_id > 0:
            imb_info = _item_info(assets, imbued_id)
            imbued_name = str(imb_info.get("name")) if imb_info and imb_info.get("name") else str(imbued_id)

        tier = int(info.get("item_tier") or 0)
        slot_type = str(info.get("item_slot_type") or "unknown").lower()
        name = str(info.get("name") or f"Item {iid}")
        class_name = str(info.get("class_name") or "")
        is_active = bool(info.get("is_active_item"))
        cost = int(info.get("cost") or 0)

        if 1 <= tier <= 4:
            tier_counts[f"T{tier}"] += 1
        if slot_type in slot_counts:
            slot_counts[slot_type] += 1

        entry = {
            "item_id": iid,
            "name": name,
            "class_name": class_name,
            "game_time_s": game_time_s,
            "sold_time_s": sold_time_s,
            "active": is_active,
            "tier": tier,
            "slot_type": slot_type,
            "cost": cost,
            "imbued_ability_id": imbued_id,
            "imbued_ability_name": imbued_name,
        }
        purchases.append(entry)
        if imbued_id > 0:
            imbues.append(
                {
                    "item_name": name,
                    "imbued_ability_id": imbued_id,
                    "imbued_ability_name": imbued_name,
                    "game_time_s": game_time_s,
                }
            )

    purchases.sort(key=lambda x: (x["game_time_s"], x["item_id"]))

    final_items = [p for p in purchases if p["sold_time_s"] == 0]
    active_items = [p for p in purchases if p["active"]]

    def _matches_keywords(item: dict[str, Any], keywords: tuple[str, ...]) -> bool:
        haystack = f"{item['class_name']} {item['name']}".lower().replace(" ", "_").replace("'", "")
        return any(kw in haystack for kw in keywords)

    spirit_def_items = [p for p in purchases if _matches_keywords(p, _SPIRIT_DEFENSE_KEYWORDS)]
    weapon_def_items = [p for p in purchases if _matches_keywords(p, _WEAPON_DEFENSE_KEYWORDS)]
    cc_def_items = [p for p in purchases if _matches_keywords(p, _CC_DEFENSE_KEYWORDS)]

    dominant_threat = enemy_damage_profile.get("dominant_threat_type", "unknown")
    late_def_threshold_s = min(1200.0, duration_s * 0.65) if duration_s > 0 else 1200.0
    defense_notes: list[str] = []
    if dominant_threat == "spirit":
        if not spirit_def_items:
            defense_notes.append(
                f"Enemy damage skewed Spirit ({enemy_damage_profile.get('weapon_vs_spirit_pct', {}).get('spirit', 0)}%), "
                "but no dedicated Spirit defense/counter-item was purchased."
            )
        else:
            first_t = spirit_def_items[0]["game_time_s"]
            if first_t > late_def_threshold_s:
                defense_notes.append(
                    f"First Spirit counter-item ({spirit_def_items[0]['name']}) arrived late at {first_t // 60}:{first_t % 60:02d}."
                )
    elif dominant_threat == "weapon":
        if not weapon_def_items:
            defense_notes.append(
                f"Enemy damage skewed Weapon ({enemy_damage_profile.get('weapon_vs_spirit_pct', {}).get('weapon', 0)}%), "
                "but no dedicated Bullet/Weapon defense item was purchased."
            )
        else:
            first_t = weapon_def_items[0]["game_time_s"]
            if first_t > late_def_threshold_s:
                defense_notes.append(
                    f"First Weapon defense item ({weapon_def_items[0]['name']}) arrived late at {first_t // 60}:{first_t % 60:02d}."
                )

    cc_map = enemy_damage_profile.get("cc_received_ms") or {}
    hard_cc_ms = sum(int(cc_map.get(k, 0)) for k in ("Stun", "Root", "Silence", "Disarm", "Tether"))
    if hard_cc_ms >= 20000 and not cc_def_items:
        defense_notes.append(
            f"Heavy hard-CC exposure ({hard_cc_ms / 1000.0:.1f}s score) without Dispel/Debuff Remover/Ethereal Shift."
        )

    wpa_lookup = {r["item_id"]: r for r in patch_benchmarks.get("purchased_item_wpa", [])}
    low_wpa_buys = [
        wpa_lookup[p["item_id"]]
        for p in purchases
        if p["item_id"] in wpa_lookup and wpa_lookup[p["item_id"]]["wpa"] < -0.5
    ]

    return {
        "total_upgrades_bought": len(purchases),
        "final_inventory_count": len(final_items),
        "sold_count": len(purchases) - len(final_items),
        "tier_counts": tier_counts,
        "slot_counts": slot_counts,
        "purchase_timeline": purchases,
        "final_inventory": [p["name"] for p in final_items],
        "active_items": [
            {
                "item_id": p["item_id"],
                "name": p["name"],
                "class_name": p["class_name"],
                "game_time_s": p["game_time_s"],
                "sold_time_s": p["sold_time_s"],
            }
            for p in active_items
        ],
        "imbues": imbues,
        "spirit_defense_items": [
            {"name": p["name"], "game_time_s": p["game_time_s"]} for p in spirit_def_items
        ],
        "weapon_defense_items": [
            {"name": p["name"], "game_time_s": p["game_time_s"]} for p in weapon_def_items
        ],
        "cc_defense_items": [
            {"name": p["name"], "game_time_s": p["game_time_s"]} for p in cc_def_items
        ],
        "defense_audit_notes": defense_notes,
        "low_wpa_purchases": low_wpa_buys,
        "missed_high_wpa_items": patch_benchmarks.get("missed_high_wpa_items", []),
    }


def _analyze_standard_lane_and_economy(
    match_info: dict[str, Any],
    target_raw: dict[str, Any],
    assets: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    players = match_info.get("players") or []
    target_team = int(target_raw.get("team", 0))
    target_lane = target_raw.get("assigned_lane")
    target_stats = target_raw.get("stats") or []

    # 0-9m lane efficiency (nearest checkpoint to 540s)
    lane_stat = _stat_at_or_before(target_stats, 540.0) or {}
    lane_ts = int(lane_stat.get("time_stamp_s") or 540)
    lh_9m = int(lane_stat.get("creep_kills") or 0)
    possible_9m = int(lane_stat.get("possible_creeps") or 0)
    denies_9m = int(lane_stat.get("denies") or 0)
    nw_9m = int(lane_stat.get("net_worth") or 0)
    gold_lane_creep_9m = int(lane_stat.get("gold_lane_creep") or 0)
    gold_lane_creep_orbs_9m = int(lane_stat.get("gold_lane_creep_orbs") or 0)
    wave_souls_9m = gold_lane_creep_9m + gold_lane_creep_orbs_9m
    floating_orb_share_pct_9m = _pct(gold_lane_creep_orbs_9m, wave_souls_9m) if wave_souls_9m > 0 else 0.0
    gold_denied_9m = int(lane_stat.get("gold_denied") or 0)

    lane_allies: list[dict[str, Any]] = []
    lane_opponents: list[dict[str, Any]] = []
    for p in players:
        if p.get("account_id") == target_raw.get("account_id"):
            continue
        if target_lane is not None and p.get("assigned_lane") != target_lane:
            continue
        p_st = _stat_at_or_before(p.get("stats") or [], float(lane_ts)) or {}
        p_gc = int(p_st.get("gold_lane_creep") or 0)
        p_go = int(p_st.get("gold_lane_creep_orbs") or 0)
        row = {
            "account_id": int(p.get("account_id") or 0),
            "player_slot": int(p.get("player_slot") or 0),
            "hero_id": int(p.get("hero_id") or 0),
            "hero_name": _hero_name(assets, int(p.get("hero_id") or 0)),
            "net_worth_9m": int(p_st.get("net_worth") or 0),
            "last_hits_9m": int(p_st.get("creep_kills") or 0),
            "denies_9m": int(p_st.get("denies") or 0),
            "kills_9m": int(p_st.get("kills") or 0),
            "deaths_9m": int(p_st.get("deaths") or 0),
            "gold_lane_creep_9m": p_gc,
            "gold_lane_creep_orbs_9m": p_go,
            "wave_souls_9m": p_gc + p_go,
            "gold_denied_9m": int(p_st.get("gold_denied") or 0),
        }
        if int(p.get("team", -1)) == target_team:
            lane_allies.append(row)
        else:
            lane_opponents.append(row)

    allies_with_wave = [a["wave_souls_9m"] for a in lane_allies if a["wave_souls_9m"] > 0]
    opps_with_wave = [o["wave_souls_9m"] for o in lane_opponents if o["wave_souls_9m"] > 0]
    avg_ally_wave_souls_9m = round(mean(allies_with_wave), 1) if allies_with_wave else None
    wave_souls_diff_vs_ally_9m = (
        round(wave_souls_9m - avg_ally_wave_souls_9m, 1)
        if (avg_ally_wave_souls_9m is not None and wave_souls_9m > 0)
        else None
    )
    avg_opponent_wave_souls_9m = round(mean(opps_with_wave), 1) if opps_with_wave else None
    wave_souls_diff_vs_opponent_9m = (
        round(wave_souls_9m - avg_opponent_wave_souls_9m, 1)
        if (avg_opponent_wave_souls_9m is not None and wave_souls_9m > 0)
        else None
    )
    team_denies_9m = denies_9m + sum(a["denies_9m"] for a in lane_allies)
    opponent_denies_9m = sum(o["denies_9m"] for o in lane_opponents)
    net_orb_deny_swing_9m = (team_denies_9m - opponent_denies_9m) if lane_opponents else 0
    team_gold_denied_9m = gold_denied_9m + sum(a["gold_denied_9m"] for a in lane_allies)
    opponent_gold_denied_9m = sum(o["gold_denied_9m"] for o in lane_opponents)
    net_deny_souls_swing_9m = (
        (team_gold_denied_9m - opponent_gold_denied_9m)
        if (team_gold_denied_9m or opponent_gold_denied_9m)
        else 0
    )

    avg_opp_nw = round(mean(o["net_worth_9m"] for o in lane_opponents), 1) if lane_opponents else 0.0
    lane_nw_diff = round(nw_9m - avg_opp_nw, 1) if lane_opponents else 0.0
    if not lane_opponents:
        lane_status = "unknown"
    elif lane_nw_diff >= 400:
        lane_status = "ahead"
    elif lane_nw_diff <= -400:
        lane_status = "behind"
    else:
        lane_status = "even"

    # Objective participation
    target_end = target_stats[-1] if target_stats else {}
    target_boss_dmg = int(target_end.get("boss_damage") or 0)
    team_boss_dmg = 0
    for p in players:
        if int(p.get("team", -1)) == target_team:
            p_end = (p.get("stats") or [{}])[-1]
            team_boss_dmg += int(p_end.get("boss_damage") or 0)

    objectives = match_info.get("objectives") or []
    obj_destroyed_by_team = 0
    obj_lost_by_team = 0
    first_team_obj_s: int | None = None
    first_enemy_obj_s: int | None = None
    for obj in objectives:
        dtime = int(obj.get("destroyed_time_s") or 0)
        if dtime <= 0:
            continue
        # obj['team'] is the owning team of the objective structure
        owner_team = obj.get("team")
        if owner_team is None:
            continue
        if int(owner_team) != target_team:
            obj_destroyed_by_team += 1
            if first_team_obj_s is None or dtime < first_team_obj_s:
                first_team_obj_s = dtime
        else:
            obj_lost_by_team += 1
            if first_enemy_obj_s is None or dtime < first_enemy_obj_s:
                first_enemy_obj_s = dtime

    mid_boss_list = match_info.get("mid_boss") or []
    mid_boss_team = sum(1 for mb in mid_boss_list if mb.get("team_killed") == target_team)
    mid_boss_enemy = sum(
        1 for mb in mid_boss_list if mb.get("team_killed") is not None and mb.get("team_killed") != target_team
    )

    lane_summary = {
        "mode": "6v6_standard",
        "applicable": True,
        "assigned_lane": target_lane,
        "lane_checkpoint_s": lane_ts,
        "last_hits_9m": lh_9m,
        "possible_creeps_9m": possible_9m,
        "cs_efficiency_pct": _pct(lh_9m, possible_9m) if possible_9m else 0.0,
        "denies_9m": denies_9m,
        "deny_ratio_9m": round(_safe_div(denies_9m, lh_9m + denies_9m), 3),
        "net_worth_9m": nw_9m,
        "kills_9m": int(lane_stat.get("kills") or 0),
        "deaths_9m": int(lane_stat.get("deaths") or 0),
        "assists_9m": int(lane_stat.get("assists") or 0),
        "player_damage_9m": int(lane_stat.get("player_damage") or 0),
        "gold_lane_creep_9m": gold_lane_creep_9m,
        "gold_lane_creep_orbs_9m": gold_lane_creep_orbs_9m,
        "wave_souls_9m": wave_souls_9m,
        "floating_orb_share_pct_9m": floating_orb_share_pct_9m,
        "avg_ally_wave_souls_9m": avg_ally_wave_souls_9m,
        "wave_souls_diff_vs_ally_9m": wave_souls_diff_vs_ally_9m,
        "avg_opponent_wave_souls_9m": avg_opponent_wave_souls_9m,
        "wave_souls_diff_vs_opponent_9m": wave_souls_diff_vs_opponent_9m,
        "team_denies_9m": team_denies_9m,
        "opponent_denies_9m": opponent_denies_9m,
        "net_orb_deny_swing_9m": net_orb_deny_swing_9m,
        "gold_denied_9m": gold_denied_9m,
        "team_gold_denied_9m": team_gold_denied_9m,
        "opponent_gold_denied_9m": opponent_gold_denied_9m,
        "net_deny_souls_swing_9m": net_deny_souls_swing_9m,
        "gold_death_loss_9m": int(lane_stat.get("gold_death_loss") or 0),
        "lane_allies": lane_allies,
        "lane_opponents": lane_opponents,
        "avg_opponent_net_worth_9m": avg_opp_nw,
        "lane_net_worth_diff_9m": lane_nw_diff,
        "lane_status": lane_status,
        "objectives": {
            "boss_damage_total": target_boss_dmg,
            "team_boss_damage_total": team_boss_dmg,
            "boss_damage_share_pct": _pct(target_boss_dmg, team_boss_dmg),
            "objectives_destroyed_by_team": obj_destroyed_by_team,
            "objectives_lost_by_team": obj_lost_by_team,
            "mid_boss_kills_team": mid_boss_team,
            "mid_boss_kills_enemy": mid_boss_enemy,
            "first_team_objective_time_s": first_team_obj_s,
            "first_enemy_objective_time_s": first_enemy_obj_s,
        },
    }

    # Economy & soul-source snapshots at 9m, 15m, 25m, and End
    duration_s = float(match_info.get("duration_s") or 0.0)
    checkpoints: list[tuple[str, float]] = [("9m", 540.0), ("15m", 900.0), ("25m", 1500.0)]
    if target_stats:
        end_ts = float(target_stats[-1].get("time_stamp_s") or duration_s)
        checkpoints.append(("End", end_ts))

    economy_snapshots: list[dict[str, Any]] = []
    seen_timestamps: set[int] = set()
    for label, target_s in checkpoints:
        if label != "End" and duration_s > 0 and target_s > duration_s + 60.0:
            continue
        st = target_stats[-1] if (label == "End" and target_stats) else _nearest_stat(target_stats, target_s)
        if not st:
            continue
        ts = int(st.get("time_stamp_s") or 0)
        if ts in seen_timestamps and label != "End":
            continue
        seen_timestamps.add(ts)

        # Compute team/enemy average net worth & rank at this timestamp
        all_nws: list[tuple[int, int]] = []
        team_nws: list[int] = []
        enemy_nws: list[int] = []
        for p in players:
            p_st = _nearest_stat(p.get("stats") or [], float(ts))
            p_nw = int(p_st.get("net_worth") or 0) if p_st else 0
            all_nws.append((p_nw, int(p.get("account_id") or 0)))
            if int(p.get("team", -1)) == target_team:
                team_nws.append(p_nw)
            else:
                enemy_nws.append(p_nw)
        all_nws.sort(key=lambda x: -x[0])
        target_nw = int(st.get("net_worth") or 0)
        rank = 1 + sum(1 for nw, _ in all_nws if nw > target_nw)

        team_sum_nw = sum(team_nws)
        enemy_sum_nw = sum(enemy_nws)
        economy_snapshots.append(
            {
                "label": label,
                "time_stamp_s": ts,
                "match_time_s": float(ts),
                "net_worth": target_nw,
                "team_net_worth": team_sum_nw,
                "enemy_net_worth": enemy_sum_nw,
                "lead": team_sum_nw - enemy_sum_nw,
                "team_avg_net_worth": round(mean(team_nws), 1) if team_nws else 0.0,
                "enemy_avg_net_worth": round(mean(enemy_nws), 1) if enemy_nws else 0.0,
                "net_worth_rank_in_match": rank,
                "kills": int(st.get("kills") or 0),
                "deaths": int(st.get("deaths") or 0),
                "assists": int(st.get("assists") or 0),
                "creep_kills": int(st.get("creep_kills") or 0),
                "neutral_kills": int(st.get("neutral_kills") or 0),
                "denies": int(st.get("denies") or 0),
                "player_damage": int(st.get("player_damage") or 0),
                "soul_sources": _extract_soul_sources(st),
            }
        )

    return lane_summary, economy_snapshots


def _cluster_brawl_draft_windows(
    players: list[dict[str, Any]],
    assets: dict[str, Any],
    num_rounds: int,
) -> list[tuple[int, int]]:
    """Cluster upgrade purchase timestamps into per-round Street Brawl draft phases."""
    purchase_times: list[int] = []
    for p in players:
        for it in p.get("items") or []:
            info = _item_info(assets, int(it.get("item_id") or 0))
            if info is not None and info.get("type") != "upgrade":
                continue
            t = int(it.get("game_time_s") or 0)
            if t >= 0:
                purchase_times.append(t)

    if not purchase_times or num_rounds <= 0:
        return []

    purchase_times.sort()
    clusters: list[list[int]] = [[purchase_times[0]]]
    for t in purchase_times[1:]:
        if t - clusters[-1][-1] >= 40:
            clusters.append([t])
        else:
            clusters[-1].append(t)

    if len(clusters) != num_rounds:
        return []
    return [(c[0], c[-1]) for c in clusters]


def _analyze_street_brawl(
    match_info: dict[str, Any],
    target_raw: dict[str, Any],
    assets: dict[str, Any],
    build_audit: dict[str, Any],
    roster_by_slot: dict[int, PlayerRosterEntry],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    players = match_info.get("players") or []
    target_team = int(target_raw.get("team", 0))
    target_slot = int(target_raw.get("player_slot", -1))
    duration_s = float(match_info.get("duration_s") or 0.0)
    raw_rounds = match_info.get("street_brawl_rounds") or []

    # Collect all deaths across all 8 players for opening-pick detection
    all_deaths: list[dict[str, Any]] = []
    for p in players:
        pslot = int(p.get("player_slot") or 0)
        pteam = int(p.get("team") or 0)
        is_target = pslot == target_slot
        for dd in p.get("death_details") or []:
            all_deaths.append(
                {
                    "game_time_s": float(dd.get("game_time_s") or 0.0),
                    "player_slot": pslot,
                    "team": pteam,
                    "is_target": is_target,
                    "hero_name": _hero_name(assets, int(p.get("hero_id") or 0)),
                    "killer_slot": int(dd.get("killer_player_slot") or 0),
                    "ttk_s": float(dd.get("time_to_kill_s") or 0.0),
                    "death_duration_s": float(dd.get("death_duration_s") or 0.0),
                }
            )
    all_deaths.sort(key=lambda d: d["game_time_s"])

    # Reconstruct round windows using draft clusters if they align cleanly, else evenly distribute overhead
    n_rounds = len(raw_rounds)
    draft_windows = _cluster_brawl_draft_windows(players, assets, n_rounds)
    total_round_dur = sum(float(r.get("round_duration_s") or 0.0) for r in raw_rounds)
    avg_overhead = max(0.0, duration_s - total_round_dur) / n_rounds if n_rounds else 0.0

    purchase_timeline = build_audit.get("purchase_timeline") or []
    brawl_rounds: list[dict[str, Any]] = []
    cursor_s = 0.0
    opening_pick_count = 0

    for idx, rnd in enumerate(raw_rounds):
        r_dur = float(rnd.get("round_duration_s") or 0.0)
        win_team = int(rnd.get("winning_team", -1))
        won_round = win_team == target_team

        if draft_windows:
            draft_start_s = float(draft_windows[idx][0])
            combat_start_s = float(draft_windows[idx][1])
            round_end_s = combat_start_s + r_dur
            if idx + 1 < n_rounds:
                next_draft_s = float(draft_windows[idx + 1][0])
                round_end_s = min(round_end_s + 10.0, next_draft_s - 1.0)
            else:
                round_end_s = max(round_end_s, duration_s)
        else:
            draft_start_s = cursor_s
            combat_start_s = cursor_s + avg_overhead
            round_end_s = combat_start_s + r_dur
            cursor_s = round_end_s

        # Items drafted by target player before/during this round's buy window
        draft_upper = combat_start_s + 8.0
        draft_lower = max(0.0, draft_start_s - 12.0)
        round_draft_items = [
            {
                "name": p["name"],
                "slot_type": p["slot_type"],
                "tier": p["tier"],
                "active": p["active"],
                "game_time_s": p["game_time_s"],
            }
            for p in purchase_timeline
            if draft_lower <= float(p["game_time_s"]) <= draft_upper
        ]

        # Deaths in this round
        r_deaths = [
            d for d in all_deaths if combat_start_s - 5.0 <= d["game_time_s"] <= round_end_s + 2.0
        ]
        target_r_deaths = [d for d in r_deaths if d["is_target"]]
        team_r_deaths = [d for d in r_deaths if d["team"] == target_team]
        enemy_r_deaths = [d for d in r_deaths if d["team"] != target_team]

        first_death_overall = r_deaths[0] if r_deaths else None
        first_team_death = team_r_deaths[0] if team_r_deaths else None
        target_was_opening_pick = bool(
            first_team_death is not None and first_team_death["is_target"]
        )
        if target_was_opening_pick:
            opening_pick_count += 1

        valid_ttks = [d["ttk_s"] for d in target_r_deaths if d["ttk_s"] > 0]
        brawl_rounds.append(
            {
                "round_index": idx + 1,
                "round_duration_s": round(r_dur, 1),
                "winning_team": win_team,
                "won_round": won_round,
                "draft_start_s": round(draft_start_s, 1),
                "combat_start_s": round(combat_start_s, 1),
                "round_end_s": round(round_end_s, 1),
                "drafted_items": round_draft_items,
                "target_deaths_count": len(target_r_deaths),
                "team_deaths_count": len(team_r_deaths),
                "enemy_deaths_count": len(enemy_r_deaths),
                "target_was_opening_pick": target_was_opening_pick,
                "first_death_overall_hero": (
                    first_death_overall["hero_name"] if first_death_overall else ""
                ),
                "first_death_overall_is_target": bool(
                    first_death_overall and first_death_overall["is_target"]
                ),
                "target_deaths": [
                    {
                        "game_time_s": d["game_time_s"],
                        "ttk_s": round(d["ttk_s"], 2),
                        "killer_hero": (
                            roster_by_slot[d["killer_slot"]].hero_name
                            if d["killer_slot"] in roster_by_slot
                            else f"Slot {d['killer_slot']}"
                        ),
                    }
                    for d in target_r_deaths
                ],
                "target_avg_ttk_s": round(mean(valid_ttks), 2) if valid_ttks else None,
            }
        )

    # Team damage focus & economy snapshots for Street Brawl
    target_stats = target_raw.get("stats") or []
    target_end = target_stats[-1] if target_stats else {}
    target_dmg = int(target_end.get("player_damage") or 0)
    team_dmg = 0
    for p in players:
        if int(p.get("team", -1)) == target_team:
            p_end = (p.get("stats") or [{}])[-1]
            team_dmg += int(p_end.get("player_damage") or 0)

    target_all_ttks = [
        float(dd.get("time_to_kill_s") or 0.0)
        for dd in (target_raw.get("death_details") or [])
        if float(dd.get("time_to_kill_s") or 0.0) > 0
    ]

    rounds_won = sum(1 for r in brawl_rounds if r["won_round"])
    rounds_lost = len(brawl_rounds) - rounds_won

    brawl_summary = {
        "mode": "4v4_street_brawl",
        "applicable": False,
        "note": "4v4 Street Brawl has no 0-9m laning phase; see brawl_rounds for round-by-round breakdown.",
        "total_rounds": len(brawl_rounds),
        "rounds_won": rounds_won,
        "rounds_lost": rounds_lost,
        "avg_round_duration_s": (
            round(mean(r["round_duration_s"] for r in brawl_rounds), 1) if brawl_rounds else 0.0
        ),
        "opening_pick_deaths_count": opening_pick_count,
        "opening_pick_rate_pct": _pct(opening_pick_count, max(1, len(brawl_rounds))),
        "target_player_damage": target_dmg,
        "team_player_damage": team_dmg,
        "target_damage_share_pct": _pct(target_dmg, team_dmg),
        "avg_ttk_s": round(mean(target_all_ttks), 2) if target_all_ttks else None,
    }

    economy_snapshots: list[dict[str, Any]] = []
    for st in target_stats:
        economy_snapshots.append(
            {
                "label": f"{int(st.get('time_stamp_s') or 0) // 60}m",
                "time_stamp_s": int(st.get("time_stamp_s") or 0),
                "net_worth": int(st.get("net_worth") or 0),
                "kills": int(st.get("kills") or 0),
                "deaths": int(st.get("deaths") or 0),
                "assists": int(st.get("assists") or 0),
                "player_damage": int(st.get("player_damage") or 0),
                "player_damage_taken": int(st.get("player_damage_taken") or 0),
            }
        )

    return brawl_summary, brawl_rounds, economy_snapshots


def _identify_meta_leaks(
    game_mode: int,
    target_player: dict[str, Any],
    lane_summary: dict[str, Any],
    brawl_rounds: list[dict[str, Any]],
    build_audit: dict[str, Any],
    enemy_damage_profile: dict[str, Any],
) -> list[dict[str, Any]]:
    leaks: list[dict[str, Any]] = []

    deaths_per_10m = float(target_player.get("deaths_per_10m") or 0.0)
    if deaths_per_10m >= 2.2 and game_mode == GAME_MODE_STANDARD:
        leaks.append(
            {
                "id": "high_death_rate",
                "severity": "high" if deaths_per_10m >= 3.0 else "medium",
                "category": "survivability",
                "title": "Elevated death rate in 6v6 Standard",
                "metric": f"{deaths_per_10m:.2f} deaths/10m ({target_player['deaths']} deaths, {int(target_player.get('total_death_duration_s', 0))}s dead)",
                "detail": "Review death windows for over-extensions, unspent souls, and missed active/escape cooldowns.",
            }
        )

    if game_mode == GAME_MODE_STANDARD:
        nw_diff = float(lane_summary.get("lane_net_worth_diff_9m") or 0.0)
        wave_souls_9m = int(lane_summary.get("wave_souls_9m") or 0)
        if nw_diff <= -600:
            leaks.append(
                {
                    "id": "lane_deficit_9m",
                    "severity": "high" if nw_diff <= -1200 else "medium",
                    "category": "laning",
                    "title": "9-minute laning net-worth deficit",
                    "metric": f"{nw_diff:+.0f} souls vs lane opponent avg ({lane_summary.get('net_worth_9m', 0)} vs {lane_summary.get('avg_opponent_net_worth_9m', 0):.0f})",
                    "detail": (
                        f"0-9m wave souls={wave_souls_9m:,} "
                        f"(ground {int(lane_summary.get('gold_lane_creep_9m') or 0):,} + "
                        f"air orbs {int(lane_summary.get('gold_lane_creep_orbs_9m') or 0):,}), "
                        f"orb-deny swing={int(lane_summary.get('net_orb_deny_swing_9m') or 0):+d} "
                        f"(lane {int(lane_summary.get('team_denies_9m') or 0)} vs enemy {int(lane_summary.get('opponent_denies_9m') or 0)})."
                    ),
                }
            )

        ally_wave_diff = lane_summary.get("wave_souls_diff_vs_ally_9m")
        opp_wave_diff = lane_summary.get("wave_souls_diff_vs_opponent_9m")
        if wave_souls_9m > 0 and (
            (ally_wave_diff is not None and float(ally_wave_diff) <= -650.0)
            or (ally_wave_diff is None and opp_wave_diff is not None and float(opp_wave_diff) <= -650.0)
        ):
            if ally_wave_diff is not None and float(ally_wave_diff) <= -650.0:
                avg_ally_wave = float(lane_summary.get("avg_ally_wave_souls_9m") or 0.0)
                wave_metric = (
                    f"{wave_souls_9m:,} wave souls vs {avg_ally_wave:.0f} duo partner "
                    f"({float(ally_wave_diff):+.0f} souls at 9m)"
                )
            else:
                avg_opp_wave = float(lane_summary.get("avg_opponent_wave_souls_9m") or 0.0)
                wave_metric = (
                    f"{wave_souls_9m:,} wave souls vs {avg_opp_wave:.0f} lane opponent avg "
                    f"({float(opp_wave_diff):+.0f} souls at 9m)"
                )
            leaks.append(
                {
                    "id": "low_lane_wave_soul_capture",
                    "severity": "medium",
                    "category": "laning",
                    "title": "Missed 0–9m wave & ground-orb soul capture",
                    "metric": wave_metric,
                    "detail": "Trooper souls require staying within ~42m on death and stepping within ~18m of ground orbs before expiry—avoid backing or dying as waves crash.",
                }
            )

        opp_denies = int(lane_summary.get("opponent_denies_9m") or 0)
        team_denies = int(lane_summary.get("team_denies_9m") or 0)
        net_swing = int(lane_summary.get("net_orb_deny_swing_9m") or 0)
        if lane_summary.get("lane_opponents") and opp_denies >= 6 and net_swing <= -4:
            leaks.append(
                {
                    "id": "negative_lane_orb_deny_swing",
                    "severity": "medium",
                    "category": "laning",
                    "title": "Enemy duo won 0–9m floating-orb deny war",
                    "metric": f"{net_swing:+d} net orb swing (your lane {team_denies} denies vs enemy {opp_denies})",
                    "detail": "Against active enemy deniers, shoot your own green floating orbs early instead of waiting for auto-pop, or melee-finish close troopers to skip spawning floating orbs.",
                }
            )

        obj_info = lane_summary.get("objectives") or {}
        if obj_info.get("team_boss_damage_total", 0) > 10000 and float(obj_info.get("boss_damage_share_pct", 0.0)) < 10.0:
            leaks.append(
                {
                    "id": "low_objective_damage",
                    "severity": "low",
                    "category": "macro",
                    "title": "Low objective/structure damage share",
                    "metric": f"{obj_info.get('boss_damage_share_pct', 0.0):.1f}% of team boss/objective damage ({obj_info.get('boss_damage_total', 0)})",
                    "detail": "Convert won skirmishes into Guardian/Walker pressure instead of resetting early.",
                }
            )
    elif game_mode == GAME_MODE_STREET_BRAWL:
        opening_picks = int(lane_summary.get("opening_pick_deaths_count") or 0)
        total_rounds = len(brawl_rounds)
        if opening_picks >= 2 or (total_rounds > 0 and opening_picks / total_rounds >= 0.4):
            leaks.append(
                {
                    "id": "brawl_opening_picks",
                    "severity": "high",
                    "category": "positioning",
                    "title": "Frequent opening-pick deaths in Street Brawl",
                    "metric": f"First death on team in {opening_picks}/{total_rounds} rounds",
                    "detail": "Avoid face-checking or committing before teammates establish crossfire in Brawl openers.",
                }
            )
        avg_ttk = lane_summary.get("avg_ttk_s")
        if avg_ttk is not None and float(avg_ttk) < 7.0:
            leaks.append(
                {
                    "id": "brawl_fast_ttk",
                    "severity": "medium",
                    "category": "survivability",
                    "title": "Fast burst deaths in Street Brawl",
                    "metric": f"Average death TTK {float(avg_ttk):.1f}s across {target_player['deaths']} deaths",
                    "detail": "Draft defensive counter-items earlier when enemy burst damage spikes.",
                }
            )

    for idx, note in enumerate(build_audit.get("defense_audit_notes") or []):
        leaks.append(
            {
                "id": f"defense_audit_{idx + 1}",
                "severity": "medium",
                "category": "itemization",
                "title": "Defensive itemization mismatch vs enemy damage profile",
                "metric": f"Enemy mix: {enemy_damage_profile.get('weapon_vs_spirit_pct', {}).get('weapon', 0):.0f}% Weapon / {enemy_damage_profile.get('weapon_vs_spirit_pct', {}).get('spirit', 0):.0f}% Spirit",
                "detail": note,
            }
        )

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    leaks.sort(key=lambda lk: severity_rank.get(lk["severity"], 3))
    return leaks


def _tier_span_from_badges(badges: list[int]) -> tuple[int, int]:
    tiers = sorted({int(b) // 10 for b in badges if int(b) > 0})
    if not tiers:
        return (21, 46)
    lo_tier = max(1, tiers[0])
    hi_tier = min(11, tiers[-1])
    if lo_tier == hi_tier:
        lo_tier = max(1, lo_tier - 1)
        hi_tier = min(11, hi_tier + 1)
    return (lo_tier * 10 + 1, hi_tier * 10 + 6)


def infer_lobby_rank_bracket(
    match_info: dict[str, Any],
    player_ranks: dict[int, dict[str, Any]] | None,
    ranks_by_tier: dict[int, str] | None = None,
    roster_by_account: dict[int, PlayerRosterEntry] | None = None,
) -> dict[str, Any]:
    """Infer lobby MMR bracket from match team badges or visible ranked peers."""
    tiers = ranks_by_tier or DEFAULT_RANKS_BY_TIER
    avg_b0 = int(match_info.get("average_badge_team0") or 0)
    avg_b1 = int(match_info.get("average_badge_team1") or 0)

    ranked_peers: list[dict[str, Any]] = []
    for p in match_info.get("players") or []:
        if not isinstance(p, dict):
            continue
        acc = int(p.get("account_id") or 0)
        rec = (player_ranks or {}).get(acc) or {}
        badge = int(rec.get("badge") or 0)
        if badge <= 0:
            rk = int(rec.get("rank") or 0)
            sr = int(rec.get("subrank") or 0)
            if rk > 0:
                badge = rk * 10 + sr
        if badge > 0:
            entry = (roster_by_account or {}).get(acc)
            ranked_peers.append(
                {
                    "account_id": acc,
                    "hero_name": entry.hero_name if entry else f"Hero {p.get('hero_id', 0)}",
                    "team": int(p.get("team") or 0),
                    "badge": badge,
                    "rank_name": format_rank_badge(badge, tiers),
                }
            )
    ranked_peers.sort(key=lambda r: r["badge"], reverse=True)

    team_badges = [b for b in (avg_b0, avg_b1) if b > 0]
    if team_badges:
        med_badge = median_rank_badge(team_badges)
        min_b, max_b = _tier_span_from_badges(team_badges)
        bracket_label = (
            f"{format_rank_badge(min_b, tiers)} – {format_rank_badge(max_b, tiers)} "
            f"(Lobby Avg {format_rank_badge(med_badge, tiers)})"
        )
        source = "match_average_badge"
    elif ranked_peers:
        peer_badges = [r["badge"] for r in ranked_peers]
        med_badge = median_rank_badge(peer_badges)
        min_b, max_b = _tier_span_from_badges(peer_badges)
        lo_peer = format_rank_badge(min(peer_badges), tiers)
        hi_peer = format_rank_badge(max(peer_badges), tiers)
        med_str = format_rank_badge(med_badge, tiers)
        span_txt = f"{lo_peer} – {hi_peer}" if lo_peer != hi_peer else lo_peer
        bracket_label = f"{span_txt} (Median {med_str}; {len(ranked_peers)} ranked peers)"
        source = "lobby_peer_ranks"
    else:
        med_badge = 33
        min_b, max_b = (21, 46)
        bracket_label = (
            f"{format_rank_badge(min_b, tiers)} – {format_rank_badge(max_b, tiers)} "
            "(Default Unranked Peer Bracket)"
        )
        source = "fallback_unranked_bracket"

    return {
        "min_badge": min_b,
        "max_badge": max_b,
        "median_badge": med_badge,
        "median_rank_name": format_rank_badge(med_badge, tiers),
        "bracket_label": bracket_label,
        "bracket_source": source,
        "average_badge_team0": avg_b0,
        "average_badge_team1": avg_b1,
        "ranked_peers_count": len(ranked_peers),
        "lobby_size": len(match_info.get("players") or []),
        "ranked_peers": ranked_peers,
    }


def _extract_player_lobby_metrics(
    player_raw: dict[str, Any],
    duration_min: float,
    game_mode: int,
) -> dict[str, float]:
    stats = player_raw.get("stats") or []
    end_stat = stats[-1] if stats else {}
    kills = float(player_raw.get("kills") or end_stat.get("kills") or 0)
    deaths = float(player_raw.get("deaths") or end_stat.get("deaths") or 0)
    assists = float(player_raw.get("assists") or end_stat.get("assists") or 0)
    net_worth = float(player_raw.get("net_worth") or end_stat.get("net_worth") or 0)
    last_hits = float(player_raw.get("last_hits") or end_stat.get("creep_kills") or 0)
    denies = float(player_raw.get("denies") or end_stat.get("denies") or 0)
    player_damage = float(end_stat.get("player_damage") or 0)
    boss_damage = float(end_stat.get("boss_damage") or 0)
    player_healing = float(end_stat.get("player_healing") or 0)
    shots_hit = float(end_stat.get("shots_hit") or 0)
    shots_missed = float(end_stat.get("shots_missed") or 0)
    hero_bullets = float(end_stat.get("hero_bullets_hit") or 0)
    hero_crits = float(end_stat.get("hero_bullets_hit_crit") or 0)

    row: dict[str, float] = {
        "souls_per_min": round(net_worth / duration_min, 1),
        "net_worth": net_worth,
        "hero_damage_per_min": round(player_damage / duration_min, 1),
        "boss_damage": boss_damage,
        "player_healing": player_healing,
        "kda": round((kills + assists) / max(1.0, deaths), 2),
        "deaths_per_10m": round(deaths / (duration_min / 10.0), 2),
        "shot_accuracy_pct": _pct(shots_hit, shots_hit + shots_missed),
        "crit_rate_pct": _pct(hero_crits, hero_bullets),
    }
    if game_mode == GAME_MODE_STANDARD:
        st9 = _stat_at_or_before(stats, 540.0) or {}
        row["last_hits"] = last_hits
        row["denies"] = denies
        row["net_worth_9m"] = float(st9.get("net_worth") or 0)
        row["wave_souls_9m"] = float(
            int(st9.get("gold_lane_creep") or 0) + int(st9.get("gold_lane_creep_orbs") or 0)
        )
        row["last_hits_9m"] = float(st9.get("creep_kills") or 0)
        row["denies_9m"] = float(st9.get("denies") or 0)
    return row


def _benchmark_verdict(rank: int, total: int, delta_oriented_pct: float) -> str:
    if total <= 1:
        return "ON PAR"
    pct_pos = (rank - 1) / max(1, total - 1)
    if pct_pos <= 0.25 and delta_oriented_pct >= 5.0:
        return "TOP 25%"
    if delta_oriented_pct >= 8.0 or pct_pos <= 0.35:
        return "ABOVE AVG"
    if pct_pos >= 0.75 and delta_oriented_pct <= -5.0:
        return "BOTTOM 25%"
    if delta_oriented_pct <= -8.0:
        return "BELOW AVG"
    return "ON PAR"


def _compute_lobby_benchmarks(
    match_info: dict[str, Any],
    target_account_id: int,
    target_team: int,
    duration_min: float,
    game_mode: int,
    player_ranks: dict[int, dict[str, Any]] | None,
    ranks_by_tier: dict[int, str],
    roster_by_account: dict[int, PlayerRosterEntry],
) -> dict[str, Any]:
    players = [p for p in (match_info.get("players") or []) if isinstance(p, dict)]
    bracket_info = infer_lobby_rank_bracket(
        match_info, player_ranks, ranks_by_tier, roster_by_account
    )
    if not players:
        return {**bracket_info, "metrics": {}, "metric_order": []}

    per_player: list[tuple[int, int, dict[str, float]]] = []
    target_metrics: dict[str, float] | None = None
    for p in players:
        acc = int(p.get("account_id") or 0)
        pteam = int(p.get("team") or 0)
        mvals = _extract_player_lobby_metrics(p, duration_min, game_mode)
        per_player.append((acc, pteam, mvals))
        if acc == int(target_account_id):
            target_metrics = mvals

    if target_metrics is None:
        return {**bracket_info, "metrics": {}, "metric_order": []}

    metric_specs: list[tuple[str, str, bool]] = [
        ("souls_per_min", "Souls / Min", True),
        ("hero_damage_per_min", "Hero Damage / Min", True),
        ("boss_damage", "Objective Damage", True),
        ("deaths_per_10m", "Deaths / 10m", False),
        ("kda", "KDA Ratio", True),
        ("shot_accuracy_pct", "Gun Accuracy %", True),
        ("crit_rate_pct", "Headshot / Crit %", True),
    ]
    if game_mode == GAME_MODE_STANDARD:
        metric_specs.extend(
            [
                ("net_worth_9m", "0–9m Lane Net Worth", True),
                ("wave_souls_9m", "0–9m Wave Souls", True),
                ("denies_9m", "0–9m Lane Denies", True),
                ("denies", "Total Denies", True),
            ]
        )

    n_players = len(per_player)
    metrics_out: dict[str, dict[str, Any]] = {}
    for key, label, higher_is_better in metric_specs:
        t_val = float(target_metrics.get(key, 0.0))
        all_vals = [float(mv.get(key, 0.0)) for _, _, mv in per_player]
        other_vals = [float(mv.get(key, 0.0)) for acc, _, mv in per_player if acc != int(target_account_id)]
        ally_vals = [float(mv.get(key, 0.0)) for _, tm, mv in per_player if tm == target_team]
        enemy_vals = [float(mv.get(key, 0.0)) for _, tm, mv in per_player if tm != target_team]

        lobby_avg = mean(all_vals) if all_vals else 0.0
        other_avg = mean(other_vals) if other_vals else lobby_avg
        lobby_med = float(median(all_vals)) if all_vals else 0.0
        ally_avg = mean(ally_vals) if ally_vals else lobby_avg
        enemy_avg = mean(enemy_vals) if enemy_vals else lobby_avg

        if higher_is_better:
            better_count = sum(1 for v in all_vals if v > t_val + 1e-9)
        else:
            better_count = sum(1 for v in all_vals if v < t_val - 1e-9)
        rank = better_count + 1

        raw_delta_pct = round(((t_val - lobby_avg) / lobby_avg) * 100.0, 1) if abs(lobby_avg) > 1e-9 else 0.0
        oriented_delta = raw_delta_pct if higher_is_better else -raw_delta_pct

        metrics_out[key] = {
            "key": key,
            "label": label,
            "higher_is_better": higher_is_better,
            "target_value": round(t_val, 2),
            "lobby_avg": round(lobby_avg, 2),
            "other_players_avg": round(other_avg, 2),
            "lobby_median": round(lobby_med, 2),
            "ally_avg": round(ally_avg, 2),
            "enemy_avg": round(enemy_avg, 2),
            "delta_vs_lobby_pct": raw_delta_pct,
            "rank": rank,
            "lobby_size": n_players,
            "verdict": _benchmark_verdict(rank, n_players, oriented_delta),
        }

    return {
        **bracket_info,
        "metrics": metrics_out,
        "metric_order": [spec[0] for spec in metric_specs],
    }


def _compute_rank_benchmarks(
    target_player: dict[str, Any],
    duration_s: float,
    game_mode: int,
    rank_hero_benchmark: dict[str, Any] | None,
    lobby_benchmarks: dict[str, Any],
    ranks_by_tier: dict[int, str],
) -> dict[str, Any]:
    if not isinstance(rank_hero_benchmark, dict) or not rank_hero_benchmark.get("matches"):
        return {}

    min_b = rank_hero_benchmark.get("min_badge")
    max_b = rank_hero_benchmark.get("max_badge")
    if min_b and max_b:
        bracket_str = f"{format_rank_badge(min_b, ranks_by_tier)} – {format_rank_badge(max_b, ranks_by_tier)}"
    else:
        bracket_str = "All Ranks"

    dur_win = rank_hero_benchmark.get("duration_window_s")
    if isinstance(dur_win, (list, tuple)) and len(dur_win) == 2:
        dur_label = f"{int(dur_win[0]) // 60}–{int(dur_win[1]) // 60}m duration-matched"
    else:
        dur_label = "all durations"

    duration_min = max(duration_s / 60.0, 1e-6)
    avg_nw = float(rank_hero_benchmark.get("avg_net_worth") or 0.0)
    avg_dmg = float(rank_hero_benchmark.get("avg_player_damage") or 0.0)

    specs: list[tuple[str, str, float, float, bool]] = [
        ("net_worth", "Net Worth", float(target_player.get("net_worth") or 0.0), avg_nw, True),
        ("kills", "Kills", float(target_player.get("kills") or 0.0), float(rank_hero_benchmark.get("avg_kills") or 0.0), True),
        ("deaths", "Deaths", float(target_player.get("deaths") or 0.0), float(rank_hero_benchmark.get("avg_deaths") or 0.0), False),
        ("assists", "Assists", float(target_player.get("assists") or 0.0), float(rank_hero_benchmark.get("avg_assists") or 0.0), True),
        ("kda", "KDA Ratio", float(target_player.get("kda") or 0.0), float(rank_hero_benchmark.get("avg_kda") or 0.0), True),
        ("player_damage", "Hero Damage", float(target_player.get("player_damage") or 0.0), avg_dmg, True),
        ("boss_damage", "Objective Damage", float(target_player.get("boss_damage") or 0.0), float(rank_hero_benchmark.get("avg_boss_damage") or 0.0), True),
        ("shot_accuracy_pct", "Gun Accuracy %", float(target_player.get("shot_accuracy_pct") or 0.0), float(rank_hero_benchmark.get("avg_accuracy_pct") or 0.0), True),
    ]
    if game_mode == GAME_MODE_STANDARD:
        specs.extend(
            [
                ("last_hits", "Last Hits", float(target_player.get("last_hits") or 0.0), float(rank_hero_benchmark.get("avg_last_hits") or 0.0), True),
                ("denies", "Denies", float(target_player.get("denies") or 0.0), float(rank_hero_benchmark.get("avg_denies") or 0.0), True),
            ]
        )

    metrics: dict[str, dict[str, Any]] = {}
    for key, label, t_val, r_avg, higher_is_better in specs:
        delta_pct = round(((t_val - r_avg) / r_avg) * 100.0, 1) if abs(r_avg) > 1e-9 else 0.0
        oriented = delta_pct if higher_is_better else -delta_pct
        if oriented >= 10.0:
            verdict = "ABOVE RANK AVG"
        elif oriented <= -10.0:
            verdict = "BELOW RANK AVG"
        else:
            verdict = "ON PAR"
        metrics[key] = {
            "key": key,
            "label": label,
            "higher_is_better": higher_is_better,
            "target_value": round(t_val, 2),
            "rank_avg": round(r_avg, 2),
            "delta_vs_rank_pct": delta_pct,
            "verdict": verdict,
        }

    return {
        "hero_id": int(rank_hero_benchmark.get("hero_id") or target_player.get("hero_id") or 0),
        "hero_name": str(target_player.get("hero_name") or ""),
        "matches": int(rank_hero_benchmark.get("matches") or 0),
        "hero_winrate_pct": float(rank_hero_benchmark.get("winrate_pct") or 0.0),
        "bracket_label": bracket_str,
        "bracket_source": str(lobby_benchmarks.get("bracket_source") or "rank_bracket"),
        "duration_label": dur_label,
        "duration_window_s": dur_win,
        "implied_souls_per_min": round(avg_nw / duration_min, 1) if dur_win else None,
        "metrics": metrics,
        "metric_order": [s[0] for s in specs],
    }


def analyze_meta(
    metadata: dict[str, Any],
    assets: dict[str, Any],
    patch_analytics: dict[str, Any] | None = None,
    account_id: int = DEFAULT_ACCOUNT_ID,
    *,
    player_ranks: dict[int, dict[str, Any]] | None = None,
    rank_hero_benchmark: dict[str, Any] | None = None,
    steam_profiles: dict[int, dict[str, Any]] | None = None,
) -> MetaForensicsSummary:
    """Analyze `.meta` match metadata for 6v6 Standard or 4v4 Street Brawl."""
    match_info = metadata.get("match_info", metadata) if isinstance(metadata, dict) else {}
    match_id = int(match_info.get("match_id") or 0)
    raw_rounds = match_info.get("street_brawl_rounds") or []
    players = match_info.get("players") or []

    game_mode = int(match_info.get("game_mode") or (GAME_MODE_STREET_BRAWL if raw_rounds else GAME_MODE_STANDARD))
    duration_s = float(match_info.get("duration_s") or 0.0)
    duration_min = max(duration_s / 60.0, 1e-6)

    target_raw: dict[str, Any] | None = None
    for p in players:
        if int(p.get("account_id", -1)) == int(account_id):
            target_raw = p
            break
    if target_raw is None:
        avail = [p.get("account_id") for p in players]
        raise ValueError(f"Account {account_id} not found in match {match_id} players: {avail}")

    won = _resolve_match_won(match_info, target_raw)
    target_team = int(target_raw.get("team") or 0)
    target_slot = int(target_raw.get("player_slot") or 0)
    target_hero_id = int(target_raw.get("hero_id") or 0)

    ranks_by_tier = (assets or {}).get("ranks_by_tier") or DEFAULT_RANKS_BY_TIER
    roster: list[PlayerRosterEntry] = []
    roster_by_slot: dict[int, PlayerRosterEntry] = {}
    roster_by_account: dict[int, PlayerRosterEntry] = {}
    enemy_hero_ids: list[int] = []
    for p in players:
        acc = int(p.get("account_id") or 0)
        hid = int(p.get("hero_id") or 0)
        pslot = int(p.get("player_slot") or 0)
        pteam = int(p.get("team") or 0)
        is_target = acc == int(account_id)
        steam_name = ((steam_profiles or {}).get(acc) or {}).get("personaname")
        pname = str(
            p.get("name")
            or steam_name
            or f"Player {acc}"
        )
        pr_rec = (player_ranks or {}).get(acc) or {}
        r_badge = int(pr_rec.get("badge") or 0)
        if r_badge <= 0 and int(pr_rec.get("rank") or 0) > 0:
            r_badge = int(pr_rec["rank"]) * 10 + int(pr_rec.get("subrank") or 0)
        r_name = format_rank_badge(r_badge, ranks_by_tier) if r_badge > 0 else ""
        entry = PlayerRosterEntry(
            account_id=acc,
            steam_id64=account_to_steam64(acc),
            name=pname,
            team=pteam,
            hero_id=hid,
            hero_name=_hero_name(assets, hid),
            player_slot=pslot,
            is_target=is_target,
            rank_badge=r_badge,
            rank_name=r_name,
        )
        roster.append(entry)
        roster_by_slot[pslot] = entry
        roster_by_account[acc] = entry
        if pteam != target_team:
            enemy_hero_ids.append(hid)

    # Target player aggregate summary
    target_stats = target_raw.get("stats") or []
    end_stat = target_stats[-1] if target_stats else {}
    kills = int(target_raw.get("kills") or end_stat.get("kills") or 0)
    deaths = int(target_raw.get("deaths") or end_stat.get("deaths") or 0)
    assists = int(target_raw.get("assists") or end_stat.get("assists") or 0)
    net_worth = int(target_raw.get("net_worth") or end_stat.get("net_worth") or 0)
    last_hits = int(target_raw.get("last_hits") or end_stat.get("creep_kills") or 0)
    denies = int(target_raw.get("denies") or end_stat.get("denies") or 0)
    shots_hit = int(end_stat.get("shots_hit") or 0)
    shots_missed = int(end_stat.get("shots_missed") or 0)
    hero_bullets = int(end_stat.get("hero_bullets_hit") or 0)
    hero_crits = int(end_stat.get("hero_bullets_hit_crit") or 0)

    death_details = target_raw.get("death_details") or []
    valid_ttks = [
        float(d.get("time_to_kill_s") or 0.0)
        for d in death_details
        if float(d.get("time_to_kill_s") or 0.0) > 0
    ]
    total_death_dur_s = sum(float(d.get("death_duration_s") or 0.0) for d in death_details)

    target_player = {
        "account_id": int(account_id),
        "steam_id64": account_to_steam64(int(account_id)),
        "name": roster_by_slot[target_slot].name if target_slot in roster_by_slot else str(account_id),
        "player_slot": target_slot,
        "team": target_team,
        "hero_id": target_hero_id,
        "hero_name": _hero_name(assets, target_hero_id),
        "assigned_lane": target_raw.get("assigned_lane"),
        "level": int(target_raw.get("level") or end_stat.get("level") or 0),
        "kills": kills,
        "deaths": deaths,
        "assists": assists,
        "kda": round((kills + assists) / max(1, deaths), 2),
        "net_worth": net_worth,
        "net_worth_per_min": round(net_worth / duration_min, 1),
        "last_hits": last_hits,
        "denies": denies,
        "deny_ratio": round(_safe_div(denies, last_hits + denies), 3),
        "deaths_per_10m": round(deaths / (duration_min / 10.0), 2),
        "player_damage": int(end_stat.get("player_damage") or 0),
        "player_damage_taken": int(end_stat.get("player_damage_taken") or 0),
        "boss_damage": int(end_stat.get("boss_damage") or 0),
        "creep_damage": int(end_stat.get("creep_damage") or 0),
        "neutral_damage": int(end_stat.get("neutral_damage") or 0),
        "damage_mitigated": int(end_stat.get("damage_mitigated") or 0),
        "player_healing": int(end_stat.get("player_healing") or 0),
        "shots_hit": shots_hit,
        "shots_missed": shots_missed,
        "shot_accuracy_pct": _pct(shots_hit, shots_hit + shots_missed),
        "hero_bullets_hit": hero_bullets,
        "hero_bullets_hit_crit": hero_crits,
        "crit_rate_pct": _pct(hero_crits, hero_bullets),
        "death_count": len(death_details) or deaths,
        "total_death_duration_s": round(total_death_dur_s, 1),
        "avg_ttk_s": round(mean(valid_ttks), 2) if valid_ttks else None,
    }

    enemy_damage_profile = _analyze_enemy_damage_profile(
        match_info, target_slot, target_team, roster_by_slot
    )

    purchased_upgrade_ids = {
        int(it.get("item_id") or 0)
        for it in (target_raw.get("items") or [])
        if (_item_info(assets, int(it.get("item_id") or 0)) or {}).get("type") == "upgrade"
    }
    patch_benchmarks = _extract_patch_benchmarks(
        patch_analytics, assets, target_hero_id, enemy_hero_ids, purchased_upgrade_ids
    )
    build_audit = _analyze_build_audit(
        target_raw, assets, enemy_damage_profile, patch_benchmarks, duration_s=duration_s
    )

    brawl_rounds: list[dict[str, Any]] = []
    if game_mode == GAME_MODE_STREET_BRAWL:
        lane_summary, brawl_rounds, economy_snapshots = _analyze_street_brawl(
            match_info, target_raw, assets, build_audit, roster_by_slot
        )
    else:
        lane_summary, economy_snapshots = _analyze_standard_lane_and_economy(
            match_info, target_raw, assets
        )

    key_leaks = _identify_meta_leaks(
        game_mode, target_player, lane_summary, brawl_rounds, build_audit, enemy_damage_profile
    )

    lobby_benchmarks = _compute_lobby_benchmarks(
        match_info,
        int(account_id),
        target_team,
        duration_min,
        game_mode,
        player_ranks,
        ranks_by_tier,
        roster_by_account,
    )
    rank_benchmarks = _compute_rank_benchmarks(
        target_player,
        duration_s,
        game_mode,
        rank_hero_benchmark,
        lobby_benchmarks,
        ranks_by_tier,
    )

    return MetaForensicsSummary(
        match_id=match_id,
        game_mode=game_mode,
        game_mode_label=_game_mode_label(game_mode),
        duration_s=duration_s,
        won=won,
        target_player=target_player,
        roster=roster,
        lane_summary=lane_summary,
        economy_snapshots=economy_snapshots,
        build_audit=build_audit,
        brawl_rounds=brawl_rounds,
        enemy_damage_profile=enemy_damage_profile,
        patch_benchmarks=patch_benchmarks,
        key_leaks=key_leaks,
        lobby_benchmarks=lobby_benchmarks,
        rank_benchmarks=rank_benchmarks,
    )


def _summarize_mode_bucket(
    matches: list[dict[str, Any]],
    assets: dict[str, Any],
    game_mode: int,
) -> dict[str, Any]:
    if not matches:
        return {
            "game_mode": game_mode,
            "game_mode_label": _game_mode_label(game_mode),
            "matches": 0,
            "wins": 0,
            "losses": 0,
            "winrate_pct": 0.0,
            "avg_duration_min": 0.0,
            "avg_kills": 0.0,
            "avg_deaths": 0.0,
            "avg_assists": 0.0,
            "avg_kda": 0.0,
            "avg_last_hits": 0.0,
            "avg_denies": 0.0,
            "avg_net_worth_per_min": 0.0,
            "avg_deaths_per_10m": 0.0,
            "heroes": [],
            "recent_matches": [],
        }

    wins = 0
    total_dur_min = 0.0
    total_k = 0
    total_d = 0
    total_a = 0
    total_lh = 0
    total_denies = 0
    nw_per_min_vals: list[float] = []
    d_per_10m_vals: list[float] = []

    hero_buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    recent_rows: list[dict[str, Any]] = []

    for m in matches:
        dur_s = max(float(m.get("match_duration_s") or m.get("duration_s") or 0.0), 1.0)
        dur_min = dur_s / 60.0
        outcome = m.get("player_match_outcome")
        if outcome is not None:
            won = int(outcome) == 1
        else:
            won = int(m.get("player_team", -1)) == int(m.get("match_result", -2))

        k = int(m.get("player_kills") or 0)
        d = int(m.get("player_deaths") or 0)
        a = int(m.get("player_assists") or 0)
        lh = int(m.get("last_hits") or 0)
        denies = int(m.get("denies") or 0)
        nw = int(m.get("net_worth") or 0)
        hid = int(m.get("hero_id") or 0)
        nw_pm = nw / dur_min
        d_p10 = d / (dur_min / 10.0)

        if won:
            wins += 1
        total_dur_min += dur_min
        total_k += k
        total_d += d
        total_a += a
        total_lh += lh
        total_denies += denies
        nw_per_min_vals.append(nw_pm)
        d_per_10m_vals.append(d_p10)

        row = {
            "match_id": int(m.get("match_id") or 0),
            "start_time": int(m.get("start_time") or 0),
            "hero_id": hid,
            "hero_name": _hero_name(assets, hid),
            "won": won,
            "duration_s": round(dur_s, 1),
            "kills": k,
            "deaths": d,
            "assists": a,
            "kda": round((k + a) / max(1, d), 2),
            "last_hits": lh,
            "denies": denies,
            "net_worth": nw,
            "net_worth_per_min": round(nw_pm, 1),
            "deaths_per_10m": round(d_p10, 2),
        }
        if game_mode == GAME_MODE_STREET_BRAWL:
            row["brawl_score_team0"] = m.get("brawl_score_team0")
            row["brawl_score_team1"] = m.get("brawl_score_team1")
            row["brawl_avg_round_time_s"] = m.get("brawl_avg_round_time_s")
        hero_buckets[hid].append(row)
        recent_rows.append(row)

    n = len(matches)
    heroes_summary: list[dict[str, Any]] = []
    for hid, rows in hero_buckets.items():
        hn = len(rows)
        hwins = sum(1 for r in rows if r["won"])
        hk = sum(r["kills"] for r in rows)
        hd = sum(r["deaths"] for r in rows)
        ha = sum(r["assists"] for r in rows)
        heroes_summary.append(
            {
                "hero_id": hid,
                "hero_name": _hero_name(assets, hid),
                "matches": hn,
                "wins": hwins,
                "losses": hn - hwins,
                "winrate_pct": _pct(hwins, hn),
                "avg_kills": round(hk / hn, 2),
                "avg_deaths": round(hd / hn, 2),
                "avg_assists": round(ha / hn, 2),
                "kda": round((hk + ha) / max(1, hd), 2),
                "avg_last_hits": round(mean(r["last_hits"] for r in rows), 1),
                "avg_denies": round(mean(r["denies"] for r in rows), 1),
                "avg_net_worth_per_min": round(mean(r["net_worth_per_min"] for r in rows), 1),
                "avg_deaths_per_10m": round(mean(r["deaths_per_10m"] for r in rows), 2),
            }
        )
    heroes_summary.sort(key=lambda h: (-h["matches"], -h["winrate_pct"], h["hero_name"]))

    summary: dict[str, Any] = {
        "game_mode": game_mode,
        "game_mode_label": _game_mode_label(game_mode),
        "matches": n,
        "wins": wins,
        "losses": n - wins,
        "winrate_pct": _pct(wins, n),
        "avg_duration_min": round(total_dur_min / n, 1),
        "avg_kills": round(total_k / n, 2),
        "avg_deaths": round(total_d / n, 2),
        "avg_assists": round(total_a / n, 2),
        "avg_kda": round((total_k + total_a) / max(1, total_d), 2),
        "avg_last_hits": round(total_lh / n, 1),
        "avg_denies": round(total_denies / n, 1),
        "avg_net_worth_per_min": round(mean(nw_per_min_vals), 1),
        "avg_deaths_per_10m": round(mean(d_per_10m_vals), 2),
        "heroes": heroes_summary,
        "recent_matches": recent_rows[:10],
    }

    if game_mode == GAME_MODE_STREET_BRAWL:
        avg_r_times = [
            float(m["brawl_avg_round_time_s"])
            for m in matches
            if m.get("brawl_avg_round_time_s") is not None
        ]
        summary["avg_brawl_round_time_s"] = round(mean(avg_r_times), 1) if avg_r_times else None

    return summary


def _identify_recurring_leaks(
    standard_bucket: dict[str, Any],
    brawl_bucket: dict[str, Any],
    standard_rows: list[dict[str, Any]],
    brawl_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    leaks: list[dict[str, Any]] = []

    if standard_bucket["matches"] > 0:
        d10 = standard_bucket["avg_deaths_per_10m"]
        if d10 >= 2.1:
            leaks.append(
                {
                    "id": "recurring_standard_deaths",
                    "game_mode": GAME_MODE_STANDARD,
                    "severity": "high" if d10 >= 2.7 else "medium",
                    "title": "High recurring death rate in 6v6 Standard",
                    "metric": f"{d10:.2f} deaths/10m across {standard_bucket['matches']} games",
                    "detail": "Deaths scale rapidly in mid/late game; prioritize map-reveal awareness and defensive active timings.",
                }
            )

        # Compare deaths/10m and NW/min in wins vs losses
        win_games = [r for r in standard_rows if r["won"]]
        loss_games = [r for r in standard_rows if not r["won"]]
        if win_games and loss_games:
            win_d10 = mean(r["deaths_per_10m"] for r in win_games)
            loss_d10 = mean(r["deaths_per_10m"] for r in loss_games)
            if loss_d10 - win_d10 >= 0.7:
                leaks.append(
                    {
                        "id": "loss_death_spike",
                        "game_mode": GAME_MODE_STANDARD,
                        "severity": "high",
                        "title": "Deaths spike sharply in 6v6 losses",
                        "metric": f"{loss_d10:.2f} deaths/10m in losses vs {win_d10:.2f} in wins (+{loss_d10 - win_d10:.2f})",
                        "detail": "When behind, avoid forcing solo skirmishes; stabilize farm and trade objectives.",
                    }
                )
            win_nw = mean(r["net_worth_per_min"] for r in win_games)
            loss_nw = mean(r["net_worth_per_min"] for r in loss_games)
            if win_nw - loss_nw >= 150.0:
                leaks.append(
                    {
                        "id": "loss_farm_dropoff",
                        "game_mode": GAME_MODE_STANDARD,
                        "severity": "medium",
                        "title": "Soul income drops steeply in 6v6 losses",
                        "metric": f"{loss_nw:.0f} souls/min in losses vs {win_nw:.0f} in wins (-{win_nw - loss_nw:.0f}/min)",
                        "detail": "Maintain side-lane waves and neutral camps while playing from behind instead of ARAM-ing.",
                    }
                )

        if standard_bucket["avg_denies"] < 6.0:
            leaks.append(
                {
                    "id": "low_denies_standard",
                    "game_mode": GAME_MODE_STANDARD,
                    "severity": "medium",
                    "title": "Low soul-orb denies in 6v6 Standard",
                    "metric": f"{standard_bucket['avg_denies']:.1f} avg denies/game (avg CS {standard_bucket['avg_last_hits']:.1f})",
                    "detail": "Contesting lane soul orbs during 0-9m creates free net-worth swings without risky kills.",
                }
            )

        for hero in standard_bucket["heroes"]:
            if hero["matches"] >= 3 and hero["winrate_pct"] < 40.0:
                leaks.append(
                    {
                        "id": f"hero_slump_{hero['hero_id']}",
                        "game_mode": GAME_MODE_STANDARD,
                        "severity": "medium",
                        "title": f"Low 6v6 winrate on {hero['hero_name']}",
                        "metric": f"{hero['wins']}-{hero['losses']} ({hero['winrate_pct']:.1f}% WR, {hero['avg_deaths_per_10m']:.2f} deaths/10m)",
                        "detail": f"Audit build order and death windows on {hero['hero_name']} or tighten hero pool.",
                    }
                )

    if brawl_bucket["matches"] > 0:
        bd10 = brawl_bucket["avg_deaths_per_10m"]
        if bd10 >= 4.0:
            leaks.append(
                {
                    "id": "recurring_brawl_deaths",
                    "game_mode": GAME_MODE_STREET_BRAWL,
                    "severity": "medium",
                    "title": "High death rate in 4v4 Street Brawl",
                    "metric": f"{bd10:.2f} deaths/10m ({brawl_bucket['avg_deaths']:.1f} avg deaths across {brawl_bucket['matches']} Brawl matches)",
                    "detail": "Prioritize early defensive drafts and avoid taking first-pick aggro in round openers.",
                }
            )
        if brawl_bucket["matches"] >= 3 and brawl_bucket["winrate_pct"] < 45.0:
            leaks.append(
                {
                    "id": "brawl_winrate_leak",
                    "game_mode": GAME_MODE_STREET_BRAWL,
                    "severity": "medium",
                    "title": "Sub-45% 4v4 Street Brawl winrate",
                    "metric": f"{brawl_bucket['wins']}-{brawl_bucket['losses']} ({brawl_bucket['winrate_pct']:.1f}% WR)",
                    "detail": "Review round-by-round draft adaptation vs enemy burst compositions.",
                }
            )

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    leaks.sort(key=lambda lk: severity_rank.get(lk["severity"], 3))
    return leaks


def analyze_player_trends(
    client: Any,
    account_id: int = DEFAULT_ACCOUNT_ID,
    limit: int = 29,
) -> dict[str, Any]:
    """Aggregate recent match history split cleanly by game_mode (6v6 Standard vs 4v4 Street Brawl)."""
    history = client.get_match_history(account_id) or []
    assets = client.get_assets() or {}

    # Sort newest first by start_time (fallback match_id), then slice to limit
    ordered = sorted(
        history,
        key=lambda m: (int(m.get("start_time") or 0), int(m.get("match_id") or 0)),
        reverse=True,
    )
    sample = ordered[: max(0, int(limit))] if limit else ordered

    by_mode: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for m in sample:
        gm = int(m.get("game_mode") or GAME_MODE_STANDARD)
        by_mode[gm].append(m)

    standard_matches = by_mode.get(GAME_MODE_STANDARD, [])
    brawl_matches = by_mode.get(GAME_MODE_STREET_BRAWL, [])
    other_modes = {
        gm: _summarize_mode_bucket(ms, assets, gm)
        for gm, ms in by_mode.items()
        if gm not in (GAME_MODE_STANDARD, GAME_MODE_STREET_BRAWL)
    }

    standard_bucket = _summarize_mode_bucket(standard_matches, assets, GAME_MODE_STANDARD)
    brawl_bucket = _summarize_mode_bucket(brawl_matches, assets, GAME_MODE_STREET_BRAWL)

    # Full computed per-match rows for leak comparisons (not truncated to 10)
    def _all_rows(matches_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for m in matches_list:
            dur_min = max(float(m.get("match_duration_s") or m.get("duration_s") or 1.0) / 60.0, 1e-6)
            outcome = m.get("player_match_outcome")
            won = (int(outcome) == 1) if outcome is not None else (int(m.get("player_team", -1)) == int(m.get("match_result", -2)))
            d = int(m.get("player_deaths") or 0)
            nw = int(m.get("net_worth") or 0)
            rows.append(
                {
                    "won": won,
                    "deaths_per_10m": d / (dur_min / 10.0),
                    "net_worth_per_min": nw / dur_min,
                }
            )
        return rows

    recurring_leaks = _identify_recurring_leaks(
        standard_bucket,
        brawl_bucket,
        _all_rows(standard_matches),
        _all_rows(brawl_matches),
    )

    total_wins = standard_bucket["wins"] + brawl_bucket["wins"] + sum(
        b["wins"] for b in other_modes.values()
    )
    total_matches = len(sample)

    lobby_and_rank_standing = _compute_trends_lobby_and_rank_standing(
        client, standard_matches, standard_bucket, assets, int(account_id)
    )

    resolved_player_name = f"Player {account_id}"
    if callable(getattr(client, "get_steam_profiles", None)):
        try:
            sp = client.get_steam_profiles([int(account_id)]) or {}
            if isinstance(sp, dict):
                rec = sp.get(int(account_id))
                if isinstance(rec, dict) and rec.get("personaname"):
                    resolved_player_name = str(rec["personaname"])
        except Exception:
            pass

    return {
        "account_id": int(account_id),
        "steam_id64": account_to_steam64(int(account_id)),
        "player_name": resolved_player_name,
        "limit": int(limit),
        "total_matches_analyzed": total_matches,
        "total_history_available": len(history),
        "overall": {
            "matches": total_matches,
            "wins": total_wins,
            "losses": total_matches - total_wins,
            "winrate_pct": _pct(total_wins, total_matches),
        },
        "modes": {
            "standard_6v6": standard_bucket,
            "street_brawl_4v4": brawl_bucket,
            "other": other_modes,
        },
        "lobby_and_rank_standing": lobby_and_rank_standing,
        "recurring_leaks": recurring_leaks,
    }


def _compute_trends_lobby_and_rank_standing(
    client: Any,
    standard_matches: list[dict[str, Any]],
    standard_bucket: dict[str, Any],
    assets: dict[str, Any],
    account_id: int,
    sample_size: int = 10,
) -> dict[str, Any]:
    """Aggregate same-lobby peer standing and rank-bracket benchmarks across recent 6v6 matches."""
    if not standard_matches or not callable(getattr(client, "get_match_metadata", None)):
        return {}

    ranks_by_tier = (assets or {}).get("ranks_by_tier") or DEFAULT_RANKS_BY_TIER
    recent_std = standard_matches[: max(1, int(sample_size))]

    match_metas: list[dict[str, Any]] = []
    all_peer_accounts: set[int] = set()
    for row in recent_std:
        mid = row.get("match_id")
        if mid is None:
            continue
        try:
            m = client.get_match_metadata(int(mid))
        except Exception:
            continue
        if not isinstance(m, dict) or not m.get("players"):
            continue
        match_metas.append(m)
        for p in m.get("players") or []:
            if isinstance(p, dict) and p.get("account_id"):
                all_peer_accounts.add(int(p["account_id"]))

    if not match_metas:
        return {}

    player_ranks: dict[int, dict[str, Any]] = {}
    if all_peer_accounts and callable(getattr(client, "get_player_ranks", None)):
        try:
            player_ranks = client.get_player_ranks(sorted(all_peer_accounts)) or {}
        except Exception:
            player_ranks = {}

    peer_badges_seen: list[int] = []
    metric_accum: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in match_metas:
        dur_min = max(float(m.get("duration_s") or 1.0) / 60.0, 1e-6)
        target_team = 0
        for p in m.get("players") or []:
            if isinstance(p, dict) and int(p.get("account_id", -1)) == int(account_id):
                target_team = int(p.get("team") or 0)
                break
        lb = _compute_lobby_benchmarks(
            m,
            int(account_id),
            target_team,
            dur_min,
            GAME_MODE_STANDARD,
            player_ranks,
            ranks_by_tier,
            {},
        )
        for rp in lb.get("ranked_peers") or []:
            if int(rp.get("badge") or 0) > 0:
                peer_badges_seen.append(int(rp["badge"]))
        for k, mv in (lb.get("metrics") or {}).items():
            metric_accum[k].append(mv)

    if peer_badges_seen:
        med_badge = median_rank_badge(peer_badges_seen)
        # Use IQR-trimmed or P20..P80 tier span so a single outlier friend doesn't distort bracket
        sorted_b = sorted(peer_badges_seen)
        lo_idx = max(0, int(len(sorted_b) * 0.15))
        hi_idx = min(len(sorted_b) - 1, int(len(sorted_b) * 0.85))
        min_b, max_b = _tier_span_from_badges([sorted_b[lo_idx], sorted_b[hi_idx]])
        inferred_label = (
            f"{format_rank_badge(min_b, ranks_by_tier)} – {format_rank_badge(max_b, ranks_by_tier)} "
            f"(Median Peer: {format_rank_badge(med_badge, ranks_by_tier)} across {len(peer_badges_seen)} ranked peers)"
        )
    else:
        med_badge = 33
        min_b, max_b = (21, 46)
        inferred_label = (
            f"{format_rank_badge(min_b, ranks_by_tier)} – {format_rank_badge(max_b, ranks_by_tier)} "
            "(Default Unranked Peer Bracket)"
        )

    avg_lobby_metrics: list[dict[str, Any]] = []
    ordered_keys = [
        "souls_per_min",
        "hero_damage_per_min",
        "boss_damage",
        "deaths_per_10m",
        "kda",
        "shot_accuracy_pct",
        "crit_rate_pct",
        "net_worth_9m",
        "wave_souls_9m",
        "denies_9m",
        "denies",
    ]
    for k in ordered_keys:
        samples = metric_accum.get(k) or []
        if not samples:
            continue
        higher = bool(samples[0].get("higher_is_better", True))
        avg_target = mean(float(s["target_value"]) for s in samples)
        avg_lobby = mean(float(s["lobby_avg"]) for s in samples)
        avg_rank = mean(float(s["rank"]) for s in samples)
        lobby_sz = int(round(mean(float(s["lobby_size"]) for s in samples)))
        delta_pct = round(((avg_target - avg_lobby) / avg_lobby) * 100.0, 1) if abs(avg_lobby) > 1e-9 else 0.0
        oriented = delta_pct if higher else -delta_pct
        avg_lobby_metrics.append(
            {
                "key": k,
                "label": samples[0]["label"],
                "higher_is_better": higher,
                "matches_sampled": len(samples),
                "avg_target_value": round(avg_target, 2),
                "avg_lobby_value": round(avg_lobby, 2),
                "avg_delta_vs_lobby_pct": delta_pct,
                "avg_lobby_rank": round(avg_rank, 1),
                "lobby_size": lobby_sz,
                "verdict": _benchmark_verdict(int(round(avg_rank)), lobby_sz, oriented),
            }
        )

    hero_rank_comparisons: list[dict[str, Any]] = []
    if callable(getattr(client, "get_hero_rank_benchmarks", None)):
        top_heroes = (standard_bucket.get("heroes") or [])[:5]
        avg_dur_s = float(standard_bucket.get("avg_duration_min") or 38.0) * 60.0
        for h in top_heroes:
            hid = int(h.get("hero_id") or 0)
            if hid <= 0:
                continue
            try:
                rb = client.get_hero_rank_benchmarks(
                    hid,
                    game_mode=GAME_MODE_STANDARD,
                    min_badge=min_b,
                    max_badge=max_b,
                    duration_s=avg_dur_s,
                )
            except Exception:
                rb = {}
            if not isinstance(rb, dict) or not rb.get("matches"):
                continue
            hero_rank_comparisons.append(
                {
                    "hero_id": hid,
                    "hero_name": h["hero_name"],
                    "user_matches": h["matches"],
                    "user_winrate_pct": h["winrate_pct"],
                    "rank_winrate_pct": rb["winrate_pct"],
                    "user_kda": h.get("kda", h.get("avg_kda", 0.0)),
                    "rank_kda": rb["avg_kda"],
                    "user_deaths": h["avg_deaths"],
                    "rank_deaths": rb["avg_deaths"],
                    "user_last_hits": h["avg_last_hits"],
                    "rank_last_hits": rb["avg_last_hits"],
                    "user_denies": h["avg_denies"],
                    "rank_denies": rb["avg_denies"],
                    "rank_matches_sample": rb["matches"],
                }
            )

    return {
        "matches_sampled": len(match_metas),
        "ranked_peers_observed": len(peer_badges_seen),
        "median_peer_badge": med_badge,
        "median_peer_rank": format_rank_badge(med_badge, ranks_by_tier),
        "bracket_min_badge": min_b,
        "bracket_max_badge": max_b,
        "inferred_bracket_label": inferred_label,
        "avg_lobby_metrics": avg_lobby_metrics,
        "hero_rank_comparisons": hero_rank_comparisons,
    }
