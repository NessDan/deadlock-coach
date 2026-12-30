"""LLM coaching digest builder, token budget auditor, and trends formatter."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any, Sequence

from PIL import Image

from deadlock.contracts import (
    FightWindowTelemetry,
    KeyMoment,
    MatchForensicsReport,
    PlayerActorSnapshot,
    PlayerRosterEntry,
    minimap_uv,
)

# Gemini 3/4 vision token accounting constants
TILE_SIZE_PX = 768
TOKENS_PER_TILE = 258
HIGH_RES_SHEET_TOKENS = 1290
SMALL_STRIP_TOKENS = 258

TARGET_BUDGET_MIN_TOKENS = 15_000
TARGET_BUDGET_MAX_TOKENS = 25_000
LEAN_BUDGET_FLOOR_TOKENS = 10_000

UNSPENT_SOULS_WARN = 1600
UNSPENT_SOULS_CRIT = 3200
MINIMAP_WARN_THRESHOLD_S = 4.0

_GAME_MODE_LABELS = {1: "6v6 Standard", 4: "4v4 Street Brawl"}


def estimate_text_tokens(markdown: str) -> int:
    """Estimate LLM text tokens using the standard 4-chars-per-token rule."""
    return max(1, round(len(markdown) / 4))


def _classify_image_kind(path: Path, width: int, height: int) -> tuple[str, int]:
    """Classify an image as a small strip (258 tok) or full contact sheet (1290 tok)."""
    name_lower = path.name.lower()
    if "strip" in name_lower:
        return ("strip", SMALL_STRIP_TOKENS)
    if width <= TILE_SIZE_PX and height <= TILE_SIZE_PX:
        return ("strip", SMALL_STRIP_TOKENS)
    if width * height <= TILE_SIZE_PX * TILE_SIZE_PX and min(width, height) <= 450:
        return ("strip", SMALL_STRIP_TOKENS)
    return ("sheet", HIGH_RES_SHEET_TOKENS)


def estimate_image_tokens(image_paths: Sequence[Path | str]) -> dict[str, Any]:
    """Inspect PNG dimensions with Pillow and compute transparent token estimates.

    Reports BOTH:
    - Gemini 3/4 high-res contact-sheet / small-strip estimate (1290 per sheet, 258 per strip)
    - Exact 768x768 tile-based estimate: ceil(w / 768) * ceil(h / 768) * 258
    """
    images: list[dict[str, Any]] = []
    total_tiles = 0
    total_tile_tokens = 0
    total_high_res_tokens = 0
    existing_count = 0

    for raw_path in image_paths:
        path = Path(raw_path)
        if not path.exists():
            images.append(
                {
                    "path": str(path),
                    "filename": path.name,
                    "exists": False,
                    "width": 0,
                    "height": 0,
                    "bytes": 0,
                    "kind": "missing",
                    "tiles_x": 0,
                    "tiles_y": 0,
                    "tiles": 0,
                    "tile_tokens": 0,
                    "high_res_tokens": 0,
                }
            )
            continue

        with Image.open(path) as img:
            width, height = img.size

        file_bytes = path.stat().st_size
        tiles_x = max(1, math.ceil(width / TILE_SIZE_PX))
        tiles_y = max(1, math.ceil(height / TILE_SIZE_PX))
        tiles = tiles_x * tiles_y
        tile_tokens = tiles * TOKENS_PER_TILE
        kind, high_res_tokens = _classify_image_kind(path, width, height)

        existing_count += 1
        total_tiles += tiles
        total_tile_tokens += tile_tokens
        total_high_res_tokens += high_res_tokens

        images.append(
            {
                "path": str(path),
                "filename": path.name,
                "exists": True,
                "width": width,
                "height": height,
                "bytes": file_bytes,
                "kind": kind,
                "tiles_x": tiles_x,
                "tiles_y": tiles_y,
                "tiles": tiles,
                "tile_tokens": tile_tokens,
                "high_res_tokens": high_res_tokens,
            }
        )

    return {
        "images": images,
        "count": len(images),
        "existing_count": existing_count,
        "total_tiles": total_tiles,
        "total_tile_tokens": total_tile_tokens,
        "total_high_res_tokens": total_high_res_tokens,
        "total_tokens": total_high_res_tokens,
    }


def _fmt_time(seconds: float | int | None) -> str:
    if seconds is None:
        return "—"
    total = max(0, int(round(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _fmt_signed_time(seconds: float | int | None) -> str:
    if seconds is None:
        return "—"
    val = float(seconds)
    sign = "-" if val < 0 else "+"
    return f"{sign}{abs(val):.1f}s"


def _fmt_int(value: Any, default: str = "—") -> str:
    if value is None or isinstance(value, (bool, list, dict)):
        return default
    try:
        return f"{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return default


def _fmt_signed_int(value: Any, default: str = "—") -> str:
    if value is None or isinstance(value, (bool, list, dict)):
        return default
    try:
        return f"{int(round(float(value))):+,}"
    except (TypeError, ValueError):
        return default


def _fmt_float(value: Any, digits: int = 1, suffix: str = "", default: str = "—") -> str:
    if value is None or isinstance(value, (bool, list, dict)):
        return default
    try:
        return f"{float(value):.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return default


def _fmt_pct_100(value: Any, digits: int = 1, default: str = "—") -> str:
    """Format a percentage already scaled to 0..100."""
    if value is None or isinstance(value, (bool, list, dict)):
        return default
    try:
        return f"{float(value):.{digits}f}%"
    except (TypeError, ValueError):
        return default


def _fmt_pct_auto(value: Any, digits: int = 1, default: str = "—") -> str:
    """Format a percentage that may be passed as a 0..1 ratio OR 0..100 percent."""
    if value is None or isinstance(value, (bool, list, dict)):
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if 0.0 < abs(v) <= 1.0:
        v *= 100.0
    return f"{v:.{digits}f}%"


def _first(mapping: dict[str, Any] | None, *keys: Any, default: Any = None) -> Any:
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _severity_to_score(val: Any, default: float = 72.0) -> float:
    if val is None:
        return default
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("critical", "crit"):
            return 90.0
        if low == "high":
            return 83.0
        if low in ("medium", "med", "warn", "warning"):
            return 74.0
        if low == "low":
            return 64.0
    try:
        return min(95.0, max(55.0, float(val)))
    except (TypeError, ValueError):
        return default


def _team_label(team: int | None) -> str:
    if team in (0, 2):
        return f"Amber ({team})"
    if team in (1, 3):
        return f"Sapphire ({team})"
    return f"Team {team}" if team is not None else "—"


def _budget_status(total_tokens: int) -> str:
    if TARGET_BUDGET_MIN_TOKENS <= total_tokens <= TARGET_BUDGET_MAX_TOKENS:
        return "WITHIN TARGET (15k-25k tokens/game)"
    if LEAN_BUDGET_FLOOR_TOKENS <= total_tokens < TARGET_BUDGET_MIN_TOKENS:
        return "LEAN / OPTIMAL (10k-15k; headroom for video sheets within 25k)"
    if total_tokens < LEAN_BUDGET_FLOOR_TOKENS:
        return "UNDER 10k (compact / meta-only or short match)"
    return "OVER 25k TARGET (consider lowering --max-moments or omitting video sheets)"


def _extract_scorecard(report: MatchForensicsReport) -> dict[str, Any]:
    """Normalize tick-level execution scorecard metrics from report.demo (and moments)."""
    demo = report.demo
    if demo is None:
        return {"has_demo": False, "is_brawl": report.game_mode == 4}

    is_brawl = report.game_mode == 4
    moments = list(demo.moments or [])
    death_moments = [m for m in moments if "death" in (m.kind or "").lower() or m.killer_hero]

    # 1. Unspent souls at deaths (6v6 Standard only; Street Brawl uses free round drafts)
    if is_brawl:
        unspent_rows: list[dict[str, Any]] = []
        souls_values: list[int] = []
    else:
        unspent_rows = list(demo.unspent_souls_at_deaths or [])
        if not unspent_rows and death_moments:
            unspent_rows = [
                {
                    "death_index": idx,
                    "match_time_s": m.match_time_s,
                    "unspent_souls": m.unspent_souls,
                    "killer_hero": m.killer_hero,
                    "moment_id": m.moment_id,
                    "in_shop": False,
                }
                for idx, m in enumerate(death_moments, start=1)
            ]
        souls_values = [
            int(_first(r, "unspent_souls", "souls", "gold", default=0) or 0)
            for r in unspent_rows
        ]
    deaths_ge_1600 = sum(1 for s in souls_values if s >= UNSPENT_SOULS_WARN)
    deaths_ge_3200 = sum(1 for s in souls_values if s >= UNSPENT_SOULS_CRIT)
    avg_unspent = (sum(souls_values) / len(souls_values)) if souls_values else 0.0
    max_unspent = max(souls_values) if souls_values else 0

    # 2. Unused off-CD actives & hero escape/ult abilities
    ua = demo.unused_actives_summary or {}
    deaths_with_unused_active = _first(
        ua, "deaths_with_unused_active", "deaths_with_unused_actives"
    )
    deaths_with_unused_ability = _first(
        ua, "deaths_with_unused_ability", "deaths_with_unused_abilities", "ability_flagged_deaths"
    )
    deaths_with_any_unused = _first(
        ua, "deaths_with_unused", "deaths_with_any_unused", "flagged_deaths"
    )
    if deaths_with_unused_active is None:
        deaths_with_unused_active = sum(1 for m in death_moments if m.unused_actives)
    if deaths_with_unused_ability is None:
        deaths_with_unused_ability = sum(1 for m in death_moments if m.unused_abilities)
    if deaths_with_any_unused is None:
        deaths_with_any_unused = sum(
            1 for m in death_moments if (m.unused_actives or m.unused_abilities)
        )
    total_deaths_checked = _first(
        ua,
        "deaths_analyzed",
        "total_deaths",
        "deaths_checked",
        default=max(len(unspent_rows), len(death_moments)),
    )

    active_counts: dict[str, int] = dict(_first(ua, "by_item", "active_counts", default={}) or {})
    ability_counts: dict[str, int] = dict(_first(ua, "by_ability", "ability_counts", default={}) or {})
    if not active_counts:
        for m in death_moments:
            for item_name in m.unused_actives:
                active_counts[item_name] = active_counts.get(item_name, 0) + 1
    if not ability_counts:
        for m in death_moments:
            for ab_name in m.unused_abilities:
                ability_counts[ab_name] = ability_counts.get(ab_name, 0) + 1

    # 3. Minimap gank awareness
    ma = demo.minimap_awareness_summary or {}
    warned_deaths = _first(
        ma, "warned_deaths", "warned_deaths_ge_4s", "deaths_with_warning", "avoidable_gank_deaths"
    )
    blind_deaths = _first(
        ma, "blind_flank_deaths_lt_4s", "blind_deaths", "blind_flank_deaths", "unwarned_deaths"
    )
    avg_warn_s = _first(ma, "avg_warning_s", "mean_warning_s", "avg_minimap_warning_s")
    if warned_deaths is None or blind_deaths is None:
        warned_vals = [
            m.minimap_warning_s
            for m in death_moments
            if m.minimap_warning_s is not None and m.minimap_warning_s >= MINIMAP_WARN_THRESHOLD_S
        ]
        blind_count = sum(
            1
            for m in death_moments
            if m.minimap_warning_s is None or m.minimap_warning_s < MINIMAP_WARN_THRESHOLD_S
        )
        warned_deaths = len(warned_vals) if warned_deaths is None else int(warned_deaths)
        blind_deaths = blind_count if blind_deaths is None else int(blind_deaths)
        if avg_warn_s is None and warned_vals:
            avg_warn_s = sum(warned_vals) / len(warned_vals)

    awareness_denom = int(warned_deaths) + int(blind_deaths)
    warned_pct = _first(ma, "awareness_ratio_pct")
    if warned_pct is None:
        warned_pct = (100.0 * int(warned_deaths) / awareness_denom) if awareness_denom > 0 else 0.0

    # 4. Combat micro
    cm = demo.combat_micro_summary or {}
    dmg_taken_weapon = float(
        _first(
            cm,
            "damage_taken_weapon",
            "weapon_damage_taken",
            default=sum(m.damage_taken_weapon for m in moments),
        )
        or 0.0
    )
    dmg_taken_spirit = float(
        _first(
            cm,
            "damage_taken_spirit",
            "spirit_damage_taken",
            default=sum(m.damage_taken_spirit for m in moments),
        )
        or 0.0
    )
    dmg_taken_other = float(
        _first(
            cm,
            "damage_taken_other",
            "other_damage_taken",
            default=sum(m.damage_taken_other for m in moments),
        )
        or 0.0
    )
    dmg_taken_total = dmg_taken_weapon + dmg_taken_spirit + dmg_taken_other
    dmg_dealt_weapon = _first(cm, "damage_dealt_weapon", "weapon_damage_dealt")
    dmg_dealt_spirit = _first(cm, "damage_dealt_spirit", "spirit_damage_dealt")
    dmg_dealt_other = _first(cm, "damage_dealt_other", "other_damage_dealt")
    dmg_dealt_total = float(
        _first(
            cm,
            "damage_dealt_total",
            "total_damage_dealt",
            default=sum(m.damage_dealt_total for m in moments),
        )
        or 0.0
    )
    dmg_absorbed = float(
        _first(cm, "damage_absorbed_total", "shield_absorbed", "damage_absorbed", default=0.0) or 0.0
    )

    # Prefer explicit *_pct (0..100 scale) to avoid ratio ambiguity
    crit_rate_pct = _first(cm, "headshot_crit_rate_pct")
    if crit_rate_pct is None:
        raw_crit = _first(cm, "headshot_crit_rate", "crit_rate", "headshot_rate")
        if raw_crit is None:
            moment_crits = [m.headshot_crit_rate for m in moments if m.headshot_crit_rate is not None]
            if moment_crits:
                raw_crit = sum(moment_crits) / len(moment_crits)
        if raw_crit is not None:
            v = float(raw_crit)
            crit_rate_pct = round(v * 100.0, 1) if 0.0 < v <= 1.0 else round(v, 1)
    else:
        crit_rate_pct = round(float(crit_rate_pct), 1)

    mp = demo.melee_parry_summary or {}
    pings = demo.ping_summary or {}

    return {
        "has_demo": True,
        "is_brawl": is_brawl,
        "cost_units": demo.cost_units,
        "query_count": demo.query_count,
        "total_deaths_analyzed": int(total_deaths_checked),
        "unspent_rows": unspent_rows,
        "avg_unspent_souls": round(avg_unspent, 1),
        "max_unspent_souls": int(max_unspent),
        "deaths_ge_1600": int(deaths_ge_1600),
        "deaths_ge_3200": int(deaths_ge_3200),
        "deaths_with_unused_actives": int(deaths_with_unused_active),
        "deaths_with_unused_abilities": int(deaths_with_unused_ability),
        "deaths_with_any_unused": int(deaths_with_any_unused),
        "unused_active_counts": active_counts,
        "unused_ability_counts": ability_counts,
        "unused_per_death": list(ua.get("per_death") or []),
        "minimap_per_death": list(ma.get("per_death") or []),
        "warned_deaths": int(warned_deaths),
        "blind_deaths": int(blind_deaths),
        "warned_pct": round(float(warned_pct), 1),
        "avg_warning_s": round(float(avg_warn_s), 2) if avg_warn_s is not None else None,
        "damage_taken_weapon": round(dmg_taken_weapon, 1),
        "damage_taken_spirit": round(dmg_taken_spirit, 1),
        "damage_taken_other": round(dmg_taken_other, 1),
        "damage_taken_total": round(dmg_taken_total, 1),
        "weapon_taken_pct": round(100.0 * dmg_taken_weapon / dmg_taken_total, 1) if dmg_taken_total > 0 else 0.0,
        "spirit_taken_pct": round(100.0 * dmg_taken_spirit / dmg_taken_total, 1) if dmg_taken_total > 0 else 0.0,
        "damage_dealt_weapon": dmg_dealt_weapon,
        "damage_dealt_spirit": dmg_dealt_spirit,
        "damage_dealt_other": dmg_dealt_other,
        "damage_dealt_total": round(dmg_dealt_total, 1),
        "damage_absorbed": round(dmg_absorbed, 1),
        "headshot_crit_rate_pct": crit_rate_pct,
        "incoming_crit_rate_pct": _first(cm, "incoming_crit_rate_pct"),
        "melee_parry": mp,
        "pings": pings,
    }


def _build_prioritized_action_plan(
    report: MatchForensicsReport,
    scorecard: dict[str, Any],
) -> list[dict[str, Any]]:
    """Rank top 3 highest-ROI coaching fixes backed by quantified match evidence."""
    candidates: list[dict[str, Any]] = []
    meta = report.meta
    demo = report.demo
    moments = list(demo.moments) if demo else []

    # 1. Unused off-cooldown actives / escape / ult abilities at death
    if scorecard.get("has_demo") and scorecard.get("deaths_with_any_unused", 0) > 0:
        n_unused = scorecard["deaths_with_any_unused"]
        total_d = max(1, scorecard["total_deaths_analyzed"])
        flagged_m = [
            f"#{i}"
            for i, m in enumerate(moments, 1)
            if m.unused_actives or m.unused_abilities
        ]
        top_items = sorted(
            scorecard["unused_active_counts"].items(), key=lambda kv: kv[1], reverse=True
        )
        top_abs = sorted(
            scorecard["unused_ability_counts"].items(), key=lambda kv: kv[1], reverse=True
        )
        names = [f"{k} (x{v})" for k, v in (top_items + top_abs)[:4]]
        score = min(100.0, 86.0 + min(12.0, n_unused * 3.0) + (4.0 if top_items else 0.0))
        candidates.append(
            {
                "impact_score": round(score, 1),
                "category": "Survival & Active-Item Execution",
                "title": "Trigger Defensive Actives & Escape Cooldowns Before Reaching Lethal HP",
                "evidence": (
                    f"Died with off-cooldown actives/abilities unused in {n_unused}/{total_d} "
                    f"deaths ({', '.join(flagged_m) or 'see scorecard'}); left unused: "
                    f"{', '.join(names) or 'active/ability slots'}."
                ),
                "root_cause": (
                    "Holding defensive actives or mobility/ult cooldowns for a 'perfect' moment "
                    "results in getting bursted through 35-50% HP before reacting."
                ),
                "drill": (
                    "Pre-commit a 45% HP trigger rule: before entering any skirmish, pick one "
                    "primary panic button (active item or escape ability) and press it the instant "
                    "you cross half HP or see 2+ enemies commit."
                ),
                "target_metric": "Drop unused-active death rate to <= 15% over the next 5 matches.",
            }
        )

    # 2. Unspent souls hoarded at death (6v6 Standard only; Street Brawl has free round drafts)
    if report.game_mode != 4 and scorecard.get("has_demo") and scorecard.get("deaths_ge_1600", 0) > 0:
        n_hoard = scorecard["deaths_ge_1600"]
        n_crit = scorecard["deaths_ge_3200"]
        max_s = scorecard["max_unspent_souls"]
        avg_s = scorecard["avg_unspent_souls"]
        flagged_m = [f"#{i}" for i, m in enumerate(moments, 1) if m.unspent_souls >= UNSPENT_SOULS_WARN]
        score = min(100.0, 80.0 + min(18.0, n_hoard * 4.5 + n_crit * 4.0))
        candidates.append(
            {
                "impact_score": round(score, 1),
                "category": "Economy & Power-Spike Discipline",
                "title": "Spend Unspent Souls Before Taking Contested Fights (Stop Fighting Down an Item)",
                "evidence": (
                    f"{n_hoard} deaths with >=1,600 unspent souls ({n_crit} critical >=3,200; "
                    f"peak {max_s:,}, avg {avg_s:,.0f}; moments {', '.join(flagged_m) or 'see scorecard'})."
                ),
                "root_cause": (
                    "Fighting while holding unspent souls converts a real net-worth advantage into "
                    "zero combat stats (missing resistances, HP, or damage breakpoints)."
                ),
                "drill": (
                    "Treat 1,600 unspent souls (early/mid) and 3,200 souls (mid/late) as a mandatory "
                    "shop reset trigger—shove the nearest wave and buy before joining the next skirmish."
                ),
                "target_metric": "Zero deaths with >= 3,200 unspent souls and avg unspent at death < 1,100.",
            }
        )

    # 3. Minimap gank awareness
    if scorecard.get("has_demo") and scorecard.get("warned_deaths", 0) > 0:
        warned = scorecard["warned_deaths"]
        blind = scorecard["blind_deaths"]
        avg_w = scorecard.get("avg_warning_s")
        flagged_m = [
            f"#{i}"
            for i, m in enumerate(moments, 1)
            if m.minimap_warning_s is not None and m.minimap_warning_s >= MINIMAP_WARN_THRESHOLD_S
        ]
        score = min(100.0, 78.0 + min(18.0, warned * 5.0))
        if report.game_mode == 4:
            mm_root = (
                "Tunnel-visioning on a single target in tight 4v4 Brawl sightlines while flanking "
                "enemies were already visible on team vision left no escape angle once the collapse hit."
            )
            mm_drill = (
                "Check the minimap between magazine reloads and ability cooldowns; if 2+ enemies "
                "pinch your quadrant for >3s, immediately reposition behind hard cover and reset into teammate crossfires."
            )
        else:
            mm_root = (
                "Tunnel-visioning on the current target or wave while rotating enemies were "
                "already visible on team vision left no escape vector once the flank closed."
            )
            mm_drill = (
                "Glance at the minimap between every wave/magazine reload; if 2+ enemies vanish "
                "or show rotating toward your quadrant for >3s, immediately pull back to cover or zipline."
            )
        candidates.append(
            {
                "impact_score": round(score, 1),
                "category": "Map Awareness & Positioning",
                "title": "Respect >=4s Minimap Reveals and Disengage Before Flanks Close",
                "evidence": (
                    f"{warned} of {warned + blind} tracked deaths had >=4.0s prior minimap vision "
                    f"on the killer/assister (avg warning {_fmt_float(avg_w, 1, 's')}; moments "
                    f"{', '.join(flagged_m) or 'see scorecard'})."
                ),
                "root_cause": mm_root,
                "drill": mm_drill,
                "target_metric": "Cut avoidable (>=4s minimap warning) deaths by >= 50%.",
            }
        )

    # 4. Counter-itemization vs enemy damage mix
    enemy_prof = (meta.enemy_damage_profile or {}) if meta else {}
    build_audit = (meta.build_audit or {}) if meta else {}
    core_split = enemy_prof.get("weapon_vs_spirit_pct") or {}
    spirit_pct = _first(
        core_split,
        "spirit",
        default=_first(enemy_prof, "spirit_pct", "spirit_share_pct", default=scorecard.get("spirit_taken_pct")),
    )
    weapon_pct = _first(
        core_split,
        "weapon",
        default=_first(enemy_prof, "weapon_pct", "weapon_share_pct", default=scorecard.get("weapon_taken_pct")),
    )
    defense_notes = list(_first(build_audit, "defense_audit_notes", default=[]) or [])
    missing_counters = list(
        _first(build_audit, "missing_counters", "recommended_counters", "counter_gaps", default=[]) or []
    )
    if spirit_pct is not None and 0.0 < float(spirit_pct) <= 1.0:
        spirit_pct = float(spirit_pct) * 100.0
    if weapon_pct is not None and 0.0 < float(weapon_pct) <= 1.0:
        weapon_pct = float(weapon_pct) * 100.0

    dom_raw = str(_first(enemy_prof, "dominant_threat_type", "dominant_type", default="") or "").lower()
    dominant_type = None
    dominant_pct = 0.0
    if "spirit" in dom_raw or (spirit_pct is not None and float(spirit_pct) >= 56.0):
        dominant_type = "Spirit"
        dominant_pct = float(spirit_pct or 0.0)
    elif "weapon" in dom_raw or (weapon_pct is not None and float(weapon_pct) >= 58.0):
        dominant_type = "Weapon"
        dominant_pct = float(weapon_pct or 0.0)

    if defense_notes or missing_counters or dominant_type:
        counter_hint = (
            ", ".join(str(x) for x in missing_counters[:3])
            if missing_counters
            else (
                "Spirit Resilience / Spellbreaker / Debuff Remover"
                if dominant_type == "Spirit"
                else "Bullet Armor / Plated Armor / Metal Skin / Return Fire"
            )
        )
        ev_extra = f" Audit: {defense_notes[0]}" if defense_notes else f" Suggested counters: {counter_hint}."
        score = min(100.0, 76.0 + (12.0 if (defense_notes or missing_counters) else 0.0) + (6.0 if dominant_pct >= 60.0 else 0.0))
        if report.game_mode == 4:
            counter_drill = (
                f"Check the enemy damage breakdown after Round 1; prioritize a dedicated defensive "
                f"counter ({counter_hint}) in your Round 2-3 Brawl draft."
            )
            counter_target = "Draft at least 1 matched resistance/counter item by Round 3."
        else:
            counter_drill = (
                f"Check the damage breakdown tab at 10 minutes; slot a dedicated defensive counter "
                f"({counter_hint}) before mid-game teamfights."
            )
            counter_target = "Buy at least 1 matched resistance/counter item before 18:00."
        candidates.append(
            {
                "impact_score": round(score, 1),
                "category": "Build Adaptation & Counter-Itemization",
                "title": f"Tech Early Defensive Counter-Items Against {dominant_type or 'Enemy'} Damage",
                "evidence": (
                    f"Enemy damage profile: Weapon {_fmt_pct_100(weapon_pct)} / Spirit {_fmt_pct_100(spirit_pct)}."
                    f"{ev_extra}"
                ),
                "root_cause": (
                    "Following a static offensive build order into a lopsided enemy damage profile "
                    "shortens your time-to-kill in mid/late-game fights."
                ),
                "drill": counter_drill,
                "target_metric": counter_target,
            }
        )

    # 5. Mode-specific macro fix (6v6 lane efficiency OR 4v4 Brawl opening survival)
    if report.game_mode == 1 and meta and meta.lane_summary:
        lane = meta.lane_summary
        denies = _first(lane, "denies_9m", "denies", "early_denies")
        wave9 = _first(lane, "wave_souls_9m")
        if wave9 is None and (
            lane.get("gold_lane_creep_9m") is not None or lane.get("gold_lane_creep_orbs_9m") is not None
        ):
            wave9 = int(lane.get("gold_lane_creep_9m") or 0) + int(lane.get("gold_lane_creep_orbs_9m") or 0)
        ally_wave_diff = _first(lane, "wave_souls_diff_vs_ally_9m")
        orb_swing = _first(lane, "net_orb_deny_swing_9m")
        nw_diff = _first(lane, "lane_net_worth_diff_9m", "net_worth_diff_9m", "lane_nw_diff")
        if (
            (denies is not None and float(denies) < 6)
            or (nw_diff is not None and float(nw_diff) < -500)
            or (ally_wave_diff is not None and float(ally_wave_diff) <= -650)
            or (orb_swing is not None and float(orb_swing) <= -4)
        ):
            score = min(100.0, 74.0 + (8.0 if nw_diff is not None and float(nw_diff) < -1000 else 0.0))
            ev_parts: list[str] = []
            if wave9 is not None and int(wave9) > 0:
                ally_bit = f" ({_fmt_signed_int(ally_wave_diff)} vs duo partner)" if ally_wave_diff is not None else ""
                ev_parts.append(f"{_fmt_int(wave9)} wave souls{ally_bit}")
            if denies is not None:
                swing_bit = f" ({_fmt_signed_int(orb_swing)} net lane orb swing)" if orb_swing is not None else ""
                ev_parts.append(f"{_fmt_int(denies)} denies{swing_bit}")
            if nw_diff is not None:
                ev_parts.append(f"lane net-worth delta {_fmt_signed_int(nw_diff)} souls")
            candidates.append(
                {
                    "impact_score": round(score, 1),
                    "category": "6v6 Early Laning & Soul Control",
                    "title": "Tighten 0-9m Wave Soul Capture & Floating-Orb Denies",
                    "evidence": f"0-9m laning: {', '.join(ev_parts) or 'early lane deficit'}.",
                    "root_cause": (
                        "Leaving the ~42m drop / ~18m ground-orb radius on crashing waves or losing "
                        "floating-orb deny races compounds into slower Tier-2/Tier-3 item spikes."
                    ),
                    "drill": (
                        "Stay within ~42m of dying troopers and sweep within ~18m to collect ground orbs; "
                        "contest red enemy floating orbs, and shoot your own green orbs early "
                        "(or melee-finish close troopers) against active enemy deniers."
                    ),
                    "target_metric": (
                        "Match your duo partner's 0-9m wave souls, hit >= 8 denies with a non-negative "
                        "lane orb swing, and finish 09:00 >= even in net worth."
                    ),
                }
            )
    elif report.game_mode == 4 and meta and meta.brawl_rounds:
        lost_rounds = [
            r for r in meta.brawl_rounds if not _first(r, "won_round", "target_won", "won", default=False)
        ]
        opening_deaths = sum(
            1
            for r in meta.brawl_rounds
            if _first(r, "target_was_opening_pick", "target_died_first", "opening_pick_death", default=False)
        )
        score = min(100.0, 80.0 + min(17.0, opening_deaths * 4.5 + len(lost_rounds) * 2.5))
        candidates.append(
            {
                "impact_score": round(score, 1),
                "category": "4v4 Street Brawl Round Tempo",
                "title": "Avoid Giving Up Opening Picks & Adapt Round-to-Round Drafts",
                "evidence": (
                    f"Lost {len(lost_rounds)}/{len(meta.brawl_rounds)} Street Brawl rounds"
                    + (f" (first death on your team in {opening_deaths}/{len(meta.brawl_rounds)} rounds)." if opening_deaths else ".")
                ),
                "root_cause": (
                    "In 4v4 Brawl, losing the first teammate immediately snowballs the round into a "
                    "3v4 collapse before item spikes can trade back."
                ),
                "drill": (
                    "Play the first 10 seconds of each round around hard cover and teammate crossfires—"
                    "let enemy engage cooldowns come out before committing forward."
                ),
                "target_metric": "Zero first-team-death rounds in losses; stabilize survival through first 15s.",
            }
        )

    # 6. Meta key_leaks integration
    if meta and meta.key_leaks:
        for leak in meta.key_leaks[:4]:
            title = str(_first(leak, "title", "label", "name", default="Address Recurring Match Leak"))
            metric = _first(leak, "metric")
            detail = str(_first(leak, "detail", "summary", "evidence", "description", default="Flagged by metadata audit."))
            ev_txt = f"{metric} — {detail}" if metric else detail
            score = _severity_to_score(_first(leak, "severity", "score"))
            candidates.append(
                {
                    "impact_score": round(score, 1),
                    "category": str(_first(leak, "category", default="Macro / Match Leak")).title(),
                    "title": title,
                    "evidence": ev_txt,
                    "root_cause": str(_first(leak, "root_cause", default="Identified from match telemetry outlier.")),
                    "drill": str(_first(leak, "drill", "action", default="Review the linked moments and enforce a pre-fight checklist.")),
                    "target_metric": str(_first(leak, "target_metric", default="Track positive trend across next 5 matches.")),
                }
            )

    # Fallback items so we always guarantee 3 distinct, concrete fixes
    fallback_items = [
        {
            "impact_score": 65.0,
            "category": "Positioning & Sightline Discipline",
            "title": "Audit Yaw Cones and Cover Spacing in Key Skirmishes",
            "evidence": (
                f"Review contact sheets moment_1..moment_{max(1, len(moments))} focusing on target "
                f"FOV cone orientation relative to flanking enemies."
            ),
            "root_cause": "Extended exposure away from hard cover turns favorable trades into lethal collapses.",
            "drill": "Maintain a 1-dash escape path to hard cover during every mid-fight reload.",
            "target_metric": "Reduce average deaths per 10 minutes by >= 0.5.",
        },
        {
            "impact_score": 60.0,
            "category": "Combat Micro & Headshot / Melee Consistency",
            "title": "Sharpen Burst Conversion and Heavy-Melee / Parry Discipline",
            "evidence": (
                f"Combat micro headshot/crit rate: {_fmt_pct_100(scorecard.get('headshot_crit_rate_pct'))}; "
                f"damage dealt across windows: {_fmt_int(scorecard.get('damage_dealt_total'))}."
            ),
            "root_cause": "Telegraphed heavy melees or missed headshots extend TTK and let targets escape or counter-parry.",
            "drill": "Bait parry with light melee or close-range gun pressure before committing heavy melee.",
            "target_metric": "Raise headshot/crit consistency and eliminate telegraphed parried heavy melees.",
        },
        {
            "impact_score": 55.0,
            "category": "Round Conversion & Tempo" if report.game_mode == 4 else "Objective Conversion & Tempo",
            "title": (
                "Press Numbers Advantages Immediately After Opening Picks"
                if report.game_mode == 4
                else "Convert Pick Windows Into Immediate Objective or Economy Gains"
            ),
            "evidence": (
                f"Match result: {'WIN' if report.won else 'LOSS'} in {_fmt_time(report.duration_s)} "
                f"as {report.target_hero}."
            ),
            "root_cause": (
                "Hesitating after an opening pick gives enemies time to reset cooldowns and equalize the round."
                if report.game_mode == 4
                else "Unconverted kill windows allow opponents to catch up in soul efficiency and map pressure."
            ),
            "drill": (
                "When your team gets the first elimination in a round, immediately focus-fire the next isolated enemy together from cover."
                if report.game_mode == 4
                else "After every pick, immediately call one objective action: shove wave, chip walker/guardian, or steal enemy camps."
            ),
            "target_metric": (
                "Convert >= 80% of rounds where your team scores the opening kill."
                if report.game_mode == 4
                else "Increase objective damage per 10 minutes and post-pick map conversion."
            ),
        },
    ]

    seen_titles: set[str] = set()
    ranked: list[dict[str, Any]] = []
    for item in sorted(candidates, key=lambda x: x["impact_score"], reverse=True) + fallback_items:
        key = item["title"].strip().lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)
        ranked.append(item)
        if len(ranked) == 3:
            break

    for idx, item in enumerate(ranked, start=1):
        item["rank"] = idx
    return ranked


def _render_token_audit_section(
    report: MatchForensicsReport,
    text_tokens: int,
    text_chars: int,
    text_words: int,
    tactical_est: dict[str, Any],
    video_est: dict[str, Any],
    replay_cfg_path: Path | None,
) -> list[str]:
    total_high_res = text_tokens + tactical_est["total_high_res_tokens"] + video_est["total_high_res_tokens"]
    total_tile = text_tokens + tactical_est["total_tile_tokens"] + video_est["total_tile_tokens"]
    status = _budget_status(total_high_res)

    lines: list[str] = []
    lines.append("## 1. Verified Token Budget Audit")
    lines.append("")
    lines.append(
        f"> **Target Budget Window**: `{TARGET_BUDGET_MIN_TOKENS:,}–{TARGET_BUDGET_MAX_TOKENS:,} tokens/game` | "
        f"**Verified Total (High-Res)**: **{total_high_res:,} tokens** | "
        f"**Verified Total (768x768 Tiles)**: **{total_tile:,} tokens** | "
        f"**Status**: `{status}`"
    )
    lines.append("")
    lines.append("| Component | Count / Size | High-Res Est. (Gemini 3/4) | Exact 768x768 Tile Est. | Notes |")
    lines.append("| --- | --- | ---: | ---: | --- |")
    lines.append(
        f"| Coaching Markdown Digest (`match_{report.match_id}_digest.md`) | "
        f"{text_chars:,} chars / {text_words:,} words | {text_tokens:,} | {text_tokens:,} | "
        f"`round(chars / 4)` (target 4.5k-8k) |"
    )
    lines.append(
        f"| Tactical Contact Sheets (`overview.png`, `moment_*.png`) | "
        f"{tactical_est['existing_count']} PNG(s) ({tactical_est['total_tiles']} tiles) | "
        f"{tactical_est['total_high_res_tokens']:,} | {tactical_est['total_tile_tokens']:,} | "
        f"1,290/sheet, 258/strip; `ceil(w/768)*ceil(h/768)*258` |"
    )
    if video_est["count"] > 0:
        lines.append(
            f"| First-Person Video Sheets & 1:1 HUD Strips | "
            f"{video_est['existing_count']} PNG(s) ({video_est['total_tiles']} tiles) | "
            f"{video_est['total_high_res_tokens']:,} | {video_est['total_tile_tokens']:,} | "
            f"1,290 per 1920x1080 3x3, 258 per HUD strip |"
        )
    else:
        lines.append(
            "| First-Person Video Sheets & 1:1 HUD Strips | 0 PNGs (not attached) | 0 | 0 | "
            "Pass `--video <path>` to attach POV + 1:1 HUD strips |"
        )
    lines.append(
        f"| **TOTAL MATCH CONTEXT** | **{1 + tactical_est['existing_count'] + video_est['existing_count']} files** | "
        f"**{total_high_res:,}** | **{total_tile:,}** | **{status}** |"
    )
    lines.append("")

    all_images = list(tactical_est["images"]) + list(video_est["images"])
    if all_images:
        lines.append("### Visual Artifact Dimensions & Per-Image Token Audit")
        lines.append("")
        lines.append("| File | Kind | Dimensions (px) | 768x768 Grid | Tile Tokens | High-Res Tokens | Size |")
        lines.append("| --- | --- | --- | --- | ---: | ---: | ---: |")
        for img in all_images:
            dims = f"{img['width']}x{img['height']}" if img["exists"] else "MISSING"
            grid = f"{img['tiles_x']}x{img['tiles_y']} ({img['tiles']})" if img["exists"] else "—"
            kb = f"{img['bytes'] / 1024.0:.1f} KB" if img["exists"] else "—"
            lines.append(
                f"| `{img['filename']}` | {img['kind']} | {dims} | {grid} | "
                f"{img['tile_tokens']:,} | {img['high_res_tokens']:,} | {kb} |"
            )
        lines.append("")

    if replay_cfg_path is not None:
        lines.append(
            f"- **Source 2 Replay Helper**: `{Path(replay_cfg_path).name}` generated — "
            f"run `exec coach_capture_{report.match_id}` in Deadlock console (`-vconsole`) "
            f"to jump directly to `coach_m1`..`coach_mN`."
        )
        lines.append("")

    return lines


def _render_roster_section(report: MatchForensicsReport) -> list[str]:
    meta = report.meta
    roster: list[PlayerRosterEntry] = []
    if meta and meta.roster:
        roster = list(meta.roster)
    elif report.demo and report.demo.roster:
        roster = list(report.demo.roster)

    if not roster:
        return []

    has_ranks = any(bool(getattr(p, "rank_name", "")) for p in roster)
    lines: list[str] = []
    lines.append("### Match Roster")
    lines.append("")
    if has_ranks:
        lines.append("| Team | Hero | Player | Rank | Account ID | Slot | Target |")
        lines.append("| --- | --- | --- | --- | ---: | ---: | --- |")
    else:
        lines.append("| Team | Hero | Player | Account ID | Slot | Target |")
        lines.append("| --- | --- | --- | ---: | ---: | --- |")
    for p in sorted(roster, key=lambda r: (r.team, not r.is_target, r.hero_name)):
        marker = "**YOU**" if p.is_target else ""
        slot_str = str(p.player_slot) if p.player_slot is not None else "—"
        safe_name = str(p.name).replace("|", "/")
        if has_ranks:
            r_str = (getattr(p, "rank_name", "") or "Unranked").replace("|", "/")
            lines.append(
                f"| {_team_label(p.team)} | {p.hero_name} (`{p.hero_id}`) | {safe_name} | {r_str} | `{p.account_id}` | `{slot_str}` | {marker} |"
            )
        else:
            lines.append(
                f"| {_team_label(p.team)} | {p.hero_name} (`{p.hero_id}`) | {safe_name} | `{p.account_id}` | `{slot_str}` | {marker} |"
            )
    lines.append("")
    return lines


def _fmt_bench_val(key: str, val: Any) -> str:
    if val is None:
        return "—"
    if "pct" in key:
        return _fmt_pct_100(val, 1)
    if key in ("kda", "deaths_per_10m"):
        return _fmt_float(val, 2)
    if key in ("kills", "deaths", "assists", "last_hits", "denies", "last_hits_9m", "denies_9m"):
        fval = float(val)
        return _fmt_int(fval) if abs(fval - round(fval)) < 0.05 else _fmt_float(fval, 1)
    return _fmt_int(val)


def _render_benchmarks_section(report: MatchForensicsReport) -> list[str]:
    meta = report.meta
    if meta is None:
        return []
    lb = getattr(meta, "lobby_benchmarks", None) or {}
    rb = getattr(meta, "rank_benchmarks", None) or {}
    demo_lb = getattr(report.demo, "lobby_unspent_benchmark", None) or {} if report.demo else {}

    lb_metrics = lb.get("metrics") or {}
    rb_metrics = rb.get("metrics") or {}
    if not lb_metrics and not rb_metrics and not demo_lb:
        return []

    lines: list[str] = []
    lines.append("### Same-Lobby & Rank-Bracket Benchmarks")
    lines.append("")

    if lb:
        bracket_lbl = str(lb.get("bracket_label") or "Unranked Lobby").replace("|", "/")
        ranked_peers = lb.get("ranked_peers") or []
        peer_bits = ", ".join(
            f"{p.get('hero_name', '?')} ({p.get('rank_name', '?')})" for p in ranked_peers[:6]
        )
        peer_note = f" — Ranked peers: {peer_bits}" if peer_bits else ""
        lines.append(
            f"- **Inferred Lobby MMR Bracket**: `{bracket_lbl}`{peer_note}"
        )
        lines.append("")

    if lb_metrics:
        order = lb.get("metric_order") or list(lb_metrics.keys())
        lines.append("#### Same-Lobby Peer Standing (You vs All Players in This Match)")
        lines.append("")
        lines.append("| Metric | You | Lobby Avg | Lobby Med | Ally / Enemy Avg | Delta vs Lobby | Lobby Rank | Standing |")
        lines.append("| --- | ---: | ---: | ---: | --- | ---: | ---: | --- |")
        for key in order:
            row = lb_metrics.get(key)
            if not isinstance(row, dict):
                continue
            label = str(row.get("label") or key).replace("|", "/")
            t_str = _fmt_bench_val(key, row.get("target_value"))
            l_avg = _fmt_bench_val(key, row.get("lobby_avg"))
            l_med = _fmt_bench_val(key, row.get("lobby_median"))
            a_avg = _fmt_bench_val(key, row.get("ally_avg"))
            e_avg = _fmt_bench_val(key, row.get("enemy_avg"))
            delta = float(row.get("delta_vs_lobby_pct") or 0.0)
            rk = int(row.get("rank") or 0)
            sz = int(row.get("lobby_size") or 0)
            verdict = str(row.get("verdict") or "ON PAR").replace("|", "/")
            lines.append(
                f"| {label} | **{t_str}** | {l_avg} | {l_med} | {a_avg} / {e_avg} | "
                f"{delta:+.1f}% | **#{rk}/{sz}** | {verdict} |"
            )

        if demo_lb and report.game_mode != 4:
            t_u = _fmt_int(demo_lb.get("target_avg_unspent_at_death"))
            l_u = _fmt_int(demo_lb.get("lobby_avg_unspent_at_death"))
            m_u = _fmt_int(demo_lb.get("lobby_median_unspent_at_death"))
            a_u = _fmt_int(demo_lb.get("ally_avg_unspent_at_death"))
            e_u = _fmt_int(demo_lb.get("enemy_avg_unspent_at_death"))
            d_u = float(demo_lb.get("delta_vs_lobby_pct") or 0.0)
            rk_u = int(demo_lb.get("discipline_rank") or 0)
            sz_u = int(demo_lb.get("players_compared") or 0)
            v_u = "TOP 25%" if rk_u <= max(1, sz_u // 4) else ("BOTTOM 25%" if rk_u >= max(1, sz_u - sz_u // 4) else ("BELOW AVG" if d_u > 15.0 else "ON PAR"))
            lines.append(
                f"| Unspent Souls at Death (64 Hz `.dem`) | **{t_u}** | {l_u} | {m_u} | {a_u} / {e_u} | "
                f"{d_u:+.1f}% | **#{rk_u}/{sz_u}** | {v_u} |"
            )
        lines.append("")

    if rb_metrics:
        rb_hero = str(rb.get("hero_name") or report.target_hero).replace("|", "/")
        rb_bracket = str(rb.get("bracket_label") or "Rank Bracket").replace("|", "/")
        rb_dur = str(rb.get("duration_label") or "").replace("|", "/")
        rb_n = _fmt_int(rb.get("matches"))
        rb_wr = _fmt_pct_100(rb.get("hero_winrate_pct"))
        lines.append(
            f"#### Rank-Bracket Hero Benchmark (`{rb_hero}` · `{rb_bracket}` · {rb_dur} · `{rb_n}` matches · WR `{rb_wr}`)"
        )
        lines.append("")
        lines.append("| Metric | You | Rank-Bracket Hero Avg | Delta vs Rank | Verdict |")
        lines.append("| --- | ---: | ---: | ---: | --- |")
        for key in (rb.get("metric_order") or list(rb_metrics.keys())):
            row = rb_metrics.get(key)
            if not isinstance(row, dict):
                continue
            label = str(row.get("label") or key).replace("|", "/")
            t_str = _fmt_bench_val(key, row.get("target_value"))
            r_str = _fmt_bench_val(key, row.get("rank_avg"))
            delta = float(row.get("delta_vs_rank_pct") or 0.0)
            verdict = str(row.get("verdict") or "ON PAR").replace("|", "/")
            lines.append(
                f"| {label} | **{t_str}** | {r_str} | {delta:+.1f}% | {verdict} |"
            )
        lines.append("")

    return lines


def _render_macro_and_build_section(report: MatchForensicsReport) -> list[str]:
    meta = report.meta
    lines: list[str] = []

    if report.game_mode == 4:
        lines.append("## 2. 4v4 Street Brawl Macro, Round-by-Round & Draft Audit")
    elif report.game_mode == 1:
        lines.append("## 2. 6v6 Standard Macro, Lane Economy & Build Audit")
    else:
        lines.append(f"## 2. Mode-Specific Macro & Build Audit ({report.game_mode_label})")
    lines.append("")

    if meta is None:
        lines.append("_Metadata forensics summary was not provided._")
        lines.append("")
        return lines

    tp = meta.target_player or {}
    kills = _first(tp, "kills")
    deaths = _first(tp, "deaths")
    assists = _first(tp, "assists")
    nw = _first(tp, "net_worth", "total_souls")
    hero_dmg = _first(tp, "player_damage", "hero_damage", "damage_dealt")
    obj_dmg = _first(tp, "boss_damage", "objective_damage", "obj_damage")
    healing = _first(tp, "player_healing", "healing")
    spm = _first(tp, "net_worth_per_min", "souls_per_min")
    if spm is None and nw is not None and report.duration_s > 0:
        spm = float(nw) / (report.duration_s / 60.0)
    shot_acc = _first(tp, "shot_accuracy_pct")
    crit_pct = _first(tp, "crit_rate_pct")
    death_dur = _first(tp, "total_death_duration_s")
    avg_ttk = _first(tp, "avg_ttk_s")

    lines.append("### Player Match Summary")
    lines.append("")
    lines.append("| K / D / A | Net Worth | Souls / Min | Hero Damage | Objective Dmg | Healing | Last Hits / Denies | Acc / Crit |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |")
    lh = _first(tp, "last_hits")
    dn = _first(tp, "denies")
    kda_str = f"{_fmt_int(kills)} / {_fmt_int(deaths)} / {_fmt_int(assists)}"
    lh_dn_str = f"{_fmt_int(lh)} / {_fmt_int(dn)}" if (lh is not None or dn is not None) else "—"
    acc_crit_str = (
        f"{_fmt_pct_100(shot_acc)} / {_fmt_pct_100(crit_pct)}"
        if (shot_acc is not None or crit_pct is not None)
        else "—"
    )
    lines.append(
        f"| **{kda_str}** | {_fmt_int(nw)} | {_fmt_float(spm, 0)} | {_fmt_int(hero_dmg)} | "
        f"{_fmt_int(obj_dmg)} | {_fmt_int(healing)} | {lh_dn_str} | {acc_crit_str} |"
    )
    if death_dur is not None or avg_ttk is not None:
        lines.append("")
        lines.append(
            f"- **Survivability Snapshot**: Total time dead `{_fmt_int(death_dur)}s` | "
            f"Avg death TTK `{_fmt_float(avg_ttk, 2, 's')}` | "
            f"Deaths/10m `{_fmt_float(_first(tp, 'deaths_per_10m'), 2)}`"
        )
    lines.append("")

    lines.extend(_render_benchmarks_section(report))

    # Branch cleanly on game_mode
    if report.game_mode == 4:
        # 4v4 Street Brawl: round-by-round breakdown & draft adaptation (NO 6v6 lane-deny audit)
        brawl_meta = meta.lane_summary or {}
        if brawl_meta and brawl_meta.get("total_rounds"):
            lines.append(
                f"- **Street Brawl Summary**: Rounds `{_fmt_int(brawl_meta.get('rounds_won'))}W-"
                f"{_fmt_int(brawl_meta.get('rounds_lost'))}L` | "
                f"Avg Round `{_fmt_time(brawl_meta.get('avg_round_duration_s'))}` | "
                f"Opening-Pick Deaths `{_fmt_int(brawl_meta.get('opening_pick_deaths_count'))}` "
                f"({_fmt_pct_100(brawl_meta.get('opening_pick_rate_pct'))}) | "
                f"Team Damage Share `{_fmt_pct_100(brawl_meta.get('target_damage_share_pct'))}`"
            )
            lines.append("")

        lines.append("### Street Brawl Round-by-Round Breakdown")
        lines.append("")
        if meta.brawl_rounds:
            lines.append("| Round | Duration | Winner | Result | Team vs Enemy Deaths | Target Deaths / TTK | Drafted Items & Opening-Pick Notes |")
            lines.append("| ---: | ---: | --- | --- | --- | --- | --- |")
            for idx, rd in enumerate(meta.brawl_rounds, start=1):
                rnum = _first(rd, "round_index", "round", "round_number", default=idx)
                rdur = _first(rd, "round_duration_s", "duration_s", "duration")
                wteam = _first(rd, "winning_team", "winner_team")
                won_r = _first(rd, "won_round", "target_won", "won")
                res_str = "**WIN**" if won_r is True else ("LOSS" if won_r is False else "—")

                # `target_deaths_count` is int; `target_deaths` may be list of death dicts or int in simple fixtures
                r_deaths_count = _first(rd, "target_deaths_count")
                if r_deaths_count is None:
                    raw_td = _first(rd, "target_deaths", "deaths", default=0)
                    r_deaths_count = len(raw_td) if isinstance(raw_td, list) else raw_td
                t_deaths_cnt = _first(rd, "team_deaths_count")
                e_deaths_cnt = _first(rd, "enemy_deaths_count")
                team_vs_enemy = (
                    f"{_fmt_int(t_deaths_cnt)} vs {_fmt_int(e_deaths_cnt)}"
                    if (t_deaths_cnt is not None or e_deaths_cnt is not None)
                    else "—"
                )
                r_ttk = _first(rd, "target_avg_ttk_s")
                td_cell = f"{_fmt_int(r_deaths_count, '0')}" + (
                    f" (TTK {_fmt_float(r_ttk, 1, 's')})" if r_ttk is not None else ""
                )

                notes_parts: list[str] = []
                first_hero = _first(rd, "first_death_overall_hero", "first_death_hero")
                if _first(rd, "first_death_overall_is_target"):
                    notes_parts.append("**First blood victim (opening pick)**")
                elif _first(rd, "target_was_opening_pick", "target_died_first", "opening_pick_death"):
                    notes_parts.append("**First death on your team**")
                    if first_hero:
                        notes_parts.append(f"Round first death: {first_hero}")
                elif first_hero:
                    notes_parts.append(f"Round first death: {first_hero}")
                drafted = _first(rd, "drafted_items", "items_drafted", default=[])
                if isinstance(drafted, list) and drafted:
                    d_names = [
                        d["name"] if isinstance(d, dict) and "name" in d else str(d)
                        for d in drafted[:4]
                    ]
                    notes_parts.append("Drafted: " + ", ".join(d_names))
                if _first(rd, "notes", "summary"):
                    notes_parts.append(str(_first(rd, "notes", "summary")))
                lines.append(
                    f"| R{rnum} | {_fmt_time(rdur)} | {_team_label(wteam)} | {res_str} | "
                    f"{team_vs_enemy} | {td_cell} | {'; '.join(notes_parts) or '—'} |"
                )
            lines.append("")
        else:
            lines.append("_No per-round `street_brawl_rounds` records available in metadata._")
            lines.append("")
    else:
        # 6v6 Standard: 0-9m lane efficiency + objective participation + soul-source progression
        lines.append("### 0–9m Lane Efficiency Audit (6v6 Standard)")
        lines.append("")
        lane = meta.lane_summary or {}
        if lane:
            lines.append("| Metric | Value | Context / Benchmark |")
            lines.append("| --- | --- | --- |")
            lane_num = _first(lane, "assigned_lane", "lane", "lane_id")
            if lane_num is not None:
                lines.append(f"| Assigned Lane | `Lane {lane_num}` | Match lane assignment |")
            lh9 = _first(lane, "last_hits_9m", "early_last_hits", "last_hits")
            gc9 = _first(lane, "gold_lane_creep_9m")
            go9 = _first(lane, "gold_lane_creep_orbs_9m")
            wave9 = _first(lane, "wave_souls_9m")
            if wave9 is None and (gc9 is not None or go9 is not None):
                wave9 = int(gc9 or 0) + int(go9 or 0)
            ally_wave = _first(lane, "avg_ally_wave_souls_9m")
            ally_diff = _first(lane, "wave_souls_diff_vs_ally_9m")
            opp_wave = _first(lane, "avg_opponent_wave_souls_9m")
            dn9 = _first(lane, "denies_9m", "early_denies", "denies")
            team_dn9 = _first(lane, "team_denies_9m")
            opp_dn9 = _first(lane, "opponent_denies_9m")
            orb_swing = _first(lane, "net_orb_deny_swing_9m")
            g_den9 = _first(lane, "gold_denied_9m")
            nw9 = _first(lane, "net_worth_9m", "early_net_worth", "target_nw_9m")
            opp_nw9 = _first(lane, "avg_opponent_net_worth_9m", "lane_opponent_nw_9m", "opp_nw_9m")
            nw_diff9 = _first(lane, "lane_net_worth_diff_9m", "net_worth_diff_9m", "lane_nw_diff")
            if nw_diff9 is None and nw9 is not None and opp_nw9 is not None:
                nw_diff9 = float(nw9) - float(opp_nw9)
            lane_status = _first(lane, "lane_status")

            if wave9 is not None and int(wave9) > 0:
                if gc9 is not None or go9 is not None:
                    wave_val = f"{_fmt_int(wave9)} (Ground {_fmt_int(gc9, '0')} + Air Orbs {_fmt_int(go9, '0')})"
                else:
                    wave_val = _fmt_int(wave9)
                ctx_bits: list[str] = []
                if ally_wave is not None and float(ally_wave) > 0:
                    ctx_bits.append(f"Duo partner: {_fmt_int(ally_wave)} ({_fmt_signed_int(ally_diff)})")
                if opp_wave is not None and float(opp_wave) > 0:
                    ctx_bits.append(f"Opp avg: {_fmt_int(opp_wave)}")
                wave_ctx = "; ".join(ctx_bits) if ctx_bits else "Stay <=42m on death & <=18m for ground orbs"
                lines.append(f"| 0–9m Wave Souls (Creeps + Orbs) | {wave_val} | {wave_ctx} |")
            elif lh9 is not None:
                lines.append(
                    f"| 0–9m Trooper Final Blows | {_fmt_int(lh9)} | Proximity & orbs grant souls without last-hitting |"
                )

            if orb_swing is not None and team_dn9 is not None and opp_dn9 is not None:
                g_part = f", +{_fmt_int(g_den9)} deny souls" if g_den9 else ""
                deny_val = (
                    f"{_fmt_int(dn9)} you ({_fmt_int(team_dn9)} lane vs {_fmt_int(opp_dn9)} enemy; "
                    f"{_fmt_signed_int(orb_swing)} swing{g_part})"
                )
            else:
                deny_val = _fmt_int(dn9)
            lines.append(f"| 0–9m Orb Denies & Net Swing | {deny_val} | Target >= 8 denies & non-negative lane swing |")
            lines.append(
                f"| 0–9m Net Worth vs Lane Opp | {_fmt_int(nw9)} vs {_fmt_int(opp_nw9)} "
                f"(Delta: {_fmt_signed_int(nw_diff9)}) | Status: `{lane_status or '—'}` |"
            )

            raw_opps = _first(lane, "lane_opponents", "lane_opponent_hero", "opponent_hero")
            if raw_opps:
                if isinstance(raw_opps, list):
                    opp_parts = []
                    for o in raw_opps:
                        if isinstance(o, dict):
                            opp_parts.append(
                                f"{o.get('hero_name', 'Enemy')} ({_fmt_int(o.get('net_worth_9m'))} NW)"
                            )
                        else:
                            opp_parts.append(str(o))
                    opp_txt = ", ".join(opp_parts)
                else:
                    opp_txt = str(raw_opps)
                lines.append(f"| Direct Lane Opponent(s) | {opp_txt} | 0–9m matchup |")

            k9 = _first(lane, "kills_9m")
            d9 = _first(lane, "deaths_9m", "lane_deaths", "early_deaths")
            a9 = _first(lane, "assists_9m")
            if d9 is not None:
                kda9 = f"{_fmt_int(k9, '0')}/{_fmt_int(d9, '0')}/{_fmt_int(a9, '0')}" if k9 is not None else f"{_fmt_int(d9)} deaths"
                lines.append(f"| 0–9m Lane K/D/A | `{kda9}` | Target <= 1 early death |")
            lines.append("")

            objs = lane.get("objectives")
            if isinstance(objs, dict) and objs:
                lines.append(
                    f"- **Objective Participation**: Structure/Boss Dmg `{_fmt_int(objs.get('boss_damage_total'))}` "
                    f"(`{_fmt_pct_100(objs.get('boss_damage_share_pct'))}` of team `{_fmt_int(objs.get('team_boss_damage_total'))}`) | "
                    f"Structures Destroyed `{_fmt_int(objs.get('objectives_destroyed_by_team'))}` vs Lost `{_fmt_int(objs.get('objectives_lost_by_team'))}` | "
                    f"Mid-Boss `{_fmt_int(objs.get('mid_boss_kills_team'))}` vs `{_fmt_int(objs.get('mid_boss_kills_enemy'))}`"
                )
                lines.append("")
        else:
            lines.append("_0–9m lane breakdown unavailable in match metadata._")
            lines.append("")

        if meta.economy_snapshots:
            lines.append("### Soul-Source & Economy Progression (9m / 15m / 25m / End)")
            lines.append("")
            lines.append("| Checkpoint | Net Worth (Rank) | Souls/Min | Lane Creeps+Orbs | Neutrals | Player Kills | Objectives/Boss | Team NW Lead |")
            lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
            for snap in meta.economy_snapshots[:8]:
                label = _first(snap, "label", "checkpoint")
                t_s = _first(snap, "time_stamp_s", "match_time_s", "time_s")
                if not label:
                    label = _fmt_time(t_s)
                snw = _first(snap, "net_worth", "total_souls")
                rank = _first(snap, "net_worth_rank_in_match")
                nw_cell = f"{_fmt_int(snw)}" + (f" (#{rank})" if rank is not None else "")
                sspm = _first(snap, "souls_per_min", "spm")
                if sspm is None and snw is not None and t_s and float(t_s) > 0:
                    sspm = float(snw) / (float(t_s) / 60.0)
                sources = _first(snap, "soul_sources", "sources", default={}) or {}
                creeps = _first(
                    snap,
                    "lane_souls",
                    "creep_souls",
                    default=_first(sources, "lane_total", "lane_creeps", "creeps", "lane"),
                )
                neutrals = _first(
                    snap,
                    "neutral_souls",
                    "jungle_souls",
                    default=_first(sources, "neutrals", "neutral_camps", "jungle"),
                )
                p_kills = _first(
                    snap,
                    "player_souls",
                    "kill_souls",
                    default=_first(sources, "player_kills", "players", "kills"),
                )
                obj_other = _first(
                    snap,
                    "objective_souls",
                    "other_souls",
                    default=_first(sources, "objectives_boss", "objectives", "bosses", "other"),
                )
                team_lead = _first(snap, "lead", "team_nw_lead", "team_lead", "net_worth_lead")
                lines.append(
                    f"| {label} | {nw_cell} | {_fmt_float(sspm, 0)} | {_fmt_int(creeps)} | "
                    f"{_fmt_int(neutrals)} | {_fmt_int(p_kills)} | {_fmt_int(obj_other)} | {_fmt_signed_int(team_lead)} |"
                )
            lines.append("")

    # Enemy Damage Mix & Defensive Counter-Item Audit (BOTH 6v6 & 4v4)
    lines.append("### Enemy Damage Mix & Item Build Audit")
    lines.append("")
    edp = meta.enemy_damage_profile or {}
    if edp:
        w_dmg = _first(edp, "weapon_damage", "weapon_total", "gun_damage")
        s_dmg = _first(edp, "spirit_damage", "spirit_total", "tech_damage")
        o_dmg = _first(edp, "misc_damage", "other_damage", "other_total")
        w_pct = _first(edp, "weapon_share_pct", "weapon_pct")
        s_pct = _first(edp, "spirit_share_pct", "spirit_pct")
        if w_pct is not None and 0.0 < float(w_pct) <= 1.0:
            w_pct = float(w_pct) * 100.0
        if s_pct is not None and 0.0 < float(s_pct) <= 1.0:
            s_pct = float(s_pct) * 100.0
        core_split = edp.get("weapon_vs_spirit_pct") or {}
        dominant = _first(edp, "dominant_threat_type", "dominant_type", "primary_damage_type")
        core_note = (
            f" (Core W/S: `{core_split.get('weapon', 0):.1f}%` / `{core_split.get('spirit', 0):.1f}%`)"
            if isinstance(core_split, dict) and core_split
            else ""
        )
        lines.append(
            f"- **Enemy Damage Taken Profile**: Weapon `{_fmt_int(w_dmg)}` ({_fmt_pct_100(w_pct)}) | "
            f"Spirit `{_fmt_int(s_dmg)}` ({_fmt_pct_100(s_pct)}) | "
            f"Misc/Other `{_fmt_int(o_dmg)}`{core_note} — **Skew: `{dominant or 'unknown'}`**"
        )
        top_threats = _first(
            edp, "top_enemy_dealers", "top_threats", "top_attackers", "enemy_breakdown", default=[]
        )
        if isinstance(top_threats, list) and top_threats:
            threat_strs = []
            for th in top_threats[:5]:
                if isinstance(th, dict):
                    hname = _first(th, "hero_name", "hero", "name", default="Enemy")
                    tdmg = _first(th, "total_damage", "damage", "damage_to_target")
                    tsh = _first(th, "share_pct")
                    dtype = _first(th, "dominant_type", "type", default="")
                    extra = f", {_fmt_pct_100(tsh)}" if tsh is not None else (f" {dtype}" if dtype else "")
                    threat_strs.append(f"{hname} ({_fmt_int(tdmg)}{extra})")
                else:
                    threat_strs.append(str(th))
            lines.append(f"- **Top Enemy Damage Dealers**: {', '.join(threat_strs)}")

        top_srcs = edp.get("top_damage_sources") or []
        if isinstance(top_srcs, list) and top_srcs:
            src_strs = [
                f"{s.get('source_name', '?')} ({_fmt_int(s.get('damage'))})"
                for s in top_srcs[:5]
                if isinstance(s, dict)
            ]
            if src_strs:
                lines.append(f"- **Top Lethal Damage Sources**: {', '.join(src_strs)}")

        cc_ms = edp.get("cc_received_ms") or {}
        if isinstance(cc_ms, dict) and cc_ms:
            cc_parts = [f"{k}: `{v / 1000.0:.1f}s`" for k, v in list(cc_ms.items())[:5] if v]
            if cc_parts:
                lines.append(f"- **Crowd Control Received**: {' | '.join(cc_parts)}")
        lines.append("")

    ba = meta.build_audit or {}
    if ba:
        cat_counts = _first(ba, "slot_counts", "category_counts", "by_slot", default={})
        tier_counts = _first(ba, "tier_counts", default={})
        if isinstance(cat_counts, dict) and cat_counts:
            cat_str = " | ".join(f"{k}: `{v}`" for k, v in cat_counts.items())
            tier_str = (
                " — Tiers: " + " / ".join(f"{k}:`{v}`" for k, v in tier_counts.items())
                if isinstance(tier_counts, dict) and tier_counts
                else ""
            )
            lines.append(f"- **Item Slot Mix**: {cat_str}{tier_str}")

        actives_owned = _first(ba, "active_items", "owned_actives", default=[])
        if actives_owned:
            act_names = [
                f"{a['name']} (@ {_fmt_time(a.get('game_time_s'))})"
                if isinstance(a, dict) and "name" in a and a.get("game_time_s") is not None
                else (a["name"] if isinstance(a, dict) and "name" in a else str(a))
                for a in actives_owned
            ]
            lines.append(f"- **Active Items Purchased**: {', '.join(act_names)}")

        def_groups = [
            ("Spirit Def", ba.get("spirit_defense_items") or []),
            ("Weapon Def", ba.get("weapon_defense_items") or []),
            ("CC Def", ba.get("cc_defense_items") or []),
        ]
        def_parts: list[str] = []
        for lbl, items_list in def_groups:
            if items_list:
                names = [
                    f"{c['name']} (@ {_fmt_time(c.get('game_time_s'))})"
                    if isinstance(c, dict) and "name" in c
                    else str(c)
                    for c in items_list
                ]
                def_parts.append(f"{lbl}: {', '.join(names)}")
        counters_bought = _first(ba, "counter_items_bought", "defensive_items", "counters_bought", default=[])
        if def_parts:
            lines.append(f"- **Defensive / Counter Items Bought**: {' | '.join(def_parts)}")
        elif counters_bought:
            cb_names = [c["name"] if isinstance(c, dict) and "name" in c else str(c) for c in counters_bought]
            lines.append(f"- **Defensive / Counter Items Bought**: {', '.join(cb_names)}")

        missing_counters = _first(ba, "missing_counters", "recommended_counters", "counter_gaps", default=[])
        if missing_counters:
            lines.append(f"- **Counter-Item Gaps Flagged**: {', '.join(str(x) for x in missing_counters)}")

        audit_notes = _first(ba, "defense_audit_notes", "notes", "findings", default=[])
        if isinstance(audit_notes, list):
            for note in audit_notes[:5]:
                lines.append(f"- **Defense Audit**: {note}")
        lines.append("")

        timeline = _first(ba, "purchase_timeline", "items", "timeline", default=[])
        if isinstance(timeline, list) and timeline:
            lines.append("#### Chronological Item Purchase & Imbue Timeline")
            lines.append("")
            lines.append("| Time | Item | Slot / Tier | Cost | Active | Status / Imbue |")
            lines.append("| ---: | --- | --- | ---: | --- | --- |")
            for item in timeline[:26]:
                if not isinstance(item, dict):
                    continue
                t_buy = _first(item, "game_time_s", "buy_time_s", "time_s")
                iname = _first(item, "name", "item_name", default=f"Item #{_first(item, 'item_id', default='?')}")
                slot = _first(item, "slot_type", "slot", "item_slot_type", "category", default="—")
                tier = _first(item, "tier")
                slot_cell = f"{slot} T{tier}" if tier else str(slot)
                cost = _first(item, "cost", "soul_cost")
                is_act = "YES" if _first(item, "active", "is_active", "is_active_item", default=False) else "—"
                notes = []
                sold_t = _first(item, "sold_time_s", "sell_time_s")
                if sold_t is not None and float(sold_t) > 0:
                    notes.append(f"Sold @ {_fmt_time(sold_t)}")
                imbue = _first(item, "imbued_ability_name", "imbued_ability", "imbue_target")
                if imbue:
                    notes.append(f"Imbued: {imbue}")
                if _first(item, "flags", "note"):
                    notes.append(str(_first(item, "flags", "note")))
                lines.append(
                    f"| {_fmt_time(t_buy)} | {iname} | {slot_cell} | {_fmt_int(cost)} | {is_act} | {'; '.join(notes) or 'Kept'} |"
                )
            if len(timeline) > 26:
                lines.append(f"| … | _(+{len(timeline) - 26} additional items truncated for budget)_ | | | | |")
            lines.append("")

    # Live Patch Benchmarks
    pb = meta.patch_benchmarks or {}
    if pb:
        lines.append("### Live Patch Benchmarks")
        lines.append("")
        hero_wr = _first(pb, "hero_winrate", "winrate", "patch_winrate")
        top_builds = pb.get("top_hero_builds") or []
        purchased_wpa = pb.get("purchased_item_wpa") or []
        missed_wpa = _first(pb, "missed_high_wpa_items", "top_items", "high_wpa_items", default=[])
        matchups = _first(pb, "enemy_matchups", "hard_counters", "counter_notes", default=[])
        emitted_any = False

        if hero_wr is not None:
            lines.append(f"- **Patch Hero Winrate ({report.target_hero})**: {_fmt_pct_auto(hero_wr)}")
            emitted_any = True
        if isinstance(top_builds, list) and top_builds:
            b_strs = [
                f"Build `{b.get('hero_build_id')}` ({_fmt_pct_100(b.get('winrate_pct'))} over {_fmt_int(b.get('matches'))}g)"
                for b in top_builds[:3]
                if isinstance(b, dict)
            ]
            if b_strs:
                lines.append(f"- **Top Patch Builds**: {', '.join(b_strs)}")
                emitted_any = True
        if isinstance(purchased_wpa, list) and purchased_wpa:
            p_strs = [
                f"{it.get('name')} ({float(it.get('wpa', 0.0)):+.2f} WPA{', ' + str(it.get('grade')) if it.get('grade') else ''})"
                for it in purchased_wpa[:6]
                if isinstance(it, dict)
            ]
            if p_strs:
                lines.append(f"- **Purchased Item Patch WPA**: {', '.join(p_strs)}")
                emitted_any = True
        if isinstance(missed_wpa, list) and missed_wpa:
            m_strs = []
            for ti in missed_wpa[:6]:
                if isinstance(ti, dict):
                    nm = _first(ti, "name", "item_name", default=str(_first(ti, "item_id", default="?")))
                    if "wpa" in ti and ti["wpa"] is not None:
                        grade = f", {ti['grade']}" if ti.get("grade") else ""
                        m_strs.append(f"{nm} ({float(ti['wpa']):+.2f} WPA{grade})")
                    elif _first(ti, "winrate", "win_rate") is not None:
                        m_strs.append(f"{nm} ({_fmt_pct_auto(_first(ti, 'winrate', 'win_rate'))})")
                    else:
                        m_strs.append(nm)
                else:
                    m_strs.append(str(ti))
            if m_strs:
                lines.append(f"- **Unbought High-WPA Patch Items**: {', '.join(m_strs)}")
                emitted_any = True
        if isinstance(matchups, list) and matchups:
            c_strs = []
            for c in matchups[:6]:
                if isinstance(c, dict):
                    nm = _first(c, "enemy_hero_name", "hero_name", "enemy_hero", "name", default="Enemy")
                    wr_pct = _first(c, "winrate_pct")
                    wr_raw = _first(c, "winrate", "matchup_winrate")
                    wr_str = _fmt_pct_100(wr_pct) if wr_pct is not None else _fmt_pct_auto(wr_raw)
                    c_strs.append(f"vs {nm} ({wr_str})")
                else:
                    c_strs.append(str(c))
            if c_strs:
                lines.append(f"- **Patch Enemy Matchups ({report.target_hero})**: {', '.join(c_strs)}")
                emitted_any = True
        if not emitted_any:
            lines.append("- _Live patch analytics unavailable or empty for this hero/mode._")
        lines.append("")

    if meta.key_leaks:
        lines.append("### Metadata Key Leaks Flagged")
        lines.append("")
        for leak in meta.key_leaks[:6]:
            sev = str(_first(leak, "severity", default="info")).upper()
            title = _first(leak, "title", "label", "name", default="Leak")
            metric = _first(leak, "metric")
            detail = _first(leak, "detail", "summary", "evidence", "description", default="")
            metric_part = f" (`{metric}`)" if metric else ""
            lines.append(f"- **[{sev}] {title}**{metric_part}: {detail}")
        lines.append("")

    return lines


def _render_demo_scorecard_section(
    report: MatchForensicsReport,
    scorecard: dict[str, Any],
) -> list[str]:
    lines: list[str] = []
    lines.append("## 3. Tick-Level `.dem` Execution Scorecard (64 Hz Replay Forensics)")
    lines.append("")

    demo = report.demo
    is_brawl = report.game_mode == 4
    if demo is None or not scorecard.get("has_demo"):
        if is_brawl:
            lines.append(
                "_Demo `.dem` forensics skipped (`--no-demo` mode or demo unavailable). "
                "Re-run without `--no-demo` to inspect 64 Hz pawn trajectories, "
                "unused off-cooldown actives, minimap reveal timings, and combat micro._"
            )
        else:
            lines.append(
                "_Demo `.dem` forensics skipped (`--no-demo` mode or demo unavailable). "
                "Re-run without `--no-demo` to inspect 64 Hz pawn trajectories, unspent souls at death, "
                "unused off-cooldown actives, minimap reveal timings, and combat micro._"
            )
        lines.append("")
        return lines

    lines.append(
        f"_Replay telemetry extracted in `{demo.query_count}` SQL queries (`{demo.cost_units}` API units; "
        f"`game_start_curtime={demo.game_start_curtime:.2f}`, `tick_offset={demo.tick_offset}`)._"
    )
    lines.append("")

    total_d = scorecard["total_deaths_analyzed"]
    hoard_verdict = (
        "CRITICAL"
        if scorecard["deaths_ge_3200"] > 0
        else ("LEAK" if scorecard["deaths_ge_1600"] > 0 else "CLEAN")
    )
    unused_verdict = "LEAK" if scorecard["deaths_with_any_unused"] > 0 else "CLEAN"
    warn_verdict = (
        "HIGH LEAK"
        if scorecard["warned_pct"] >= 50.0 and scorecard["warned_deaths"] >= 2
        else ("WATCH" if scorecard["warned_deaths"] > 0 else "CLEAN")
    )

    lines.append("| Execution Dimension | Match Value | Threshold / Target | Verdict |")
    lines.append("| --- | --- | --- | --- |")
    if not is_brawl:
        lines.append(
            f"| **Unspent Souls Hoarded at Death** | "
            f"Avg `{scorecard['avg_unspent_souls']:,.0f}` / Max `{scorecard['max_unspent_souls']:,}` | "
            f"`>= 1,600` warn ({scorecard['deaths_ge_1600']}x), `>= 3,200` crit ({scorecard['deaths_ge_3200']}x) | "
            f"**{hoard_verdict}** |"
        )
    lines.append(
        f"| **Unused Off-CD Actives & Escape/Ult at Death** | "
        f"`{scorecard['deaths_with_any_unused']}/{total_d}` deaths "
        f"(Actives: `{scorecard['deaths_with_unused_actives']}`, Abilities: `{scorecard['deaths_with_unused_abilities']}`) | "
        f"`0` deaths with unused panic buttons | **{unused_verdict}** |"
    )
    lines.append(
        f"| **Minimap Gank-Awareness Ratio** | "
        f"`{scorecard['warned_deaths']}` warned (`>=4s`) vs `{scorecard['blind_deaths']}` blind flanks "
        f"(`{scorecard['warned_pct']:.1f}%` warned, avg `{_fmt_float(scorecard['avg_warning_s'], 1, 's')}`) | "
        f"Lower warned-death share = less tunnel vision | **{warn_verdict}** |"
    )
    lines.append(
        f"| **Combat Damage Taken Mix (64 Hz Match)** | "
        f"Weapon `{scorecard['damage_taken_weapon']:,.0f}` ({scorecard['weapon_taken_pct']:.1f}%) / "
        f"Spirit `{scorecard['damage_taken_spirit']:,.0f}` ({scorecard['spirit_taken_pct']:.1f}%) / "
        f"Other `{scorecard['damage_taken_other']:,.0f}` | Match armor & resistances to mix | INFO |"
    )
    dealt_parts = f"Dealt `{scorecard['damage_dealt_total']:,.0f}`"
    if scorecard.get("damage_dealt_weapon") is not None and scorecard.get("damage_dealt_spirit") is not None:
        dealt_parts += (
            f" (W `{float(scorecard['damage_dealt_weapon']):,.0f}` / "
            f"S `{float(scorecard['damage_dealt_spirit']):,.0f}`)"
        )
    lines.append(
        f"| **Combat Micro (Dealt / Crit / Shields)** | "
        f"{dealt_parts} · Headshot/Crit `{_fmt_pct_100(scorecard['headshot_crit_rate_pct'])}` · "
        f"Shield Absorbed `{scorecard['damage_absorbed']:,.0f}` | Track crit & barrier efficiency | INFO |"
    )

    mp = scorecard["melee_parry"]
    mp_heavy = _first(mp, "target_heavy_melees", "heavy_melee_attempts", "heavy_melees", default=0)
    mp_parries = _first(mp, "target_parries", "parry_attempts", "parries", default=0)
    mp_parried = _first(mp, "potential_parried_melees", default=0)
    mp_counter = _first(mp, "successful_counter_parries", default=0)
    raw_mp_note = _first(mp, "summary", "note")
    mp_target_txt = (
        str(raw_mp_note).replace("|", "·")
        if raw_mp_note
        else f"Parried by enemy: `{mp_parried}` · Counter-parries: `{mp_counter}`"
    )
    lines.append(
        f"| **Heavy Melee & Parry Trades** | "
        f"Heavy melees: `{mp_heavy}` · Parries: `{mp_parries}` | {mp_target_txt} | INFO |"
    )

    pings = scorecard["pings"]
    total_pings = _first(pings, "total_pings", "map_pings", "count", default=0)
    ally_pings = _first(pings, "ally_pings")
    ally_pre_pings = _first(
        pings,
        "ally_pings_before_deaths",
        "pre_death_ally_pings",
        default=sum(m.ally_pings_pre_window for m in demo.moments),
    )
    ping_val = (
        f"Match pings: `{total_pings}`"
        + (f" (ally `{ally_pings}`)" if ally_pings is not None else "")
        + f" · Pre-death ally pings: `{ally_pre_pings}`"
    )
    lines.append(
        f"| **Ping Comms & Danger Signals** | "
        f"{ping_val} | React to danger/retreat pings immediately | INFO |"
    )
    lines.append("")

    notable_mp = mp.get("notable_exchanges") or []
    if notable_mp:
        lines.append("- **Notable Melee/Parry Exchanges**: " + " | ".join(str(x) for x in notable_mp[:5]))
        lines.append("")

    # Per-death audit table (mode-aware: includes Unspent Souls for 6v6 Standard, omits for 4v4 Street Brawl)
    unused_by_didx = {
        int(u["death_index"]): u
        for u in scorecard.get("unused_per_death", [])
        if isinstance(u, dict) and u.get("death_index") is not None
    }
    if not is_brawl and scorecard["unspent_rows"]:
        lines.append("### Unspent Souls & Unused Off-CD Items at Death (Per-Death Audit)")
        lines.append("")
        lines.append("| Death # | Match Time | Unspent Souls | Killer | Unused Off-CD Actives / Abilities | Flag |")
        lines.append("| ---: | ---: | ---: | --- | --- | --- |")
        for idx, row in enumerate(scorecard["unspent_rows"][:15], start=1):
            d_idx = int(_first(row, "death_index", default=idx))
            t_s = _first(row, "match_time_s", "time_s")
            souls = int(_first(row, "unspent_souls", "souls", "gold", default=0) or 0)
            killer = _first(row, "killer_hero", "killer", default="—")
            u_entry = unused_by_didx.get(d_idx, {})
            u_names = list(u_entry.get("unused_actives") or []) + list(u_entry.get("unused_abilities") or [])
            u_str = ", ".join(u_names[:4]) if u_names else "—"
            flag = (
                "**CRIT >= 3,200**"
                if souls >= UNSPENT_SOULS_CRIT
                else ("**WARN >= 1,600**" if souls >= UNSPENT_SOULS_WARN else "OK")
            )
            lines.append(
                f"| #{d_idx} | {_fmt_time(t_s)} | {souls:,} | {killer} | {u_str} | {flag} |"
            )
        lines.append("")
    elif is_brawl and scorecard.get("unused_per_death"):
        killer_by_didx = {
            int(m["death_index"]): str(m.get("killer_hero") or "—")
            for m in scorecard.get("minimap_per_death", [])
            if isinstance(m, dict) and m.get("death_index") is not None
        }
        for m_obj in demo.moments:
            if m_obj.kind == "death" and m_obj.killer_hero:
                # Match by nearest match_time_s if death_index wasn't in minimap_per_death
                for u_row in scorecard.get("unused_per_death", []):
                    if abs(float(u_row.get("match_time_s", -999)) - m_obj.match_time_s) <= 1.0:
                        killer_by_didx.setdefault(int(u_row["death_index"]), m_obj.killer_hero)
        lines.append("### Unused Off-CD Actives & Abilities at Death (Per-Death Audit)")
        lines.append("")
        lines.append("| Death # | Match Time | Killer | Unused Off-CD Actives / Abilities | Status |")
        lines.append("| ---: | ---: | --- | --- | --- |")
        for idx, u_row in enumerate(scorecard["unused_per_death"][:15], start=1):
            d_idx = int(_first(u_row, "death_index", default=idx))
            t_s = _first(u_row, "match_time_s", "time_s")
            killer = killer_by_didx.get(d_idx, "—")
            u_act = list(u_row.get("unused_actives") or [])
            u_ab = list(u_row.get("unused_abilities") or [])
            u_names = u_act + u_ab
            u_str = ", ".join(u_names[:4]) if u_names else "—"
            status = "**UNUSED CD**" if u_names else "OK"
            lines.append(
                f"| #{d_idx} | {_fmt_time(t_s)} | {killer} | {u_str} | {status} |"
            )
        lines.append("")

    # Unused Actives / Abilities breakdown
    if scorecard["unused_active_counts"] or scorecard["unused_ability_counts"]:
        lines.append("### Unused Off-Cooldown Actives & Escape/Ult Abilities Left on the Table")
        lines.append("")
        if scorecard["unused_active_counts"]:
            act_items = ", ".join(
                f"**{k}** (unused at {v} death{'s' if v != 1 else ''})"
                for k, v in sorted(
                    scorecard["unused_active_counts"].items(), key=lambda kv: kv[1], reverse=True
                )
            )
            lines.append(f"- **Active Items Off-CD at Death**: {act_items}")
        if scorecard["unused_ability_counts"]:
            ab_items = ", ".join(
                f"**{k}** (unused at {v} death{'s' if v != 1 else ''})"
                for k, v in sorted(
                    scorecard["unused_ability_counts"].items(), key=lambda kv: kv[1], reverse=True
                )
            )
            lines.append(f"- **Hero Abilities / Escapes / Ults Off-CD at Death**: {ab_items}")
        lines.append("")

    # Net worth advantage curve summary (aligns numerically with overview.png)
    if demo.net_worth_timeline:
        lead_key = None
        for sample in demo.net_worth_timeline:
            for candidate in ("lead", "target_team_lead", "team_lead", "net_worth_lead"):
                if candidate in sample and sample[candidate] is not None:
                    lead_key = candidate
                    break
            if lead_key:
                break
        if lead_key:
            points = [
                (float(_first(s, "match_time_s", "time_s", default=0.0) or 0.0), float(s[lead_key]))
                for s in demo.net_worth_timeline
                if s.get(lead_key) is not None
            ]
            if points:
                peak_t, peak_v = max(points, key=lambda x: x[1])
                low_t, low_v = min(points, key=lambda x: x[1])
                end_t, end_v = points[-1]
                lines.append("### Team Net-Worth Advantage Curve (`overview.png`)")
                lines.append("")
                lines.append(
                    f"- **Peak Lead**: `{peak_v:+,.0f}` souls @ `{_fmt_time(peak_t)}` | "
                    f"**Deepest Deficit**: `{low_v:+,.0f}` souls @ `{_fmt_time(low_t)}` | "
                    f"**Final Lead**: `{end_v:+,.0f}` souls @ `{_fmt_time(end_t)}`"
                )
                lines.append("")

    return lines


def _coaching_questions_for_moment(
    moment: KeyMoment,
    sheet_filename: str,
    game_mode: int,
) -> list[str]:
    questions: list[str] = []
    if moment.unused_actives or moment.unused_abilities:
        unused_str = ", ".join(moment.unused_actives + moment.unused_abilities)
        questions.append(
            f"You died with **{unused_str}** off cooldown—inspect `{sheet_filename}` between "
            f"`-4.0s` and `-1.0s`: at which exact beat could triggering it have broken enemy burst or created an escape?"
        )
    if game_mode != 4 and moment.unspent_souls >= UNSPENT_SOULS_WARN:
        questions.append(
            f"You entered this skirmish carrying **{moment.unspent_souls:,} unspent souls**—what map "
            f"trigger kept you on the field instead of resetting to shop for a power spike first?"
        )
    if moment.minimap_warning_s is not None and moment.minimap_warning_s >= MINIMAP_WARN_THRESHOLD_S:
        questions.append(
            f"The killer/assister was visible on team minimap **{moment.minimap_warning_s:.1f}s** before "
            f"engagement/death—looking at the gold FOV yaw cone in `{sheet_filename}`, why did your aim stay committed "
            f"instead of disengaging early?"
        )
    else:
        questions.append(
            f"This engagement had limited/no prior minimap warning (`{_fmt_float(moment.minimap_warning_s, 1, 's')}`)—"
            f"check your spacing to hard cover and teammate crossfires in `{sheet_filename}` at `-6.0s` and `-2.0s`."
        )

    total_in = moment.damage_taken_weapon + moment.damage_taken_spirit + moment.damage_taken_other
    if total_in > 0 and moment.damage_taken_spirit / total_in >= 0.55 and len(questions) < 3:
        questions.append(
            f"Spirit damage accounted for **{100.0 * moment.damage_taken_spirit / total_in:.0f}%** of lethal "
            f"damage here (`{moment.damage_taken_spirit:,.0f}` Spirit vs `{moment.damage_taken_weapon:,.0f}` Weapon)—"
            f"did you respect key enemy ability cooldowns or need Spirit resistance earlier?"
        )
    elif game_mode == 4 and len(questions) < 3:
        questions.append(
            f"In 4v4 Street Brawl, losing this trade swings the round instantly—check `{sheet_filename}` "
            f"to see whether waiting 2-3s for teammate engage or drafting a defensive item flips the TTK."
        )
    elif len(questions) < 3:
        questions.append(
            f"Compare your target selection and retreat angle across the 3x3 cells of `{sheet_filename}`—"
            f"was this fight worth committing to given your HP trajectory and ally positions?"
        )

    return questions[:3]


def _sample_telemetry_beats(
    moment: KeyMoment,
    telemetry: FightWindowTelemetry | None,
) -> list[str]:
    """Build compact chronological snapshot beats + top combat/ability events for a moment."""
    if telemetry is None:
        return []

    lines: list[str] = []

    # 1. Sampled positional / HP beats from frames_by_tick (max 6 beats)
    frames = telemetry.frames_by_tick or {}
    if frames:
        sorted_ticks = sorted(frames.keys())
        if len(sorted_ticks) <= 6:
            chosen_ticks = sorted_ticks
        else:
            step = (len(sorted_ticks) - 1) / 5.0
            chosen_ticks = list(dict.fromkeys(sorted_ticks[round(i * step)] for i in range(6)))

        beat_rows: list[str] = []
        for tk in chosen_ticks:
            snaps: list[PlayerActorSnapshot] = frames.get(tk, [])
            if not snaps:
                continue
            target = next((s for s in snaps if s.is_target), None)
            t_rel = (target.match_time_s if target else snaps[0].match_time_s) - moment.match_time_s
            if target:
                hp_pct = (100.0 * target.health / target.max_health) if target.max_health > 0 else 0.0
                target_team = target.team
                enemies_near = 0
                allies_near = 0
                revealed_enemies = 0
                for s in snaps:
                    if s.is_target:
                        continue
                    dist = math.hypot(s.x - target.x, s.y - target.y)
                    if dist <= 2200.0:
                        if s.team == target_team:
                            allies_near += 1
                        else:
                            enemies_near += 1
                            if s.revealed_to_target_team:
                                revealed_enemies += 1
                beat_rows.append(
                    f"| `{_fmt_signed_time(t_rel)}` | `{target.health}/{target.max_health}` ({hp_pct:.0f}%) | "
                    f"`{target.yaw_deg:.0f}°` | {allies_near} ally / {enemies_near} enemy ({revealed_enemies} vis) | "
                    f"`({target.x:.0f}, {target.y:.0f})` |"
                )
        if beat_rows:
            lines.append("#### Tactical Window Beats")
            lines.append("")
            lines.append("| Rel Time | Target HP | Aim Yaw | Nearby (<=2200u) | World (X, Y) |")
            lines.append("| ---: | --- | ---: | --- | --- |")
            lines.extend(beat_rows)
            lines.append("")

    # 2. Compact high-impact combat/ability/melee/ping log (capped at 12 events)
    events: list[tuple[float, str, str]] = []
    dmg_list = list(telemetry.damage_events or [])
    if len(dmg_list) > 8:
        dmg_list = sorted(dmg_list, key=lambda d: d.damage, reverse=True)[:8]
    for dmg in dmg_list:
        t_rel = dmg.match_time_s - moment.match_time_s
        abs_str = f", absorbed {dmg.damage_absorbed:.0f}" if dmg.damage_absorbed > 0 else ""
        crit_str = " [CRIT]" if dmg.crit_damage > 0 or dmg.hitgroup_id == 1 else ""
        ab = f" via {dmg.ability_name}" if dmg.ability_name else ""
        events.append(
            (
                t_rel,
                f"DMG ({dmg.damage:.0f})",
                f"{dmg.attacker_name} -> {dmg.victim_name} for **{dmg.damage:.0f}**{ab}{crit_str}{abs_str}",
            )
        )

    for cast in (telemetry.ability_casts or [])[:6]:
        t_s = _first(cast, "match_time_s", "time_s", default=moment.match_time_s)
        t_rel = float(t_s) - moment.match_time_s
        caster = _first(cast, "caster_hero", "caster_name", "hero_name", "player_name", default="Hero")
        ab_name = _first(cast, "ability_name", "ability", default="Ability")
        events.append((t_rel, "ABILITY", f"{caster or 'Hero'} cast **{ab_name}**"))

    for mp_ev in (telemetry.melee_parry_events or [])[:4]:
        t_s = _first(mp_ev, "match_time_s", "time_s", default=moment.match_time_s)
        t_rel = float(t_s) - moment.match_time_s
        actor = _first(mp_ev, "hero_name", "actor_name", default="Hero")
        kind = _first(mp_ev, "kind", "event_type", default="Melee/Parry")
        note = _first(mp_ev, "note", "detail", default="")
        events.append((t_rel, "MELEE", f"{actor or 'Hero'} {kind}{': ' + str(note) if note else ''}"))

    for pg in (telemetry.pings or [])[:4]:
        t_s = _first(pg, "match_time_s", "time_s", default=moment.match_time_s)
        t_rel = float(t_s) - moment.match_time_s
        sender = _first(pg, "sender_hero", "sender_name", "hero_name", default="Ally")
        ptype = _first(pg, "ping_type", "kind", default="map_ping")
        extra = _first(pg, "pinged_hero_name", "ability_name", default="")
        extra_str = f" ({extra})" if extra else ""
        events.append((t_rel, "PING", f"{sender or 'Ally'} sent **{ptype}**{extra_str}"))

    if events:
        events.sort(key=lambda e: e[0])
        lines.append("#### Key Combat & Event Log (Top Window Exchanges)")
        lines.append("")
        lines.append("| Rel Time | Type | Event Detail |")
        lines.append("| ---: | --- | --- |")
        for t_rel, etype, detail in events[:12]:
            lines.append(f"| `{_fmt_signed_time(t_rel)}` | `{etype}` | {detail} |")
        lines.append("")

    return lines


def _render_moments_section(
    report: MatchForensicsReport,
    image_paths: Sequence[Path],
    video_sheet_paths: Sequence[Path],
    replay_cfg_path: Path | None,
) -> list[str]:
    lines: list[str] = []
    lines.append("## 4. Moment-by-Moment Fight Forensics")
    lines.append("")

    demo = report.demo
    moments = list(demo.moments) if demo else []
    if not moments:
        lines.append(
            "_No tick-level moments extracted (`.meta`-only mode or 0 high-leverage events). "
            "See `overview.png` and Section 2 for match-level macro analysis._"
        )
        lines.append("")
        return lines

    img_names = [Path(p).name for p in image_paths]
    vid_names = [Path(p).name for p in video_sheet_paths]

    for idx, moment in enumerate(moments, start=1):
        sheet_name = f"moment_{idx}.png"
        if sheet_name not in img_names:
            matched = next((n for n in img_names if moment.moment_id in n or f"_{idx}." in n), sheet_name)
            sheet_name = matched

        vid_sheet = next((n for n in vid_names if f"video_moment_{idx}" in n), None)
        hud_strip = next((n for n in vid_names if f"hud_strip_{idx}" in n), None)

        headline = moment.headline or f"{moment.kind.upper()} @ {_fmt_time(moment.match_time_s)}"
        lines.append(f"### Moment #{idx} (`{moment.moment_id}`) — {headline}")
        lines.append("")

        u, v = minimap_uv(moment.pos_xyz[0], moment.pos_xyz[1])
        visual_refs = [f"Tactical Contact Sheet: `{sheet_name}`"]
        if vid_sheet:
            visual_refs.append(f"POV 3x3 Sheet: `{vid_sheet}`")
        if hud_strip:
            visual_refs.append(f"1:1 HUD Strip: `{hud_strip}`")
        if replay_cfg_path is not None:
            visual_refs.append(f"Replay Jump Alias: `coach_m{idx}` (tick `{moment.start_tick}`)")

        lines.append(
            f"- **Timestamp**: `{_fmt_time(moment.match_time_s)}` "
            f"(window `{_fmt_time(moment.start_time_s)}–{_fmt_time(moment.end_time_s)}`, "
            f"ticks `{moment.start_tick}–{moment.end_tick}`, severity `{moment.severity_score:.1f}`)"
        )
        lines.append(
            f"- **Context**: Kind=`{moment.kind}` | Killer=`{moment.killer_hero or '—'}` | "
            f"TTK=`{_fmt_float(moment.ttk_s, 2, 's')}` | "
            f"Pos=`({moment.pos_xyz[0]:.0f}, {moment.pos_xyz[1]:.0f}, {moment.pos_xyz[2]:.0f})` "
            f"(minimap UV `{u:.2f}, {v:.2f}`)"
        )
        lines.append(f"- **Linked Visuals**: {' | '.join(visual_refs)}")
        lines.append("")

        souls_flag = (
            "CRIT >=3.2k"
            if moment.unspent_souls >= UNSPENT_SOULS_CRIT
            else ("WARN >=1.6k" if moment.unspent_souls >= UNSPENT_SOULS_WARN else "OK")
        )
        warn_txt = (
            f"{moment.minimap_warning_s:.1f}s prior reveal"
            if moment.minimap_warning_s is not None and moment.minimap_warning_s > 0
            else "Blind flank / no prior reveal"
        )
        unused_act_txt = ", ".join(moment.unused_actives) if moment.unused_actives else "None"
        unused_ab_txt = ", ".join(moment.unused_abilities) if moment.unused_abilities else "None"
        dmg_in_total = (
            moment.damage_taken_weapon + moment.damage_taken_spirit + moment.damage_taken_other
        )
        if dmg_in_total > 0:
            dmg_mix_txt = (
                f"W {moment.damage_taken_weapon:,.0f} ({100.0 * moment.damage_taken_weapon / dmg_in_total:.0f}%) / "
                f"S {moment.damage_taken_spirit:,.0f} ({100.0 * moment.damage_taken_spirit / dmg_in_total:.0f}%) / "
                f"O {moment.damage_taken_other:,.0f}"
            )
        else:
            dmg_mix_txt = "—"

        if report.game_mode == 4:
            lines.append("| TTK | Unused Off-CD Actives | Unused Off-CD Abilities | Minimap Warning | Damage Taken (W / S / O) | Dealt / Crit | Ally Pings |")
            lines.append("| --- | --- | --- | --- | --- | --- | ---: |")
            lines.append(
                f"| `{_fmt_float(moment.ttk_s, 1, 's')}` | {unused_act_txt} | {unused_ab_txt} | "
                f"{warn_txt} | {dmg_mix_txt} | `{moment.damage_dealt_total:,.0f}` / {_fmt_pct_auto(moment.headshot_crit_rate)} | "
                f"{moment.ally_pings_pre_window} |"
            )
        else:
            lines.append("| Unspent Souls | Unused Off-CD Actives | Unused Off-CD Abilities | Minimap Warning | Damage Taken (W / S / O) | Dealt / Crit | Ally Pings |")
            lines.append("| --- | --- | --- | --- | --- | --- | ---: |")
            lines.append(
                f"| `{moment.unspent_souls:,}` ({souls_flag}) | {unused_act_txt} | {unused_ab_txt} | "
                f"{warn_txt} | {dmg_mix_txt} | `{moment.damage_dealt_total:,.0f}` / {_fmt_pct_auto(moment.headshot_crit_rate)} | "
                f"{moment.ally_pings_pre_window} |"
            )
        lines.append("")

        if moment.melee_parry_notes:
            lines.append(
                "- **Melee / Parry Notes**: " + "; ".join(str(n) for n in moment.melee_parry_notes)
            )
            lines.append("")

        telemetry = demo.window_telemetry.get(moment.moment_id) if demo else None
        lines.extend(_sample_telemetry_beats(moment, telemetry))

        questions = _coaching_questions_for_moment(moment, sheet_name, report.game_mode)
        lines.append("**Coaching Questions for AI Coach:**")
        for q in questions:
            lines.append(f"- {q}")
        lines.append("")

    return lines


def _render_action_plan_section(action_plan: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    lines.append("## 5. Concrete Prioritized Action Plan (Top 3 Highest-ROI Fixes)")
    lines.append("")
    for item in action_plan:
        lines.append(
            f"### #{item['rank']}. {item['title']} _({item['category']} — Impact Score {item['impact_score']:.0f}/100)_"
        )
        lines.append(f"- **Match Evidence**: {item['evidence']}")
        lines.append(f"- **Root Cause**: {item['root_cause']}")
        lines.append(f"- **Next-Game Habit / Drill**: {item['drill']}")
        lines.append(f"- **Target Metric**: {item['target_metric']}")
        lines.append("")
    return lines


def build_match_digest(
    report: MatchForensicsReport,
    image_paths: list[Path],
    video_sheet_paths: list[Path] | None = None,
    replay_cfg_path: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the dense LLM coaching markdown digest and structured JSON packet.

    Uses a fixpoint token convergence loop so the text token count printed inside
    the Verified Token Budget Audit Table matches `estimate_text_tokens(markdown)`
    exactly.
    """
    tactical_paths = [Path(p) for p in (image_paths or [])]
    video_paths = [Path(p) for p in (video_sheet_paths or [])]

    tactical_est = estimate_image_tokens(tactical_paths)
    video_est = estimate_image_tokens(video_paths)
    scorecard = _extract_scorecard(report)
    action_plan = _build_prioritized_action_plan(report, scorecard)

    generated_at = report.generated_at or datetime.now(timezone.utc).isoformat()
    outcome_str = "WIN" if report.won else "LOSS"

    header_lines = [
        f"# Deadlock Coaching Digest — Match `{report.match_id}`",
        "",
        (
            f"**Player**: `{report.target_name}` (`account_id={report.account_id}`) | "
            f"**Hero**: **{report.target_hero}** | "
            f"**Mode**: `{report.game_mode_label}` (`game_mode={report.game_mode}`) | "
            f"**Outcome**: **{outcome_str}** | "
            f"**Duration**: `{_fmt_time(report.duration_s)}`"
        ),
        (
            f"**Generated**: `{generated_at}` | "
            f"**Forensics Depth**: `{'64 Hz .dem + .meta' if report.demo is not None else '.meta only (--no-demo)'}`"
        ),
        "",
    ]

    roster_lines = _render_roster_section(report)
    body_lines: list[str] = []
    body_lines.extend(_render_macro_and_build_section(report))
    body_lines.extend(_render_demo_scorecard_section(report, scorecard))
    body_lines.extend(_render_moments_section(report, tactical_paths, video_paths, replay_cfg_path))
    body_lines.extend(_render_action_plan_section(action_plan))

    est_tokens = 5000
    est_chars = 20000
    est_words = 3000
    markdown = ""
    for _ in range(5):
        audit_lines = _render_token_audit_section(
            report=report,
            text_tokens=est_tokens,
            text_chars=est_chars,
            text_words=est_words,
            tactical_est=tactical_est,
            video_est=video_est,
            replay_cfg_path=replay_cfg_path,
        )
        candidate = "\n".join(header_lines + audit_lines + roster_lines + body_lines).strip() + "\n"
        new_chars = len(candidate)
        new_words = len(candidate.split())
        new_tokens = estimate_text_tokens(candidate)
        markdown = candidate
        if new_tokens == est_tokens and new_chars == est_chars:
            break
        est_tokens = new_tokens
        est_chars = new_chars
        est_words = new_words

    final_text_tokens = estimate_text_tokens(markdown)
    total_high_res = (
        final_text_tokens
        + tactical_est["total_high_res_tokens"]
        + video_est["total_high_res_tokens"]
    )
    total_tile = (
        final_text_tokens
        + tactical_est["total_tile_tokens"]
        + video_est["total_tile_tokens"]
    )

    token_budget = {
        "text_chars": len(markdown),
        "text_words": len(markdown.split()),
        "text_tokens": final_text_tokens,
        "tactical_images": tactical_est,
        "video_images": video_est,
        "total_high_res_tokens": total_high_res,
        "total_tile_tokens": total_tile,
        "target_range": [TARGET_BUDGET_MIN_TOKENS, TARGET_BUDGET_MAX_TOKENS],
        "within_target_high_res": TARGET_BUDGET_MIN_TOKENS <= total_high_res <= TARGET_BUDGET_MAX_TOKENS,
        "within_target_tile": TARGET_BUDGET_MIN_TOKENS <= total_tile <= TARGET_BUDGET_MAX_TOKENS,
        "status": _budget_status(total_high_res),
    }

    packet: dict[str, Any] = {
        "schema_version": "1.0",
        "match_id": report.match_id,
        "account_id": report.account_id,
        "target_name": report.target_name,
        "target_hero": report.target_hero,
        "game_mode": report.game_mode,
        "game_mode_label": report.game_mode_label,
        "duration_s": report.duration_s,
        "won": report.won,
        "generated_at": generated_at,
        "token_budget": token_budget,
        "artifacts": {
            "digest_filename": f"match_{report.match_id}_digest.md",
            "packet_filename": f"match_{report.match_id}_packet.json",
            "tactical_images": [p.name for p in tactical_paths],
            "video_images": [p.name for p in video_paths],
            "replay_cfg": Path(replay_cfg_path).name if replay_cfg_path else None,
        },
        "scorecard": scorecard,
        "prioritized_action_plan": action_plan,
        "report": report.to_dict(),
    }

    return markdown, packet


