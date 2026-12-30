"""100% local deterministic item recommendation engine for Deadlock live HUD.

Combines:
- Exact item graph, upgrade trees, component discounts, and properties from `.cache/assets/items.json`
- Empirical per-hero pick/win/buy-time stats (`/v1/analytics/item-stats`) + patch WPA (`/v1/analytics/item-wpa-stats`)
- Live Tab-screen game state: unspent souls bank, match clock, K/D/A, Orange Gun % vs Purple Spirit %
  incoming damage skew, owned items, and enemy roster / fed-carry threat archetypes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import html
import math
import re
from typing import Any

# Deterministic enemy hero threat archetypes across Deadlock's 2026 roster.
# Normalized lowercase hero names.
GUN_CARRIES: frozenset[str] = frozenset({
    "haze", "wraith", "infernus", "vyper", "silver", "drifter", "vindicta",
    "mirage", "mcginnis", "holliday", "warden", "rat king", "venator", "ivy",
})
SPIRIT_BURST: frozenset[str] = frozenset({
    "grey talon", "lady geist", "bebop", "lash", "pocket", "seven", "paradox",
    "yamato", "calico", "solomon", "celeste", "baba", "kelvin", "viscous",
    "paige", "graves", "violet", "apollo", "sinclair", "deadman danny",
})
HEAL_TANKS: frozenset[str] = frozenset({
    "abrams", "victor", "lady geist", "infernus", "mo & krill", "shiv",
    "kelvin", "billy", "ivy", "drifter", "warden", "mcginnis", "baba",
})
HARD_CC_HEROES: frozenset[str] = frozenset({
    "dynamo", "lash", "mo & krill", "bebop", "seven", "warden", "abrams",
    "paradox", "holliday", "the doorman", "infernus", "kelvin", "baba",
    "deadman danny", "wraith", "haze",
})

# High-clarity tactical item name hints supplementing property/description classification.
_BULLET_RESIST_NAMES: frozenset[str] = frozenset({
    "bullet resilience", "plated armor", "battle vest", "metal skin",
    "return fire", "warp stone", "bullet armor", "juggernaut",
    "weapon shielding", "improved bullet armor", "inhibitor",
    "colossus", "escalating resilience",
})
_SPIRIT_RESIST_NAMES: frozenset[str] = frozenset({
    "spirit resilience", "spellbreaker", "enchanter's emblem",
    "spirit shielding", "witchmail", "spirit armor", "improved spirit armor",
    "diviner's kevlar", "counterspell", "colossus",
})
_ANTI_HEAL_NAMES: frozenset[str] = frozenset({
    "healbane", "toxic bullets", "decay", "spirit burn",
    "crippling headshot", "inhibitor",
})
_CC_DEFENSE_NAMES: frozenset[str] = frozenset({
    "unstoppable", "dispel magic", "debuff remover", "debuff reducer",
    "reactive barrier", "counterspell", "ethereal shift", "divine barrier",
    "spellbreaker",
})
_SUSTAIN_NAMES: frozenset[str] = frozenset({
    "extra regen", "healing rite", "restorative locket", "fortitude",
    "bullet lifesteal", "spirit lifesteal", "leech", "siphon bullets",
    "infuser", "healing nova", "vampiric burst", "melee lifesteal",
    "mystic regeneration", "radiant regeneration", "healing tempo",
})

_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_PUNCT_SPACE_RE = re.compile(r"\s+([,.;:!?])")

# Default Deadlock shop category tab colors & keybinds (auto-overridden from local Steam userdata if rebound).
SHOP_TAB_META: dict[str, tuple[str, str]] = {
    "weapon": ("ORANGE", ""),
    "spirit": ("PURPLE", ""),
    "vitality": ("GREEN", ""),
}


@dataclass
class EnemyHeroState:
    hero_id: int
    hero_name: str
    souls: int = 0
    kills: int = 0
    deaths: int = 0
    is_fed: bool = False


@dataclass
class LiveHudState:
    hero_id: int | None
    hero_name: str
    unspent_souls: int
    match_time_s: float
    kills: int = 0
    deaths: int = 0
    assists: int = 0
    player_souls: int | None = None
    lobby_median_souls: int | None = None
    team_soul_diff: int | None = None
    incoming_weapon_pct: float = 50.0
    incoming_spirit_pct: float = 50.0
    owned_item_ids: set[int] = field(default_factory=set)
    enemy_heroes: list[EnemyHeroState] = field(default_factory=list)
    is_spectating: bool = False
    self_column_x_norm: float | None = None
    clock_parsed: bool = True
    souls_parsed: bool = True
    damage_split_confidence: float = 1.0
    kda_parsed: bool = True
    shop_open_hud: bool = False
    own_hud_visible: bool = True
    occupied_item_slots: int | None = None


@dataclass
class CatalogItem:
    item_id: int
    class_name: str
    name: str
    slot_type: str  # weapon | vitality | spirit
    tier: int       # 1..4
    cost: int
    is_active: bool
    component_ids: tuple[int, ...]
    upgraded_by_ids: frozenset[int]
    tags: frozenset[str]
    plain_summary: str


@dataclass
class RecommendedItem:
    item_id: int
    name: str
    slot_type: str
    tier: int
    base_cost: int
    effective_cost: int
    is_active: bool
    upgrades_from_name: str | None
    why: str
    score: float
    affordable_now: bool
    buy_prob_pct: float = 0.0
    patch_win_rate_pct: float | None = None
    wpa_delta: float | None = None
    option_tag: str = ""
    builds_into_name: str | None = None


@dataclass
class LiveRecommendation:
    state: LiveHudState
    buy_now: RecommendedItem
    next_up: RecommendedItem | None
    pulse: str
    latency_ms: float = 0.0
    options: list[RecommendedItem] = field(default_factory=list)
    spend_now: RecommendedItem | None = None
    model_source: str = "Heuristic"


def get_playable_heroes(assets: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all live playable Deadlock heroes sorted alphabetically A-Z."""
    heroes_by_id = assets.get("heroes_by_id") or {}
    playable: list[dict[str, Any]] = []
    for hero in heroes_by_id.values():
        if not isinstance(hero, dict):
            continue
        if hero.get("id") is None:
            continue
        name = str(hero.get("name") or "").strip()
        if not name:
            continue
        if hero.get("disabled") is True:
            continue
        if hero.get("in_development") is True and not (
            hero.get("player_selectable") is True and hero.get("disabled") is False
        ):
            continue
        if hero.get("player_selectable") is False:
            continue
        playable.append(hero)
    playable.sort(key=lambda h: str(h.get("name") or "").strip().lower())
    return playable


def _clean_description(raw_desc: Any) -> str:
    if isinstance(raw_desc, dict):
        text = str(raw_desc.get("desc") or raw_desc.get("active") or raw_desc.get("passive") or "")
    else:
        text = str(raw_desc or "")
    text = _SVG_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    text = _PUNCT_SPACE_RE.sub(r"\1", text)
    return text


