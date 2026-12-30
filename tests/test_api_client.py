"""Fast, targeted unit tests for `deadlock.contracts` and `deadlock.api_client`."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

import duckdb

from deadlock.api_client import (
    DEFAULT_USER_AGENT,
    DeadlockAPIClient,
    DeadlockRateLimitError,
    DemoQueryError,
    format_rank_badge,
    median_rank_badge,
    parse_steam_account_input,
)
from deadlock.contracts import (
    DEFAULT_ACCOUNT_ID,
    DEMO_TICK_RATE,
    MIDTOWN_MAP_RADIUS,
    STEAM_ID64_BASE,
    DamageChunk,
    DemoForensicsSummary,
    FightWindowTelemetry,
    KeyMoment,
    MatchForensicsReport,
    MetaForensicsSummary,
    PlayerActorSnapshot,
    PlayerRosterEntry,
    account_to_steam64,
    curtime_for_tick,
    decode_le_int,
    entity_index_from_handle,
    minimap_uv,
    steam64_to_account,
    world_from_cell,
)


def _make_response(
    status_code: int = 200,
    *,
    json_data=None,
    content: bytes = b"",
    text: str = "",
    headers: dict[str, str] | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_data is not None:
        resp.json.return_value = json_data
        resp.text = text or json.dumps(json_data)
        resp.content = content or resp.text.encode("utf-8")
    else:
        resp.content = content
        resp.text = text
        resp.json.side_effect = ValueError("No JSON payload")
    return resp


def _write_sample_parquet(path: Path, rows: list[tuple[int, int, bytes]]) -> bytes:
    con = duckdb.connect()
    try:
        con.execute("CREATE TABLE sample (tick INTEGER, handle UINTEGER, enum_val BLOB)")
        if rows:
            con.executemany("INSERT INTO sample VALUES (?, ?, ?)", rows)
        con.execute(f"COPY sample TO '{path.as_posix()}' (FORMAT PARQUET)")
    finally:
        con.close()
    return path.read_bytes()


class TestContracts(unittest.TestCase):
    def test_account_and_entity_helpers(self) -> None:
        self.assertEqual(DEFAULT_ACCOUNT_ID, 0)
        self.assertEqual(account_to_steam64(10000001), STEAM_ID64_BASE + 10000001)
        self.assertEqual(account_to_steam64(10000001), 76561197970265729)
        self.assertEqual(entity_index_from_handle(0x12340000 | 42), 42)
        self.assertEqual(entity_index_from_handle(0x3FFF), 16383)
        self.assertEqual(entity_index_from_handle(0x4005), 5)

    def test_world_coordinates_and_minimap_uv(self) -> None:
        self.assertAlmostEqual(world_from_cell(64, 0.0), 0.0)
        self.assertAlmostEqual(world_from_cell(65, 12.5), 524.5)
        self.assertAlmostEqual(world_from_cell(60, -10.0), -2058.0)

        u0, v0 = minimap_uv(0.0, 0.0)
        self.assertAlmostEqual(u0, 0.5)
        self.assertAlmostEqual(v0, 0.5)

        # Matches official Deadlock Midtown map unstable_rift calibration: (-7648, 0) -> (0.1443, 0.5)
        u_rift, v_rift = minimap_uv(-7648.0, 0.0, MIDTOWN_MAP_RADIUS)
        self.assertAlmostEqual(u_rift, 0.144345, places=4)
        self.assertAlmostEqual(v_rift, 0.5, places=4)

        # Out-of-bounds clamping
        self.assertEqual(minimap_uv(-99999.0, 99999.0), (0.0, 0.0))
        self.assertEqual(minimap_uv(99999.0, -99999.0), (1.0, 1.0))

    def test_decode_le_int_and_curtime(self) -> None:
        self.assertEqual(decode_le_int(b"\x06\x00\x00\x00\x00\x00\x00\x00"), 6)
        self.assertEqual(decode_le_int(bytearray(b"\x02\x01\x00\x00\x00\x00\x00\x00")), 258)
        self.assertEqual(decode_le_int(memoryview(b"\x0a\x00\x00\x00\x00\x00\x00\x00")), 10)
        self.assertEqual(decode_le_int(17), 17)
        self.assertEqual(decode_le_int(None), 0)

        self.assertEqual(DEMO_TICK_RATE, 64.0)
        self.assertAlmostEqual(curtime_for_tick(128, 10.5), 12.5)

    def test_report_to_dict_is_json_serializable(self) -> None:
        roster = [
            PlayerRosterEntry(
                account_id=DEFAULT_ACCOUNT_ID,
                steam_id64=account_to_steam64(DEFAULT_ACCOUNT_ID),
                name="NessDan",
                team=2,
                hero_id=19,
                hero_name="Shiv",
                pawn_entindex=101,
                controller_entindex=12,
                player_slot=0,
                is_target=True,
            )
        ]
        snap = PlayerActorSnapshot(
            tick=6400,
            match_time_s=100.0,
            entity_index=101,
            hero_id=19,
            hero_name="Shiv",
            team=2,
            is_target=True,
            x=100.0,
            y=-200.0,
            z=32.0,
            health=450,
            max_health=900,
            yaw_deg=45.0,
        )
        dmg = DamageChunk(
            tick=6400,
            match_time_s=100.0,
            attacker_entindex=205,
            victim_entindex=101,
            attacker_name="Warden",
            victim_name="Shiv",
            damage=120.5,
            citadel_type=1,
            crit_damage=40.0,
            hitgroup_id=1,
        )
        moment = KeyMoment(
            moment_id="m1",
            kind="death",
            match_time_s=100.0,
            start_time_s=85.0,
            end_time_s=105.0,
            tick=6400,
            start_tick=5440,
            end_tick=6720,
            severity_score=9.2,
            headline="Death #1",
            pos_xyz=(100.0, -200.0, 32.0),
            unspent_souls=3400,
            unused_actives=["Warp Stone"],
        )
        telemetry = FightWindowTelemetry(
            moment_id="m1",
            frames_by_tick={6400: [snap]},
            snapshots=[snap],
            damage_events=[dmg],
        )
        report = MatchForensicsReport(
            match_id=153502247,
            account_id=DEFAULT_ACCOUNT_ID,
            target_name="NessDan",
            target_hero="Shiv",
            game_mode=1,
            game_mode_label="6v6 Standard",
            duration_s=3660.0,
            won=False,
            meta=MetaForensicsSummary(
                match_id=153502247,
                game_mode=1,
                game_mode_label="6v6 Standard",
                duration_s=3660.0,
                won=False,
                roster=roster,
            ),
            demo=DemoForensicsSummary(
                match_id=153502247,
                game_start_curtime=12.0,
                cost_units=24,
                query_count=10,
                roster=roster,
                moments=[moment],
                window_telemetry={"m1": telemetry},
            ),
            salts={"match_id": 153502247},
            generated_at="2026-12-18T00:00:00Z",
        )

        payload = report.to_dict()
        dumped = json.dumps(payload)
        parsed = json.loads(dumped)
        self.assertEqual(parsed["match_id"], 153502247)
        self.assertEqual(parsed["demo"]["moments"][0]["unused_actives"], ["Warp Stone"])
        self.assertEqual(parsed["demo"]["window_telemetry"]["m1"]["damage_events"][0]["damage"], 120.5)


class TestDeadlockAPIClient(unittest.TestCase):
    def test_default_session_sets_user_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = DeadlockAPIClient(cache_dir=tmp)
            try:
                self.assertEqual(client.session.headers.get("User-Agent"), DEFAULT_USER_AGENT)
            finally:
                client.close()

    def test_metadata_unwraps_match_info_and_uses_disk_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}
            session.request.return_value = _make_response(
                200,
                json_data={"match_info": {"match_id": 153502247, "game_mode": 1, "duration_s": 3600}},
            )
            client = DeadlockAPIClient(cache_dir=tmp, session=session)

            first = client.get_match_metadata(153502247)
            second = client.get_match_metadata(153502247)

            self.assertEqual(first["match_id"], 153502247)
            self.assertEqual(first["game_mode"], 1)
            self.assertEqual(first, second)
            self.assertEqual(session.request.call_count, 1)

    def test_get_assets_indexes_active_items_and_caches_minimap_and_icons(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}

            heroes_payload = [
                {
                    "id": 19,
                    "name": "Shiv",
                    "class_name": "hero_shiv",
                    "images": {
                        "icon_image_small": "https://assets-bucket.deadlock-api.com/shiv_sm.png"
                    },
                }
            ]
            items_payload = [
                {
                    "id": 1001,
                    "class_name": "upgrade_warp_stone",
                    "name": "Warp Stone",
                    "type": "upgrade",
                    "is_active_item": True,
                    "activation": "press",
                },
                {
                    "id": 1002,
                    "class_name": "upgrade_basic_magazine",
                    "name": "Basic Magazine",
                    "type": "upgrade",
                    "is_active_item": False,
                    "activation": "passive",
                },
            ]
            map_payload = {
                "radius": 10752,
                "images": {
                    "minimap": "https://assets-bucket.deadlock-api.com/minimap_midtown_mid.png"
                },
            }

            def fake_request(method, url, **kwargs):
                if url.endswith("/v1/assets/heroes"):
                    return _make_response(200, json_data=heroes_payload)
                if url.endswith("/v1/assets/items"):
                    return _make_response(200, json_data=items_payload)
                if url.endswith("/v1/assets/map"):
                    return _make_response(200, json_data=map_payload)
                if url.endswith("/v1/assets/ranks"):
                    return _make_response(
                        200,
                        json_data=[
                            {"tier": 2, "name": "Seeker"},
                            {"tier": 3, "name": "Acolyte"},
                            {"tier": 4, "name": "Sentinel"},
                        ],
                    )
                raise AssertionError(f"Unexpected request URL: {url}")

            fake_png = b"\x89PNG\r\n\x1a\nFAKEPNG"
            session.request.side_effect = fake_request
            session.get.return_value = _make_response(200, content=fake_png)

            client = DeadlockAPIClient(cache_dir=tmp, session=session)
            assets = client.get_assets()

            self.assertIn(19, assets["heroes_by_id"])
            self.assertEqual(assets["heroes_by_id"][19]["name"], "Shiv")
            self.assertIn(1001, assets["items_by_id"])
            self.assertIn("upgrade_warp_stone", assets["items_by_class"])
            self.assertIn(1001, assets["active_items_by_id"])
            self.assertNotIn(1002, assets["active_items_by_id"])
            self.assertEqual(assets["ranks_by_tier"][3], "Acolyte")
            self.assertIsNotNone(assets["minimap_path"])
            self.assertTrue(Path(assets["minimap_path"]).exists())
            self.assertEqual(Path(assets["minimap_path"]).read_bytes(), fake_png)

            icon_path = client.get_hero_icon_path(19)
            self.assertIsNotNone(icon_path)
            assert icon_path is not None
            self.assertTrue(icon_path.exists())
            self.assertEqual(icon_path.read_bytes(), fake_png)

            # Second icon fetch hits disk without extra GET
            calls_before = session.get.call_count
            self.assertEqual(client.get_hero_icon_path(19), icon_path)
            self.assertEqual(session.get.call_count, calls_before)

    def test_get_patch_analytics_gracefully_handles_non_200(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}

            def fake_request(method, url, **kwargs):
                if "/hero-build-stats/" in url:
                    return _make_response(503, text="Service unavailable")
                if "/item-wpa-stats" in url:
                    return _make_response(200, json_data=[{"item_id": 1001, "wpa": 2.4}])
                if "/hero-counter-stats" in url:
                    return _make_response(
                        200,
                        json_data=[
                            {"hero_id": 19, "enemy_hero_id": 25, "wins": 60, "matches_played": 100},
                            {"hero_id": 1, "enemy_hero_id": 25, "wins": 50, "matches_played": 100},
                        ],
                    )
                raise AssertionError(f"Unexpected URL: {url}")

            session.request.side_effect = fake_request
            client = DeadlockAPIClient(cache_dir=tmp, session=session)
            stats = client.get_patch_analytics(hero_id=19, game_mode=4)

            self.assertEqual(stats["game_mode_param"], "street_brawl")
            self.assertEqual(stats["hero_build_stats"], [])
            self.assertIn("hero_build_stats", stats["errors"])
            self.assertEqual(stats["item_wpa_by_id"][1001]["wpa"], 2.4)
            self.assertEqual(len(stats["hero_counter_stats"]), 1)
            self.assertIn(25, stats["hero_counters_by_enemy_id"])

    def test_get_demo_schema_normalizes_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}
            session.request.return_value = _make_response(
                200,
                json_data={
                    "match_id": 153502247,
                    "demo_url": "http://example/demo.dem.bz2",
                    "tables": [
                        {
                            "name": "CCitadelPlayerPawn",
                            "kind": "entity",
                            "columns": [
                                {"name": "tick", "data_type": "Int32", "nullable": False},
                                {"name": "m_iHealth", "data_type": "Int32", "nullable": True},
                            ],
                        }
                    ],
                },
            )
            client = DeadlockAPIClient(cache_dir=tmp, session=session)
            schema = client.get_demo_schema(153502247)
            self.assertEqual(
                schema,
                {"CCitadelPlayerPawn": {"tick": "Int32", "m_iHealth": "Int32"}},
            )

    def test_run_demo_queries_local_duckdb_parquet_roundtrip_and_zero_cost_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p1_bytes = _write_sample_parquet(
                tmp_path / "src1.parquet",
                [(64, 0x10005, b"\x06\x00\x00\x00\x00\x00\x00\x00")],
            )
            p2_bytes = _write_sample_parquet(tmp_path / "src2.parquet", [])

            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}
            poll_responses = iter(
                [
                    _make_response(200, json_data={"job_id": "job-abc", "status": "queued"}),
                    _make_response(200, json_data={"job_id": "job-abc", "status": "running"}),
                    _make_response(
                        200,
                        json_data={
                            "job_id": "job-abc",
                            "status": "done",
                            "cost_units": 12,
                            "result_urls": [
                                "https://cdn.example/job-abc-0.parquet",
                                "https://cdn.example/job-abc-1.parquet",
                            ],
                        },
                    ),
                ]
            )

            def fake_request(method, url, **kwargs):
                if method == "POST" and url.endswith("/v1/matches/demo/query"):
                    self.assertEqual(kwargs["json"]["format"], "parquet")
                    return next(poll_responses)
                if method == "GET" and url.endswith("/v1/matches/demo/query/job-abc"):
                    return next(poll_responses)
                raise AssertionError(f"Unexpected call: {method} {url}")

            def fake_get(url, **kwargs):
                if url.endswith("0.parquet"):
                    return _make_response(200, content=p1_bytes)
                if url.endswith("1.parquet"):
                    return _make_response(200, content=p2_bytes)
                raise AssertionError(f"Unexpected download URL: {url}")

            session.request.side_effect = fake_request
            session.get.side_effect = fake_get

            cache_dir = tmp_path / "cache"
            client = DeadlockAPIClient(cache_dir=cache_dir, session=session)
            queries = ["SELECT * FROM t1", "SELECT * FROM t2"]

            results, cost_units = client.run_demo_queries(
                153502247, queries, poll_interval_s=0.0, timeout_s=10.0
            )
            self.assertEqual(cost_units, 12)
            self.assertEqual(len(results), 2)
            self.assertEqual(len(results[0]), 1)
            self.assertEqual(results[0][0]["tick"], 64)
            self.assertEqual(entity_index_from_handle(results[0][0]["handle"]), 5)
            self.assertEqual(decode_le_int(results[0][0]["enum_val"]), 6)
            self.assertEqual(results[1], [])

            # Verify local Parquet files were written to cache_dir/demo_parquet/
            self.assertTrue((cache_dir / "demo_parquet" / "job-abc-0.parquet").exists())
            self.assertTrue((cache_dir / "demo_parquet" / "job-abc-1.parquet").exists())

            # Second identical run costs 0 API units and makes 0 HTTP requests!
            req_before = session.request.call_count
            get_before = session.get.call_count
            cached_results, cached_cost = client.run_demo_queries(
                153502247, queries, poll_interval_s=0.0, timeout_s=10.0
            )
            self.assertEqual(cached_cost, 0)
            self.assertEqual(cached_results, results)
            self.assertEqual(session.request.call_count, req_before)
            self.assertEqual(session.get.call_count, get_before)

    def test_run_demo_queries_raises_on_failed_and_429_and_batch_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}
            client = DeadlockAPIClient(cache_dir=tmp, session=session)

            with self.assertRaises(ValueError):
                client.run_demo_queries(1, [f"SELECT {i}" for i in range(17)])

            session.request.return_value = _make_response(
                429, text="Too Many Requests", headers={"Retry-After": "15"}
            )
            with self.assertRaises(DeadlockRateLimitError):
                client.run_demo_queries(1, ["SELECT 1"], poll_interval_s=0.0)

            session.request.side_effect = [
                _make_response(200, json_data={"job_id": "job-bad", "status": "queued"}),
                _make_response(
                    200,
                    json_data={"job_id": "job-bad", "status": "failed", "error": "SQL syntax error"},
                ),
            ]
            with self.assertRaises(DemoQueryError) as ctx:
                client.run_demo_queries(2, ["SELECT bad"], poll_interval_s=0.0)
            self.assertIn("SQL syntax error", str(ctx.exception))

    def test_format_rank_badge_and_player_and_hero_rank_benchmarks(self) -> None:
        self.assertEqual(format_rank_badge(0), "Unranked")
        self.assertEqual(format_rank_badge(None), "Unranked")
        self.assertEqual(format_rank_badge(24), "Seeker 4")
        self.assertEqual(format_rank_badge(33), "Acolyte 3")
        self.assertEqual(format_rank_badge(46), "Sentinel 6")
        # Base-6 subrank median: [Seeker 4 (24), Seeker 5 (25), Acolyte 1 (31), Acolyte 3 (33)] -> Seeker 6 (26), NOT 28!
        self.assertEqual(median_rank_badge([24, 25, 31, 33]), 26)
        self.assertEqual(format_rank_badge(median_rank_badge([24, 25, 31, 33])), "Seeker 6")
        self.assertEqual(median_rank_badge([24, 36]), 32)
        self.assertEqual(format_rank_badge(median_rank_badge([24, 36])), "Acolyte 2")

        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}

            def fake_request(method, url, **kwargs):
                if url.endswith("/v1/players/rank"):
                    return _make_response(
                        200,
                        json_data=[
                            {"account_id": 10000001, "badge": 0, "rank": 0, "subrank": 0},
                            {"account_id": 1271997418, "badge": 33, "rank": 3, "subrank": 3},
                        ],
                    )
                if url.endswith("/v1/analytics/hero-stats"):
                    params = kwargs.get("params") or {}
                    self.assertEqual(params.get("game_mode"), "normal")
                    self.assertEqual(params.get("min_average_badge"), 21)
                    self.assertEqual(params.get("max_average_badge"), 46)
                    return _make_response(
                        200,
                        json_data=[
                            {
                                "hero_id": 77,
                                "wins": 500,
                                "losses": 500,
                                "matches": 1000,
                                "total_kills": 8200,
                                "total_deaths": 8500,
                                "total_assists": 12800,
                                "total_net_worth": 50000000,
                                "total_last_hits": 165000,
                                "total_denies": 3000,
                                "total_player_damage": 42000000,
                                "total_boss_damage": 6500000,
                                "total_shots_hit": 570000,
                                "total_shots_missed": 430000,
                            }
                        ],
                    )
                raise AssertionError(f"Unexpected call: {method} {url}")

            session.request.side_effect = fake_request
            client = DeadlockAPIClient(cache_dir=tmp, session=session)

            ranks = client.get_player_ranks([10000001, 1271997418])
            self.assertEqual(ranks[1271997418]["badge"], 33)
            self.assertEqual(ranks[10000001]["badge"], 0)

            bench = client.get_hero_rank_benchmarks(
                77, game_mode=1, min_badge=21, max_badge=46, duration_s=2800.0
            )
            self.assertEqual(bench["matches"], 1000)
            self.assertAlmostEqual(bench["winrate_pct"], 50.0)
            self.assertAlmostEqual(bench["avg_net_worth"], 50000.0)
            self.assertAlmostEqual(bench["avg_accuracy_pct"], 57.0)
            self.assertEqual(bench["duration_window_s"], [2400, 3240])

    def test_steam_search_profiles_and_resolve_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}

            def fake_request(method, url, **kwargs):
                if url.endswith("/v1/players/steam-search"):
                    return _make_response(
                        200,
                        json_data=[
                            {
                                "account_id": 10000002,
                                "personaname": "SamplePlayer",
                                "profileurl": "https://steamcommunity.com/id/SamplePlayer92/",
                                "matches_played_last_30d": 46,
                            },
                            {
                                "account_id": 9999999,
                                "personaname": "SamplePlayer Other",
                                "profileurl": "https://steamcommunity.com/profiles/999/",
                                "matches_played_last_30d": 1,
                            },
                        ],
                    )
                if url.endswith("/v1/players/steam"):
                    return _make_response(
                        200,
                        json_data=[
                            {"account_id": 10000002, "personaname": "SamplePlayer"},
                            {"account_id": 10000001, "personaname": "AlphaTester"},
                        ],
                    )
                raise AssertionError(f"Unexpected call: {method} {url}")

            session.request.side_effect = fake_request
            client = DeadlockAPIClient(cache_dir=tmp, session=session)

            aid, pname = client.resolve_account("SamplePlayer92")
            self.assertEqual(aid, 10000002)
            self.assertEqual(pname, "SamplePlayer")

            profiles = client.get_steam_profiles([10000001, 10000002])
            self.assertEqual(profiles[10000002]["personaname"], "SamplePlayer")
            self.assertEqual(profiles[10000001]["personaname"], "AlphaTester")

    def test_run_demo_queries_fetches_status_when_post_returns_deduplicated_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p1_bytes = _write_sample_parquet(
                tmp_path / "dedup.parquet",
                [(128, 0x10007, b"\x04\x00\x00\x00\x00\x00\x00\x00")],
            )
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}
            calls: list[tuple[str, str]] = []

            def fake_request(method, url, **kwargs):
                calls.append((method, url))
                if method == "POST" and url.endswith("/v1/matches/demo/query"):
                    return _make_response(
                        200,
                        json_data={"job_id": "dedup-1", "status": "done"},
                    )
                if method == "GET" and url.endswith("/v1/matches/demo/query/dedup-1"):
                    return _make_response(
                        200,
                        json_data={
                            "job_id": "dedup-1",
                            "status": "done",
                            "cost_units": 5,
                            "result_urls": ["https://cdn.example/dedup-1-0.parquet"],
                        },
                    )
                raise AssertionError(f"Unexpected call: {method} {url}")

            session.request.side_effect = fake_request
            session.get.return_value = _make_response(200, content=p1_bytes)

            cache_dir = tmp_path / "cache"
            client = DeadlockAPIClient(cache_dir=cache_dir, session=session)
            results, cost_units = client.run_demo_queries(
                150603094, ["SELECT * FROM t1"], poll_interval_s=5.0, timeout_s=10.0
            )
            self.assertEqual(cost_units, 5)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0][0]["tick"], 128)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], "POST")
            self.assertEqual(calls[1][0], "GET")
            self.assertTrue((cache_dir / "demo_parquet" / "dedup-1-0.parquet").exists())

            # Second call reads local Parquet cache with 0 API calls
            cached_results, cached_cost = client.run_demo_queries(
                150603094, ["SELECT * FROM t1"], poll_interval_s=5.0, timeout_s=10.0
            )
            self.assertEqual(cached_cost, 0)
            self.assertEqual(cached_results, results)
            self.assertEqual(len(calls), 2)

    def test_steam_profile_urls_and_steamid64_resolution(self) -> None:
        self.assertEqual(steam64_to_account(76561197970265731), 10000003)
        with self.assertRaises(ValueError):
            steam64_to_account(12345)

        self.assertEqual(
            parse_steam_account_input("https://steamcommunity.com/profiles/76561197970265731/"),
            (10000003, None, False),
        )
        self.assertEqual(
            parse_steam_account_input(76561197970265731),
            (10000003, None, False),
        )
        self.assertEqual(
            parse_steam_account_input("https://steamcommunity.com/id/VanityHero31/"),
            (None, "VanityHero31", True),
        )

        with tempfile.TemporaryDirectory() as tmp:
            session = MagicMock()
            session.headers = {"User-Agent": DEFAULT_USER_AGENT}

            def fake_request(method, url, **kwargs):
                if url.endswith("/v1/players/steam"):
                    return _make_response(
                        200,
                        json_data=[{"account_id": 10000003, "personaname": "BetaTester"}],
                    )
                if url.endswith("/v1/players/steam-search"):
                    params = kwargs.get("params") or {}
                    self.assertEqual(params.get("search_query"), "VanityHero31")
                    return _make_response(
                        200,
                        json_data=[
                            {
                                "account_id": 1506380248,
                                "personaname": "VanityHero",
                                "profileurl": "https://steamcommunity.com/profiles/76561199466645976/",
                                "matches_played_last_30d": 147,
                            },
                            {
                                "account_id": 276230928,
                                "personaname": "VanityHero",
                                "profileurl": "https://steamcommunity.com/id/VanityHero31/",
                                "matches_played_last_30d": 15,
                            },
                        ],
                    )
                raise AssertionError(f"Unexpected call: {method} {url}")

            session.request.side_effect = fake_request
            client = DeadlockAPIClient(cache_dir=tmp, session=session)

            # /profiles/<steam_id64> and raw steam_id64 both map to 32-bit account_id
            self.assertEqual(
                client.resolve_account("https://steamcommunity.com/profiles/76561197970265731/"),
                (10000003, "BetaTester"),
            )
            self.assertEqual(
                client.resolve_account(76561197970265731),
                (10000003, "BetaTester"),
            )
            # /id/VanityHero31/ exact vanity slug beats higher-volume player named "VanityHero"
            self.assertEqual(
                client.resolve_account("https://steamcommunity.com/id/VanityHero31/"),
                (276230928, "VanityHero"),
            )


if __name__ == "__main__":
    unittest.main()
