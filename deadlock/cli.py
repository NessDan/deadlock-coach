"""Command-line interface for Deadlock coaching forensics and trends analysis."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from deadlock.api_client import DeadlockAPIClient, DeadlockAPIError
from deadlock.contact_sheets import (
    render_fight_contact_sheet,
    render_match_overview_sheet,
)
from deadlock.contracts import (
    DEFAULT_ACCOUNT_ID,
    STEAM_ID64_BASE,
    FightWindowTelemetry,
    MatchForensicsReport,
    steam64_to_account,
)
from deadlock.demo_forensics import analyze_demo
from deadlock.digest import build_match_digest, build_trends_digest, estimate_text_tokens
from deadlock.meta_forensics import (
    analyze_meta,
    analyze_player_trends,
    infer_lobby_rank_bracket,
)
from deadlock.video_slicer import (
    slice_video_contact_sheets,
    write_vconsole_replay_cfg,
)


DEFAULT_OUT_DIR = Path(__file__).resolve().parent.parent / "output"


def _require_callable(fn: Any, qualified_name: str) -> Any:
    if fn is None:
        raise RuntimeError(
            f"Required component `{qualified_name}` is not available. "
            "Ensure all deadlock submodules are installed."
        )
    return fn


def _resolve_match_id(client: DeadlockAPIClient, match_id_arg: str, account_id: int) -> int:
    raw = str(match_id_arg).strip()
    if raw.lower() == "latest":
        history = client.get_match_history(account_id=account_id)
        if not history:
            raise RuntimeError(
                f"No match history found for account_id={account_id}; cannot resolve 'latest'."
            )
        ranked = sorted(
            history,
            key=lambda row: (
                int(row.get("start_time") or row.get("match_time") or 0),
                int(row.get("match_id") or 0),
            ),
            reverse=True,
        )
        latest_id = ranked[0].get("match_id")
        if latest_id is None:
            raise RuntimeError("Latest match history entry is missing 'match_id'.")
        return int(latest_id)
    try:
        match_id = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid match_id '{match_id_arg}': expected a positive integer or 'latest'."
        ) from exc
    if match_id <= 0:
        raise ValueError(f"Invalid match_id '{match_id_arg}': must be > 0.")
    return match_id


def _extract_target_and_hero_ids(
    metadata: dict[str, Any], account_id: int
) -> tuple[int | None, list[int]]:
    players = metadata.get("players") or []
    target_hero_id: int | None = None
    all_hero_ids: list[int] = []
    for p in players:
        if not isinstance(p, dict):
            continue
        hid = p.get("hero_id")
        if hid is not None:
            try:
                hid_int = int(hid)
                all_hero_ids.append(hid_int)
            except (TypeError, ValueError):
                hid_int = None
        else:
            hid_int = None
        try:
            if int(p.get("account_id", -1)) == int(account_id) and hid_int is not None:
                target_hero_id = hid_int
        except (TypeError, ValueError):
            pass
    return target_hero_id, all_hero_ids


def _collect_video_paths(slice_results: Any) -> list[Path]:
    paths: list[Path] = []
    if not slice_results:
        return paths
    for entry in slice_results:
        if isinstance(entry, (str, Path)):
            paths.append(Path(entry))
            continue
        if isinstance(entry, dict):
            for key in (
                "sheet_path",
                "contact_sheet_path",
                "video_sheet_path",
                "hud_strip_path",
                "strip_path",
                "path",
            ):
                val = entry.get(key)
                if val:
                    p = Path(val)
                    if p not in paths:
                        paths.append(p)
    return paths


def _fmt_duration(seconds: float) -> str:
    total = max(0, int(round(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _parse_account_arg(value: str) -> int | str:
    raw = str(value).strip()
    if raw.isdigit():
        val = int(raw)
        return steam64_to_account(val) if val >= STEAM_ID64_BASE else val
    return raw


def _resolve_account_id(api: DeadlockAPIClient, account_arg: int | str) -> tuple[int, str | None]:
    if isinstance(account_arg, int):
        val = int(account_arg)
        if val == 0:
            from deadlock.steam_local import discover_local_steam_identity

            ident = discover_local_steam_identity()
            if ident.account_id:
                return (int(ident.account_id), None)
            raise DeadlockAPIError(
                "No local Steam login detected — pass --account <steam_id_or_profile_url>."
            )
        aid = steam64_to_account(val) if val >= STEAM_ID64_BASE else val
        return (aid, None)
    raw = str(account_arg).strip()
    if raw.isdigit():
        val = int(raw)
        if val == 0:
            return _resolve_account_id(api, 0)
        aid = steam64_to_account(val) if val >= STEAM_ID64_BASE else val
        return (aid, None)
    if callable(getattr(api, "resolve_account", None)):
        return api.resolve_account(raw)
    raise ValueError(f"Cannot resolve non-numeric Steam handle/URL '{raw}' without resolve_account().")


def _select_match_out_dir(out_root: Path, match_id: int, account_id: int) -> Path:
    """Use `<out_root>/<match_id>`, or `<match_id>_<account_id>` if another account owns that folder."""
    base = Path(out_root) / str(match_id)
    pkt = base / f"match_{match_id}_packet.json"
    if pkt.exists():
        try:
            existing = json.loads(pkt.read_text(encoding="utf-8"))
            existing_acc = existing.get("account_id")
            if existing_acc is not None and int(existing_acc) != int(account_id):
                return Path(out_root) / f"{match_id}_{account_id}"
        except (OSError, ValueError, TypeError):
            pass
    return base


def run_analyze(
    match_id_arg: str,
    *,
    account_id: int | str = DEFAULT_ACCOUNT_ID,
    video_path: Path | None = None,
    clock_offset: float = 0.0,
    max_moments: int = 6,
    prepare_cfg: bool = False,
    out_dir: Path = DEFAULT_OUT_DIR,
    no_demo: bool = False,
    client: DeadlockAPIClient | None = None,
) -> dict[str, Any]:
    """Run full match forensics, visual rendering, optional video/cfg, and digest output."""
    meta_fn = _require_callable(analyze_meta, "deadlock.meta_forensics.analyze_meta")
    overview_fn = _require_callable(
        render_match_overview_sheet, "deadlock.contact_sheets.render_match_overview_sheet"
    )
    fight_fn = _require_callable(
        render_fight_contact_sheet, "deadlock.contact_sheets.render_fight_contact_sheet"
    )
    demo_fn = None if no_demo else _require_callable(analyze_demo, "deadlock.demo_forensics.analyze_demo")
    video_fn = (
        _require_callable(slice_video_contact_sheets, "deadlock.video_slicer.slice_video_contact_sheets")
        if video_path is not None
        else None
    )
    cfg_fn = (
        _require_callable(write_vconsole_replay_cfg, "deadlock.video_slicer.write_vconsole_replay_cfg")
        if prepare_cfg
        else None
    )

    owns_client = client is None
    api = client if client is not None else DeadlockAPIClient()
    try:
        resolved_account_id, resolved_steam_name = _resolve_account_id(api, account_id)
        account_id = resolved_account_id
        match_id = _resolve_match_id(api, match_id_arg, account_id)
        metadata = api.get_match_metadata(match_id)
        assets = api.get_assets()

        game_mode = int(metadata.get("game_mode") or 1)
        target_hero_id, all_hero_ids = _extract_target_and_hero_ids(metadata, account_id)

        if all_hero_ids and hasattr(api, "prefetch_hero_icons"):
            try:
                icon_map = api.prefetch_hero_icons(all_hero_ids)
                if isinstance(assets, dict) and icon_map:
                    assets.setdefault("hero_icon_paths", {}).update(icon_map)
            except Exception:
                pass

        patch_analytics: dict[str, Any] = {}
        if target_hero_id is not None and target_hero_id > 0:
            try:
                patch_analytics = api.get_patch_analytics(target_hero_id, game_mode=game_mode)
            except Exception:
                patch_analytics = {}

        salts: dict[str, Any] = {}
        try:
            salts = api.get_match_salts(match_id) or {}
            if not salts.get("demo_url"):
                salts = api.get_match_salts(match_id, force_refresh=True) or salts
        except (DeadlockAPIError, Exception):
            salts = {}

        all_account_ids = [
            int(p["account_id"])
            for p in (metadata.get("players") or [])
            if isinstance(p, dict) and p.get("account_id")
        ]
        player_ranks: dict[int, dict[str, Any]] = {}
        if all_account_ids and callable(getattr(api, "get_player_ranks", None)):
            try:
                raw_ranks = api.get_player_ranks(all_account_ids)
                if isinstance(raw_ranks, dict):
                    player_ranks = raw_ranks
            except Exception:
                player_ranks = {}

        rank_hero_benchmark: dict[str, Any] = {}
        if (
            target_hero_id is not None
            and target_hero_id > 0
            and callable(getattr(api, "get_hero_rank_benchmarks", None))
        ):
            try:
                bracket = infer_lobby_rank_bracket(
                    metadata,
                    player_ranks,
                    assets.get("ranks_by_tier") if isinstance(assets, dict) else None,
                )
                raw_bench = api.get_hero_rank_benchmarks(
                    target_hero_id,
                    game_mode=game_mode,
                    min_badge=bracket.get("min_badge"),
                    max_badge=bracket.get("max_badge"),
                    duration_s=float(metadata.get("duration_s") or 0.0) or None,
                )
                if isinstance(raw_bench, dict):
                    rank_hero_benchmark = raw_bench
            except Exception:
                rank_hero_benchmark = {}

        steam_profiles: dict[int, dict[str, Any]] = {}
        if all_account_ids and callable(getattr(api, "get_steam_profiles", None)):
            try:
                raw_sp = api.get_steam_profiles(all_account_ids)
                if isinstance(raw_sp, dict):
                    steam_profiles = raw_sp
            except Exception:
                steam_profiles = {}
        if resolved_steam_name and account_id not in steam_profiles:
            steam_profiles[account_id] = {"account_id": account_id, "personaname": resolved_steam_name}

        meta_summary = meta_fn(
            metadata,
            assets,
            patch_analytics,
            account_id=account_id,
            player_ranks=player_ranks,
            rank_hero_benchmark=rank_hero_benchmark,
            steam_profiles=steam_profiles,
        )
        demo_summary = None
        if not no_demo and demo_fn is not None:
            try:
                demo_summary = demo_fn(
                    api,
                    match_id,
                    metadata,
                    assets,
                    account_id=account_id,
                    max_moments=max_moments,
                )
            except DeadlockAPIError as exc:
                if exc.status_code in (404, 410):
                    print(
                        f"[warn] 64 Hz .dem replay unavailable for match {match_id} "
                        f"(HTTP {exc.status_code}); falling back to .meta-only analysis.",
                        file=sys.stderr,
                    )
                    demo_summary = None
                else:
                    raise

        target_player = meta_summary.target_player or {}
        target_roster = next((r for r in (meta_summary.roster or []) if r.is_target), None)
        if target_roster is None and demo_summary is not None:
            target_roster = next((r for r in (demo_summary.roster or []) if r.is_target), None)

        target_name = str(
            target_player.get("name")
            or target_player.get("player_name")
            or (target_roster.name if target_roster else f"Account {account_id}")
        )
        target_hero = str(
            target_player.get("hero_name")
            or (target_roster.hero_name if target_roster else "Unknown Hero")
        )

        report = MatchForensicsReport(
            match_id=match_id,
            account_id=account_id,
            target_name=target_name,
            target_hero=target_hero,
            game_mode=meta_summary.game_mode,
            game_mode_label=meta_summary.game_mode_label,
            duration_s=meta_summary.duration_s,
            won=meta_summary.won,
            meta=meta_summary,
            demo=demo_summary,
            salts=salts,
            generated_at=datetime.now(timezone.utc).isoformat(),
        )

        match_out_dir = _select_match_out_dir(Path(out_dir), match_id, account_id)
        match_out_dir.mkdir(parents=True, exist_ok=True)

        # Render overview + moment contact sheets
        image_paths: list[Path] = []
        overview_path = Path(overview_fn(report, assets, match_out_dir / "overview.png"))
        image_paths.append(overview_path)

        moments = list(demo_summary.moments) if demo_summary is not None else []
        report_meta = {
            "match_id": report.match_id,
            "target_name": report.target_name,
            "target_hero": report.target_hero,
            "game_mode": report.game_mode,
            "game_mode_label": report.game_mode_label,
            "won": report.won,
            "duration_s": report.duration_s,
        }
        for idx, moment in enumerate(moments, start=1):
            telemetry = (
                demo_summary.window_telemetry.get(moment.moment_id)
                if demo_summary is not None
                else None
            )
            if telemetry is None:
                telemetry = FightWindowTelemetry(moment_id=moment.moment_id)
            sheet_path = Path(
                fight_fn(
                    moment,
                    telemetry,
                    assets,
                    match_out_dir / f"moment_{idx}.png",
                    report_meta=report_meta,
                )
            )
            image_paths.append(sheet_path)

        # Optional video slicing
        video_sheet_paths: list[Path] = []
        if video_path is not None and video_fn is not None:
            vp = Path(video_path)
            if not vp.exists():
                raise FileNotFoundError(f"Video file not found: {vp}")
            slice_results = video_fn(
                vp,
                moments,
                match_out_dir,
                clock_offset_s=clock_offset,
            )
            video_sheet_paths = _collect_video_paths(slice_results)

        # Optional Source 2 vconsole replay cfg
        replay_cfg_path: Path | None = None
        if prepare_cfg and cfg_fn is not None:
            replay_cfg_path = Path(cfg_fn(match_id, moments, salts, match_out_dir))

        # Build digest markdown & structured JSON packet
        digest_md, packet = build_match_digest(
            report,
            image_paths,
            video_sheet_paths=video_sheet_paths or None,
            replay_cfg_path=replay_cfg_path,
        )

        digest_path = match_out_dir / f"match_{match_id}_digest.md"
        packet_path = match_out_dir / f"match_{match_id}_packet.json"
        digest_path.write_text(digest_md, encoding="utf-8")
        packet_path.write_text(json.dumps(packet, indent=2), encoding="utf-8")

        return {
            "match_id": match_id,
            "report": report,
            "out_dir": match_out_dir,
            "digest_path": digest_path,
            "packet_path": packet_path,
            "image_paths": image_paths,
            "video_sheet_paths": video_sheet_paths,
            "replay_cfg_path": replay_cfg_path,
            "token_budget": packet["token_budget"],
            "demo_cost_units": demo_summary.cost_units if demo_summary is not None else 0,
        }
    finally:
        if owns_client:
            api.close()


def run_trends(
    *,
    account_id: int | str = DEFAULT_ACCOUNT_ID,
    limit: int = 29,
    out_dir: Path = DEFAULT_OUT_DIR,
    client: DeadlockAPIClient | None = None,
) -> dict[str, Any]:
    """Run multi-match player trend aggregation and write `trends_<account_id>.md`."""
    trends_fn = _require_callable(
        analyze_player_trends, "deadlock.meta_forensics.analyze_player_trends"
    )
    owns_client = client is None
    api = client if client is not None else DeadlockAPIClient()
    try:
        resolved_account_id, resolved_steam_name = _resolve_account_id(api, account_id)
        trends_data = trends_fn(api, account_id=resolved_account_id, limit=limit)
        if (
            isinstance(trends_data, dict)
            and resolved_steam_name
            and str(trends_data.get("player_name", "")).startswith("Player ")
        ):
            trends_data["player_name"] = resolved_steam_name
        trends_md = build_trends_digest(trends_data)
        out_root = Path(out_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        trends_path = out_root / f"trends_{resolved_account_id}.md"
        trends_path.write_text(trends_md, encoding="utf-8")
        return {
            "account_id": resolved_account_id,
            "limit": limit,
            "trends_path": trends_path,
            "trends_data": trends_data,
            "text_tokens": estimate_text_tokens(trends_md),
            "text_chars": len(trends_md),
        }
    finally:
        if owns_client:
            api.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m deadlock",
        description="Deadlock Phase 2 match forensics, tactical contact sheets, and LLM coaching digest builder.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # `analyze` subcommand
    analyze_p = subparsers.add_parser(
        "analyze",
        help="Analyze a Deadlock match (.meta + 64 Hz .dem) and emit coaching digest + contact sheets.",
    )
    analyze_p.add_argument(
        "match_id",
        help="Numeric match ID or 'latest' to analyze the most recent match for --account.",
    )
    analyze_p.add_argument(
        "--account",
        type=_parse_account_arg,
        default=DEFAULT_ACCOUNT_ID,
        help=(
            "32-bit Steam account ID, 64-bit SteamID64, Steam profile URL, or Steam handle "
            "(defaults to locally logged-in Steam account)."
        ),
    )
    analyze_p.add_argument(
        "--video",
        type=Path,
        default=None,
        help="Optional path to local OBS/WGC gameplay recording (.mp4/.mkv) for POV + 1:1 HUD slicing.",
    )
    analyze_p.add_argument(
        "--clock-offset",
        type=float,
        default=0.0,
        help="Seconds to add to match_time_s to align with --video timeline (default: 0.0).",
    )
    analyze_p.add_argument(
        "--max-moments",
        type=int,
        default=6,
        help="Maximum key moments to extract and render (default: 6).",
    )
    analyze_p.add_argument(
        "--prepare-cfg",
        action="store_true",
        help="Write Source 2 -vconsole replay helper coach_capture_<match_id>.cfg into the match output dir.",
    )
    analyze_p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Root output directory (default: {DEFAULT_OUT_DIR}).",
    )
    analyze_p.add_argument(
        "--no-demo",
        action="store_true",
        help="Skip 64 Hz .dem replay queries and run in .meta-only fallback mode.",
    )

    # `trends` subcommand
    trends_p = subparsers.add_parser(
        "trends",
        help="Aggregate recent match history split cleanly by Standard 6v6 vs Street Brawl 4v4.",
    )
    trends_p.add_argument(
        "--account",
        type=_parse_account_arg,
        default=DEFAULT_ACCOUNT_ID,
        help=(
            "32-bit Steam account ID, 64-bit SteamID64, Steam profile URL, or Steam handle "
            "(defaults to locally logged-in Steam account)."
        ),
    )
    trends_p.add_argument(
        "--limit",
        type=int,
        default=29,
        help="Number of recent matches to aggregate (default: 29).",
    )
    trends_p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output directory for trends_<account_id>.md (default: {DEFAULT_OUT_DIR}).",
    )

    # `live-hud` subcommand (100% local Tab-triggered item recommendation overlay)
    live_p = subparsers.add_parser(
        "live-hud",
        help="Run the 100% local, VAC-safe Tab-triggered item recommendation overlay (zero LLM/cloud).",
    )
    live_p.add_argument(
        "--hero",
        type=str,
        default=None,
        help="Optional hero name or ID (e.g. Apollo, Shiv). Omit to auto-detect on Tab or click in the Hero Picker.",
    )
    live_p.add_argument(
        "--account",
        type=_parse_account_arg,
        default=None,
        help=(
            "Optional 32-bit Steam account ID, 64-bit SteamID64, Steam profile URL, or Steam handle "
            "(default: auto-detected from local Steam client)."
        ),
    )
    live_p.add_argument(
        "--linger",
        type=float,
        default=0.0,
        help="Seconds to keep the Card visible after releasing Tab (default: 0.0 — hides immediately when Tab is released).",
    )
    live_p.add_argument(
        "--hold-ms",
        type=int,
        default=40,
        help="Milliseconds Tab must be held before showing/scanning (default: 40 — instant pop-up).",
    )
    live_p.add_argument(
        "--no-shop-guide",
        action="store_true",
        help="Disable the automatic on-screen in-shop category tab & item card highlighter.",
    )
    live_p.add_argument(
        "--no-combat-pill",
        action="store_true",
        help="Disable the top-left always-on combat mini-pill (only show recommendations on Tab / in Shop).",
    )
    live_p.add_argument(
        "--any-window",
        action="store_true",
        help="Allow Tab trigger even when Deadlock is not the active window (for testing).",
    )
    live_p.add_argument(
        "--screenshot",
        type=Path,
        default=None,
        help="Optional local screenshot PNG to analyze offline instead of launching the live overlay.",
    )
    live_p.add_argument(
        "--preview-out",
        type=Path,
        default=None,
        help="Render a single 1:1 Tactical Card (or Hero Picker with --preview-picker) PNG and exit.",
    )
    live_p.add_argument(
        "--preview-picker",
        action="store_true",
        help="Render the 1:1 interactive Hero Picker PNG offline (with --preview-out) and exit.",
    )
    live_p.add_argument(
        "--debug-session",
        nargs="?",
        const="auto",
        default=None,
        help=(
            "Record composited TAB/Shop/F10 debug snapshots, events.jsonl, and summary.md for offline audit. "
            "Pass an optional directory path or omit to auto-create under output/debug_sessions/."
        ),
    )
    live_p.add_argument(
        "--audit-session",
        type=Path,
        default=None,
        help="Regenerate and print the chronological summary.md audit for a recorded debug session directory, then exit.",
    )

    # `patch-check` subcommand (sync latest Deadlock patch, diff items/icons, validate HUD invariants)
    patch_p = subparsers.add_parser(
        "patch-check",
        help="Check for new Deadlock patches, refresh items/icons/ML caches, and verify HUD/recommender invariants.",
    )
    patch_p.add_argument(
        "--no-refresh",
        action="store_true",
        help="Audit local cached assets without hitting the network for fresh patch checks.",
    )
    patch_p.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON health report.",
    )

    # `app` subcommand (double-click Windows Desktop Studio + System Tray app)
    app_p = subparsers.add_parser(
        "app",
        help="Launch the Deadlock Coach Windows desktop control window and system tray app.",
    )
    app_p.add_argument("--minimized", "--tray", action="store_true", help="Start minimized in the Windows system tray.")
    app_p.add_argument("--quit", "--exit", dest="quit_running", action="store_true", help="Signal any running instance to exit cleanly.")
    app_p.add_argument("--self-test", action="store_true", help="Run headless self-test and exit.")
    app_p.add_argument("--self-test-out", type=Path, default=None, help="Write JSON self-test output to a file.")
    app_p.add_argument("--render-preview", type=Path, default=None, help="Export headless Studio & HUD preview PNGs to a directory.")

    return parser


def _print_analyze_summary(result: dict[str, Any]) -> None:
    report: MatchForensicsReport = result["report"]
    tb = result["token_budget"]
    tact = tb["tactical_images"]
    vid = tb["video_images"]
    outcome = "WIN" if report.won else "LOSS"

    print(
        f"Match {report.match_id} | {report.target_hero} ({report.target_name}) | "
        f"{report.game_mode_label} | {outcome} | {_fmt_duration(report.duration_s)}"
    )
    print(f"Output Dir : {result['out_dir']}")
    print(f"  Digest   : {result['digest_path']}")
    print(f"  Packet   : {result['packet_path']}")
    print(
        f"  Tactical : {len(result['image_paths'])} PNG(s) "
        f"({', '.join(p.name for p in result['image_paths'])})"
    )
    if result["video_sheet_paths"]:
        print(
            f"  Video    : {len(result['video_sheet_paths'])} PNG(s) "
            f"({', '.join(p.name for p in result['video_sheet_paths'])})"
        )
    if result["replay_cfg_path"] is not None:
        print(f"  ReplayCfg: {result['replay_cfg_path']}")
    if result["demo_cost_units"]:
        print(f"  Demo Cost: {result['demo_cost_units']} API units")
    print("Verified Token Budget:")
    print(f"  Text Digest     : {tb['text_tokens']:,} tokens ({tb['text_chars']:,} chars)")
    print(
        f"  Tactical Sheets : {tact['total_high_res_tokens']:,} high-res / "
        f"{tact['total_tile_tokens']:,} tile tokens ({tact['existing_count']} PNGs)"
    )
    if vid["count"] > 0:
        print(
            f"  Video & HUD     : {vid['total_high_res_tokens']:,} high-res / "
            f"{vid['total_tile_tokens']:,} tile tokens ({vid['existing_count']} PNGs)"
        )
    print(
        f"  TOTAL           : {tb['total_high_res_tokens']:,} high-res / "
        f"{tb['total_tile_tokens']:,} tile tokens — {tb['status']}"
    )


def _print_trends_summary(result: dict[str, Any]) -> None:
    data = result["trends_data"] or {}
    total = (
        data.get("total_matches_analyzed")
        or data.get("total_matches")
        or data.get("match_count")
        or data.get("matches_analyzed")
        or 0
    )
    modes = data.get("modes") or {}
    std_n = (modes.get("standard_6v6") or data.get("standard_6v6") or {}).get("matches", 0)
    brawl_n = (modes.get("street_brawl_4v4") or data.get("street_brawl_4v4") or {}).get("matches", 0)
    print(
        f"Trends Profile | account_id={result['account_id']} | matches={total} "
        f"(6v6 Standard: {std_n}, 4v4 Street Brawl: {brawl_n}; limit={result['limit']})"
    )
    print(f"  Output   : {result['trends_path']}")
    print(f"  Tokens   : {result['text_tokens']:,} text tokens ({result['text_chars']:,} chars)")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "analyze":
        result = run_analyze(
            args.match_id,
            account_id=args.account,
            video_path=args.video,
            clock_offset=args.clock_offset,
            max_moments=args.max_moments,
            prepare_cfg=args.prepare_cfg,
            out_dir=args.out_dir,
            no_demo=args.no_demo,
        )
        _print_analyze_summary(result)
        return 0

    if args.command == "trends":
        result = run_trends(
            account_id=args.account,
            limit=args.limit,
            out_dir=args.out_dir,
        )
        _print_trends_summary(result)
        return 0

    if args.command == "live-hud":
        if args.audit_session is not None:
            from deadlock.live_overlay import build_debug_session_audit_markdown

            sess_dir = Path(args.audit_session)
            summary_md = build_debug_session_audit_markdown(sess_dir)
            print(f"Debug Session Audit: {sess_dir / 'summary.md'}")
            print(summary_md)
            return 0

        from deadlock.live_overlay import run_live_hud, run_live_hud_preview

        api = DeadlockAPIClient()
        try:
            resolved_account_id = (
                _resolve_account_id(api, args.account)[0] if args.account is not None else None
            )
            if args.preview_out is not None or args.screenshot is not None or args.preview_picker:
                default_name = "live_hud_picker_preview.png" if args.preview_picker else "live_hud_preview.png"
                out_png = args.preview_out or (DEFAULT_OUT_DIR / default_name)
                res = run_live_hud_preview(
                    screenshot_path=args.screenshot,
                    preview_out=out_png,
                    hero_arg=args.hero,
                    account_id=resolved_account_id,
                    api_client=api,
                    preview_picker=bool(args.preview_picker),
                )
                if res.get("mode") == "picker":
                    sz = (res.get("layout") or {}).get("card_size")
                    print(
                        f"Live HUD Hero Picker Preview | {res.get('hero_count', 0)} playable heroes | "
                        f"Size: {sz}"
                    )
                    print(f"  Output   : {res['preview_path']}")
                    return 0
                rec = res["recommendation"]
                print(
                    f"Live HUD Preview | {rec.state.hero_name} [{rec.model_source}] | "
                    f"BUY NOW: {rec.buy_now.name} ({rec.buy_now.effective_cost:,}, "
                    f"{rec.buy_now.slot_type.upper()}, {int(round(rec.buy_now.buy_prob_pct))}%) | "
                    f"Next: {rec.next_up.name if rec.next_up else '—'} | {rec.latency_ms:.1f}ms local"
                )
                for idx, opt in enumerate(rec.options[:3], start=1):
                    wr_s = f" · {opt.patch_win_rate_pct:.1f}% WR" if opt.patch_win_rate_pct is not None else ""
                    print(
                        f"  Option #{idx}: {opt.name} ({opt.effective_cost:,}, {opt.slot_type.upper()}, "
                        f"T{opt.tier}{wr_s}) — {int(round(opt.buy_prob_pct))}% [{opt.option_tag}]"
                    )
                print(f"  Output   : {res['preview_path']}")
                print(f"  Why      : {rec.buy_now.why}")
                print(f"  Pulse    : {rec.pulse}")
                return 0

            debug_session_dir: Path | None = None
            if args.debug_session is not None:
                raw_ds = str(args.debug_session).strip()
                if not raw_ds or raw_ds.lower() == "auto":
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    debug_session_dir = DEFAULT_OUT_DIR / "debug_sessions" / f"session_{stamp}"
                else:
                    debug_session_dir = Path(raw_ds)

            run_live_hud(
                hero_arg=args.hero,
                account_id=resolved_account_id,
                linger_s=args.linger,
                hold_ms=args.hold_ms,
                any_window=args.any_window,
                shop_guide=not bool(args.no_shop_guide),
                combat_pill=not bool(args.no_combat_pill),
                debug_session_dir=debug_session_dir,
                api_client=api,
            )
            return 0
        finally:
            if callable(getattr(api, "close", None)):
                api.close()

    if args.command == "patch-check":
        from deadlock.patch_monitor import format_patch_health_report, run_patch_health_check

        report = run_patch_health_check(refresh=not bool(args.no_refresh))
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_patch_health_report(report))
        return 0 if report.get("ok") else 1

    if args.command == "app":
        from deadlock.desktop_app import main as desktop_main

        fwd: list[str] = []
        if args.minimized:
            fwd.append("--minimized")
        if args.quit_running:
            fwd.append("--quit")
        if args.self_test:
            fwd.append("--self-test")
        if args.self_test_out is not None:
            fwd.extend(["--self-test-out", str(args.self_test_out)])
        if args.render_preview is not None:
            fwd.extend(["--render-preview", str(args.render_preview)])
        return int(desktop_main(fwd))

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