def _short_summary_from_desc(name: str, clean_desc: str, slot_type: str, tier: int) -> str:
    if clean_desc:
        first_sent = clean_desc.split(". ", 1)[0].strip().rstrip(".")
        if len(first_sent) > 78:
            first_sent = first_sent[:75].rsplit(" ", 1)[0].rstrip(",;:") + "..."
        if len(first_sent) >= 14:
            return first_sent
    slot_label = {"weapon": "Weapon DPS", "spirit": "Spirit burst", "vitality": "survivability"}.get(
        slot_type, "core stats"
    )
    return f"Tier-{tier} {slot_label} spike ({name})."


def _prop_float(props: dict[str, Any], *keys: str) -> float:
    """Return the first numeric property value found among `keys` (0.0 if absent)."""
    for k in keys:
        entry = props.get(k)
        raw_val = entry.get("value") if isinstance(entry, dict) else entry
        if raw_val is None:
            continue
        s = str(raw_val).strip().rstrip("%ms")
        try:
            return float(s)
        except ValueError:
            continue
    return 0.0


def _classify_item_tags(item: dict[str, Any], clean_desc: str) -> frozenset[str]:
    """Classify defensive/utility tactical roles using positive self-stat values and verified sets.

    Avoids false positives from offensive resist-shredders (negative `BulletArmorReduction` /
    `TechArmorDamageReduction` such as Hollow Point or Mystic Vulnerability).
    """
    tags: set[str] = set()
    name_low = str(item.get("name") or "").strip().lower()
    cls_low = str(item.get("class_name") or "").strip().lower()
    slot_type = str(item.get("item_slot_type") or "").strip().lower()
    props = item.get("properties") if isinstance(item.get("properties"), dict) else {}

    self_bullet_res = max(
        _prop_float(props, "BulletResist", "BuffBulletResist"),
        _prop_float(props, "BulletArmorDamageReduction"),
    )
    self_spirit_res = max(
        _prop_float(props, "TechResist", "SpiritResist", "BuffTechResist"),
        _prop_float(props, "TechArmorDamageReduction"),
    )
    heal_penalty = _prop_float(props, "HealAmpReceivePenaltyPercent")
    status_res = _prop_float(props, "StatusResistancePercent")

    if (
        name_low in _BULLET_RESIST_NAMES
        or (slot_type == "vitality" and self_bullet_res >= 15.0)
        or self_bullet_res >= 25.0
    ):
        tags.add("bullet_resist")

    if (
        name_low in _SPIRIT_RESIST_NAMES
        or (slot_type == "vitality" and self_spirit_res >= 15.0 and name_low != "fury trance")
    ):
        tags.add("spirit_resist")

    if (
        name_low in _ANTI_HEAL_NAMES
        or (heal_penalty <= -25.0 and name_low not in ("cheat death", "leech"))
    ):
        tags.add("anti_heal")

    if (
        name_low in _CC_DEFENSE_NAMES
        or (slot_type == "vitality" and status_res >= 20.0)
    ):
        tags.add("cc_defense")

    if (
        name_low in _SUSTAIN_NAMES
        or _prop_float(props, "BulletLifestealPercent", "TechLifestealPercent") >= 10.0
    ):
        tags.add("sustain")

    if any(k in name_low for k in ("knockdown", "silencer", "curse", "slowing hex", "disarming hex")):
        tags.add("anti_channel")

    if any(k in name_low or k in cls_low for k in ("sprint", "enduring speed", "fleetfoot", "warp stone", "stamina", "majestic leap")):
        tags.add("mobility")

    return frozenset(tags)


def build_shop_catalog(assets: dict[str, Any]) -> dict[int, CatalogItem]:
    """Index all shopable Deadlock upgrade items with upgrade trees and tactical tags."""
    items_by_id = assets.get("items_by_id") or {}
    items_by_class = assets.get("items_by_class") or {}
    active_by_id = assets.get("active_items_by_id") or {}

    raw_shop: dict[int, dict[str, Any]] = {}
    for iid_key, raw in items_by_id.items():
        if not isinstance(raw, dict):
            continue
        if raw.get("type") != "upgrade":
            continue
        if raw.get("disabled") is True or raw.get("shopable") is False:
            continue
        slot_type = str(raw.get("item_slot_type") or "").strip().lower()
        if slot_type not in ("weapon", "vitality", "spirit"):
            continue
        tier = int(raw.get("item_tier") or 0)
        cost = int(raw.get("cost") or 0)
        if tier < 1 or tier > 4 or cost <= 0 or cost > 6500:
            continue
        iid = int(iid_key)
        raw_shop[iid] = raw

    # Resolve direct component edges (component_id -> set of parent upgraded item_ids)
    direct_components: dict[int, tuple[int, ...]] = {}
    direct_parents: dict[int, set[int]] = {iid: set() for iid in raw_shop}

    for iid, raw in raw_shop.items():
        comps_raw = raw.get("component_items")
        comp_ids: list[int] = []
        if isinstance(comps_raw, list):
            for entry in comps_raw:
                cid: int | None = None
                if isinstance(entry, int) and entry in raw_shop:
                    cid = entry
                elif isinstance(entry, str):
                    comp_obj = items_by_class.get(entry)
                    if isinstance(comp_obj, dict) and comp_obj.get("id") is not None:
                        cand_id = int(comp_obj["id"])
                        if cand_id in raw_shop:
                            cid = cand_id
                if cid is not None and cid != iid and cid not in comp_ids:
                    comp_ids.append(cid)
                    direct_parents.setdefault(cid, set()).add(iid)
        direct_components[iid] = tuple(comp_ids)

    # Transitive closure: if A -> B -> C, owning C supersedes both B and A.
    def _all_ancestors(start_id: int) -> frozenset[int]:
        seen: set[int] = set()
        stack = list(direct_parents.get(start_id, ()))
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(direct_parents.get(cur, ()))
        return frozenset(seen)

    catalog: dict[int, CatalogItem] = {}
    for iid, raw in raw_shop.items():
        name = str(raw.get("name") or f"Item {iid}").strip()
        slot_type = str(raw.get("item_slot_type") or "").strip().lower()
        tier = int(raw.get("item_tier") or 1)
        cost = int(raw.get("cost") or 0)
        is_active = bool(raw.get("is_active_item")) or (iid in active_by_id)
        clean_desc = _clean_description(raw.get("description"))
        tags = _classify_item_tags(raw, clean_desc)
        summary = _short_summary_from_desc(name, clean_desc, slot_type, tier)
        catalog[iid] = CatalogItem(
            item_id=iid,
            class_name=str(raw.get("class_name") or ""),
            name=name,
            slot_type=slot_type,
            tier=tier,
            cost=cost,
            is_active=is_active,
            component_ids=direct_components.get(iid, ()),
            upgraded_by_ids=_all_ancestors(iid),
            tags=tags,
            plain_summary=summary,
        )
    return catalog


def effective_purchase_cost(
    item: CatalogItem,
    owned_item_ids: set[int],
    catalog: dict[int, CatalogItem],
) -> tuple[int, str | None]:
    """Compute net soul cost after subtracting all owned direct component items."""
    owned_comps: list[CatalogItem] = [
        catalog[cid]
        for cid in item.component_ids
        if cid in owned_item_ids and cid in catalog
    ]
    if not owned_comps:
        return (max(0, item.cost), None)
    owned_comps.sort(key=lambda c: c.cost, reverse=True)
    total_discount = sum(c.cost for c in owned_comps)
    comp_label = (
        owned_comps[0].name
        if len(owned_comps) == 1
        else f"{owned_comps[0].name} +{len(owned_comps) - 1}"
    )
    return (max(0, item.cost - total_discount), comp_label)