def _format_winrate_field(bucket: dict[str, Any] | None) -> str:
    if not isinstance(bucket, dict):
        return "—"
    wr_pct = _first(bucket, "winrate_pct")
    if wr_pct is not None:
        return _fmt_pct_100(wr_pct)
    wr = _first(bucket, "winrate", "win_rate")
    if wr is not None:
        return _fmt_pct_auto(wr)
    games = int(_first(bucket, "matches", "games", "match_count", default=0) or 0)
    wins = int(_first(bucket, "wins", default=0) or 0)
    return _fmt_pct_100(100.0 * wins / games) if games > 0 else "—"


def _render_mode_trends_block(mode_title: str, mode_data: dict[str, Any] | None) -> list[str]:
    lines: list[str] = []
    lines.append(f"## {mode_title}")
    lines.append("")
    if not mode_data or int(_first(mode_data, "matches", "games", "match_count", default=0) or 0) == 0:
        lines.append("_No recent matches recorded in this mode within the analyzed window._")
        lines.append("")
        return lines

    games = int(_first(mode_data, "matches", "games", "match_count", default=0) or 0)
    wins = int(_first(mode_data, "wins", default=0) or 0)
    losses = int(_first(mode_data, "losses", default=max(0, games - wins)) or 0)
    wr_str = _format_winrate_field(mode_data)
    avg_kda = _first(mode_data, "avg_kda", "kda")
    avg_kills = _first(mode_data, "avg_kills")
    avg_deaths = _first(mode_data, "avg_deaths")
    avg_assists = _first(mode_data, "avg_assists")
    d_per_10 = _first(mode_data, "avg_deaths_per_10m", "deaths_per_10m")
    nw_pm = _first(mode_data, "avg_net_worth_per_min", "net_worth_per_min", "souls_per_min")
    avg_cs = _first(mode_data, "avg_last_hits", "avg_cs")
    avg_denies = _first(mode_data, "avg_denies")
    avg_dur_s = _first(mode_data, "avg_duration_s")
    if avg_dur_s is None and mode_data.get("avg_duration_min") is not None:
        avg_dur_s = float(mode_data["avg_duration_min"]) * 60.0

    lines.append("| Matches | Record (W-L) | Winrate | Avg K / D / A (KDA) | Deaths / 10m | Souls / Min | Avg LH / Denies | Avg Duration |")
    lines.append("| ---: | --- | ---: | --- | ---: | ---: | --- | ---: |")
    if avg_kills is not None and avg_deaths is not None and avg_assists is not None:
        kda_cell = (
            f"{float(avg_kills):.1f} / {float(avg_deaths):.1f} / {float(avg_assists):.1f}"
            + (f" ({float(avg_kda):.2f})" if avg_kda is not None else "")
        )
    else:
        kda_cell = _fmt_float(avg_kda, 2)
    cs_cell = (
        f"{_fmt_float(avg_cs, 1)} / {_fmt_float(avg_denies, 1)}"
        if (avg_cs is not None or avg_denies is not None)
        else "—"
    )
    lines.append(
        f"| {games} | {wins}W - {losses}L | {wr_str} | {kda_cell} | "
        f"{_fmt_float(d_per_10, 2)} | {_fmt_float(nw_pm, 0)} | {cs_cell} | {_fmt_time(avg_dur_s)} |"
    )
    if mode_data.get("avg_brawl_round_time_s") is not None:
        lines.append("")
        lines.append(
            f"- **Average Street Brawl Round Time**: `{_fmt_time(mode_data['avg_brawl_round_time_s'])}`"
        )
    lines.append("")

    heroes = _first(mode_data, "heroes", "hero_pool", "by_hero", default=[])
    hero_rows = list(heroes.values()) if isinstance(heroes, dict) else (list(heroes) if isinstance(heroes, list) else [])

    if hero_rows:
        lines.append(f"### Hero Pool Breakdown ({mode_title})")
        lines.append("")
        lines.append("| Hero | Games | W-L | Winrate | Avg KDA | Deaths/10m | Souls/Min | Avg LH / Denies |")
        lines.append("| --- | ---: | --- | ---: | ---: | ---: | ---: | --- |")
        sorted_heroes = sorted(
            hero_rows,
            key=lambda h: (
                int(_first(h, "matches", "games", "match_count", default=0) or 0),
                float(_first(h, "winrate_pct", "winrate", "win_rate", default=0.0) or 0.0),
            ),
            reverse=True,
        )
        for h in sorted_heroes:
            hname = _first(h, "hero_name", "hero", "name", default=f"Hero #{_first(h, 'hero_id', default='?')}")
            hg = int(_first(h, "matches", "games", "match_count", default=0) or 0)
            hw = int(_first(h, "wins", default=0) or 0)
            hl = int(_first(h, "losses", default=max(0, hg - hw)) or 0)
            hwr = _format_winrate_field(h)
            hkda = _first(h, "avg_kda", "kda")
            hd10 = _first(h, "avg_deaths_per_10m", "deaths_per_10m")
            hnw = _first(h, "avg_net_worth_per_min", "net_worth_per_min", "souls_per_min")
            hlh = _first(h, "avg_last_hits", "avg_cs")
            hdn = _first(h, "avg_denies")
            hcs = f"{_fmt_float(hlh, 1)} / {_fmt_float(hdn, 1)}" if (hlh is not None or hdn is not None) else "—"
            lines.append(
                f"| **{hname}** | {hg} | {hw}-{hl} | {hwr} | "
                f"{_fmt_float(hkda, 2)} | {_fmt_float(hd10, 2)} | {_fmt_float(hnw, 0)} | {hcs} |"
            )
        lines.append("")

    recent = _first(mode_data, "recent_matches", "matches_list", default=[])
    if isinstance(recent, list) and recent:
        lines.append(f"### Recent Matches ({mode_title})")
        lines.append("")
        lines.append("| Match ID | Hero | Result | K / D / A | Net Worth | Souls/Min | Duration |")
        lines.append("| ---: | --- | --- | --- | ---: | ---: | ---: |")
        for m in recent[:15]:
            mid = _first(m, "match_id", default="—")
            mh = _first(m, "hero_name", "hero", default="—")
            mwon = _first(m, "won", "match_result_won")
            res = "**WIN**" if mwon is True else ("LOSS" if mwon is False else "—")
            mk = _first(m, "kills", "player_kills")
            md = _first(m, "deaths", "player_deaths")
            ma = _first(m, "assists", "player_assists")
            mnw = _first(m, "net_worth")
            mnw_pm = _first(m, "net_worth_per_min")
            mdur = _first(m, "duration_s", "match_duration_s")
            lines.append(
                f"| `{mid}` | {mh} | {res} | {_fmt_int(mk)}/{_fmt_int(md)}/{_fmt_int(ma)} | "
                f"{_fmt_int(mnw)} | {_fmt_float(mnw_pm, 0)} | {_fmt_time(mdur)} |"
            )
        lines.append("")

    return lines


