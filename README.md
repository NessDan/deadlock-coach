<div align="center">

# Deadlock Coach

**Real-time current-patch ML item coach, in-shop visual highlighter, and 64 Hz Source 2 match forensics for Deadlock.**

Native Windows Desktop & System Tray App · Per-User `.msi` Installer · Current-Patch Local ML · Zero-Focus-Steal HUD · 100% Local & VAC-Safe

[![Platform](https://img.shields.io/badge/platform-Windows%20x64-1a1a19?style=flat-square)](#install)
[![Engine](https://img.shields.io/badge/ML%20%2B%20CV-100%25%20Local%20WinRT-4cccae?style=flat-square)](#how-the-current-patch-ml-engine-works)
[![Anti-Cheat](https://img.shields.io/badge/VAC--Safe-Read--Only%20Overlay-2ecc71?style=flat-square)](#measured-footprint--vac-safe-privacy)
[![License](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

<br />

<img src="docs/screenshots/hero-showcase.png" alt="Deadlock Coach live inside the Curiosity Catalog shop with Unified-Left 3-Pick Tactical Card and glowing item reticles" width="860" />

<sub><strong>Live In-Shop Guidance</strong> — Compact 300px Unified-Left 3-Pick Card tucked beside Deadlock's Curiosity Catalog alongside clean inside-card reticles (<code>BUY #1</code> &amp; <code>SAVE #2</code>) that never block neighboring item names.</sub>

</div>

---

Deadlock Coach reads your live HUD strictly from screen pixels using native Windows WinRT OCR and computer vision, scores every shop item locally against current-patch hero & win-rate data, and surfaces the **top 3 calibrated picks** the moment you tap `TAB` or open the Shop — then highlights the exact card to click inside the shop so you never waste time hunting through 220+ items.

Zero cloud LLMs. Zero game memory reads or DLL injection. Zero lag during FPS combat.

---

## Install

### Windows Installer (`.msi`) — Recommended
Download `DeadlockCoach-1.0.3-win-x64.msi` from [GitHub Releases](https://github.com/NessDan/deadlock-coach/releases/latest) and double-click to install per-user:
- **No admin / UAC prompt** (`%LocalAppData%\Programs\DeadlockCoach`)
- **No Python required** — self-contained x64 `--onedir` app with bundled WinRT OCR and CV engine (instant cold startup, zero `%TEMP%` extraction)
- Adds **Deadlock Coach** to your Start Menu, optionally starts minimized in the system tray at Windows sign-in (`~1.9 MB` RAM, `0.0000%` idle CPU — ML & OCR load only when Deadlock opens and unload completely when it closes), and cleanly stops any running instance on upgrade or uninstall

### From Source (Python 3.11+)
```powershell
cd deadlock
pip install -e .
py -3 -m deadlock app            # Launch Desktop Studio & System Tray app
py -3 -m deadlock live-hud       # Or run headless CLI overlay directly
```

---

## Visual Tour

### 1. Single-Row Top-Left Card → Expands in Place on `TAB` (`300 px` Unified Width)

<p align="center">
  <img src="docs/screenshots/tab-unified-left.png" alt="Side-by-side comparison of the 300x70 single-row card during gameplay and its in-place 300x194 expansion when holding TAB" width="840" /><br />
  <sub>During active combat, only your pinned top-left item row (<code>300×70 px</code>) stays visible clear of hero portraits, flashing 4× every 10 s once you have enough souls to buy. Holding <strong>TAB</strong> expands rows #2–#3 and the Gun/Spirit footer right underneath it in place (<code>300×194 px</code>) with the exact same <code>300 px</code> width.</sub>
</p>

### 2. Card Anatomy, Direct Click-to-Pin & Per-Tier Emblems (`1:1`)

<p align="center">
  <img src="docs/screenshots/card-anatomy-and-tiers.png" alt="1:1 Tactical Card anatomy, hover and click-to-pin state, Combat Mini-Pill transitions, and Tier 1-4 geometric emblems" width="860" /><br />
  <sub><strong>Click any row to pin it</strong> without stealing Deadlock window focus — the In-Shop Reticle and Combat Mini-Pill immediately lock onto your chosen pick. Four distinct geometric emblems (Coin → Diamond → Hex → Starburst) let you read item tiers in peripheral vision.</sub>
</p>

### 3. Desktop Studio & System Tray App

<p align="center">
  <img src="docs/screenshots/desktop-studio-app.png" alt="Deadlock Coach dark Win32 Desktop Studio window, Armed and Paused system tray icons, and tray context menu" width="820" /><br />
  <sub>Double-click to launch, close to tray, and forget it exists. Toggle the Live Tactical Overlay, In-Shop Highlighter, Combat Mini-Pill, Windows Startup, Hero Picker, or Patch Refresh with a single click.</sub>
</p>

### 4. Post-Match 64 Hz Source 2 Replay Forensics

<p align="center">
  <img src="docs/screenshots/forensics-overview.png" alt="1440x900 Post-match 64 Hz Source 2 match overview sheet with Midtown minimap markers, net-worth curve, damage profile, and execution scorecard" width="840" /><br />
  <sub>Want deeper review after a match? Run <code>deadlock analyze latest</code> to inspect tick-level deaths, unspent-souls discipline, unused off-cooldown actives, minimap flank warning times, and same-lobby / rank-bracket benchmarks.</sub>
</p>

---

## Key Features

- **Unified `300 px` Top-Left Card (`300×70` ↔ `300×194`)** — While playing, shows just your single pinned item row (`300×70 px`) at the top-left clear of all hero portraits. Hold `TAB` to expand rows `#2–#3` and the Gun/Spirit footer right underneath it in place (`300×194 px`), or open the Shop to dock neatly below Quick Buy. Displays official Valve item icons, distinct Tier `1–4` geometric emblems, clean category color pills (`ORANGE`, `GREEN`, `PURPLE`), calibrated ML pick probability (`%`), and `BUY NOW` vs `SAVE +deficit`.
- **Direct Hover & Click Row Pinning (Zero Focus Steal)** — Hover any of the 3 rows while holding `TAB` or browsing the Shop and click to pin it as your shop target (`WS_EX_NOACTIVATE` + `MA_NOACTIVATE`). Outside the 3 rows and during active combat, the overlay stays strictly `WS_EX_TRANSPARENT` click-through.
- **In-Shop Visual Highlighter** — Detects the Curiosity Catalog tab and matches visible item cards at native resolution, drawing glowing reticles with compact top-left inside-card tags (`BUY #1`, `SAVE #2` — never covering neighboring item names) and directional tab arrows when your target lives on another category tab.
- **4-Pulse Attention Flash & Periodic Buy Reminder** — Reads only the tiny bottom-left `` `$SOULS` `` strip (~0.02% CPU) while farming, counting down your deficit and firing a high-visibility **4-pulse electric-mint flash burst** (repeating every `10 s` while you still hold unspent souls, settling to `0%` animation CPU between bursts) so you never forget to shop mid-match.
- **Automatic Hero, Bank, Component & Cooldown Awareness** — Auto-detects your hero from the top portrait strip (with one-click Hero Picker fallback), tracks owned items even while darkened on active cooldown, automatically discounts upgrade costs when you already own a component, and recommends cheaper affordable components early instead of trapping you on a 6,400-soul luxury spike.
- **Self-Healing Patch Sync** — Checks `api.deadlock-api.com/v1/patches/big-days` on launch and automatically refreshes new/reworked items, hero portraits, icons, and current-patch ML models whenever Valve ships a major balance patch.
- **Desktop Studio + System Tray + Per-User MSI** — Native dark Win32 control panel, single-instance mutex/IPC, `Armed` vs `Paused` tray icons, self-healing Windows Startup entry, and zero-UAC per-user `.msi` packaging.

---

## How the Current-Patch ML Engine Works

Deadlock Coach does **not** send screenshots to an LLM or rely on static hand-written build guides that go stale every two weeks. All scoring runs locally in ~11 ms using live empirical statistics pulled from **`api.deadlock-api.com`** (cached cleanly on disk):

1. **Automatic Current-Patch Boundary (`/v1/patches/big-days`)** — Queries Valve's latest major Deadlock balance patch date and pulls hero-specific item win rates, pick counts, buy-order timings, and co-occurrence pairs exclusively from matches played **on the current patch**. On patch day itself (while sample volume is still below `5,000` matches), it automatically blends with the previous major patch until fresh patch data stabilizes.
2. **Hero × Game-Phase Distribution** — Models when top players buy each item across match time (`early lane`, `mid spike`, `late luxury`) so it recommends high-impact Tier 1/2 components early and Tier 3/4 closers late.
3. **Owned-Item Synergy (PMI)** — Computes Pointwise Mutual Information between items already in your inventory and candidate next buys, naturally following real build synergies (gun carry, spirit burst, hybrid bruiser) without hardcoded build strings.
4. **Empirical-Bayes Shrunk Win-Rate Added (WPA)** — Rewards items with genuinely positive win-rate lift on your hero while shrinking noisy low-sample outliers back toward the baseline.
5. **Live Enemy Damage & Threat Adaptation** — Reads the incoming Gun vs. Spirit damage mix from your `TAB` screen plus enemy hero threats, smoothly boosting armor (`Bullet Resilience`, `Juggernaut`, `Battle Vest`), spirit barriers, anti-heal, or lockdown counters when a lobby skews hard.
6. **Temporal Hysteresis & Component Pathing** — Prevents frantic pick-flipping between consecutive `TAB` presses and resolves upgrade chains so you always see the exact next component you can buy right now alongside your higher-tier save target.

---

## Measured Footprint & VAC-Safe Privacy

| Metric | Measured Value |
| :--- | :--- |
| **Tray idle / game closed** (Windows startup) | **`0.0000%` CPU** (0.0000 s across 6 s steady-state) · **`1.87 MB` Working Set** (`1` process · `0 MB` ML/OCR/NumPy loaded) · `0` GUI timers · `1.5 s` single `FindWindowW` check |
| **Game running, Alt-Tabbed out** | **`0.000%` CPU** · zero captures, zero OCR, zero key polling (`0.25 s` `GetForegroundWindow` check) |
| **Active in-game worker** (loaded only while Deadlock is open) | `~108 MB` Working Set (`~85 MB` Private) — **100% unloaded back to OS** ~4.5 s after Deadlock closes |
| **Active FPS combat (TAB released, 1-row reminder on)** | `~0.02%` CPU (polls only the tiny bottom-left `` `$SOULS` `` strip) · `0%` animation CPU between 10 s flash bursts |
| **Active FPS combat (1-row reminder off)** | `0.000%` CPU · zero background polling |
| **TAB / Shop scan + ML scoring** | `~11 ms` local inference (native WinRT OCR + NumPy/Pillow CV) |
| **Frozen Desktop App verification** | `--self-test` (`20.8 ms`, `0.0 px` drift, WinRT OCR OK) + `--gui-smoke-test` + `--worker-smoke-test` |
| **Per-user `.msi` installer size** | `83.41 MB` `.msi` (installs `--onedir` app cleanly into `%LocalAppData%\Programs\DeadlockCoach`, zero external runtime) |
| **Anti-Cheat / VAC safety** | **100% read-only** — standard Windows screen capture + layered `WS_EX_TOPMOST` overlay only. Zero DLL injection, zero process memory reads, zero game file hooks, zero automated inputs |
| **Privacy & Telemetry** | **100% local vision & ML** — screenshots never leave RAM, zero cloud uploads, zero Steam credentials, zero username collection |

---

## In-Game Controls

| Control | Action |
| :--- | :--- |
| **Hold `TAB`** | Show the Unified-Left 3-Pick Tactical Card immediately (hides the instant you release `TAB`) |
| **Open Shop (`B`)** | Keeps the Tactical Card visible on the left and activates glowing item reticles + tab arrows inside the Curiosity Catalog |
| **Hover & Click Row `#1`–`#3`** | Pin that pick as your active shop reticle & Combat Mini-Pill target (never steals Deadlock focus) |
| **`F6`** | Mark the top item owned / skip it |
| **`F7`** | Open the clickable Hero Picker anytime |
| **`F8`** | Force-rescan the current screen |
| **`F9`** | Hide overlay immediately |

---

## CLI & Post-Match Forensics Reference

You can run every desktop, patch-health, and post-match replay analysis command from the CLI as well:

```powershell
# Desktop Studio & System Tray App
DeadlockCoach.exe                         # Launch Studio window + tray icon
DeadlockCoach.exe --minimized             # Start quietly in the system tray (--tray)
DeadlockCoach.exe --quit                  # Gracefully exit a running instance via IPC
DeadlockCoach.exe --self-test             # Verify frozen WinRT OCR, optical alignment & renderers

# Python CLI (from deadlock/)
py -3 -m deadlock app                     # Launch Desktop Studio from source
py -3 -m deadlock live-hud                # Run live overlay directly in terminal
py -3 -m deadlock patch-check             # Audit active Deadlock patch, catalog health & ML smoke test
py -3 -m deadlock analyze latest          # 64 Hz Source 2 demo forensics + contact sheets + coaching digest
py -3 -m deadlock analyze <match_id> --account <steam_id_url_or_name> --prepare-cfg
py -3 -m deadlock trends --account <steam_id_url_or_name> --limit 29
```

Each `analyze` run writes into `deadlock/output/<match_id>/`:
- `overview.png` — `1440×900` 1-page tactical overview (Midtown minimap, net-worth lead curve, lobby/rank standing, damage split, unspent-souls bars, execution KPIs)
- `moment_1.png` .. `moment_N.png` — `1440×1160` 3×3 tick-level fight contact sheets (zoomed minimap, 3 s trails, target yaw FOV cone, vision indicators, HP bars)
- `match_<id>_digest.md` & `match_<id>_packet.json` — token-audited coaching digest and structured telemetry packet

---

## Build from Source & Package `.msi`

Requires **Python 3.11+** (`requests`, `Pillow`, `numpy`, `winocr`, `duckdb` for post-match replay analysis) and **Visual Studio 2022** (`x64` Desktop C++ toolset, used for the zero-WiX native Win32 MSI builder):

```powershell
cd deadlock
py -3 -m unittest discover -s tests -q     # Run fast unit + optical-alignment test suite
.\scripts\build-msi.ps1 -RebuildExe -InstallLocal # Freeze --onedir DeadlockCoach app, run all 3 smoke tests, build dist\DeadlockCoach-1.0.3-win-x64.msi & upgrade local install
.\scripts\build-msi.ps1                    # Fast re-pack of the .msi (~4 s when .exe is unchanged)
```

---

## License

MIT License — Copyright (c) 2026 `NessDan`. See [LICENSE](LICENSE).