def merge_session_owned_items(
    session_owned: set[int],
    newly_detected: set[int],
    catalog: dict[int, CatalogItem],
    *,
    max_slots: int = 12,
) -> set[int]:
    """Merge match-persistent owned items, prune upgraded components, and enforce the 12-slot cap.

    Keeps previously detected items owned even when temporarily darkened by Deadlock's
    `#CooldownMask` on a later Tab frame, while dropping lower-tier components once
    their upgraded parent item is detected and never exceeding Deadlock's 12 physical slots.
    """
    current = {int(iid) for iid in newly_detected if int(iid) in catalog}
    merged = {int(iid) for iid in session_owned if int(iid) in catalog} | current
    pruned = {
        iid
        for iid in merged
        if not any(anc in merged for anc in catalog[iid].upgraded_by_ids)
    }
    cap = max(1, int(max_slots))
    if len(pruned) <= cap:
        return pruned
    cur_pruned = pruned & current
    if len(cur_pruned) >= cap:
        ranked_cur = sorted(
            cur_pruned,
            key=lambda iid: (catalog[iid].tier, catalog[iid].cost, iid),
            reverse=True,
        )
        return set(ranked_cur[:cap])
    prev_only = sorted(
        pruned - cur_pruned,
        key=lambda iid: (catalog[iid].tier, catalog[iid].cost, iid),
        reverse=True,
    )
    return cur_pruned | set(prev_only[: cap - len(cur_pruned)])


def _compute_enemy_threats(enemies: list[EnemyHeroState]) -> dict[str, Any]:
    gun_w = 0.0
    spirit_w = 0.0
    heal_w = 0.0
    cc_w = 0.0
    fed_names: list[str] = []
    healer_names: list[str] = []
    cc_names: list[str] = []
    gun_fed_names: list[str] = []
    spirit_fed_names: list[str] = []

    for enemy in enemies:
        nlow = enemy.hero_name.strip().lower()
        weight = 1.6 if enemy.is_fed else 1.0
        if enemy.is_fed:
            fed_names.append(enemy.hero_name)
        if nlow in GUN_CARRIES:
            gun_w += weight
            if enemy.is_fed:
                gun_fed_names.append(enemy.hero_name)
        if nlow in SPIRIT_BURST:
            spirit_w += weight
            if enemy.is_fed:
                spirit_fed_names.append(enemy.hero_name)
        if nlow in HEAL_TANKS:
            heal_w += weight
            healer_names.append(enemy.hero_name)
        if nlow in HARD_CC_HEROES:
            cc_w += weight
            cc_names.append(enemy.hero_name)

    return {
        "gun_w": gun_w,
        "spirit_w": spirit_w,
        "heal_w": heal_w,
        "cc_w": cc_w,
        "fed_names": fed_names,
        "healer_names": healer_names[:2],
        "cc_names": cc_names[:2],
        "gun_fed_names": gun_fed_names[:2],
        "spirit_fed_names": spirit_fed_names[:2],
    }


def _build_why_line(
    item: CatalogItem,
    *,
    upgrades_from: str | None,
    effective_cost: int,
    primary_reason: str,
    state: LiveHudState,
    threats: dict[str, Any],
) -> str:
    if primary_reason == "bullet_resist":
        who = f" from {threats['gun_fed_names'][0]}" if threats["gun_fed_names"] else ""
        return f"Cuts {state.incoming_weapon_pct:.0f}% Orange Gun dmg{who} — skip Spirit armor."
    if primary_reason == "spirit_resist":
        who = f" from {threats['spirit_fed_names'][0]}" if threats["spirit_fed_names"] else ""
        return f"Cuts {state.incoming_spirit_pct:.0f}% Purple Spirit burst{who} so you survive fights."
    if primary_reason == "anti_heal":
        who = "/".join(threats["healer_names"]) or "enemy frontline"
        return f"Cuts {who} healing so drain-tanks cannot out-sustain skirmishes."
    if primary_reason == "cc_defense":
        who = "/".join(threats["cc_names"]) or "enemy CC"
        if item.name.lower() == "unstoppable":
            return f"Pop before ulting so {who} cannot stun-cancel you."
        return f"Cleanses & protects against {who} stuns, roots, and silences."
    if upgrades_from:
        return item.plain_summary
    return item.plain_summary


def _build_game_pulse(
    state: LiveHudState,
    threats: dict[str, Any],
    buy_now: RecommendedItem,
) -> str:
    has_kda = bool(state.kda_parsed or (state.kills + state.deaths + state.assists) > 0)
    kda_str = f"{state.kills}/{state.deaths}/{state.assists}"
    kda_dot = f" · KDA {kda_str}" if has_kda else ""
    kda_paren = f" ({kda_str})" if has_kda else ""
    if state.incoming_weapon_pct >= 62.0:
        fed_tag = f" ({threats['gun_fed_names'][0]} fed)" if threats["gun_fed_names"] else ""
        return f"Taking {state.incoming_weapon_pct:.0f}% Gun dmg{fed_tag}{kda_dot} — build Green gun armor."[:88]
    if state.incoming_spirit_pct >= 62.0:
        fed_tag = f" ({threats['spirit_fed_names'][0]} fed)" if threats["spirit_fed_names"] else ""
        return f"Taking {state.incoming_spirit_pct:.0f}% Spirit dmg{fed_tag}{kda_dot} — build Spirit defense."[:88]
    if state.unspent_souls >= 3200:
        lead = ""
        if state.team_soul_diff is not None and abs(state.team_soul_diff) >= 1500:
            sign = "+" if state.team_soul_diff >= 0 else "-"
            lead = f" ({sign}{abs(state.team_soul_diff)/1000.0:.1f}k team)"
        return f"Holding {state.unspent_souls:,} unspent{lead} — spend now before the next fight!"[:88]
    if state.deaths >= 4 and (state.kills + 0.5 * state.assists) / max(1, state.deaths) < 1.2:
        return f"Rough skirmishes ({kda_str}) — stabilize with {buy_now.name} before greed buys."[:88]
    if state.team_soul_diff is not None and state.team_soul_diff >= 2000:
        return f"Ahead +{state.team_soul_diff/1000.0:.1f}k{kda_paren} — press tempo with {buy_now.name}."[:88]
    if state.team_soul_diff is not None and state.team_soul_diff <= -3000:
        return f"Down -{abs(state.team_soul_diff)/1000.0:.1f}k{kda_paren} — farm waves & spike on {buy_now.name}."[:88]
    return f"{state.hero_name}{kda_paren} · {state.unspent_souls:,} bank -> {buy_now.name} next."[:88]


def _sigmoid(x: float) -> float:
    clamped = max(-20.0, min(20.0, float(x)))
    return 1.0 / (1.0 + math.exp(-clamped))


