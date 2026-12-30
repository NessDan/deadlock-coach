# AGENTS.md

Self-contained Deadlock live item coach, desktop tray app, Windows `.msi` installer, and 64 Hz Source 2 match-forensics toolkit (`NessDan`). Fetches current-patch analytics, assets, match metadata, and 64 Hz demo telemetry from `api.deadlock-api.com`, runs 100% local WinRT OCR/CV + ML item recommendations live in-game, and generates post-match tactical contact sheets and coaching digests.

## Stack & Layout

- Python 3.11 (`requests`, `Pillow`, `numpy`, `winocr`; optional `duckdb` for post-match `.dem` Parquet queries and `ffmpeg` for local video slicing)
- Visual Studio 2022 `x64` C++20 toolset for zero-WiX native per-user Windows Installer (`.msi`) packaging
- `deadlock/` (inside this `deadlock/` project root) — core Python package:
  - `contracts.py` — shared constants, Source 2 coordinate/handle/minimap helpers, JSON-serializable forensics dataclasses
  - `api_client.py` — disk-cached Deadlock API client (`%LocalAppData%\DeadlockCoach\cache` when frozen, `deadlock/.cache/` in dev), 24h asset TTL, `sync_with_latest_patch()` auto-refresh + stale model pruning, lazy DuckDB loader, and batched demo SQL/Parquet runner
  - `patch_monitor.py` — daily/on-demand patch freshness & structural drift audit (`run_patch_health_check`, `format_patch_health_report`)
  - `meta_forensics.py` — mode-branched `.meta` forensics (`game_mode == 1` vs `4`), same-lobby & rank-bracket benchmarks, patch benchmarks, and trends
  - `demo_forensics.py` — schema-checked 64 Hz `.dem` analyzer (<= 2 batched SQL calls per match) + lobby unspent-souls discipline benchmark
  - `contact_sheets.py` — `1440x1160` 3x3 tactical fight sheets and `1440x900` overview sheets (ink-bounds optical centering)
  - `video_slicer.py` — `ffmpeg` 1080p POV + `1:1` HUD micro-strip slicer and Source 2 `-vconsole` `.cfg` generator
  - `digest.py` — Pillow image/text token auditor and markdown/JSON digest builder
  - `item_recommender.py` — 100% local current-patch probabilistic/ML item recommender (phase distributions, owned-item PMI synergy, shrunk WPA, smooth logistic counters, hysteresis, Top-3 calibrated `%`, upgrade component pathing)
  - `steam_local.py` — zero-config local Steam identity (`loginusers.vdf`) and Deadlock shop category keybind auto-discovery
  - `tab_vision.py` — 100% local Tab-screen CV + Windows native WinRT OCR (`winocr`), temporal `MatchStateTracker`, and Deadlock Shop UI tab/item-card locator
  - `live_overlay.py` — DPI-aware Win32 `UpdateLayeredWindow` Unified `300 px` Top-Left Card (`300x70` single-row collapse with 4-pulse 10s buy flash -> expands in place to `300x194` 3-pick card on `TAB` and docks below Quick Buy in Shop), direct hover/click zero-focus-steal row pinning, Per-Tier 1–4 geometric emblems, inside-card `BUY #1`/`SAVE #2` In-Shop Visual Highlighter, clickable Hero Picker, and zero-wake idle backoff (`LiveHudController`)
  - `desktop_app.py` — OpenMic-style zero-third-party-import 64-bit `ctypes` Win32 Studio control window (`540x496` logical DIPs with Per-Monitor V2 `GetDpiForWindow` + `WM_DPICHANGED` scaling), `Shell_NotifyIconW` system tray icon (`Armed`/`Paused`) + context menu, on-demand `--hud-worker` subprocess (loads only when Deadlock opens, unloads 100% on close for `1.87 MB` tray RAM), kernel-blocking `WaitForMultipleObjects` IPC, `%LocalAppData%\DeadlockCoach\settings.json`, self-healing HKCU Startup key, and `--self-test`/`--gui-smoke-test`/`--worker-smoke-test`
  - `cli.py` / `__main__.py` — `python -m deadlock` CLI (`app`, `live-hud`, `patch-check`, `analyze`, `trends`)
