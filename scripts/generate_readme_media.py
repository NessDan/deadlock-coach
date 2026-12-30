"""Generate authentic, privacy-clean 1:1 visual press-kit screenshots for `deadlock/README.md`."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from PIL import Image, ImageDraw, ImageFilter

from deadlock.api_client import DeadlockAPIClient
from deadlock.contact_sheets import (
    draw_centered_text,
    load_font,
    measure_text,
    render_match_overview_sheet,
)
from deadlock.contracts import (
    DemoForensicsSummary,
    KeyMoment,
    MatchForensicsReport,
    MetaForensicsSummary,
)
from deadlock.desktop_app import (
    APP_NAME,
    APP_VERSION,
    DesktopSettings,
    build_app_icon_image,
    render_studio_window_image,
)
from deadlock.item_recommender import (
    LiveHudState,
    LiveRecommendation,
    RecommendedItem,
    build_shop_catalog,
)
from deadlock.live_overlay import (
    CARD_SIZE,
    ShopGuidePlan,
    _draw_optically_centered_pill,
    _render_tier_emblem,
    _rounded_mask,
    plan_shop_guide,
    render_combat_mini_pill,
    render_live_hud_card,
    render_shop_guide_overlay,
    shop_left_card_screen_rect,
)
from deadlock.tab_vision import IconCatalogMatcher, detect_shop_ui

_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS


def _mk_opt(
    by_name: dict[str, Any],
    name: str,
    cost: int,
    prob: float,
    bank: int,
    *,
    upgrades_from: str | None = None,
) -> RecommendedItem:
    it = by_name[name]
    return RecommendedItem(
        item_id=it.item_id,
        name=it.name,
        slot_type=it.slot_type,
        tier=it.tier,
        base_cost=it.cost,
        effective_cost=cost,
        is_active=it.is_active,
        upgrades_from_name=upgrades_from,
        why="Current-patch ML pick",
        score=prob,
        affordable_now=(bank >= cost),
        buy_prob_pct=prob,
    )


def _find_clean_shop_frame() -> Path | None:
    p = _ROOT / "docs" / "screenshots" / "sources" / "shop-clean-1080p.jpg"
    return p if p.is_file() else None


def _find_clean_game_frame() -> Path | None:
    p = _ROOT / "docs" / "screenshots" / "sources" / "match-clean-1080p.jpg"
    return p if p.is_file() else None


def generate_all(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    api = DeadlockAPIClient()
    try:
        assets = api.get_assets()
        catalog = build_shop_catalog(assets)
        by_name = {it.name: it for it in catalog.values()}

        # Ensure icons for showcased items & heroes are cached locally
        showcase_names = [
            "Boundless Spirit",
            "Surge of Power",
            "Quicksilver Reload",
            "Tankbuster",
            "Cold Front",
            "Mercurial Magnum",
            "Juggernaut",
            "Bullet Resilience",
            "Battle Vest",
            "Extended Magazine",
            "Extra Charge",
        ]
        need_ids = [by_name[n].item_id for n in showcase_names if n in by_name]
        api.prefetch_item_icons(need_ids)
        assets = api.get_assets()
        matcher = IconCatalogMatcher(
            item_icon_paths=assets.get("item_icon_paths"),
            hero_icon_paths=assets.get("hero_icon_paths"),
            hero_card_paths=assets.get("hero_card_paths"),
        )
        saved: list[Path] = []

        # ------------------------------------------------------------------
        # 1. hero-showcase.png — Real Curiosity Catalog Shop + Unified-Left Card + Glowing Reticle!
        # ------------------------------------------------------------------
        shop_path = _find_clean_shop_frame()
        if shop_path is not None:
            shop_bg = Image.open(shop_path).convert("RGBA")
            det = detect_shop_ui(shop_bg.convert("RGB"))
            # Pick items actually visible right on this Spirit tab frame!
            opt1_name = "Quicksilver Reload" if "Quicksilver Reload" in by_name else next(iter(by_name))
            opt2_name = "Surge of Power" if "Surge of Power" in by_name else next(iter(by_name))
            opt3_name = "Mercurial Magnum" if "Mercurial Magnum" in by_name else next(iter(by_name))
            hero_id = next(
                (int(h["id"]) for h in (assets.get("heroes_by_id") or {}).values() if str(h.get("name") or "").lower() == "sinclair"),
                7,
            )
            hero_name = str((assets.get("heroes_by_id") or {}).get(hero_id, {}).get("name") or "Wraith")
            api.get_hero_icon_path(hero_id)
            assets = api.get_assets()

            opts_shop = [
                _mk_opt(by_name, opt1_name, 1600, 48.0, 2978),
                _mk_opt(by_name, opt2_name, 3200, 31.0, 2978),
                _mk_opt(by_name, opt3_name, 6400, 21.0, 2978),
            ]
            st_shop = LiveHudState(
                hero_id=hero_id,
                hero_name=hero_name,
                unspent_souls=2978,
                match_time_s=920.0,
                incoming_weapon_pct=68.0,
                incoming_spirit_pct=32.0,
            )
            rec_shop = LiveRecommendation(
                state=st_shop,
                buy_now=opts_shop[0],
                next_up=opts_shop[1],
                options=opts_shop,
                pulse="Mid-game spirit spike",
                latency_ms=11.0,
            )
            card_shop = render_live_hud_card(rec_shop, assets, pinned_option_index=0)
            lx0, ly0, lx1, ly1 = shop_left_card_screen_rect((0, 0, shop_bg.width, shop_bg.height), CARD_SIZE)
            shop_bg.alpha_composite(card_shop, (lx0, ly0))

            if det.is_open:
                s_plan = plan_shop_guide(det, rec_shop, matcher, shop_bg.convert("RGB"), pinned_option_index=0)
                sg = render_shop_guide_overlay(
                    s_plan,
                    monitor_rect=(0, 0, shop_bg.width, shop_bg.height),
                    avoid_rect=(lx0, ly0, lx1, ly1),
                )
                if sg is not None:
                    sg_img, sg_x, sg_y = sg
                    shop_bg.alpha_composite(sg_img, (sg_x, sg_y))

            p_hero = out_dir / "hero-showcase.png"
            shop_bg.convert("RGB").resize((1280, 720), _LANCZOS).save(p_hero, format="PNG", optimize=True)
            saved.append(p_hero)

        # ------------------------------------------------------------------
        # 2. tab-unified-left.png — Side-by-Side: Combat 1-Row Collapse (300x70) -> Hold TAB Full Card (300x194)
        # ------------------------------------------------------------------
        game_path = _find_clean_game_frame()
        if game_path is not None:
            wraith_id = next(
                (int(h["id"]) for h in (assets.get("heroes_by_id") or {}).values() if str(h.get("name") or "").lower() == "wraith"),
                7,
            )
            api.get_hero_icon_path(wraith_id)
            assets = api.get_assets()

            j_name = "Juggernaut" if "Juggernaut" in by_name else "Inhibitor"
            opts_tab = [
                _mk_opt(by_name, j_name, 4800, 49.0, 4470),
                _mk_opt(by_name, "Bullet Resilience", 3200, 27.0, 4470),
                _mk_opt(by_name, "Battle Vest", 1600, 24.0, 4470),
            ]
            st_tab = LiveHudState(
                hero_id=wraith_id,
                hero_name="Wraith",
                unspent_souls=4470,
                match_time_s=1820.0,
                incoming_weapon_pct=91.0,
                incoming_spirit_pct=9.0,
            )
            rec_tab = LiveRecommendation(
                state=st_tab,
                buy_now=opts_tab[0],
                next_up=opts_tab[1],
                options=opts_tab,
                pulse="Heavy enemy weapon damage",
                latency_ms=10.5,
            )
            card_tab = render_live_hud_card(rec_tab, assets, pinned_option_index=0)
            pill_tab = render_combat_mini_pill(rec_tab, assets, pinned_option_index=0)

            base_game = Image.open(game_path).convert("RGBA")
            # Left pane: Active gameplay (TAB released) — single 300x70 row at (16, 14)
            left_full = base_game.copy()
            left_full.alpha_composite(pill_tab, (16, 14))
            # Right pane: Hold TAB — expands cleanly in place from (16, 14) to 300x194 (same 300px width!)
            right_full = base_game.copy()
            right_full.alpha_composite(card_tab, (16, 14))

            # Crop generous top-left 1:1 gameplay views (620x460 each) to keep 300px cards crisp & identical scale!
            crop_box = (0, 0, 620, 460)
            crop_l = left_full.crop(crop_box)
            crop_r = right_full.crop(crop_box)

            split = Image.new("RGBA", (1280, 524), (16, 17, 16, 255))
            spd = ImageDraw.Draw(split, "RGBA")
            fh_s = load_font("bold", 14)
            fm_s = load_font("mono", 11)
            spd.text((16, 14), "Active Gameplay (TAB Released) · Single Row (300×70)", font=fh_s, fill=(242, 242, 238, 255))
            spd.text((16, 34), "Same 300px card row tucked at top-left — clears all hero portraits", font=fm_s, fill=(148, 148, 142, 255))
            spd.text((648, 14), "Hold TAB · Expands in Place (300×194)", font=fh_s, fill=(114, 224, 196, 255))
            spd.text((648, 34), "Row #1 stays locked at (16, 14); rows #2–#3 unfold cleanly below", font=fm_s, fill=(148, 148, 142, 255))
            split.alpha_composite(crop_l, (14, 54))
            split.alpha_composite(crop_r, (646, 54))
            spd.rectangle((14, 54, 633, 513), outline=(56, 58, 56, 255), width=1)
            spd.rectangle((646, 54, 1265, 513), outline=(72, 166, 142, 255), width=1)

            p_tab = out_dir / "tab-unified-left.png"
            split.convert("RGB").save(p_tab, format="PNG", optimize=True)
            saved.append(p_tab)

        # ------------------------------------------------------------------
        # 3. card-anatomy-and-tiers.png — 1:1 Tactical Card, Hover/Pin, Tier 1-4 Emblems & Combat Pills
        # ------------------------------------------------------------------
        wraith_id = next(
            (int(h["id"]) for h in (assets.get("heroes_by_id") or {}).values() if str(h.get("name") or "").lower() == "wraith"),
            7,
        )
        j_name = "Juggernaut" if "Juggernaut" in by_name else "Inhibitor"
        opts_a = [
            _mk_opt(by_name, j_name, 4800, 49.0, 4470),
            _mk_opt(by_name, "Bullet Resilience", 3200, 27.0, 4470),
            _mk_opt(by_name, "Battle Vest", 1600, 24.0, 4470),
        ]
        st_a = LiveHudState(hero_id=wraith_id, hero_name="Wraith", unspent_souls=4470, match_time_s=1820.0, incoming_weapon_pct=91.0, incoming_spirit_pct=9.0)
        rec_a = LiveRecommendation(state=st_a, buy_now=opts_a[0], next_up=opts_a[1], options=opts_a, pulse="", latency_ms=10.0)

        opts_b = [
            _mk_opt(by_name, "Extended Magazine", 800, 54.0, 850),
            _mk_opt(by_name, "Quicksilver Reload", 1600, 28.0, 850),
            _mk_opt(by_name, "Mercurial Magnum", 6400, 18.0, 850),
        ]
        st_b = LiveHudState(hero_id=wraith_id, hero_name="Wraith", unspent_souls=850, match_time_s=240.0, incoming_weapon_pct=38.0, incoming_spirit_pct=62.0)
        rec_b = LiveRecommendation(state=st_b, buy_now=opts_b[0], next_up=opts_b[1], options=opts_b, pulse="", latency_ms=10.0)

        card_a = render_live_hud_card(rec_a, assets, pinned_option_index=0)
        card_b = render_live_hud_card(rec_b, assets, pinned_option_index=1, hovered_option_index=1)
        pill_save = render_combat_mini_pill(rec_a, assets, pinned_option_index=0)
        pill_flash = render_combat_mini_pill(rec_b, assets, pinned_option_index=0, flash_phase=1.0)
        pill_buy = render_combat_mini_pill(rec_b, assets, pinned_option_index=0, flash_phase=0.0)

        board = Image.new("RGBA", (1120, 486), (16, 17, 16, 255))
        bd = ImageDraw.Draw(board, "RGBA")
        f_h = load_font("bold", 14)
        f_m = load_font("mono", 11)
        f_mb = load_font("mono_bold", 11)

        # Left panel: Card A
        bd.text((28, 22), "Late-Game Counter Card (1:1 · 300×194)", font=f_h, fill=(242, 242, 238, 255))
        bd.text((28, 42), "91% Gun dmg · Vitality armor + BUY NOW", font=f_m, fill=(148, 148, 142, 255))
        board.alpha_composite(card_a, (28, 66))

        # Middle panel: Card B (Hover + Click Pinned #2)
        bd.text((374, 22), "Click Any Row to Pin Target (Hover)", font=f_h, fill=(242, 242, 238, 255))
        bd.text((374, 42), "Zero-focus-steal click moves Reticle & Pill", font=f_m, fill=(148, 148, 142, 255))
        board.alpha_composite(card_b, (374, 66))

        # Right panel: Collapsed 1-Row Top-Left Card (300x70 — exact same width & design!)
        bd.text((734, 22), "Top-Left Single-Row Card (300×70)", font=f_h, fill=(242, 242, 238, 255))
        bd.text((734, 42), "Matches Row #1 · Polls $SOULS (~0.02% CPU)", font=f_m, fill=(148, 148, 142, 255))
        bd.text((734, 66), "While farming (tracks deficit):", font=f_m, fill=(242, 166, 90, 255))
        board.alpha_composite(pill_save, (734, 83))
        bd.text((734, 161), "Flashes 4× + repeats every 10s when ready:", font=f_m, fill=(148, 252, 224, 255))
        board.alpha_composite(pill_flash, (734, 178))
        bd.text((734, 256), "Settles between reminder bursts (0% CPU):", font=f_m, fill=(76, 204, 174, 255))
        board.alpha_composite(pill_buy, (734, 273))

        # Bottom strip: Per-Tier Geometric # Emblems
        bd.line((28, 356, 1092, 356), fill=(44, 45, 43, 255), width=1)
        bd.text((28, 368), "Per-Tier Geometric Emblems (Distinct Shape & Prestige Per Tier · 1:1 Native + Vector Detail)", font=f_h, fill=(242, 242, 238, 255))
        tier_meta = (
            (1, "Tier 1 · 800", "Pewter Coin"),
            (2, "Tier 2 · 1,600", "Cyan Diamond"),
            (3, "Tier 3 · 3,200", "Amethyst Hex"),
            (4, "Tier 4 · 6,400", "Gilded Starburst"),
        )
        for idx, (tnum, ttitle, tdesc) in enumerate(tier_meta):
            tx0 = 28 + idx * 270
            bd.rounded_rectangle((tx0, 394, tx0 + 254, 470), radius=8, fill=(24, 25, 24, 255), outline=(46, 47, 45, 255), width=1)
            em18, _ = _render_tier_emblem(tnum, 18)
            em52, _ = _render_tier_emblem(tnum, 52)
            board.alpha_composite(em52, (tx0 + 14, 406))
            board.alpha_composite(em18, (tx0 + 78, 439))
            bd.text((tx0 + 78, 407), ttitle, font=f_mb, fill=(242, 242, 238, 255))
            bd.text((tx0 + 102, 441), tdesc, font=f_m, fill=(152, 152, 146, 255))

        p_anat = out_dir / "card-anatomy-and-tiers.png"
        board.convert("RGB").save(p_anat, format="PNG", optimize=True)
        saved.append(p_anat)

        # ------------------------------------------------------------------
        # 4. desktop-studio-app.png — OpenMic-style Studio Window + System Tray Showcase
        # ------------------------------------------------------------------
        studio_im = render_studio_window_image(
            DesktopSettings(paused=False, shop_guide=True, combat_pill=True, close_to_tray=True, start_with_windows=True),
            {
                "active_hero_name": "Wraith",
                "in_deadlock_fg": True,
                "patch_label": "Patch 2026-09-29",
                "shop_item_count": len(catalog),
                "playable_hero_count": len(assets.get("hero_card_paths") or {}) or 44,
                "ocr_available": True,
                "last_status_line": "WinRT OCR ON · Auto-synced with latest patch",
            },
            hovered_control="toggle_armed",
        )
        wx0, wy0 = 28, 26
        win_w, win_h = studio_im.width, studio_im.height + 32
        right_col_w = 356
        stage_w = wx0 + win_w + 28 + right_col_w + 28
        stage_h = max(566, wy0 + win_h + 26)
        stage = Image.new("RGBA", (stage_w, stage_h), (15, 16, 15, 255))
        sd = ImageDraw.Draw(stage, "RGBA")

        # Simulated dark Windows 11 titlebar chrome around the Studio client area
        sd.rounded_rectangle((wx0 - 1, wy0 - 1, wx0 + win_w, wy0 + win_h), radius=10, fill=(26, 26, 25, 255))
        mini_ic = build_app_icon_image(16, state="armed")
        stage.alpha_composite(mini_ic, (wx0 + 10, wy0 + 8))
        sd.text((wx0 + 32, wy0 + 9), f"{APP_NAME} {APP_VERSION}", font=load_font("regular", 11), fill=(215, 215, 210, 255))
        # Subtle min / close glyphs
        sd.line((wx0 + win_w - 54, wy0 + 16, wx0 + win_w - 44, wy0 + 16), fill=(170, 170, 165, 255), width=1)
        sd.line((wx0 + win_w - 24, wy0 + 11, wx0 + win_w - 14, wy0 + 21), fill=(170, 170, 165, 255), width=1)
        sd.line((wx0 + win_w - 14, wy0 + 11, wx0 + win_w - 24, wy0 + 21), fill=(170, 170, 165, 255), width=1)
        stage.alpha_composite(studio_im, (wx0, wy0 + 32))
        sd.rounded_rectangle((wx0 - 1, wy0 - 1, wx0 + win_w, wy0 + win_h), radius=10, outline=(66, 66, 62, 255), width=1)

        # Right column: System Tray States + Context Menu preview (aligned cleanly to Studio window bottom)
        rx0 = wx0 + win_w + 28
        rx1 = stage_w - 28
        sd.text((rx0, 28), "System Tray & Installer", font=f_h, fill=(242, 242, 238, 255))
        sd.text((rx0, 49), "Zero terminal · ~2 MB tray RAM · 0.00% CPU", font=f_m, fill=(148, 148, 142, 255))

        # Armed vs Paused tray badges
        sd.rounded_rectangle((rx0, 76, rx1, 174), radius=8, fill=(24, 25, 24, 255), outline=(48, 49, 47, 255), width=1)
        ic_armed = build_app_icon_image(48, state="armed")
        ic_paused = build_app_icon_image(48, state="paused")
        stage.alpha_composite(ic_armed, (rx0 + 16, 101))
        sd.text((rx0 + 74, 105), "Armed / Live", font=f_mb, fill=(76, 204, 174, 255))
        sd.text((rx0 + 74, 123), "Waiting for TAB", font=f_m, fill=(156, 156, 150, 255))
        stage.alpha_composite(ic_paused, (rx0 + 196, 101))
        sd.text((rx0 + 254, 105), "Paused", font=f_mb, fill=(242, 166, 90, 255))
        sd.text((rx0 + 254, 123), "0 captures", font=f_m, fill=(156, 156, 150, 255))

        # Simulated dark tray right-click menu with crisp vector checkmarks
        sd.rounded_rectangle((rx0, 192, rx1, 452), radius=8, fill=(26, 26, 25, 255), outline=(62, 62, 58, 255), width=1)
        menu_items = [
            ("Open Deadlock Coach", True, False, False),
            ("---", False, False, False),
            ("Live Tactical Overlay (Armed)", False, True, True),
            ("In-Shop Visual Highlighter", False, True, True),
            ("Top-Left Combat Mini-Pill", False, True, True),
            ("---", False, False, False),
            ("Switch Hero Picker", False, False, False),
            ("Refresh Patch Data Now", False, False, False),
            ("Start Minimized with Windows", False, True, True),
            ("---", False, False, False),
            ("Quit Deadlock Coach", False, False, False),
        ]
        my = 205
        for mtxt, is_bold, is_teal, is_checked in menu_items:
            if mtxt == "---":
                sd.line((rx0 + 10, my + 5, rx1 - 10, my + 5), fill=(46, 46, 44, 255), width=1)
                my += 12
            else:
                col = (245, 245, 242, 255) if is_bold else ((114, 224, 196, 255) if is_teal else (196, 196, 190, 255))
                if is_checked:
                    cx_c, cy_c = rx0 + 18, my + 6
                    sd.line([(cx_c - 3, cy_c), (cx_c, cy_c + 3), (cx_c + 5, cy_c - 3)], fill=(76, 204, 174, 255), width=2)
                sd.text((rx0 + 34, my), mtxt, font=(f_mb if is_bold else f_m), fill=col)
                my += 25

        # Bottom MSI callout badge (flush with Studio window bottom)
        sd.rounded_rectangle((rx0, 470, rx1, wy0 + win_h), radius=8, fill=(22, 42, 37, 255), outline=(66, 152, 132, 255), width=1)
        sd.text((rx0 + 14, 486), "Per-User Windows Installer (.msi)", font=f_mb, fill=(114, 224, 196, 255))
        sd.text((rx0 + 14, 507), "No Python · Zero UAC · Silent auto-upgrade", font=f_m, fill=(196, 222, 214, 255))
        sd.text((rx0 + 14, 526), "Per-Monitor V2 DPI · On-demand ML worker", font=f_m, fill=(150, 186, 176, 255))

        p_studio = out_dir / "desktop-studio-app.png"
        stage.convert("RGB").save(p_studio, format="PNG", optimize=True)
        saved.append(p_studio)

        # ------------------------------------------------------------------
        # 5. forensics-overview.png — Anonymized 64 Hz Source 2 Match Overview Showcase
        # ------------------------------------------------------------------
        moments = [
            KeyMoment(
                moment_id="m1",
                kind="death",
                match_time_s=465.0,
                start_time_s=450.0,
                end_time_s=470.0,
                tick=int(465.0 * 64),
                start_tick=int(450.0 * 64),
                end_tick=int(470.0 * 64),
                severity_score=8.6,
                headline="DEATH #1 @ 07:45 — Killed by Abrams",
                pos_xyz=(-2400.0, 2100.0, 250.0),
                unspent_souls=1850,
                unused_actives=["Fleetfoot"],
                minimap_warning_s=6.2,
                damage_taken_weapon=1120.0,
                damage_taken_spirit=540.0,
                killer_hero="Abrams",
            ),
            KeyMoment(
                moment_id="m2",
                kind="death",
                match_time_s=910.0,
                start_time_s=895.0,
                end_time_s=915.0,
                tick=int(910.0 * 64),
                start_tick=int(895.0 * 64),
                end_tick=int(915.0 * 64),
                severity_score=9.1,
                headline="DEATH #2 @ 15:10 — Killed by Infernus",
                pos_xyz=(3100.0, -1650.0, 250.0),
                unspent_souls=3420,
                unused_abilities=["Telekinesis"],
                minimap_warning_s=7.8,
                damage_taken_weapon=1380.0,
                damage_taken_spirit=920.0,
                killer_hero="Infernus",
            ),
            KeyMoment(
                moment_id="m3",
                kind="death",
                match_time_s=1395.0,
                start_time_s=1380.0,
                end_time_s=1400.0,
                tick=int(1395.0 * 64),
                start_tick=int(1380.0 * 64),
                end_tick=int(1400.0 * 64),
                severity_score=7.4,
                headline="DEATH #3 @ 23:15 — Killed by Haze",
                pos_xyz=(420.0, 3950.0, 250.0),
                unspent_souls=920,
                minimap_warning_s=None,
                damage_taken_weapon=1840.0,
                damage_taken_spirit=310.0,
                killer_hero="Haze",
            ),
            KeyMoment(
                moment_id="m4",
                kind="teamfight_swing",
                match_time_s=1740.0,
                start_time_s=1725.0,
                end_time_s=1745.0,
                tick=int(1740.0 * 64),
                start_tick=int(1725.0 * 64),
                end_tick=int(1745.0 * 64),
                severity_score=8.2,
                headline="MID BOSS CONTEST @ 29:00",
                pos_xyz=(-1650.0, -3400.0, 250.0),
                unspent_souls=1150,
                damage_taken_weapon=1210.0,
                damage_taken_spirit=1180.0,
                killer_hero="Seven",
            ),
        ]
        meta = MetaForensicsSummary(
            match_id=154200001,
            game_mode=1,
            game_mode_label="6v6 Standard",
            duration_s=1980.0,
            won=True,
            target_player={"kills": 11, "deaths": 4, "assists": 14, "net_worth": 44200},
            lobby_benchmarks={
                "median_rank_name": "Emissary III",
                "ranked_peers_count": 10,
                "metrics": {
                    "souls_per_min": {"rank": 2, "lobby_size": 12},
                    "hero_damage_per_min": {"rank": 2, "lobby_size": 12},
                    "deaths_per_10m": {"rank": 3, "lobby_size": 12},
                },
            },
        )
        demo = DemoForensicsSummary(
            match_id=154200001,
            cost_units=28,
            query_count=2,
            net_worth_timeline=[
                {"match_time_s": 0.0, "lead": 0.0},
                {"match_time_s": 240.0, "lead": 1400.0},
                {"match_time_s": 465.0, "lead": -900.0},
                {"match_time_s": 720.0, "lead": 2600.0},
                {"match_time_s": 910.0, "lead": -1850.0},
                {"match_time_s": 1200.0, "lead": 3100.0},
                {"match_time_s": 1395.0, "lead": 1950.0},
                {"match_time_s": 1740.0, "lead": 6800.0},
                {"match_time_s": 1980.0, "lead": 11400.0},
            ],
            unspent_souls_at_deaths=[
                {"label": "D1", "unspent_souls": 1850},
                {"label": "D2", "unspent_souls": 3420},
                {"label": "D3", "unspent_souls": 920},
                {"label": "D4", "unspent_souls": 1150},
            ],
            unused_actives_summary={
                "total_unused_instances": 2,
                "total_unused_active_instances": 1,
                "total_unused_ability_instances": 1,
                "top_unused": ["Fleetfoot"],
            },
            minimap_awareness_summary={
                "warned_deaths": 2,
                "total_deaths": 4,
                "avg_warning_s": 7.0,
            },
            combat_micro_summary={
                "damage_taken_weapon": 19400.0,
                "damage_taken_spirit": 10200.0,
                "damage_taken_other": 1600.0,
                "headshot_crit_rate": 0.21,
            },
            melee_parry_summary={"heavy_melees": 7, "parries": 4},
            ping_summary={"total_pings": 6},
            moments=moments,
        )
        report = MatchForensicsReport(
            match_id=154200001,
            account_id=10000001,
            target_name="Sample Match",
            target_hero="Wraith",
            game_mode=1,
            game_mode_label="6v6 Standard",
            duration_s=1980.0,
            won=True,
            meta=meta,
            demo=demo,
        )
        p_forensics = out_dir / "forensics-overview.png"
        render_match_overview_sheet(report, assets, p_forensics)
        saved.append(p_forensics)

        return saved
    finally:
        api.close()


if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent / "docs" / "screenshots"
    paths = generate_all(out)
    for p in paths:
        print(f"Generated: {p} ({p.stat().st_size:,} bytes)")