def _phase_kernel_weights(minutes: float, phase_bounds: Sequence[int]) -> list[float]:
    """Compute smooth Gaussian kernel weights over current-patch time phases (zero cliff jumps)."""
    n = len(phase_bounds)
    if n <= 0:
        return []
    centers: list[float] = []
    for idx in range(n):
        lo = float(phase_bounds[idx])
        hi = float(phase_bounds[idx + 1]) if idx + 1 < n else lo + 10.0
        centers.append(0.5 * (lo + hi))
    sigma = 4.6
    raw = [math.exp(-0.5 * ((minutes - c) / sigma) ** 2) for c in centers]
    tot = sum(raw)
    if tot <= 1e-12:
        return [1.0 / n] * n
    return [w / tot for w in raw]


def _calibrated_softmax_pcts(
    items: list[RecommendedItem],
    *,
    temperature: float = 13.0,
    scores_override: Sequence[float] | None = None,
) -> list[int]:
    """Convert utility scores into calibrated integer percentages summing cleanly to 100%."""
    if not items:
        return []
    if len(items) == 1:
        return [100]
    temp = max(1.0, float(temperature))
    use_scores = [float(s) for s in scores_override] if scores_override is not None else [float(it.score) for it in items]
    max_s = max(use_scores)
    exps = [math.exp(max(-15.0, min(15.0, (s - max_s) / temp))) for s in use_scores]
    tot = sum(exps) or 1.0
    raw_pcts = [100.0 * e / tot for e in exps]

    # Floor displayed options at 4% so no surfaced option ever prints as a confusing "0%"
    floored = [max(4.0, p) for p in raw_pcts]
    fsum = sum(floored)
    scaled = [100.0 * p / fsum for p in floored]

    # Largest-remainder integer rounding guaranteeing exact sum == 100
    ints = [int(math.floor(p)) for p in scaled]
    rem = 100 - sum(ints)
    order = sorted(range(len(scaled)), key=lambda i: (scaled[i] - ints[i], use_scores[i]), reverse=True)
    for idx in order[: max(0, rem)]:
        ints[idx] += 1
    return ints


def _assign_option_tag(
    rec: RecommendedItem,
    *,
    is_primary: bool,
    is_spend_now_alt: bool,
    state: LiveHudState,
) -> str:
    if is_spend_now_alt and rec.affordable_now:
        return "SPEND NOW"
    if is_primary:
        if rec.affordable_now:
            return "BUY NOW"
        need = max(0, rec.effective_cost - state.unspent_souls)
        return f"SAVE +{need:,}"
    if rec.affordable_now:
        return "SPEND NOW"
    if rec.upgrades_from_name:
        return "UPGRADE"
    need = max(0, rec.effective_cost - state.unspent_souls)
    return f"SAVE +{need:,}"