def build_trends_digest(trends: dict[str, Any]) -> str:
    """Format `trends_<account_id>.md` cleanly split between Standard 6v6 and Street Brawl 4v4."""
    account_id = _first(trends, "account_id", default="unknown")
    player_name = _first(trends, "player_name", "target_name", default=f"Account {account_id}")
    total_matches = _first(
        trends, "total_matches_analyzed", "total_matches", "match_count", "matches_analyzed", default=0
    )
    total_avail = _first(trends, "total_history_available")
    overall = trends.get("overall") if isinstance(trends.get("overall"), dict) else None
    date_range = _first(trends, "date_range", "window_label")
    generated_at = _first(trends, "generated_at", default=datetime.now(timezone.utc).isoformat())

    modes_map = _first(trends, "modes", "by_mode", default={}) or {}
    std_data = _first(
        trends,
        "standard_6v6",
        "standard",
        default=_first(modes_map, "standard_6v6", "standard", "1", 1),
    )
    brawl_data = _first(
        trends,
        "street_brawl_4v4",
        "street_brawl",
        "brawl",
        default=_first(modes_map, "street_brawl_4v4", "street_brawl", "brawl", "4", 4),
    )

    avail_part = f" (of `{total_avail}` available)" if total_avail is not None else ""
    overall_part = ""
    if overall and overall.get("matches"):
        overall_part = (
            f" | **Overall Record**: `{overall.get('wins', 0)}W-{overall.get('losses', 0)}L` "
            f"(`{_format_winrate_field(overall)}`)"
        )

    lines: list[str] = [
        f"# Deadlock Player Trends Profile — `{player_name}` (`{account_id}`)",
        "",
        (
            f"**Matches Analyzed**: `{total_matches}`{avail_part}{overall_part}"
            + (f" | **Window**: `{date_range}`" if date_range else "")
            + f" | **Generated**: `{generated_at}`"
        ),
        "",
        "---",
        "",
    ]

    std_n = int(_first(std_data, "matches", "games", "match_count", default=0) or 0) if isinstance(std_data, dict) else 0
    brawl_n = int(_first(brawl_data, "matches", "games", "match_count", default=0) or 0) if isinstance(brawl_data, dict) else 0

    lines.append("## Mode Split Summary")
    lines.append("")
    lines.append("| Mode | Matches | Record | Winrate | Avg Deaths/10m | Avg Souls/Min |")
    lines.append("| --- | ---: | --- | ---: | ---: | ---: |")
    lines.append(
        f"| **6v6 Standard (Midtown)** | {std_n} | "
        f"{_fmt_int(_first(std_data, 'wins') if isinstance(std_data, dict) else 0, '0')}W-"
        f"{_fmt_int(_first(std_data, 'losses') if isinstance(std_data, dict) else 0, '0')}L | "
        f"{_format_winrate_field(std_data)} | "
        f"{_fmt_float(_first(std_data, 'avg_deaths_per_10m', 'deaths_per_10m') if isinstance(std_data, dict) else None, 2)} | "
        f"{_fmt_float(_first(std_data, 'avg_net_worth_per_min', 'net_worth_per_min', 'souls_per_min') if isinstance(std_data, dict) else None, 0)} |"
    )
    lines.append(
        f"| **4v4 Street Brawl** | {brawl_n} | "
        f"{_fmt_int(_first(brawl_data, 'wins') if isinstance(brawl_data, dict) else 0, '0')}W-"
        f"{_fmt_int(_first(brawl_data, 'losses') if isinstance(brawl_data, dict) else 0, '0')}L | "
        f"{_format_winrate_field(brawl_data)} | "
        f"{_fmt_float(_first(brawl_data, 'avg_deaths_per_10m', 'deaths_per_10m') if isinstance(brawl_data, dict) else None, 2)} | "
        f"{_fmt_float(_first(brawl_data, 'avg_net_worth_per_min', 'net_worth_per_min', 'souls_per_min') if isinstance(brawl_data, dict) else None, 0)} |"
    )
    lines.append("")

    # Separate detailed sections for Standard 6v6 vs Street Brawl 4v4
    lines.extend(_render_mode_trends_block("Standard 6v6 (Midtown)", std_data))

    standing = trends.get("lobby_and_rank_standing")
    if isinstance(standing, dict) and (
        standing.get("avg_lobby_metrics") or standing.get("hero_rank_comparisons")
    ):
        lines.append("## Same-Lobby & Rank-Bracket Standing (Recent 6v6 Sample)")
        lines.append("")
        bracket_lbl = str(standing.get("inferred_bracket_label") or "Unranked").replace("|", "/")
        lines.append(
            f"- **Inferred Hidden-MMR Bracket**: `{bracket_lbl}` "
            f"(sampled `{standing.get('matches_sampled', 0)}` recent 6v6 lobbies)"
        )
        lines.append("")
        avg_metrics = standing.get("avg_lobby_metrics") or []
        if avg_metrics:
            lines.append("### Average Standing vs Lobby Peers")
            lines.append("")
            lines.append("| Metric | Your Avg | Lobby Peer Avg | Delta vs Lobby | Avg Lobby Rank | Standing |")
            lines.append("| --- | ---: | ---: | ---: | ---: | --- |")
            for row in avg_metrics:
                key = str(row.get("key") or "")
                lbl = str(row.get("label") or key).replace("|", "/")
                y_val = _fmt_bench_val(key, row.get("avg_target_value"))
                l_val = _fmt_bench_val(key, row.get("avg_lobby_value"))
                d_pct = float(row.get("avg_delta_vs_lobby_pct") or 0.0)
                rk = float(row.get("avg_lobby_rank") or 0.0)
                sz = int(row.get("lobby_size") or 12)
                vd = str(row.get("verdict") or "ON PAR").replace("|", "/")
                lines.append(
                    f"| {lbl} | **{y_val}** | {l_val} | {d_pct:+.1f}% | **#{rk:.1f}/{sz}** | {vd} |"
                )
            lines.append("")
        hero_cmp = standing.get("hero_rank_comparisons") or []
        if hero_cmp:
            lines.append("### Top 6v6 Heroes vs Rank-Bracket Hero Averages")
            lines.append("")
            lines.append("| Hero | Your WR vs Rank WR | Your KDA vs Rank | Your Deaths vs Rank | Your LH / Denies vs Rank | Sample |")
            lines.append("| --- | --- | --- | --- | --- | ---: |")
            for hc in hero_cmp:
                hname = str(hc.get("hero_name") or "Hero").replace("|", "/")
                lines.append(
                    f"| **{hname}** ({hc.get('user_matches', 0)}g) | "
                    f"{_fmt_pct_100(hc.get('user_winrate_pct'))} vs {_fmt_pct_100(hc.get('rank_winrate_pct'))} | "
                    f"{_fmt_float(hc.get('user_kda'), 2)} vs {_fmt_float(hc.get('rank_kda'), 2)} | "
                    f"{_fmt_float(hc.get('user_deaths'), 1)} vs {_fmt_float(hc.get('rank_deaths'), 1)} | "
                    f"{_fmt_float(hc.get('user_last_hits'), 0)}/{_fmt_float(hc.get('user_denies'), 1)} vs "
                    f"{_fmt_float(hc.get('rank_last_hits'), 0)}/{_fmt_float(hc.get('rank_denies'), 1)} | "
                    f"{_fmt_int(hc.get('rank_matches_sample'))} |"
                )
            lines.append("")

    lines.extend(_render_mode_trends_block("Street Brawl 4v4", brawl_data))

    # Optional overall combined hero pool table if explicitly provided at top level
    overall_heroes = _first(trends, "hero_pool", "heroes", default=[])
    if overall_heroes:
        hero_list = list(overall_heroes.values()) if isinstance(overall_heroes, dict) else list(overall_heroes)
        if hero_list:
            lines.append("## Combined Hero Pool Table")
            lines.append("")
            lines.append("| Hero | Mode(s) | Games | W-L | Winrate | Avg KDA | Deaths/10m | Souls/Min |")
            lines.append("| --- | --- | ---: | --- | ---: | ---: | ---: | ---: |")
            for h in sorted(
                hero_list,
                key=lambda x: int(_first(x, "matches", "games", "match_count", default=0) or 0),
                reverse=True,
            ):
                hname = _first(h, "hero_name", "hero", "name", default="Hero")
                hmodes = _first(h, "modes", "mode_label", default="All")
                if isinstance(hmodes, list):
                    hmodes = ", ".join(str(m) for m in hmodes)
                hg = int(_first(h, "matches", "games", "match_count", default=0) or 0)
                hw = int(_first(h, "wins", default=0) or 0)
                hl = int(_first(h, "losses", default=max(0, hg - hw)) or 0)
                lines.append(
                    f"| **{hname}** | {hmodes} | {hg} | {hw}-{hl} | {_format_winrate_field(h)} | "
                    f"{_fmt_float(_first(h, 'avg_kda', 'kda'), 2)} | "
                    f"{_fmt_float(_first(h, 'avg_deaths_per_10m', 'deaths_per_10m'), 2)} | "
                    f"{_fmt_float(_first(h, 'avg_net_worth_per_min', 'net_worth_per_min', 'souls_per_min'), 0)} |"
                )
            lines.append("")

    # Recurring Personal Leaks
    leaks = _first(trends, "recurring_leaks", "personal_leaks", "key_leaks", "leaks", default=[])
    lines.append("## Recurring Personal Leaks & Coaching Priorities")
    lines.append("")
    if leaks:
        for idx, leak in enumerate(leaks, start=1):
            if isinstance(leak, dict):
                title = _first(leak, "title", "label", "name", default=f"Leak #{idx}")
                sev = _first(leak, "severity")
                mode_tag = _first(leak, "mode", "game_mode_label")
                if mode_tag is None and leak.get("game_mode") is not None:
                    mode_tag = _GAME_MODE_LABELS.get(int(leak["game_mode"]), f"Mode {leak['game_mode']}")
                metric = _first(leak, "metric")
                detail = _first(leak, "detail", "summary", "evidence", "description", default="")
                action = _first(leak, "action", "drill", "recommendation")
                sev_prefix = f"[{str(sev).upper()}] " if sev else ""
                mode_suffix = f" _[{mode_tag}]_" if mode_tag else ""
                metric_suffix = f" (`{metric}`)" if metric else ""
                lines.append(f"{idx}. **{sev_prefix}{title}**{mode_suffix}{metric_suffix}: {detail}")
                if action:
                    lines.append(f"   - _Coaching Fix_: {action}")
            else:
                lines.append(f"{idx}. {leak}")
        lines.append("")
    else:
        lines.append("_No recurring cross-match leaks flagged in this window._")
        lines.append("")

    return "\n".join(lines).strip() + "\n"