- `desktop_main.py` — frozen PyInstaller `--windowed` GUI entrypoint (`DeadlockCoach.exe`)
- `resources/deadlock_coach.ico` — multi-size Windows icon (`16..256 px`)
- `tools/make_msi.cpp`, `tools/msi_custom_action.cpp`, `tools/msi_custom_action.def` — zero-WiX native Win32 per-user `.msi` builder & CustomAction DLL (`QuitDeadlockCoach`, `CleanupStartupRunKey`)
- `scripts/build-msi.ps1` — isolated `.venv-build` PyInstaller freeze -> frozen `--self-test` -> MSVC compile -> `dist/DeadlockCoach-<version>-win-x64.msi`
- `scripts/generate_readme_media.py` — reproducible `1:1` README press-kit screenshot generator (`docs/screenshots/*.png`)
- `tests/` — fast, targeted `unittest` suite (`test_api_client`, `test_forensics`, `test_visuals`, `test_digest_cli`, `test_live_hud`, `test_desktop_and_patch`)
- `.cache/`, `output/`, `build/`, `dist/`, `.venv-build/` — local caches & build outputs (gitignored)

## Commands

Run from `deadlock/`:

```powershell
py -3 -m unittest discover -s tests -q
py -3 -m deadlock app [--minimized] [--quit] [--self-test]
py -3 -m deadlock live-hud [--hero <name_or_id>] [--linger 0.0] [--hold-ms 40] [--no-shop-guide] [--no-combat-pill]
py -3 -m deadlock patch-check [--no-refresh] [--json]
py -3 -m deadlock analyze <match_id|latest> [--account <id_url_or_name>] [--prepare-cfg] [--video PATH] [--clock-offset 0.0] [--no-demo]
py -3 -m deadlock trends [--account <id_url_or_name>] [--limit 29]
.\scripts\build-msi.ps1 -RebuildExe -InstallLocal
```

## Conventions & Gotchas

- **API headers**: Always send a non-default `User-Agent` (`deadlock-coach/0.1`) via `requests.Session()`; Cloudflare blocks default `urllib`.
- **Privacy in Live HUD / Desktop runtime**: Keep `live_overlay.py`, `item_recommender.py`, `tab_vision.py`, `steam_local.py`, `desktop_app.py`, and `patch_monitor.py` 100% free of personal account IDs or handles (only `NessDan` copyright/manufacturer credits in `LICENSE`, `README.md`, and MSI packaging).
- **PyInstaller `--windowed` GUI**: `sys.stdout` / `sys.stderr` can be `None`; always guard output in `desktop_app.py`. Collect `winocr` + `winrt` binaries explicitly and verify `ocr_available: true` via `DeadlockCoach.exe --self-test`.
- **DuckDB v0.7.1**: Lazy-imported inside `api_client._read_parquet_rows` so the frozen live desktop app excludes `duckdb`. No `httpfs` extension — always download demo Parquet URLs via `requests` to `.cache/demo_parquet/` before calling `duckdb` `read_parquet(?)`.
- **DataFusion demo SQL**: Leave table names unquoted (`FROM CCitadelPlayerPawn`), double-quote mixed-case columns (`"m_iHealth"`), mask entity handles in Python (`handle & 0x3FFF`), decode 8-byte LE enum blobs via `decode_le_int()`, and never query empty SourceTV unicast tables.
- **Always upgrade the local installation (`-InstallLocal`)**: Whenever building or updating the Deadlock Coach desktop app or `.msi` on Daniel's machine, always pass `-InstallLocal` (`.\scripts\build-msi.ps1 -RebuildExe -InstallLocal`) so `%LocalAppData%\Programs\DeadlockCoach` is upgraded automatically via `msiexec /i ... /qn` and any running tray/Studio instance restarts seamlessly without manual uninstall/reinstall.
- **Visual QA**: Use ink-bounds optical centering (`draw.textbbox`) with `<= 2.0 px` centroid drift verified in tests.
- **Git hygiene**: Never commit `.cache/`, `output/`, `build/`, `dist/`, `.venv*/`, `*.msi`, `*.exe`, `*.dll`, replay binaries, or secrets.

## Status

For work that runs past one sitting, keep `NOW.md` current so another session or another AI (Claude, Codex, Antigravity) can pick up at any moment. Rewrite it rather than appending to it: when a piece of work finishes, before a long run, and when usage is running low. Keep it to about 20 lines: the goal, the branch, what's done, what's next and open questions. In private repos, commit it with the work it describes; in public repos, exclude it locally via `.git/info/exclude` so scratchpad notes stay out of public history. Skip it for tasks that finish in one sitting.