def recommend_items(
    state: LiveHudState,
    assets: dict[str, Any],
    *,
    hero_item_stats: dict[int, dict[str, Any]] | None = None,
    item_wpa_by_id: dict[int, dict[str, Any]] | None = None,
    patch_model: dict[str, Any] | None = None,
    previous_top_ids: Sequence[int] | None = None,
    catalog: dict[int, CatalogItem] | None = None,
) -> LiveRecommendation:
    """Rank Deadlock shop items locally in < 3 ms using a patch-scoped probabilistic model.

    Combines:
    - Current-patch time-phase empirical purchase & Empirical-Bayes win-rate distributions
    - Pairwise owned-item build synergy (Pointwise Mutual Information + pair WR lift)
    - Standard-error-shrunk patch Win Probability Added (WPA)
    - Smooth continuous logistic situational threat counters (zero binary cliff flip-flops)
    - Mid/late-game Tier-1 & sell-out guards + anti-flicker hysteresis
    - Calibrated Top-3 options with softmax % probabilities (always including a Spend Now choice
      when the #1 play is a Save target and a strong affordable item exists)
    """
    cat = catalog if catalog is not None else build_shop_catalog(assets)
    stats_map = hero_item_stats or {}
    wpa_map = item_wpa_by_id or {}
    pmodel = patch_model if isinstance(patch_model, dict) and patch_model.get("items") else None
    owned = {int(iid) for iid in state.owned_item_ids}

    # Count owned defensive coverage
    owned_bullet_res = sum(1 for iid in owned if iid in cat and "bullet_resist" in cat[iid].tags)
    owned_spirit_res = sum(1 for iid in owned if iid in cat and "spirit_resist" in cat[iid].tags)
    owned_anti_heal = sum(1 for iid in owned if iid in cat and "anti_heal" in cat[iid].tags)
    owned_cc_def = sum(1 for iid in owned if iid in cat and "cc_defense" in cat[iid].tags)

    threats = _compute_enemy_threats(state.enemy_heroes)
    minutes = max(0.0, float(state.match_time_s) / 60.0)

    # Smooth ahead/behind intensities in [0, 1] (eliminates binary cliff flip-flops)
    kda_ratio = (state.kills + 0.5 * state.assists) / float(max(1, state.deaths))
    behind_kda = _sigmoid((1.25 - kda_ratio) / 0.35) * _sigmoid((state.deaths - 3.2) / 0.9)
    behind_team = (
        _sigmoid((-4500.0 - float(state.team_soul_diff)) / 2200.0)
        if state.team_soul_diff is not None
        else 0.0
    )
    behind_self = (
        _sigmoid((0.88 - (float(state.player_souls) / float(state.lobby_median_souls))) / 0.05)
        if (state.player_souls is not None and state.lobby_median_souls and state.lobby_median_souls > 0)
        else 0.0
    )
    behind_intensity = max(behind_kda, behind_team, behind_self)

    ahead_kd = _sigmoid(((state.kills - state.deaths) - 2.5) / 1.2)
    ahead_team = (
        _sigmoid((float(state.team_soul_diff) - 3000.0) / 1800.0)
        if state.team_soul_diff is not None
        else 0.0
    )
    ahead_self = (
        _sigmoid(((float(state.player_souls) / float(state.lobby_median_souls)) - 1.10) / 0.05)
        if (state.player_souls is not None and state.lobby_median_souls and state.lobby_median_souls > 0)
        else 0.0
    )
    ahead_intensity = max(0.0, max(ahead_kd, ahead_team, ahead_self) * (1.0 - behind_intensity))

    # Empirical hero stats / patch model setup
    pm_items: dict[str, dict[str, Any]] = (pmodel.get("items") or {}) if pmodel else {}
    pm_pairs: dict[str, list[list[int]]] = (pmodel.get("pairs") or {}) if pmodel else {}
    pm_wpa: dict[str, dict[str, Any]] = (pmodel.get("wpa") or {}) if pmodel else {}
    pm_phase_bounds: list[int] = list(pmodel.get("phase_bounds") or [0, 6, 12, 18, 24, 32]) if pmodel else []
    pm_phase_totals: list[list[int]] = list(pmodel.get("phase_totals") or []) if pmodel else []
    has_phase_buckets = bool(pm_phase_totals) and any(pt[0] > 0 for pt in pm_phase_totals)
    phase_weights = _phase_kernel_weights(minutes, pm_phase_bounds) if has_phase_buckets else []
    weighted_phase_total_m = (
        sum(w * float(pt[0]) for w, pt in zip(phase_weights, pm_phase_totals))
        if has_phase_buckets
        else 0.0
    )

    if pmodel and int(pmodel.get("total_item_purchases") or 0) > 0:
        total_hero_picks = int(pmodel["total_item_purchases"])
        base_hero_wr = float(pmodel.get("base_win_rate") or 0.50)
        est_hero_matches = max(
            float(total_hero_picks) / 11.5,
            max((float(v.get("matches") or 0) for v in pm_items.values()), default=1.0),
        )
        model_source = "Patch ML" if (has_phase_buckets or pm_pairs) else "Patch Stats"
    else:
        total_hero_picks = sum(int(r.get("matches") or 0) for r in stats_map.values())
        total_hero_wins = sum(int(r.get("wins") or 0) for r in stats_map.values())
        base_hero_wr = (total_hero_wins / total_hero_picks) if total_hero_picks > 0 else 0.50
        est_hero_matches = max(1.0, float(total_hero_picks) / 11.5)
        model_source = "Patch Stats" if (total_hero_picks > 0 or wpa_map) else "Heuristic"

    # Compute phase-conditioned per-tier empirical baseline win rates to remove T4 gold-survivorship
    # bias WITHOUT penalizing late-game Tier-3/Tier-4 items against inflated early-snowball averages!
    tier_m_acc: dict[int, float] = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
    tier_w_acc: dict[int, float] = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
    for ci in cat.values():
        if ci.tier not in tier_m_acc:
            continue
        t_row = pm_items.get(str(ci.item_id)) if pm_items else stats_map.get(ci.item_id)
        if not t_row:
            continue
        if pm_items and has_phase_buckets and t_row.get("phases"):
            t_phases = t_row["phases"]
            tm = sum(w * float(t_phases[idx][0]) for idx, w in enumerate(phase_weights) if idx < len(t_phases))
            tw = sum(w * float(t_phases[idx][1]) for idx, w in enumerate(phase_weights) if idx < len(t_phases))
        else:
            tm = float(t_row.get("matches") or 0)
            tw = float(t_row.get("wins") or 0)
        if tm > 0.0:
            tier_m_acc[ci.tier] += tm
            tier_w_acc[ci.tier] += tw
    tier_base_wr: dict[int, float] = {
        t: ((tier_w_acc[t] + 500.0 * base_hero_wr) / (tier_m_acc[t] + 500.0))
        for t in (1, 2, 3, 4)
    }

    # Build quick synergy lookup from currently owned items -> candidate item_id: (pair_matches, pair_wins)
    owned_pair_lookup: dict[int, list[tuple[int, int, int]]] = {}
    if pm_pairs and owned:
        for oid in owned:
            plist = pm_pairs.get(str(oid))
            if not plist:
                continue
            for entry in plist:
                if len(entry) >= 3:
                    other_id, pm_m, pm_w = int(entry[0]), int(entry[1]), int(entry[2])
                    owned_pair_lookup.setdefault(other_id, []).append((oid, pm_m, pm_w))

    # Smooth continuous situational threat intensities in [0, 1] (zero binary cliff jumps!)
    time_def_ramp = _sigmoid((minutes - 6.5) / 1.8)
    dmg_conf = max(0.25, min(1.0, float(state.damage_split_confidence)))

    gun_cov = (
        1.0
        if owned_bullet_res == 0
        else (
            0.48 * _sigmoid((state.incoming_weapon_pct - 67.0) / 3.5) * _sigmoid((minutes - 20.0) / 2.5)
            if owned_bullet_res == 1
            else 0.05
        )
    )
    gun_dmg_sig = _sigmoid((state.incoming_weapon_pct - 57.5) / 3.8) * dmg_conf
    gun_roster_sig = (
        _sigmoid((threats["gun_w"] - 2.0) / 0.55)
        * _sigmoid((state.incoming_weapon_pct - 51.0) / 4.0)
        * _sigmoid((minutes - 10.5) / 2.0)
    )
    gun_need = max(gun_dmg_sig, 0.72 * gun_roster_sig) * time_def_ramp * gun_cov

    spirit_cov = (
        1.0
        if owned_spirit_res == 0
        else (
            0.48 * _sigmoid((state.incoming_spirit_pct - 67.0) / 3.5) * _sigmoid((minutes - 20.0) / 2.5)
            if owned_spirit_res == 1
            else 0.05
        )
    )
    spirit_dmg_sig = _sigmoid((state.incoming_spirit_pct - 57.5) / 3.8) * dmg_conf
    spirit_roster_sig = (
        _sigmoid((threats["spirit_w"] - 2.0) / 0.55)
        * _sigmoid((state.incoming_spirit_pct - 51.0) / 4.0)
        * _sigmoid((minutes - 10.5) / 2.0)
    )
    spirit_need = max(spirit_dmg_sig, 0.72 * spirit_roster_sig) * time_def_ramp * spirit_cov

    heal_need = (
        _sigmoid((threats["heal_w"] - 1.55) / 0.35)
        * _sigmoid((minutes - 8.0) / 1.8)
        * (1.0 if owned_anti_heal == 0 else 0.08)
    )
    cc_need = (
        _sigmoid((threats["cc_w"] - 1.75) / 0.35)
        * _sigmoid((minutes - 13.5) / 2.2)
        * (1.0 if owned_cc_def == 0 else 0.12)
    )

    # Anti-flicker hysteresis map for previous top picks
    prev_bonus_by_id: dict[int, float] = {}
    if previous_top_ids:
        for idx, pid in enumerate(previous_top_ids[:3]):
            try:
                pid_int = int(pid)
            except (TypeError, ValueError):
                continue
            if idx == 0:
                prev_bonus_by_id[pid_int] = 3.8
            elif idx == 1:
                prev_bonus_by_id[pid_int] = 1.6
            else:
                prev_bonus_by_id[pid_int] = 0.6

    # Check if eligible non-Tier-1 items exist so mid/late game never hard-fails on tiny test catalogs
    eligible_items: list[CatalogItem] = [
        item
        for item in cat.values()
        if item.item_id not in owned and not any(parent_id in owned for parent_id in item.upgraded_by_ids)
    ]
    if not eligible_items:
        raise ValueError("Shop catalog has no eligible items to recommend.")

    has_non_t1 = any(item.tier >= 2 for item in eligible_items)
    block_t1_late = has_non_t1 and (
        minutes >= 12.0 or len(owned) >= 6 or (minutes >= 10.0 and len(owned) >= 4)
    )

    scored: list[RecommendedItem] = []

    for item in eligible_items:
        # Strictly exclude Tier-1 filler items in mid-to-late game!
        if block_t1_late and item.tier == 1:
            continue

        eff_cost, upgrades_from = effective_purchase_cost(item, owned, cat)
        score = 0.0
        reason_scores: list[tuple[float, str]] = []
        patch_wr_pct: float | None = None
        wpa_delta_val: float | None = None

        is_bullet_counter = gun_need >= 0.42 and "bullet_resist" in item.tags
        is_spirit_counter = spirit_need >= 0.42 and "spirit_resist" in item.tags
        is_heal_counter = heal_need >= 0.42 and "anti_heal" in item.tags
        is_cc_counter = cc_need >= 0.42 and "cc_defense" in item.tags
        is_active_counter = is_bullet_counter or is_spirit_counter or is_heal_counter or is_cc_counter

        # 1. Current-Patch Phase-Conditioned Empirical Model (popularity + Empirical-Bayes WR)
        pm_row = pm_items.get(str(item.item_id))
        row = pm_row if pm_row is not None else stats_map.get(item.item_id)

        if pm_row is not None and has_phase_buckets and weighted_phase_total_m > 0.0:
            phases = pm_row.get("phases") or []
            eff_m = sum(w * float(phases[idx][0]) for idx, w in enumerate(phase_weights) if idx < len(phases))
            eff_w = sum(w * float(phases[idx][1]) for idx, w in enumerate(phase_weights) if idx < len(phases))
            phase_share = eff_m / max(1.0, weighted_phase_total_m / 11.5)
            overall_m = float(pm_row.get("matches") or 0)
            overall_share = overall_m / max(1.0, est_hero_matches)

            pop_score = min(26.0, math.log1p(phase_share * 22.0) * 9.8)
            # Penalize items bought almost exclusively in earlier/later phases than current match time
            if overall_share >= 0.08 and phase_share < 0.015:
                pop_score -= 12.0

            prior = 240.0
            t_base = tier_base_wr.get(item.tier, base_hero_wr)
            adj_wr = (eff_w + prior * t_base) / (eff_m + prior)
            if eff_m >= 80.0:
                patch_wr_pct = round(adj_wr * 100.0, 1)
            wr_score = max(-10.0, min(14.0, (adj_wr - t_base) * 210.0))
            if is_active_counter and wr_score < 0.0:
                wr_score = 0.0
            score += pop_score + wr_score
        elif row and total_hero_picks > 0:
            matches = int(row.get("matches") or 0)
            wins = int(row.get("wins") or 0)
            pick_share = matches / max(1.0, total_hero_picks / 12.0)
            pop_score = min(24.0, math.log1p(pick_share * 18.0) * 9.5)
            prior = 200.0
            t_base = tier_base_wr.get(item.tier, base_hero_wr)
            adj_wr = (wins + prior * t_base) / (matches + prior)
            if matches >= 80:
                patch_wr_pct = round(adj_wr * 100.0, 1)
            wr_score = max(-10.0, min(14.0, (adj_wr - t_base) * 195.0))
            if is_active_counter and wr_score < 0.0:
                wr_score = 0.0
            score += pop_score + wr_score

            # Smooth Gaussian match-clock timing fit (zero sharp cutoffs)
            if row.get("avg_buy_time_s"):
                avg_min = float(row["avg_buy_time_s"]) / 60.0
                diff_min = abs(minutes - avg_min)
                phase_pts = max(
                    -15.0,
                    12.0 * math.exp(-0.5 * (diff_min / 8.5) ** 2)
                    - max(0.0, (diff_min - 8.0) * 0.75),
                )
                score += phase_pts
            else:
                score += _tier_phase_prior(item.tier, minutes)
        else:
            score += 10.0 + _tier_phase_prior(item.tier, minutes)

        # Mid/late-game tier discipline + empirical sell-out guard (don't buy items players are selling!)
        if item.tier == 1 and minutes >= 10.0:
            score -= min(22.0, (minutes - 9.5) * 4.2)
        elif item.tier == 2 and minutes >= 23.0 and len(owned) >= 7 and not upgrades_from and not is_active_counter:
            score -= min(11.0, (minutes - 22.0) * 1.4)

        # Only apply sell-out penalty to non-upgrading filler items (`not item.upgraded_by_ids`):
        # in Deadlock telemetry, upgrading a component (e.g. Compress Cooldown -> Superior Cooldown)
        # records the component as `sold` (~80-90%), which is an upgrade, NOT a filler sell-out!
        if row and item.tier <= 2 and not item.upgraded_by_ids and not is_active_counter:
            sold_cnt = float(row.get("sold") or 0)
            tot_m = float(row.get("matches") or 0)
            avg_sell_s = float(row.get("avg_sell_time_s") or 0.0)
            if tot_m >= 500.0 and avg_sell_s > 0.0 and (sold_cnt / tot_m) >= 0.55 and state.match_time_s >= avg_sell_s:
                score -= 10.0

        # 2. Owned-Item Build Synergy (Empirical PMI + Pair Win-Rate Lift from current patch)
        pair_hits = owned_pair_lookup.get(item.item_id)
        if pair_hits and pm_row is not None:
            cand_m = float(pm_row.get("matches") or 0)
            pmi_sum = 0.0
            pair_wr_sum = 0.0
            valid_pairs = 0
            for oid, pm_m, pm_w in pair_hits:
                o_row = pm_items.get(str(oid))
                o_m = float(o_row.get("matches") or 0) if o_row else 0.0
                if cand_m <= 0.0 or o_m <= 0.0:
                    continue
                lift = ((pm_m + 20.0) * (est_hero_matches + 200.0)) / ((cand_m + 50.0) * (o_m + 50.0))
                pmi_sum += math.log(max(0.15, min(8.0, lift)))
                p_wr = (pm_w + 150.0 * base_hero_wr) / (pm_m + 150.0)
                pair_wr_sum += (p_wr - base_hero_wr)
                valid_pairs += 1
            if valid_pairs > 0:
                avg_pmi = pmi_sum / float(valid_pairs)
                avg_pwr = pair_wr_sum / float(valid_pairs)
                syn_pts = max(-5.0, min(11.0, avg_pmi * 5.2 + avg_pwr * 95.0))
                score += syn_pts
                if syn_pts >= 5.0:
                    reason_scores.append((syn_pts, "synergy"))

        # 3. Empirical-Bayes Shrunk Patch WPA
        wpa_row = pm_wpa.get(str(item.item_id)) or wpa_map.get(item.item_id)
        if isinstance(wpa_row, dict) and wpa_row.get("wpa") is not None:
            try:
                wpa_val = float(wpa_row["wpa"])
                se_val = max(0.05, float(wpa_row.get("standard_error") or 0.45))
                shrink = 1.0 / (1.0 + (se_val / 0.85) ** 2)
                wpa_shrunk = wpa_val * shrink
                wpa_delta_val = round(wpa_shrunk, 2)
                wpa_pts = max(-6.0, min(10.5, wpa_shrunk * 1.8))
                if is_active_counter and wpa_pts < 0.0:
                    wpa_pts = 0.0
                score += wpa_pts
            except (TypeError, ValueError):
                pass

        # 4. Direct component upgrade bonus (slot + gold discount efficiency, amplified near 12-slot cap!)
        if upgrades_from:
            slot_pressure_bonus = min(9.0, max(0.0, float(len(owned) - 8) * 3.0))
            up_pts = 15.0 + slot_pressure_bonus
            score += up_pts
            reason_scores.append((up_pts, "upgrade"))

        # 5. Smooth continuous incoming damage & enemy composition counter adaptation
        nlow = item.name.lower()
        if gun_need > 0.05 and "bullet_resist" in item.tags:
            tier_bonus = (
                16.0
                if nlow in ("bullet resilience", "plated armor")
                else (10.0 if nlow in ("battle vest", "weapon shielding", "metal skin", "warp stone") else 0.0)
            )
            boost = gun_need * (38.0 + max(0.0, (state.incoming_weapon_pct - 60.0) * 0.7) + tier_bonus)
            score += boost
            if is_bullet_counter:
                reason_scores.append((boost, "bullet_resist"))
        elif "spirit_resist" in item.tags and "bullet_resist" not in item.tags:
            # Smoothly suppress autopilot Spirit Armor into heavy Gun lobbies
            score -= 18.0 * _sigmoid((state.incoming_weapon_pct - 61.5) / 3.0) * dmg_conf

        if spirit_need > 0.05 and "spirit_resist" in item.tags:
            tier_bonus = (
                16.0
                if nlow in ("spirit resilience", "spellbreaker")
                else (10.0 if nlow in ("enchanter's emblem", "spirit shielding", "witchmail") else 0.0)
            )
            boost = spirit_need * (38.0 + max(0.0, (state.incoming_spirit_pct - 60.0) * 0.7) + tier_bonus)
            score += boost
            if is_spirit_counter:
                reason_scores.append((boost, "spirit_resist"))
        elif "bullet_resist" in item.tags and "spirit_resist" not in item.tags:
            score -= 18.0 * _sigmoid((state.incoming_spirit_pct - 61.5) / 3.0) * dmg_conf

        if heal_need > 0.05 and "anti_heal" in item.tags:
            tier_bonus = 8.0 if nlow in ("healbane", "toxic bullets", "decay", "spirit burn") else 0.0
            boost = heal_need * (28.0 + min(10.0, max(0.0, (threats["heal_w"] - 1.5) * 4.5)) + tier_bonus)
            score += boost
            if is_heal_counter:
                reason_scores.append((boost, "anti_heal"))

        if cc_need > 0.05 and "cc_defense" in item.tags:
            tier_bonus = 0.0
            if nlow == "unstoppable":
                tier_bonus = 18.0 * max(_sigmoid((minutes - 20.0) / 3.0), _sigmoid((state.unspent_souls - 5200.0) / 500.0))
            elif nlow in ("dispel magic", "debuff remover", "reactive barrier"):
                tier_bonus = 10.0 * _sigmoid((26.0 - minutes) / 3.5)
            elif nlow == "spellbreaker":
                tier_bonus = 6.0
            boost = cc_need * (26.0 + min(12.0, max(0.0, (threats["cc_w"] - 1.8) * 5.0)) + tier_bonus)
            score += boost
            if is_cc_counter:
                reason_scores.append((boost, "cc_defense"))

        # 6. Smooth Ahead vs. Behind stabilizer + passive reliability bonus
        if behind_intensity > 0.05:
            if item.slot_type == "vitality" or item.tags.intersection({"bullet_resist", "spirit_resist", "sustain", "cc_defense"}):
                score += 12.5 * behind_intensity
            elif item.tier == 4 and state.unspent_souls < 6000:
                score -= 10.0 * behind_intensity
        if ahead_intensity > 0.05 and max(gun_need, spirit_need) < 0.55:
            if item.slot_type in ("weapon", "spirit") and item.tier >= 3:
                score += 8.5 * ahead_intensity

        if not item.is_active:
            score += 4.0
        elif nlow in ("unstoppable", "dispel magic") and is_cc_counter:
            score += 6.0

        # 7. Smooth continuous bank-readiness & farm-time utility (ZERO binary step cliff at 1599->1600!)
        deficit = max(0, eff_cost - state.unspent_souls)
        spend_weight = 4.0 + 3.5 * _sigmoid((float(eff_cost) - 1800.0) / 550.0) * _sigmoid(
            (float(state.unspent_souls) - 1400.0) / 400.0
        )
        readiness_bonus = spend_weight * math.exp(-float(deficit) / 260.0)
        souls_per_min = 950.0 + min(550.0, minutes * 18.0)
        mins_to_farm = float(deficit) / souls_per_min
        farm_penalty = min(16.0, mins_to_farm * 3.2)
        score += readiness_bonus - farm_penalty

        # Keep true unbiased `score` separate from anti-flicker hysteresis so identical consecutive
        # frames NEVER artificially inflate displayed `buy_prob_pct`!
        base_score = round(score, 2)
        primary_reason = max(reason_scores, key=lambda x: x[0])[1] if reason_scores else "core"
        why = _build_why_line(
            item,
            upgrades_from=upgrades_from,
            effective_cost=eff_cost,
            primary_reason=primary_reason,
            state=state,
            threats=threats,
        )

        scored.append(
            RecommendedItem(
                item_id=item.item_id,
                name=item.name,
                slot_type=item.slot_type,
                tier=item.tier,
                base_cost=item.cost,
                effective_cost=eff_cost,
                is_active=item.is_active,
                upgrades_from_name=upgrades_from,
                why=why,
                score=base_score,
                affordable_now=(eff_cost <= state.unspent_souls),
                patch_win_rate_pct=patch_wr_pct,
                wpa_delta=wpa_delta_val,
            )
        )

    if not scored:
        raise ValueError("Shop catalog has no eligible items to recommend.")

    # Component-first stepping-stone resolution:
    # When the recommender wants a multi-tier upgrade `U` (e.g. Tankbuster 3,200 or Stamina Mastery 3,200)
    # and the player does not yet own its direct lower-tier component `C` (e.g. Mystic Burst 800 or
    # Extra Stamina 800), step down to buying `C` first instead of saving for raw `U`.
    # Standalone Tier-1 filler stays excluded when `block_t1_late == True`, while an AFFORDABLE Tier-1
    # component of an UNAFFORDABLE top-contending upgrade IS synthesized as a stepping stone (`-> U`)
    # whenever the player still has an open inventory slot (`len(owned) < 11`).
    scored_by_id: dict[int, RecommendedItem] = {r.item_id: r for r in scored}

    def _build_stepping_stone_candidate(c_item: CatalogItem) -> RecommendedItem:
        c_eff, c_up = effective_purchase_cost(c_item, owned, cat)
        c_wr_pct: float | None = None
        c_row = pm_items.get(str(c_item.item_id))
        if c_row is None:
            c_row = stats_map.get(c_item.item_id)
        if isinstance(c_row, dict):
            c_m = float(c_row.get("matches") or 0)
            c_w = float(c_row.get("wins") or 0)
            if c_m >= 80.0:
                t_base_c = tier_base_wr.get(c_item.tier, base_hero_wr)
                c_wr_pct = round(((c_w + 200.0 * t_base_c) / (c_m + 200.0)) * 100.0, 1)
        return RecommendedItem(
            item_id=c_item.item_id,
            name=c_item.name,
            slot_type=c_item.slot_type,
            tier=c_item.tier,
            base_cost=c_item.cost,
            effective_cost=c_eff,
            is_active=c_item.is_active,
            upgrades_from_name=c_up,
            why=c_item.plain_summary,
            score=0.0,
            affordable_now=(c_eff <= state.unspent_souls),
            patch_win_rate_pct=c_wr_pct,
        )

    def _resolve_stepping_stone(
        uid: int,
        *,
        allow_synth_t1: bool = False,
        _depth: int = 0,
    ) -> RecommendedItem | None:
        if _depth >= 3:
            return None
        u_cat = cat.get(uid)
        if u_cat is None or not u_cat.component_ids:
            return None
        unowned_comps: list[RecommendedItem] = []
        for cid in u_cat.component_ids:
            if cid in owned:
                continue
            c_cat = cat.get(cid)
            if c_cat is None or any(anc in owned for anc in c_cat.upgraded_by_ids):
                continue
            if cid in scored_by_id:
                unowned_comps.append(scored_by_id[cid])
            elif allow_synth_t1 and len(owned) < 11:
                c_eff, _ = effective_purchase_cost(c_cat, owned, cat)
                if c_eff <= state.unspent_souls:
                    unowned_comps.append(_build_stepping_stone_candidate(c_cat))
        if not unowned_comps:
            return None
        best_c = max(unowned_comps, key=lambda c: (1 if c.affordable_now else 0, c.score))
        if not best_c.affordable_now or (minutes < 6.5 and len(owned) < 3):
            sub_c = _resolve_stepping_stone(
                best_c.item_id,
                allow_synth_t1=allow_synth_t1,
                _depth=_depth + 1,
            )
            if sub_c is not None:
                return sub_c
        return best_c

    suppressed_parent_ids: set[int] = set()
    best_parent_score_for_step: dict[int, float] = {}
    for parent_rank_idx, parent_rec in enumerate(sorted(scored, key=lambda r: r.score, reverse=True)):
        p_cat = cat.get(parent_rec.item_id)
        if p_cat is None or not p_cat.component_ids:
            continue
        if not any(cid not in owned for cid in p_cat.component_ids):
            continue
        unaffordable_step = (not parent_rec.affordable_now) and (len(owned) < 11)
        early_t3_rush = (parent_rec.tier >= 3) and (minutes < 11.0) and (len(owned) < 4)
        early_t2_rush = (
            (parent_rec.tier == 2)
            and (minutes < 4.5)
            and (len(owned) < 2)
            and (not parent_rec.affordable_now)
        )
        if not (unaffordable_step or early_t3_rush or early_t2_rush):
            continue
        step_rec = _resolve_stepping_stone(
            parent_rec.item_id,
            allow_synth_t1=bool(unaffordable_step and parent_rank_idx < 4),
        )
        if step_rec is None or step_rec.item_id == parent_rec.item_id:
            continue
        if step_rec.item_id not in scored_by_id:
            scored_by_id[step_rec.item_id] = step_rec
            scored.append(step_rec)
        suppressed_parent_ids.add(parent_rec.item_id)
        step_boost = 4.5 if step_rec.affordable_now else 1.0
        step_rec.score = round(max(step_rec.score, parent_rec.score + step_boost), 2)
        prev_best_ps = best_parent_score_for_step.get(step_rec.item_id)
        if prev_best_ps is None or parent_rec.score > prev_best_ps:
            best_parent_score_for_step[step_rec.item_id] = parent_rec.score
            step_rec.builds_into_name = parent_rec.name
            step_cat = cat.get(step_rec.item_id)
            step_summary = step_cat.plain_summary if step_cat is not None else "core stepping stone"
            step_rec.why = (
                f"Buy first for {parent_rec.name} (full {step_rec.base_cost:,} credit) — {step_summary}"
            )

    if suppressed_parent_ids and len(scored) > len(suppressed_parent_ids):
        scored = [r for r in scored if r.item_id not in suppressed_parent_ids]

    def _rank_key(r: RecommendedItem) -> tuple[float, int]:
        return (r.score + prev_bonus_by_id.get(r.item_id, 0.0), -r.effective_cost)

    scored.sort(key=_rank_key, reverse=True)

    # #1 is ALWAYS the highest rank-utility item (stable across minor noise via hysteresis)
    buy_now = scored[0]
    affordable = [r for r in scored if r.affordable_now]
    best_aff = affordable[0] if affordable else None

    options: list[RecommendedItem] = [buy_now]
    used_ids: set[int] = {buy_now.item_id}
    spend_now_opt: RecommendedItem | None = buy_now if buy_now.affordable_now else None

    # If #1 is a SAVE target (unaffordable) and a viable affordable option exists, guarantee it in Top 3!
    if (
        not buy_now.affordable_now
        and best_aff is not None
        and best_aff.item_id not in used_ids
        and best_aff.score > 0.0
    ):
        options.append(best_aff)
        used_ids.add(best_aff.item_id)
        spend_now_opt = best_aff

    remaining = [r for r in scored if r.item_id not in used_ids]

    # When #1 is affordable, include both the next best option and a higher-tier upgrade/save target when helpful
    if buy_now.affordable_now and len(options) < 3:
        higher_goals = [
            r for r in remaining if r.effective_cost > max(buy_now.effective_cost, state.unspent_souls)
        ]
        if remaining:
            options.append(remaining[0])
            used_ids.add(remaining[0].item_id)
        if len(options) < 3 and higher_goals:
            for hg in higher_goals:
                if hg.item_id not in used_ids:
                    options.append(hg)
                    used_ids.add(hg.item_id)
                    break

    for cand in scored:
        if len(options) >= 3:
            break
        if cand.item_id not in used_ids:
            options.append(cand)
            used_ids.add(cand.item_id)

    # Order displayed options strictly by rank utility descending; compute calibrated softmax from true
    # unbiased `score` (monotonically floored only when hysteresis actively holds a tight tie-break)
    options.sort(key=_rank_key, reverse=True)
    buy_now = options[0]
    if buy_now.affordable_now:
        spend_now_opt = buy_now

    mono_base_scores = [float(o.score) for o in options]
    for idx in range(len(mono_base_scores) - 2, -1, -1):
        if mono_base_scores[idx] < mono_base_scores[idx + 1]:
            mono_base_scores[idx] = mono_base_scores[idx + 1]

    # Calibrated softmax probability distribution over the displayed Top-3 options (sums to 100%)
    probs = _calibrated_softmax_pcts(options, temperature=13.0, scores_override=mono_base_scores)
    for idx, (opt, pct) in enumerate(zip(options, probs)):
        opt.buy_prob_pct = float(pct)
        opt.option_tag = _assign_option_tag(
            opt,
            is_primary=(idx == 0),
            is_spend_now_alt=(
                idx > 0
                and spend_now_opt is not None
                and opt.item_id == spend_now_opt.item_id
                and not buy_now.affordable_now
            ),
            state=state,
        )

    next_up: RecommendedItem | None = options[1] if len(options) >= 2 else None
    pulse = _build_game_pulse(state, threats, buy_now)
    return LiveRecommendation(
        state=state,
        buy_now=buy_now,
        next_up=next_up,
        pulse=pulse,
        options=options,
        spend_now=spend_now_opt,
        model_source=model_source,
    )


def _tier_phase_prior(tier: int, minutes: float) -> float:
    """Smooth continuous tier-vs-match-minute prior when per-hero phase buckets are absent."""
    # Ideal minute centers per tier: T1 ~ 4m, T2 ~ 12m, T3 ~ 21m, T4 ~ 31m
    centers = {1: 4.0, 2: 12.0, 3: 21.0, 4: 31.0}
    widths = {1: 5.5, 2: 8.5, 3: 10.0, 4: 11.0}
    c = centers.get(int(tier), 15.0)
    w = widths.get(int(tier), 9.0)
    dist = abs(minutes - c)
    return max(-16.0, 12.5 * math.exp(-0.5 * (dist / w) ** 2) - max(0.0, (dist - w) * 0.7))
