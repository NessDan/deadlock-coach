"""Fast offline unit tests for self-healing patch sync, patch health monitor, and Desktop Studio app."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from deadlock.api_client import DeadlockAPIClient
from deadlock.desktop_app import (
    STUDIO_SIZE,
    DesktopSettings,
    _HudWorkerSupervisor,
    _create_tray_hicon_stdlib,
    _run_desktop_gui,
    build_app_icon_image,
    hit_test_studio_control,
    load_settings,
    render_studio_window_image,
    run_self_test,
    save_settings,
    write_app_ico,
)
from deadlock.item_recommender import LiveHudState, LiveRecommendation, RecommendedItem
from deadlock.live_overlay import (
    MINI_PILL_SIZE,
    LiveHudController,
    compute_buy_now_flash_phase,
    render_combat_mini_pill,
)
from deadlock.patch_monitor import format_patch_health_report, run_patch_health_check


def _png_bytes(rgb: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (32, 32), (*rgb, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _make_mock_items(*, v2: bool = False) -> list[dict]:
    items = []
    # 85 standard shop items across weapon / vitality / spirit and tiers 1..4
    slots = ("weapon", "vitality", "spirit")
    tiers = ((1, 800), (2, 1600), (3, 3200), (4, 6400))
    for i in range(84):
        slot = slots[i % 3]
        tier, cost = tiers[i % 4]
        iid = 1000 + i
        url = f"https://example.test/items/{iid}_{'v2' if (v2 and i == 0) else 'v1'}.png"
        items.append(
            {
                "id": iid,
                "name": f"Mock Item {i}",
                "type": "upgrade",
                "shopable": True,
                "item_slot_type": slot,
                "item_tier": tier,
                "cost": cost,
                "shop_image": url,
                "shop_image_webp": url,
            }
        )
    # Always include a Street Brawl legendary draft relic (tier 5, cost 9999) to verify zero false positives
    items.append(
        {
            "id": 9999,
            "name": "Mystical Piano",
            "type": "upgrade",
            "shopable": True,
            "item_slot_type": "spirit",
            "item_tier": 5,
            "cost": 9999,
            "shop_image": "https://example.test/items/9999.png",
            "shop_image_webp": "https://example.test/items/9999.png",
        }
    )
    if v2:
        # Normal newly added Curiosity Shop item + a real purchasable Tier-5 structural drift anomaly
        items.append(
            {
                "id": 2001,
                "name": "New Spirit Core",
                "type": "upgrade",
                "shopable": True,
                "item_slot_type": "spirit",
                "item_tier": 2,
                "cost": 1600,
                "shop_image": "https://example.test/items/2001.png",
                "shop_image_webp": "https://example.test/items/2001.png",
            }
        )
        items.append(
            {
                "id": 9500,
                "name": "Experimental Tier5 Shop Item",
                "type": "upgrade",
                "shopable": True,
                "item_slot_type": "spirit",
                "item_tier": 5,
                "cost": 12800,
                "shop_image": "https://example.test/items/9500.png",
                "shop_image_webp": "https://example.test/items/9500.png",
            }
        )
    return items


def _make_mock_heroes() -> list[dict]:
    return [
        {
            "id": 7,
            "name": "Wraith",
            "player_selectable": True,
            "in_development": False,
            "disabled": False,
            "images": {
                "icon_hero_card": "https://example.test/heroes/7_card.png",
                "icon_image_small": "https://example.test/heroes/7_mini.png",
            },
        },
        {
            "id": 19,
            "name": "Shiv",
            "player_selectable": True,
            "in_development": False,
            "disabled": False,
            "images": {
                "icon_hero_card": "https://example.test/heroes/19_card.png",
                "icon_image_small": "https://example.test/heroes/19_mini.png",
            },
        },
    ]


class _FakeResp:
    def __init__(self, content: bytes, status_code: int = 200) -> None:
        self.content = content
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestPatchSyncAndMonitor(unittest.TestCase):
    def test_sync_with_latest_patch_refreshes_changed_icons_and_prunes_stale_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            api = DeadlockAPIClient(cache_dir=cache_dir)
            try:
                # Seed an old patch state + cached icon + stale hero ML model
                an_dir = cache_dir / "analytics"
                an_dir.mkdir(parents=True, exist_ok=True)
                stale_model = an_dir / "hero_patch_model_7_mode1.json"
                stale_model.write_text('{"patch_ts": 1700000000}', encoding="utf-8")

                icon_dir = cache_dir / "assets" / "item_icons"
                icon_dir.mkdir(parents=True, exist_ok=True)
                old_icon = icon_dir / "item_1000.png"
                old_icon.write_bytes(_png_bytes((20, 20, 20)))

                state_file = an_dir / "patch_sync_state.json"
                state_file.write_text(
                    json.dumps(
                        {
                            "checked_at_ts": 0,
                            "last_patch_ts": 1700000000,
                            "item_icon_urls": {"1000": "https://example.test/items/1000_v1.png"},
                            "hero_card_urls": {},
                        }
                    ),
                    encoding="utf-8",
                )

                items_v2 = _make_mock_items(v2=True)
                heroes = _make_mock_heroes()
                new_png = _png_bytes((80, 200, 170))

                def _fake_request_json(method: str, path: str, **kwargs):
                    if "big-days" in path:
                        return ["2026-09-29T00:00:00Z"]
                    if path.endswith("/items"):
                        return items_v2
                    if path.endswith("/heroes"):
                        return heroes
                    if path.endswith("/map"):
                        return {"radius": 10752}
                    if path.endswith("/ranks"):
                        return []
                    return []

                def _fake_download_binary(url: str, dest_path: Path, **kwargs) -> Path:
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    dest_path.write_bytes(new_png)
                    return dest_path

                with (
                    patch.object(api, "_request_json", side_effect=_fake_request_json),
                    patch.object(api, "_download_binary", side_effect=_fake_download_binary),
                ):
                    info = api.sync_with_latest_patch(force_check=True)

                self.assertTrue(info["patch_changed"])
                self.assertEqual(info["patch_iso"], "2026-09-29")
                self.assertGreaterEqual(info["refreshed_icons"], 1)
                self.assertGreaterEqual(info["pruned_models"], 1)
                self.assertFalse(stale_model.exists())
                # Verify icon 1000 was re-downloaded with the new pixel color
                px = Image.open(old_icon).convert("RGB").getpixel((16, 16))
                self.assertEqual(px, (80, 200, 170))
            finally:
                api.close()

    def test_run_patch_health_check_diffs_catalog_and_flags_structural_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            api = DeadlockAPIClient(cache_dir=cache_dir)
            try:
                phase = {"v2": False}
                heroes = _make_mock_heroes()
                dl_png = _png_bytes((60, 120, 180))

                def _fake_request_json(method: str, path: str, **kwargs):
                    if "big-days" in path:
                        return ["2026-09-29T00:00:00Z"] if not phase["v2"] else ["2026-11-15T00:00:00Z"]
                    if path.endswith("/patches"):
                        if not phase["v2"]:
                            return [{"guid": "p1", "title": "Balance Hotfix", "content_text": "Adjusted weapon damage."}]
                        return [
                            {
                                "guid": "p2",
                                "title": "Major Shop UI Rework",
                                "content_text": "Introduced Tier 5 Curiosity Shop slots.",
                            }
                        ]
                    if path.endswith("/items"):
                        return _make_mock_items(v2=phase["v2"])
                    if path.endswith("/heroes"):
                        return heroes
                    if path.endswith("/map"):
                        return {"radius": 10752}
                    if path.endswith("/ranks"):
                        return []
                    return []

                def _fake_download_binary(url: str, dest_path: Path, **kwargs) -> Path:
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    dest_path.write_bytes(dl_png)
                    return dest_path

                with (
                    patch.object(api, "_request_json", side_effect=_fake_request_json),
                    patch.object(api, "_download_binary", side_effect=_fake_download_binary),
                ):
                    rep1 = run_patch_health_check(api, refresh=True)
                    self.assertTrue(rep1["ok"])
                    self.assertTrue(rep1["smoke_ok"])
                    self.assertEqual(rep1["structural_warnings"], [])
                    self.assertFalse(rep1["needs_attention"])

                    phase["v2"] = True
                    rep2 = run_patch_health_check(api, refresh=True)
                    self.assertTrue(rep2["needs_attention"])
                    self.assertTrue(rep2["smoke_ok"])
                    self.assertTrue(any("New Spirit Core" in x for x in rep2["catalog_diff"]["added_items"]))
                    self.assertTrue(any("tier" in w.lower() for w in rep2["structural_warnings"]))
                    self.assertTrue(any("12800" in w for w in rep2["structural_warnings"]))
                    self.assertTrue(any("shop" in kw for kw in rep2["hud_keyword_hits"]))

                    formatted = format_patch_health_report(rep2)
                    self.assertIn("ATTENTION NEEDED", formatted)
                    self.assertIn("New Spirit Core", formatted)
            finally:
                api.close()


class TestDesktopStudioAndController(unittest.TestCase):
    def test_desktop_settings_roundtrip_and_ico_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "settings.json"
            default = load_settings(p)
            self.assertFalse(default.paused)
            self.assertTrue(default.shop_guide)
            self.assertTrue(default.combat_pill)
            self.assertTrue(default.close_to_tray)
            self.assertFalse(default.start_with_windows)

            updated = DesktopSettings(
                paused=True,
                shop_guide=False,
                combat_pill=False,
                close_to_tray=False,
                start_with_windows=True,
            )
            save_settings(updated, p)
            loaded = load_settings(p)
            self.assertEqual(loaded, updated)

            ico_path = Path(tmp) / "deadlock_coach.ico"
            write_app_ico(ico_path)
            self.assertTrue(ico_path.is_file())
            self.assertGreater(ico_path.stat().st_size, 4096)

            im_armed = build_app_icon_image(48, state="armed")
            im_paused = build_app_icon_image(48, state="paused")
            self.assertEqual(im_armed.size, (48, 48))
            self.assertNotEqual(im_armed.tobytes(), im_paused.tobytes())

    def test_studio_window_optical_centering_and_hit_testing(self) -> None:
        for paused in (False, True):
            layout: dict = {}
            img = render_studio_window_image(
                DesktopSettings(paused=paused, shop_guide=True, combat_pill=not paused),
                {
                    "active_hero_name": "Wraith",
                    "in_deadlock_fg": not paused,
                    "patch_label": "Patch 2026-09-29",
                    "shop_item_count": 225,
                    "playable_hero_count": 44,
                    "ocr_available": True,
                },
                hovered_control="toggle_armed",
                out_layout=layout,
            )
            self.assertEqual(img.size, STUDIO_SIZE)
            self.assertGreaterEqual(len(layout["pills"]), 4)
            for pill in layout["pills"]:
                bx0, by0, bx1, by1 = pill["box"]
                ix0, iy0, ix1, iy1 = pill["ink_box"]
                dx = abs(((ix0 + ix1) / 2.0) - ((bx0 + bx1) / 2.0))
                dy = abs(((iy0 + iy1) / 2.0) - ((by0 + by1) / 2.0))
                self.assertLessEqual(dx, 2.0, f"Studio pill {pill['id']} X drift {dx:.2f}px > 2.0px")
                self.assertLessEqual(dy, 2.0, f"Studio pill {pill['id']} Y drift {dy:.2f}px > 2.0px")

            expected_ids = {
                "refresh_patch",
                "toggle_armed",
                "toggle_shop_guide",
                "toggle_combat_pill",
                "toggle_startup",
                "toggle_close_to_tray",
                "switch_hero",
                "hide_tray",
                "quit_app",
            }
            found_ids = {c["id"] for c in layout["controls"]}
            self.assertEqual(found_ids, expected_ids)
            for ctrl in layout["controls"]:
                x0, y0, x1, y1 = ctrl["box"]
                self.assertEqual(hit_test_studio_control(layout, (x0 + x1) / 2.0, (y0 + y1) / 2.0), ctrl["id"])
            self.assertIsNone(hit_test_studio_control(layout, 2.0, 2.0))

    def test_studio_window_high_dpi_scaling_and_optical_centering(self) -> None:
        for scale in (1.0, 1.25, 1.5):
            lay: dict = {}
            img = render_studio_window_image(
                DesktopSettings(paused=False, shop_guide=True, combat_pill=True),
                {
                    "active_hero_name": "Wraith",
                    "in_deadlock_fg": True,
                    "patch_label": "Patch 2026-09-29",
                    "shop_item_count": 225,
                    "playable_hero_count": 44,
                    "ocr_available": True,
                },
                hovered_control="refresh_patch",
                out_layout=lay,
                dpi_scale=scale,
            )
            exp_w = int(round(STUDIO_SIZE[0] * scale))
            exp_h = int(round(STUDIO_SIZE[1] * scale))
            self.assertEqual(img.size, (exp_w, exp_h))
            self.assertAlmostEqual(lay["dpi_scale"], scale, places=3)
            self.assertEqual(len(lay["controls"]), 9)
            for ctrl in lay["controls"]:
                x0, y0, x1, y1 = ctrl["box"]
                self.assertGreaterEqual(x0, 0)
                self.assertGreaterEqual(y0, 0)
                self.assertLessEqual(x1, exp_w)
                self.assertLessEqual(y1, exp_h)
                self.assertEqual(hit_test_studio_control(lay, (x0 + x1) / 2.0, (y0 + y1) / 2.0), ctrl["id"])
            for pill in lay["pills"]:
                bx0, by0, bx1, by1 = pill["box"]
                ix0, iy0, ix1, iy1 = pill["ink_box"]
                dx = abs(((ix0 + ix1) / 2.0) - ((bx0 + bx1) / 2.0))
                dy = abs(((iy0 + iy1) / 2.0) - ((by0 + by1) / 2.0))
                self.assertLessEqual(dx, 2.0, f"DPI {scale}x pill {pill['id']} X drift {dx:.2f}px > 2.0px")
                self.assertLessEqual(dy, 2.0, f"DPI {scale}x pill {pill['id']} Y drift {dy:.2f}px > 2.0px")

    def test_live_hud_controller_thread_safe_state_and_commands(self) -> None:
        ctrl = LiveHudController(paused=False, shop_guide_enabled=True, combat_pill_enabled=True)
        self.assertFalse(ctrl.paused)
        ctrl.update(
            paused=True,
            shop_guide_enabled=False,
            combat_pill_enabled=False,
            active_hero_name="Wraith",
            patch_label="Patch 2026-09-29",
        )
        snap = ctrl.snapshot()
        self.assertTrue(snap["paused"])
        self.assertFalse(snap["shop_guide_enabled"])
        self.assertFalse(snap["combat_pill_enabled"])
        self.assertEqual(snap["active_hero_name"], "Wraith")
        self.assertEqual(snap["patch_label"], "Patch 2026-09-29")

        self.assertFalse(ctrl.request_picker_event.is_set())
        self.assertFalse(ctrl.request_patch_sync_event.is_set())
        self.assertFalse(ctrl.stop_event.is_set())
        ctrl.request_picker_event.set()
        ctrl.request_patch_sync_event.set()
        ctrl.stop_event.set()
        self.assertTrue(ctrl.request_picker_event.is_set())
        self.assertTrue(ctrl.request_patch_sync_event.is_set())
        self.assertTrue(ctrl.stop_event.is_set())

    def test_desktop_app_self_test_passes(self) -> None:
        res = run_self_test()
        self.assertTrue(res["ok"])
        self.assertEqual(res["studio_size"], list(STUDIO_SIZE))
        self.assertLessEqual(float(res["max_studio_optical_drift_px"]), 2.0)

    @unittest.skipUnless(sys.platform == "win32", "Native Win32 Studio GUI smoke test requires Windows")
    def test_real_win32_studio_window_paint_tray_and_quit(self) -> None:
        rc = _run_desktop_gui(start_minimized=False, smoke_test_ms=120, skip_hud_thread=True)
        self.assertEqual(rc, 0)

    def test_desktop_app_zero_heavy_imports_at_startup(self) -> None:
        code = (
            "import sys, deadlock.desktop_app; "
            "heavy = [m for m in ('numpy', 'PIL', 'requests', 'winocr', 'winrt', 'win32gui', "
            "'deadlock.live_overlay', 'deadlock.tab_vision', 'deadlock.item_recommender', "
            "'deadlock.api_client') if m in sys.modules]; "
            "assert not heavy, f'Unexpected heavy imports: {heavy}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Heavy imports leaked at startup:\n{proc.stderr}")

    @unittest.skipUnless(sys.platform == "win32", "Win32 HICON creation requires Windows")
    def test_stdlib_tray_hicon_creation(self) -> None:
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        u32.DestroyIcon.argtypes = [wintypes.HICON]
        u32.DestroyIcon.restype = wintypes.BOOL
        for state in ("armed", "paused"):
            hicon = _create_tray_hicon_stdlib(state)
            self.assertGreater(hicon, 0)
            self.assertTrue(bool(u32.DestroyIcon(hicon)))

    def test_hud_worker_supervisor_spawns_and_offloads(self) -> None:
        class _FakeStdin:
            def __init__(self, owner) -> None:
                self._owner = owner
                self.lines: list[str] = []

            def write(self, data: str) -> int:
                self.lines.append(data)
                if '"stop"' in data:
                    self._owner.rc = 0
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _FakeProc:
            def __init__(self, cmd: list[str]) -> None:
                self.cmd = cmd
                self.rc: int | None = None
                self.stdin = _FakeStdin(self)
                self.stdout = iter([])

            def poll(self) -> int | None:
                return self.rc

            def wait(self, timeout: float | None = None) -> int:
                self.rc = 0 if self.rc is None else self.rc
                return self.rc

            def terminate(self) -> None:
                self.rc = 0

            def kill(self) -> None:
                self.rc = 0

        state = {"game_open": False}
        spawned: list[_FakeProc] = []

        def _fake_spawn(cmd: list[str]) -> _FakeProc:
            p = _FakeProc(cmd)
            spawned.append(p)
            return p

        sup = _HudWorkerSupervisor(
            DesktopSettings(paused=False, shop_guide=True, combat_pill=True),
            is_game_open_fn=lambda: state["game_open"],
            spawn_fn=_fake_spawn,
            poll_interval_s=0.02,
            close_grace_polls=2,
        )
        sup.start()
        try:
            time.sleep(0.08)
            # Deadlock closed -> 0 workers spawned
            self.assertEqual(len(spawned), 0)
            self.assertFalse(sup.is_worker_running)

            # Deadlock opens -> worker spawns immediately
            state["game_open"] = True
            deadline = time.monotonic() + 1.0
            while not sup.is_worker_running and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(spawned), 1)
            self.assertIn("--hud-worker", spawned[0].cmd)
            self.assertTrue(sup.is_worker_running)

            # Deadlock closes -> worker stops and offloads cleanly after close grace polls
            state["game_open"] = False
            deadline = time.monotonic() + 1.0
            while sup.is_worker_running and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(sup.is_worker_running)
            self.assertTrue(any('"stop"' in ln for ln in spawned[0].stdin.lines))
        finally:
            sup.stop()

    def test_buy_now_flash_schedule_and_high_contrast_pill_rendering(self) -> None:
        # 1. Verify 4 crisp pulses inside the initial 1.44s burst, 0% idle rest, and 10s periodic repeat
        for t_peak in (0.18, 0.54, 0.90, 1.26, 10.18, 20.18):
            phase, active = compute_buy_now_flash_phase(t_peak)
            self.assertTrue(active, f"Expected active burst at t={t_peak}s")
            self.assertGreater(phase, 0.95, f"Expected peak flash near 1.0 at t={t_peak}s, got {phase}")

        for t_trough in (0.0, 0.36, 0.72, 1.08):
            phase, active = compute_buy_now_flash_phase(t_trough)
            self.assertTrue(active)
            self.assertLess(phase, 0.05)

        for t_rest in (1.44, 2.0, 5.0, 9.5, 11.5):
            phase, active = compute_buy_now_flash_phase(t_rest)
            self.assertFalse(active, f"Expected calm 0% idle rest at t={t_rest}s")
            self.assertEqual(phase, 0.0)

        # 2. Verify high-contrast luminance jump, optical centering <= 2.0px, and SAVE-state flash guard
        opt_buy = RecommendedItem(
            item_id=1001,
            name="Extended Magazine",
            slot_type="weapon",
            tier=1,
            base_cost=800,
            effective_cost=800,
            is_active=False,
            upgrades_from_name=None,
            why="Test",
            score=50.0,
            affordable_now=True,
            buy_prob_pct=50.0,
        )
        opt_save = RecommendedItem(
            item_id=1002,
            name="Juggernaut",
            slot_type="vitality",
            tier=4,
            base_cost=6400,
            effective_cost=4800,
            is_active=False,
            upgrades_from_name=None,
            why="Test",
            score=49.0,
            affordable_now=False,
            buy_prob_pct=49.0,
        )
        rec_buy = LiveRecommendation(
            state=LiveHudState(hero_id=7, hero_name="Wraith", unspent_souls=1200, match_time_s=300.0),
            buy_now=opt_buy,
            next_up=opt_save,
            options=[opt_buy, opt_save],
            pulse="",
            latency_ms=5.0,
        )
        rec_save = LiveRecommendation(
            state=LiveHudState(hero_id=7, hero_name="Wraith", unspent_souls=1200, match_time_s=300.0),
            buy_now=opt_save,
            next_up=opt_buy,
            options=[opt_save, opt_buy],
            pulse="",
            latency_ms=5.0,
        )
        assets = {"item_icon_paths": {}, "hero_icon_paths": {}, "hero_card_paths": {}}

        rendered: dict[float, Image.Image] = {}
        for fp in (0.0, 0.5, 1.0):
            lay: dict = {}
            im = render_combat_mini_pill(rec_buy, assets, flash_phase=fp, out_layout=lay)
            self.assertEqual(im.size, MINI_PILL_SIZE)
            self.assertAlmostEqual(lay["flash_phase"], fp, places=4)
            pinfo = lay["pills"][0]
            bx0, by0, bx1, by1 = pinfo["box"]
            ix0, iy0, ix1, iy1 = pinfo["ink_box"]
            self.assertLessEqual(abs(0.5 * (ix0 + ix1) - 0.5 * (bx0 + bx1)), 2.0)
            self.assertLessEqual(abs(0.5 * (iy0 + iy1) - 0.5 * (by0 + by1)), 2.0)
            rendered[fp] = im

        lum_calm = float(np.asarray(rendered[0.0].convert("RGB"), dtype=np.float32).mean())
        lum_peak = float(np.asarray(rendered[1.0].convert("RGB"), dtype=np.float32).mean())
        self.assertGreaterEqual(
            lum_peak - lum_calm,
            30.0,
            f"Flash peak luminance jump too weak ({lum_peak - lum_calm:.1f} < 30.0)",
        )

        # Unaffordable SAVE pill must never flash even if flash_phase=1.0 is passed
        lay_save: dict = {}
        im_save_0 = render_combat_mini_pill(rec_save, assets, flash_phase=0.0)
        im_save_1 = render_combat_mini_pill(rec_save, assets, flash_phase=1.0, out_layout=lay_save)
        self.assertEqual(lay_save["flash_phase"], 0.0)
        self.assertEqual(im_save_0.tobytes(), im_save_1.tobytes())


if __name__ == "__main__":
    unittest.main()
