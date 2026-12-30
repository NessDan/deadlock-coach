"""Automated Deadlock patch monitor, catalog diffing, icon sync, and HUD invariant checks."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

from deadlock.api_client import DeadlockAPIClient
from deadlock.item_recommender import (
    LiveHudState,
    build_shop_catalog,
    get_playable_heroes,
    recommend_items,
)

_EXPECTED_TIERS = {1, 2, 3, 4}
_EXPECTED_SLOTS = {"weapon", "vitality", "spirit"}
_EXPECTED_TIER_COSTS = {800, 1600, 3200, 6400}
_HUD_WATCH_RE = re.compile(
    r"\b(?:shop|scoreboard|hud|inventory|item\s+slot|slots|curiosity|tier\s*5|ui\s+rework|layout)\b",
    re.IGNORECASE,
)


def _snapshot_catalog(catalog: dict[int, Any], playable: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "items": {
            str(int(iid)): {
                "name": str(it.name),
                "tier": int(it.tier),
                "cost": int(it.cost),
                "slot_type": str(it.slot_type),
            }
            for iid, it in sorted(catalog.items())
        },
        "heroes": {
            str(int(h["id"])): str(h.get("name") or f"Hero {h['id']}")
            for h in playable
            if h.get("id") is not None
        },
    }


def run_patch_health_check(
    api: DeadlockAPIClient | None = None,
    *,
    refresh: bool = True,
) -> dict[str, Any]:
    """Run an end-to-end Deadlock patch audit: sync assets/icons, diff catalog, and check HUD invariants."""
    owns_api = api is None
    client = api if api is not None else DeadlockAPIClient()
    try:
        sync_info = client.sync_with_latest_patch(force_check=refresh)
        recent_patches = client.get_recent_patches(force_refresh=refresh)
        assets = client.get_assets(force_refresh=False)
        catalog = build_shop_catalog(assets)
        playable = get_playable_heroes(assets)

        baseline_path = client.cache_dir / "analytics" / "patch_catalog_baseline.json"
        prev_baseline: dict[str, Any] = {}
        if baseline_path.is_file():
            try:
                loaded = json.loads(baseline_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    prev_baseline = loaded
            except (OSError, ValueError):
                prev_baseline = {}

        cur_snap = _snapshot_catalog(catalog, playable)
        prev_items: dict[str, dict[str, Any]] = dict(prev_baseline.get("items") or {})
        prev_heroes: dict[str, str] = dict(prev_baseline.get("heroes") or {})
        cur_items = cur_snap["items"]
        cur_heroes = cur_snap["heroes"]

        added_items: list[str] = []
        removed_items: list[str] = []
        changed_items: list[str] = []
        added_heroes: list[str] = []

        if prev_items:
            for sid, meta in cur_items.items():
                if sid not in prev_items:
                    added_items.append(f"{meta['name']} (T{meta['tier']} {meta['cost']})")
                else:
                    old = prev_items[sid]
                    diffs: list[str] = []
                    if old.get("cost") != meta["cost"]:
                        diffs.append(f"cost {old.get('cost')}->{meta['cost']}")
                    if old.get("tier") != meta["tier"]:
                        diffs.append(f"T{old.get('tier')}->T{meta['tier']}")
                    if old.get("slot_type") != meta["slot_type"]:
                        diffs.append(f"{old.get('slot_type')}->{meta['slot_type']}")
                    if old.get("name") != meta["name"]:
                        diffs.append(f"renamed from {old.get('name')}")
                    if diffs:
                        changed_items.append(f"{meta['name']} ({', '.join(diffs)})")
            for sid, old in prev_items.items():
                if sid not in cur_items:
                    removed_items.append(str(old.get("name") or sid))

        if prev_heroes:
            for hid, hname in cur_heroes.items():
                if hid not in prev_heroes:
                    added_heroes.append(hname)

        # Prefetch any missing item icons or hero cards when refresh is enabled
        cached_item_icons = assets.get("item_icon_paths") or {}
        cached_hero_cards = assets.get("hero_card_paths") or {}
        missing_item_ids = [iid for iid in catalog if iid not in cached_item_icons]
        missing_hero_ids = [
            int(h["id"]) for h in playable if h.get("id") is not None and int(h["id"]) not in cached_hero_cards
        ]
        if refresh and missing_item_ids:
            client.prefetch_item_icons(missing_item_ids)
        if refresh and missing_hero_ids:
            client.prefetch_hero_cards(missing_hero_ids)
        assets_after = client.get_assets(force_refresh=False)
        still_missing_items = [
            catalog[iid].name for iid in catalog if iid not in (assets_after.get("item_icon_paths") or {})
        ]
        still_missing_heroes = [
            str(h.get("name") or h["id"])
            for h in playable
            if h.get("id") is not None and int(h["id"]) not in (assets_after.get("hero_card_paths") or {})
        ]

        # Structural invariant checks on raw shopable upgrades (flags changes that could affect CV/HUD assumptions),
        # excluding Street Brawl legendary draft relics (item_tier == 5, cost == 9999).
        structural_warnings: list[str] = []
        raw_shopable = [
            raw
            for raw in (assets_after.get("items_by_id") or {}).values()
            if isinstance(raw, dict)
            and raw.get("type") == "upgrade"
            and not bool(raw.get("disabled"))
            and raw.get("shopable") is not False
            and not (int(raw.get("item_tier") or 0) == 5 and int(raw.get("cost") or 0) == 9999)
        ]
        bad_tiers = sorted(
            {
                int(raw.get("item_tier") or 0)
                for raw in raw_shopable
                if int(raw.get("item_tier") or 0) not in _EXPECTED_TIERS
            }
        )
        if bad_tiers:
            structural_warnings.append(f"Unexpected purchasable item tiers detected: {bad_tiers} (HUD expects 1..4)")
        bad_slots = sorted(
            {
                str(raw.get("item_slot_type") or "").strip().lower()
                for raw in raw_shopable
                if str(raw.get("item_slot_type") or "").strip().lower() not in _EXPECTED_SLOTS
            }
        )
        if bad_slots:
            structural_warnings.append(f"Unexpected item slot categories detected: {bad_slots}")
        odd_costs = sorted(
            {
                int(raw.get("cost") or 0)
                for raw in raw_shopable
                if int(raw.get("cost") or 0) > 0 and int(raw.get("cost") or 0) not in _EXPECTED_TIER_COSTS
            }
        )
        if odd_costs:
            structural_warnings.append(f"Non-standard shop item costs detected: {odd_costs}")
        if len(catalog) < 80:
            structural_warnings.append(f"Unusually small shop catalog ({len(catalog)} items)")

        # Scan latest patch note metadata for potential HUD/Shop UI changes
        latest_patch_title: str | None = None
        latest_patch_guid: str | None = None
        hud_keyword_hits: list[str] = []
        if recent_patches:
            newest = recent_patches[0]
            latest_patch_title = str(newest.get("title") or "").strip() or None
            latest_patch_guid = str(newest.get("guid") or newest.get("id") or latest_patch_title or "").strip() or None
            blob = " ".join(
                str(newest.get(k) or "")
                for k in ("title", "content_text", "summary", "description")
            )
            if latest_patch_guid != prev_baseline.get("latest_patch_guid") and blob:
                hud_keyword_hits = sorted({m.group(0).lower() for m in _HUD_WATCH_RE.finditer(blob)})

        # Smoke-test the local ML recommender across early, mid, and late phases
        smoke_ok = True
        smoke_errors: list[str] = []
        sample_hero = playable[0] if playable else {"id": 7, "name": "Wraith"}
        sample_hid = int(sample_hero.get("id") or 7)
        sample_hname = str(sample_hero.get("name") or "Wraith")
        for phase_lbl, t_s, bank in (("early", 120.0, 800), ("mid", 840.0, 2200), ("late", 1680.0, 4500)):
            try:
                st = LiveHudState(
                    hero_id=sample_hid,
                    hero_name=sample_hname,
                    unspent_souls=bank,
                    match_time_s=t_s,
                    incoming_weapon_pct=65.0,
                    incoming_spirit_pct=35.0,
                )
                rec = recommend_items(st, assets_after, catalog=catalog)
                if len(rec.options) < 3:
                    smoke_ok = False
                    smoke_errors.append(f"{phase_lbl}: returned only {len(rec.options)} options")
            except Exception as exc:
                smoke_ok = False
                smoke_errors.append(f"{phase_lbl}: {exc}")

        # Persist updated baseline
        baseline_out = {
            "updated_at_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "patch_ts": sync_info.get("patch_ts"),
            "latest_patch_guid": latest_patch_guid,
            "items": cur_items,
            "heroes": cur_heroes,
        }
        try:
            baseline_path.parent.mkdir(parents=True, exist_ok=True)
            baseline_path.write_text(json.dumps(baseline_out, indent=2, sort_keys=True), encoding="utf-8")
        except OSError:
            pass

        needs_attention = bool(structural_warnings or (not smoke_ok) or hud_keyword_hits)
        return {
            "ok": smoke_ok and not structural_warnings,
            "needs_attention": needs_attention,
            "patch_ts": sync_info.get("patch_ts"),
            "patch_date": sync_info.get("patch_iso") or "unknown",
            "patch_changed": bool(sync_info.get("patch_changed")),
            "latest_patch_title": latest_patch_title,
            "catalog_diff": {
                "total_items": len(catalog),
                "total_playable_heroes": len(playable),
                "added_items": added_items,
                "removed_items": removed_items,
                "changed_items": changed_items,
                "added_heroes": added_heroes,
            },
            "icons_summary": {
                "refreshed_icons": int(sync_info.get("refreshed_icons") or 0),
                "pruned_models": int(sync_info.get("pruned_models") or 0),
                "cached_item_icons": len(assets_after.get("item_icon_paths") or {}),
                "cached_hero_cards": len(assets_after.get("hero_card_paths") or {}),
                "missing_item_icons": still_missing_items,
                "missing_hero_icons": still_missing_heroes,
            },
            "structural_warnings": structural_warnings,
            "hud_keyword_hits": hud_keyword_hits,
            "smoke_ok": smoke_ok,
            "smoke_errors": smoke_errors,
        }
    finally:
        if owns_api:
            client.close()


def format_patch_health_report(report: dict[str, Any]) -> str:
    """Format a compact human-readable Deadlock patch health check summary."""
    status = "ATTENTION NEEDED" if report.get("needs_attention") else ("OK" if report.get("ok") else "ERROR")
    diff = report.get("catalog_diff") or {}
    icons = report.get("icons_summary") or {}
    lines = [
        f"Deadlock Patch Health Check: {status}",
        f"  Active Major Patch : {report.get('patch_date', 'unknown')} (changed={report.get('patch_changed', False)})",
        f"  Latest Patch Feed  : {report.get('latest_patch_title') or 'n/a'}",
        f"  Catalog            : {diff.get('total_items', 0)} shop items | {diff.get('total_playable_heroes', 0)} playable heroes",
        f"  Icons & ML Cache   : {icons.get('cached_item_icons', 0)} item icons, {icons.get('cached_hero_cards', 0)} hero cards "
        f"(refreshed={icons.get('refreshed_icons', 0)}, pruned_models={icons.get('pruned_models', 0)})",
        f"  Recommender Smoke  : {'PASS' if report.get('smoke_ok') else 'FAIL'}",
    ]
    for label, key in (
        ("Added Items", "added_items"),
        ("Removed Items", "removed_items"),
        ("Changed Items", "changed_items"),
        ("Added Heroes", "added_heroes"),
    ):
        vals = diff.get(key) or []
        if vals:
            lines.append(f"  {label:<18} : {', '.join(vals[:8])}{' ...' if len(vals) > 8 else ''}")
    if report.get("structural_warnings"):
        lines.append("  Structural Warnings:")
        for w in report["structural_warnings"]:
            lines.append(f"    - {w}")
    if report.get("hud_keyword_hits"):
        lines.append(f"  Patch Note UI Cues : {', '.join(report['hud_keyword_hits'])}")
    if report.get("smoke_errors"):
        lines.append(f"  Smoke Errors       : {'; '.join(report['smoke_errors'])}")
    return "\n".join(lines)
