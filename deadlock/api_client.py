"""Cached Deadlock API client and batched Source 2 demo SQL/Parquet runner."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any

import requests

from deadlock.contracts import DEFAULT_ACCOUNT_ID, STEAM_ID64_BASE, steam64_to_account

DEFAULT_BASE_URL = "https://api.deadlock-api.com"
DEFAULT_USER_AGENT = "deadlock-coach/0.1"
MAX_DEMO_BATCH_QUERIES = 16

_GAME_MODE_API_NAMES: dict[int, str] = {
    1: "normal",
    4: "street_brawl",
}

DEFAULT_RANKS_BY_TIER: dict[int, str] = {
    0: "Obscurus",
    1: "Initiate",
    2: "Seeker",
    3: "Acolyte",
    4: "Sentinel",
    5: "Mystic",
    6: "Ritualist",
    7: "Emissary",
    8: "Oracle",
    9: "Phantom",
    10: "Ascendant",
    11: "Eternus",
}


def badge_to_linear_rank(badge: int) -> int:
    """Convert Deadlock base-10 badge (tier*10 + subrank 1..6) to linear index."""
    val = int(badge)
    if val <= 0:
        return 0
    tier, sub = divmod(val, 10)
    sub_clamped = max(1, min(6, sub if sub > 0 else 1))
    return (tier - 1) * 6 + (sub_clamped - 1)


def linear_rank_to_badge(linear_idx: int) -> int:
    """Convert linear rank index back to valid Deadlock badge (subrank 1..6)."""
    idx = max(0, int(linear_idx))
    tier = (idx // 6) + 1
    sub = (idx % 6) + 1
    return tier * 10 + sub


def median_rank_badge(badges: Iterable[int]) -> int:
    """Compute a valid Deadlock median badge in 6-subrank space (never subrank 0 or 7..9)."""
    valid = sorted(badge_to_linear_rank(int(b)) for b in badges if int(b) > 0)
    if not valid:
        return 0
    mid = len(valid) // 2
    if len(valid) % 2 == 1:
        med_lin = valid[mid]
    else:
        med_lin = int(round((valid[mid - 1] + valid[mid]) / 2.0))
    return linear_rank_to_badge(med_lin)


def format_rank_badge(
    badge: int | None,
    ranks_by_tier: dict[int, str] | None = None,
) -> str:
    """Format a Deadlock badge integer (e.g. 33 -> 'Acolyte 3', 0 -> 'Unranked')."""
    if badge is None:
        return "Unranked"
    try:
        val = int(badge)
    except (TypeError, ValueError):
        return "Unranked"
    if val <= 0:
        return "Unranked"
    tier, subrank = divmod(val, 10)
    tiers = ranks_by_tier if ranks_by_tier else DEFAULT_RANKS_BY_TIER
    tier_name = str(tiers.get(tier) or DEFAULT_RANKS_BY_TIER.get(tier) or f"Tier {tier}")
    if subrank > 0:
        subrank = min(6, subrank)
        return f"{tier_name} {subrank}"
    return tier_name


class DeadlockAPIError(RuntimeError):
    """Base error raised when Deadlock API requests fail."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class DeadlockRateLimitError(DeadlockAPIError):
    """Raised when the Deadlock API responds with HTTP 429."""


class DemoQueryError(DeadlockAPIError):
    """Raised when a batched demo SQL query fails or times out."""


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    _atomic_write_bytes(path, encoded)


def default_app_data_dir() -> Path:
    """Return per-user writable Deadlock Coach data directory (`%LOCALAPPDATA%\\DeadlockCoach`)."""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "DeadlockCoach"
    return Path.home() / "AppData" / "Local" / "DeadlockCoach"


def _get_duckdb() -> Any:
    """Lazily import `duckdb` only for offline `.dem` Parquet queries (omitted from desktop HUD exe)."""
    import duckdb  # type: ignore[import-untyped]

    return duckdb


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_parquet_rows(local_path: Path) -> list[dict[str, Any]]:
    """Read a local Parquet file via DuckDB (v0.7.1 safe; no httpfs required)."""
    if not local_path.exists() or local_path.stat().st_size == 0:
        return []
    ddb = _get_duckdb()
    con = ddb.connect()
    try:
        cursor = con.execute("SELECT * FROM read_parquet(?)", [str(local_path)])
        columns = [desc[0] for desc in (cursor.description or [])]
        if not columns:
            return []
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows]
    finally:
        con.close()


def _is_active_item(item: dict[str, Any]) -> bool:
    if bool(item.get("is_active_item")):
        return True
    if item.get("type") == "upgrade":
        activation = str(item.get("activation") or "").strip().lower()
        if activation in {"press", "instant_cast", "instant_cast_toggle", "hold", "activate"}:
            return True
    return False


def _query_batch_hash(match_id: int, queries: list[str]) -> str:
    canonical = json.dumps(
        {"match_id": int(match_id), "queries": list(queries)},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


_STEAM_PROFILES_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?steamcommunity\.com/profiles/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_STEAM_VANITY_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?steamcommunity\.com/id/([^/?#\s]+)(?:[/?#].*)?$",
    re.IGNORECASE,
)


def parse_steam_account_input(account_or_name: int | str) -> tuple[int | None, str | None, bool]:
    """Parse a 32-bit account ID, 64-bit SteamID64, Steam profile URL, or handle.

    Returns `(account_id, search_query, is_vanity_url)`.
    """
    if isinstance(account_or_name, int):
        val = int(account_or_name)
        if val >= STEAM_ID64_BASE:
            return (steam64_to_account(val), None, False)
        if val <= 0:
            raise ValueError(f"Invalid account ID: {val}")
        return (val, None, False)

    raw = str(account_or_name).strip()
    if not raw:
        raise ValueError("Account ID, Steam URL, or Steam name must not be empty.")

    if raw.isdigit():
        val = int(raw)
        if val >= STEAM_ID64_BASE:
            return (steam64_to_account(val), None, False)
        if val <= 0:
            raise ValueError(f"Invalid account ID: {val}")
        return (val, None, False)

    m_prof = _STEAM_PROFILES_URL_RE.match(raw)
    if m_prof:
        val = int(m_prof.group(1))
        aid = steam64_to_account(val) if val >= STEAM_ID64_BASE else val
        if aid <= 0:
            raise ValueError(f"Invalid Steam profile ID in URL: {raw}")
        return (aid, None, False)

    m_vanity = _STEAM_VANITY_URL_RE.match(raw)
    if m_vanity:
        slug = m_vanity.group(1).strip()
        if not slug:
            raise ValueError(f"Empty Steam vanity slug in URL: {raw}")
        return (None, slug, True)

    return (None, raw, False)


class DeadlockAPIClient:
    """Disk-cached HTTP client for `api.deadlock-api.com`."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: str | Path | None = None,
        session: requests.Session | None = None,
        timeout_s: float = 30.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        if cache_dir is not None:
            self.cache_dir = Path(cache_dir)
        elif getattr(sys, "frozen", False):
            self.cache_dir = default_app_data_dir() / "cache"
        else:
            self.cache_dir = Path(__file__).resolve().parent.parent / ".cache"
        self.timeout_s = float(timeout_s)
        self._user_agent = user_agent
        self._owns_session = session is None
        self._owner_thread_id = threading.get_ident()
        self.session = session if session is not None else requests.Session()
        if self._owns_session:
            self.session.headers["User-Agent"] = user_agent
        elif not self.session.headers.get("User-Agent"):
            self.session.headers["User-Agent"] = user_agent
        self._thread_local = threading.local()
        self._sessions_lock = threading.Lock()
        self._extra_sessions: list[requests.Session] = []
        self._assets_lock = threading.Lock()
        self._assets_mem_cache: dict[str, Any] | None = None

    def _get_session(self) -> requests.Session:
        """Return a thread-safe `requests.Session` (per-thread when client owns the session)."""
        if not self._owns_session or threading.get_ident() == self._owner_thread_id:
            return self.session
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers["User-Agent"] = self._user_agent
            self._thread_local.session = sess
            with self._sessions_lock:
                self._extra_sessions.append(sess)
        return sess

    def close(self) -> None:
        if self._owns_session:
            try:
                self.session.close()
            except Exception:
                pass
            with self._sessions_lock:
                extras = list(self._extra_sessions)
                self._extra_sessions.clear()
            for sess in extras:
                try:
                    sess.close()
                except Exception:
                    pass

    def __enter__(self) -> DeadlockAPIClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout_s: float | None = None,
        error_cls: type[DeadlockAPIError] = DeadlockAPIError,
    ) -> Any:
        url = self._url(path)
        sess = self._get_session()
        try:
            response = sess.request(
                method,
                url,
                params=params,
                json=json_body,
                timeout=timeout_s if timeout_s is not None else self.timeout_s,
            )
        except requests.RequestException as exc:
            raise error_cls(f"{method} {url} failed: {exc}") from exc

        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            detail = (response.text or "").strip()[:300]
            hint = f" (Retry-After: {retry_after}s)" if retry_after else ""
            raise DeadlockRateLimitError(
                f"Rate limited (HTTP 429) on {method} {url}{hint}: {detail}",
                status_code=429,
            )

        if not (200 <= response.status_code < 300):
            detail = (response.text or "").strip()[:400]
            raise error_cls(
                f"{method} {url} returned HTTP {response.status_code}: {detail}",
                status_code=response.status_code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise error_cls(
                f"{method} {url} returned invalid JSON: {exc}",
                status_code=response.status_code,
            ) from exc

    def _download_binary(
        self,
        url: str,
        dest_path: Path,
        *,
        force_refresh: bool = False,
        timeout_s: float | None = None,
    ) -> Path:
        if not force_refresh and dest_path.exists() and dest_path.stat().st_size > 0:
            return dest_path
        sess = self._get_session()
        response = sess.get(
            url,
            timeout=timeout_s if timeout_s is not None else max(self.timeout_s, 60.0),
        )
        if response.status_code == 429:
            raise DeadlockRateLimitError(
                f"Rate limited (HTTP 429) downloading {url}",
                status_code=429,
            )
        if not (200 <= response.status_code < 300):
            raise DeadlockAPIError(
                f"GET {url} returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        _atomic_write_bytes(dest_path, response.content)
        return dest_path

    def _cached_json(
        self,
        cache_path: Path,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        force_refresh: bool = False,
        max_age_s: float | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        if not force_refresh and cache_path.exists():
            is_fresh = True
            if max_age_s is not None:
                age_s = time.time() - cache_path.stat().st_mtime
                is_fresh = age_s <= max_age_s
            if is_fresh:
                try:
                    return _read_json(cache_path)
                except (OSError, ValueError):
                    pass
        data = self._request_json("GET", path, params=params, timeout_s=timeout_s)
        _atomic_write_json(cache_path, data)
        return data

    def get_match_history(
        self,
        account_id: int = DEFAULT_ACCOUNT_ID,
        *,
        force_refresh: bool = False,
        max_age_s: float | None = 300.0,
        timeout_s: float | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch a player's recent match history."""
        aid = int(account_id)
        cache_path = self.cache_dir / "history" / f"account_{aid}_history.json"
        data = self._cached_json(
            cache_path,
            f"/v1/players/{aid}/match-history",
            force_refresh=force_refresh,
            max_age_s=max_age_s,
            timeout_s=timeout_s,
        )
        if not isinstance(data, list):
            raise DeadlockAPIError(f"Expected list from match-history, got {type(data).__name__}")
        return data

    def peek_cached_match_history(
        self,
        account_id: int = DEFAULT_ACCOUNT_ID,
        *,
        max_age_s: float = 300.0,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read cached match history strictly from local disk (zero network I/O)."""
        aid = int(account_id)
        cache_path = self.cache_dir / "history" / f"account_{aid}_history.json"
        if not cache_path.is_file():
            return ([], False)
        try:
            age = time.time() - cache_path.stat().st_mtime
            raw = _read_json(cache_path)
        except (OSError, ValueError):
            return ([], False)
        if not isinstance(raw, list):
            return ([], False)
        return (raw, age <= max_age_s)

    def get_match_metadata(
        self,
        match_id: int,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetch match metadata and unwrap `match_info` when present."""
        mid = int(match_id)
        cache_path = self.cache_dir / "matches" / f"match_{mid}_metadata.json"
        data = self._cached_json(
            cache_path,
            f"/v1/matches/{mid}/metadata",
            force_refresh=force_refresh,
        )
        if isinstance(data, dict) and isinstance(data.get("match_info"), dict):
            return data["match_info"]
        if not isinstance(data, dict):
            raise DeadlockAPIError(f"Expected dict from match metadata, got {type(data).__name__}")
        return data

    def get_match_salts(
        self,
        match_id: int,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetch match replay/metadata salts and Valve CDN replay URLs."""
        mid = int(match_id)
        cache_path = self.cache_dir / "matches" / f"match_{mid}_salts.json"
        data = self._cached_json(
            cache_path,
            f"/v1/matches/{mid}/salts",
            force_refresh=force_refresh,
        )
        if not isinstance(data, dict):
            raise DeadlockAPIError(f"Expected dict from match salts, got {type(data).__name__}")
        return data

    def get_assets(
        self,
        *,
        force_refresh: bool = False,
        max_age_s: float | None = 86400.0,
    ) -> dict[str, Any]:
        """Fetch and index heroes, items, active items, map info, and cached Midtown minimap."""
        if not force_refresh and self._assets_mem_cache is not None:
            hero_icons = self._scan_cached_hero_icons()
            hero_cards = self._scan_cached_hero_cards()
            item_icons = self._scan_cached_item_icons()
            with self._assets_lock:
                if self._assets_mem_cache is not None:
                    self._assets_mem_cache["hero_icon_paths"] = hero_icons
                    self._assets_mem_cache["hero_card_paths"] = hero_cards
                    self._assets_mem_cache["item_icon_paths"] = item_icons
                    return self._assets_mem_cache

        assets_dir = self.cache_dir / "assets"
        heroes_raw = self._cached_json(
            assets_dir / "heroes.json",
            "/v1/assets/heroes",
            force_refresh=force_refresh,
            max_age_s=max_age_s,
        )
        items_raw = self._cached_json(
            assets_dir / "items.json",
            "/v1/assets/items",
            force_refresh=force_refresh,
            max_age_s=max_age_s,
        )
        map_info = self._cached_json(
            assets_dir / "map.json",
            "/v1/assets/map",
            force_refresh=force_refresh,
            max_age_s=max_age_s,
        )
        ranks_by_tier: dict[int, str] = dict(DEFAULT_RANKS_BY_TIER)
        try:
            ranks_raw = self._cached_json(
                assets_dir / "ranks.json",
                "/v1/assets/ranks",
                force_refresh=force_refresh,
                max_age_s=max_age_s,
            )
            if isinstance(ranks_raw, list):
                for entry in ranks_raw:
                    if isinstance(entry, dict) and entry.get("tier") is not None and entry.get("name"):
                        ranks_by_tier[int(entry["tier"])] = str(entry["name"])
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            pass

        heroes_by_id: dict[int, dict[str, Any]] = {}
        heroes_by_name: dict[str, dict[str, Any]] = {}
        if isinstance(heroes_raw, list):
            for hero in heroes_raw:
                if not isinstance(hero, dict) or hero.get("id") is None:
                    continue
                hid = int(hero["id"])
                heroes_by_id[hid] = hero
                name = str(hero.get("name") or "").strip().lower()
                if name:
                    heroes_by_name[name] = hero

        items_by_id: dict[int, dict[str, Any]] = {}
        items_by_class: dict[str, dict[str, Any]] = {}
        active_items_by_id: dict[int, dict[str, Any]] = {}
        if isinstance(items_raw, list):
            for item in items_raw:
                if not isinstance(item, dict) or item.get("id") is None:
                    continue
                iid = int(item["id"])
                items_by_id[iid] = item
                cls_name = str(item.get("class_name") or "").strip()
                if cls_name:
                    items_by_class[cls_name] = item
                if _is_active_item(item):
                    active_items_by_id[iid] = item

        minimap_path: str | None = None
        minimap_dest = assets_dir / "minimap_midtown_mid.png"
        images = map_info.get("images", {}) if isinstance(map_info, dict) else {}
        minimap_url = (
            images.get("minimap")
            or images.get("mid")
            or images.get("plain")
        )
        if isinstance(minimap_url, str) and minimap_url.startswith(("http://", "https://")):
            try:
                downloaded = self._download_binary(
                    minimap_url,
                    minimap_dest,
                    force_refresh=force_refresh,
                )
                minimap_path = str(downloaded)
            except (DeadlockAPIError, requests.RequestException, OSError):
                minimap_path = str(minimap_dest) if minimap_dest.exists() else None
        elif minimap_dest.exists():
            minimap_path = str(minimap_dest)

        bundle: dict[str, Any] = {
            "heroes_by_id": heroes_by_id,
            "heroes_by_name": heroes_by_name,
            "items_by_id": items_by_id,
            "items_by_class": items_by_class,
            "active_items_by_id": active_items_by_id,
            "map_info": map_info if isinstance(map_info, dict) else {},
            "ranks_by_tier": ranks_by_tier,
            "minimap_path": minimap_path,
            "hero_icon_paths": self._scan_cached_hero_icons(),
            "hero_card_paths": self._scan_cached_hero_cards(),
            "item_icon_paths": self._scan_cached_item_icons(),
        }
        self._assets_mem_cache = bundle
        return bundle

    def _scan_cached_hero_icons(self) -> dict[int, str]:
        icons_dir = self.cache_dir / "assets" / "hero_icons"
        cached: dict[int, str] = {}
        if not icons_dir.exists():
            return cached
        for path in icons_dir.glob("hero_*.png"):
            stem = path.stem.removeprefix("hero_")
            if stem.isdigit() and path.stat().st_size > 0:
                cached[int(stem)] = str(path)
        return cached

    def get_hero_icon_path(
        self,
        hero_id: int,
        *,
        force_refresh: bool = False,
        timeout_s: float | None = None,
    ) -> Path | None:
        """Download and cache a hero's small PNG portrait icon cleanly."""
        hid = int(hero_id)
        dest = self.cache_dir / "assets" / "hero_icons" / f"hero_{hid}.png"
        if not force_refresh and dest.exists() and dest.stat().st_size > 0:
            return dest

        with self._assets_lock:
            cached_assets = self._assets_mem_cache
        assets = cached_assets if cached_assets is not None else self.get_assets()
        hero = assets["heroes_by_id"].get(hid)
        if not isinstance(hero, dict):
            return None
        images = hero.get("images")
        if not isinstance(images, dict):
            return None

        candidate_keys = (
            "icon_image_small",
            "minimap_image",
            "icon_hero_card",
            "top_bar_vertical_image",
        )
        icon_url: str | None = None
        for key in candidate_keys:
            url = images.get(key)
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                icon_url = url
                break
        if not icon_url:
            return None

        try:
            saved = self._download_binary(
                icon_url,
                dest,
                force_refresh=force_refresh,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError):
            return None

        with self._assets_lock:
            if self._assets_mem_cache is not None:
                self._assets_mem_cache.setdefault("hero_icon_paths", {})[hid] = str(saved)
        return saved

    def prefetch_hero_icons(self, hero_ids: Iterable[int]) -> dict[int, str]:
        """Cache icons for a set of hero IDs and return `{hero_id: path_str}`."""
        result: dict[int, str] = {}
        for hid in {int(h) for h in hero_ids if h is not None}:
            path = self.get_hero_icon_path(hid)
            if path is not None:
                result[hid] = str(path)
        return result

    def _scan_cached_hero_cards(self) -> dict[int, str]:
        cards_dir = self.cache_dir / "assets" / "hero_cards"
        cached: dict[int, str] = {}
        if not cards_dir.exists():
            return cached
        for path in cards_dir.glob("hero_card_*.png"):
            stem = path.stem.removeprefix("hero_card_")
            if stem.isdigit() and path.stat().st_size > 0:
                cached[int(stem)] = str(path)
        return cached

    def get_hero_card_path(
        self,
        hero_id: int,
        *,
        force_refresh: bool = False,
        timeout_s: float | None = None,
    ) -> Path | None:
        """Download and cache a hero's painted Top-Bar card PNG (`icon_hero_card`)."""
        hid = int(hero_id)
        dest = self.cache_dir / "assets" / "hero_cards" / f"hero_card_{hid}.png"
        if not force_refresh and dest.exists() and dest.stat().st_size > 0:
            return dest

        with self._assets_lock:
            cached_assets = self._assets_mem_cache
        assets = cached_assets if cached_assets is not None else self.get_assets()
        hero = assets["heroes_by_id"].get(hid)
        if not isinstance(hero, dict):
            return None
        images = hero.get("images")
        if not isinstance(images, dict):
            return None

        candidate_keys = (
            "icon_hero_card",
            "top_bar_vertical_image",
            "icon_image_small",
            "minimap_image",
        )
        card_url: str | None = None
        for key in candidate_keys:
            url = images.get(key)
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                card_url = url
                break
        if not card_url:
            return None

        try:
            saved = self._download_binary(
                card_url,
                dest,
                force_refresh=force_refresh,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError):
            return None

        with self._assets_lock:
            if self._assets_mem_cache is not None:
                self._assets_mem_cache.setdefault("hero_card_paths", {})[hid] = str(saved)
        return saved

    def prefetch_hero_cards(self, hero_ids: Iterable[int]) -> dict[int, str]:
        """Cache painted Top-Bar hero cards for a set of hero IDs and return `{hero_id: path_str}`."""
        result: dict[int, str] = {}
        for hid in {int(h) for h in hero_ids if h is not None}:
            path = self.get_hero_card_path(hid)
            if path is not None:
                result[hid] = str(path)
        return result

    def _scan_cached_item_icons(self) -> dict[int, str]:
        icons_dir = self.cache_dir / "assets" / "item_icons"
        cached: dict[int, str] = {}
        if not icons_dir.exists():
            return cached
        for path in icons_dir.glob("item_*.png"):
            stem = path.stem.removeprefix("item_")
            if stem.isdigit() and path.stat().st_size > 0:
                cached[int(stem)] = str(path)
        return cached

    def get_item_icon_path(
        self,
        item_id: int,
        *,
        force_refresh: bool = False,
        timeout_s: float | None = None,
    ) -> Path | None:
        """Download and cache an item's official Deadlock shop PNG icon."""
        iid = int(item_id)
        dest = self.cache_dir / "assets" / "item_icons" / f"item_{iid}.png"
        if not force_refresh and dest.exists() and dest.stat().st_size > 0:
            return dest

        with self._assets_lock:
            cached_assets = self._assets_mem_cache
        assets = cached_assets if cached_assets is not None else self.get_assets()
        item = assets["items_by_id"].get(iid)
        if not isinstance(item, dict):
            return None

        icon_url: str | None = None
        for key in ("shop_image", "image"):
            url = item.get(key)
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                icon_url = url
                break
        if not icon_url:
            return None

        try:
            saved = self._download_binary(
                icon_url,
                dest,
                force_refresh=force_refresh,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError):
            return None

        with self._assets_lock:
            if self._assets_mem_cache is not None:
                self._assets_mem_cache.setdefault("item_icon_paths", {})[iid] = str(saved)
        return saved

    def prefetch_item_icons(self, item_ids: Iterable[int]) -> dict[int, str]:
        """Cache official shop icons for a set of item IDs and return `{item_id: path_str}`."""
        result: dict[int, str] = {}
        for iid in {int(i) for i in item_ids if i is not None}:
            path = self.get_item_icon_path(iid)
            if path is not None:
                result[iid] = str(path)
        return result

    def get_hero_item_stats(
        self,
        hero_id: int,
        game_mode: int = 1,
        *,
        force_refresh: bool = False,
        max_age_s: float = 86400.0,
        timeout_s: float | None = None,
    ) -> dict[int, dict[str, Any]]:
        """Fetch empirical per-hero item pick/win/buy-time stats indexed by item_id."""
        hid = int(hero_id)
        gm = int(game_mode)
        gm_param = _GAME_MODE_API_NAMES.get(gm, "normal")
        cache_path = self.cache_dir / "analytics" / f"item_stats_hero_{hid}_{gm_param}.json"
        try:
            rows = self._cached_json(
                cache_path,
                "/v1/analytics/item-stats",
                params={"hero_id": hid, "game_mode": gm_param},
                force_refresh=force_refresh,
                max_age_s=max_age_s,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            return {}
        out: dict[int, dict[str, Any]] = {}
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("item_id") is not None:
                    out[int(row["item_id"])] = row
        return out

    def get_hero_item_wpa(
        self,
        hero_id: int,
        *,
        force_refresh: bool = False,
        max_age_s: float = 86400.0,
        timeout_s: float | None = None,
    ) -> dict[int, dict[str, Any]]:
        """Fetch per-hero item WPA stats only (skips unused build/counter endpoints for live HUD)."""
        hid = int(hero_id)
        cache_path = self.cache_dir / "analytics" / f"item_wpa_stats_{hid}.json"
        try:
            rows = self._cached_json(
                cache_path,
                "/v1/analytics/item-wpa-stats",
                params={"hero_ids": str(hid)},
                force_refresh=force_refresh,
                max_age_s=max_age_s,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            return {}
        out: dict[int, dict[str, Any]] = {}
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("item_id") is not None:
                    out[int(row["item_id"])] = row
        return out

    def peek_cached_hero_analytics(
        self,
        hero_id: int,
        game_mode: int = 1,
        *,
        max_age_s: float = 86400.0,
    ) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], bool]:
        """Read cached hero item stats & WPA strictly from local disk (zero network I/O).

        Returns `(item_stats_by_id, item_wpa_by_id, is_fresh)` where even slightly stale
        disk caches are returned immediately so live HUD rendering never blocks on HTTP.
        """
        hid = int(hero_id)
        gm_param = _GAME_MODE_API_NAMES.get(int(game_mode), "normal")
        analytics_dir = self.cache_dir / "analytics"
        stats_path = analytics_dir / f"item_stats_hero_{hid}_{gm_param}.json"
        wpa_path = analytics_dir / f"item_wpa_stats_{hid}.json"
        now = time.time()

        def _read_indexed(path: Path) -> tuple[dict[int, dict[str, Any]], bool]:
            if not path.is_file():
                return ({}, False)
            try:
                age = now - path.stat().st_mtime
                raw = _read_json(path)
            except (OSError, ValueError):
                return ({}, False)
            indexed: dict[int, dict[str, Any]] = {}
            if isinstance(raw, list):
                for row in raw:
                    if isinstance(row, dict) and row.get("item_id") is not None:
                        indexed[int(row["item_id"])] = row
            return (indexed, age <= max_age_s)

        item_stats, stats_fresh = _read_indexed(stats_path)
        item_wpa, wpa_fresh = _read_indexed(wpa_path)
        return (item_stats, item_wpa, stats_fresh and wpa_fresh)

    def get_latest_patch_timestamp(
        self,
        *,
        force_refresh: bool = False,
        max_age_s: float = 21600.0,
        timeout_s: float | None = 5.0,
    ) -> int | None:
        """Return Unix timestamp of the most recent major Deadlock patch from `/v1/patches/big-days`."""
        cache_path = self.cache_dir / "analytics" / "patch_big_days.json"
        try:
            days = self._cached_json(
                cache_path,
                "/v1/patches/big-days",
                force_refresh=force_refresh,
                max_age_s=max_age_s,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            if cache_path.is_file():
                try:
                    days = _read_json(cache_path)
                except (OSError, ValueError):
                    return None
            else:
                return None
        if not isinstance(days, list) or not days:
            return None
        parsed_ts: list[int] = []
        for raw_entry in days:
            s = str(raw_entry or "").strip()
            if not s:
                continue
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                parsed_ts.append(int(dt.timestamp()))
            except ValueError:
                continue
        if not parsed_ts:
            return None
        now_s = int(time.time())
        past_or_now = [ts for ts in parsed_ts if ts <= now_s + 86400]
        return max(past_or_now) if past_or_now else max(parsed_ts)

    def get_recent_patches(
        self,
        *,
        force_refresh: bool = False,
        max_age_s: float = 21600.0,
        timeout_s: float = 6.0,
    ) -> list[dict[str, Any]]:
        """Fetch recent official Deadlock patch notes metadata from `/v1/patches` (best-effort)."""
        cache_path = self.cache_dir / "analytics" / "patches_feed.json"
        try:
            raw = self._cached_json(
                cache_path,
                "/v1/patches",
                force_refresh=force_refresh,
                max_age_s=max_age_s,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            if cache_path.is_file():
                try:
                    raw = _read_json(cache_path)
                except (OSError, ValueError):
                    return []
            else:
                return []
        if not isinstance(raw, list):
            return []
        return [entry for entry in raw if isinstance(entry, dict)]

    def sync_with_latest_patch(
        self,
        *,
        force_check: bool = False,
        timeout_s: float = 8.0,
    ) -> dict[str, Any]:
        """Auto-detect new major Deadlock patches, refresh changed items/heroes/icons, and prune stale ML caches."""
        patch_ts = self.get_latest_patch_timestamp(
            force_refresh=force_check,
            timeout_s=min(5.0, float(timeout_s)),
        )
        patch_iso = (
            datetime.fromtimestamp(int(patch_ts), tz=timezone.utc).strftime("%Y-%m-%d")
            if patch_ts is not None
            else None
        )
        analytics_dir = self.cache_dir / "analytics"
        state_path = analytics_dir / "patch_sync_state.json"
        prev_state: dict[str, Any] = {}
        if state_path.is_file():
            try:
                loaded = _read_json(state_path)
                if isinstance(loaded, dict):
                    prev_state = loaded
            except (OSError, ValueError):
                prev_state = {}

        prev_patch_ts = prev_state.get("last_patch_ts")
        prev_item_urls: dict[str, str] = dict(prev_state.get("item_icon_urls") or {})
        prev_hero_urls: dict[str, str] = dict(prev_state.get("hero_card_urls") or {})
        patch_changed = bool(patch_ts is not None and prev_patch_ts != patch_ts)

        assets = self.get_assets(force_refresh=(patch_changed or force_check))
        items_by_id = assets.get("items_by_id") or {}
        heroes_by_id = assets.get("heroes_by_id") or {}

        cur_item_urls: dict[str, str] = {}
        cur_hero_urls: dict[str, str] = {}
        shop_item_count = 0
        refreshed_icons = 0

        for iid, item in items_by_id.items():
            if not isinstance(item, dict) or item.get("type") != "upgrade" or not bool(item.get("shopable", True)):
                continue
            if not bool(item.get("disabled")) and not (
                int(item.get("item_tier") or 0) == 5 and int(item.get("cost") or 0) == 9999
            ):
                shop_item_count += 1
            url = str(item.get("shop_image") or item.get("image") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            key = str(int(iid))
            cur_item_urls[key] = url
            icon_dest = self.cache_dir / "assets" / "item_icons" / f"item_{int(iid)}.png"
            url_changed = bool(prev_item_urls.get(key) and prev_item_urls.get(key) != url)
            if url_changed or ((patch_changed or force_check) and not icon_dest.is_file()):
                if self.get_item_icon_path(int(iid), force_refresh=url_changed, timeout_s=min(6.0, float(timeout_s))) is not None:
                    refreshed_icons += 1

        playable_count = 0
        for hid, hero in heroes_by_id.items():
            if not isinstance(hero, dict) or bool(hero.get("disabled")) or bool(hero.get("in_development")):
                continue
            if not bool(hero.get("player_selectable", True)):
                continue
            playable_count += 1
            images = hero.get("images") if isinstance(hero.get("images"), dict) else {}
            url = str(
                images.get("icon_hero_card")
                or images.get("top_bar_vertical_image")
                or images.get("icon_image_small")
                or ""
            ).strip()
            if not url.startswith(("http://", "https://")):
                continue
            key = str(int(hid))
            cur_hero_urls[key] = url
            card_dest = self.cache_dir / "assets" / "hero_cards" / f"hero_card_{int(hid)}.png"
            url_changed = bool(prev_hero_urls.get(key) and prev_hero_urls.get(key) != url)
            if url_changed or ((patch_changed or force_check) and not card_dest.is_file()):
                if self.get_hero_card_path(int(hid), force_refresh=url_changed, timeout_s=min(6.0, float(timeout_s))) is not None:
                    refreshed_icons += 1
                self.get_hero_icon_path(int(hid), force_refresh=url_changed, timeout_s=min(6.0, float(timeout_s)))

        pruned_models = 0
        if patch_ts is not None and analytics_dir.is_dir():
            for mp in analytics_dir.glob("hero_patch_model_*.json"):
                try:
                    mdata = _read_json(mp)
                    if isinstance(mdata, dict) and mdata.get("patch_ts") != patch_ts:
                        mp.unlink(missing_ok=True)
                        pruned_models += 1
                except (OSError, ValueError):
                    continue

        new_state = {
            "last_patch_ts": patch_ts,
            "last_patch_iso": patch_iso,
            "checked_at_ts": int(time.time()),
            "shop_item_count": shop_item_count,
            "playable_hero_count": playable_count,
            "item_icon_urls": cur_item_urls,
            "hero_card_urls": cur_hero_urls,
        }
        try:
            _atomic_write_json(state_path, new_state)
        except OSError:
            pass

        return {
            "patch_ts": patch_ts,
            "patch_iso": patch_iso,
            "patch_changed": patch_changed,
            "item_count": len(cur_item_urls),
            "shop_item_count": shop_item_count,
            "playable_hero_count": playable_count,
            "refreshed_icons": refreshed_icons,
            "pruned_models": pruned_models,
        }

    def peek_cached_hero_patch_model_data(
        self,
        hero_id: int,
        game_mode: int = 1,
        *,
        max_age_s: float = 86400.0,
    ) -> tuple[dict[str, Any], bool]:
        """Read compact per-hero current-patch ML model data strictly from disk (zero network I/O)."""
        hid = int(hero_id)
        gm_param = _GAME_MODE_API_NAMES.get(int(game_mode), "normal")
        model_path = self.cache_dir / "analytics" / f"hero_patch_model_{hid}_{gm_param}.json"
        if not model_path.is_file():
            return ({}, False)
        try:
            age = time.time() - model_path.stat().st_mtime
            raw = _read_json(model_path)
        except (OSError, ValueError):
            return ({}, False)
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return ({}, False)
        return (raw, age <= max_age_s)

    def get_hero_patch_model_data(
        self,
        hero_id: int,
        game_mode: int = 1,
        *,
        force_refresh: bool = False,
        max_age_s: float = 86400.0,
        timeout_s: float | None = 12.0,
    ) -> dict[str, Any]:
        """Build & disk-cache compact current-patch phase, synergy, and WPA training data for one hero.

        Aggregates millions of current-patch matches from:
        - `/v1/patches/big-days` (exact patch boundary `min_unix_timestamp`)
        - `/v1/analytics/item-stats` (`no_bucket` + `bucket=game_time_min` -> 6 compact time phases)
        - `/v1/analytics/item-permutation-stats` (`comb_size=2` -> top pair co-occurrence & winrates)
        - `/v1/analytics/item-wpa-stats` (capped to <= 60 days per API constraint)
        """
        hid = int(hero_id)
        gm = int(game_mode)
        gm_param = _GAME_MODE_API_NAMES.get(gm, "normal")
        model_path = self.cache_dir / "analytics" / f"hero_patch_model_{hid}_{gm_param}.json"

        if not force_refresh:
            cached, is_fresh = self.peek_cached_hero_patch_model_data(hid, gm, max_age_s=max_age_s)
            if cached and is_fresh:
                return cached

        eff_timeout = float(timeout_s) if timeout_s is not None else 12.0
        patch_ts = self.get_latest_patch_timestamp(timeout_s=min(5.0, eff_timeout))
        phase_bounds = [0, 6, 12, 18, 24, 32]
        n_phases = len(phase_bounds)

        def _phase_idx(minute_bucket: int) -> int:
            for idx in range(n_phases - 1, -1, -1):
                if minute_bucket >= phase_bounds[idx]:
                    return idx
            return 0

        def _fetch_patch_bundle(min_ts: int | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
            bp: dict[str, Any] = {"hero_id": hid, "game_mode": gm_param}
            if min_ts is not None and min_ts > 0:
                bp["min_unix_timestamp"] = int(min_ts)

            ov: list[dict[str, Any]] = []
            try:
                raw_ov = self._request_json(
                    "GET", "/v1/analytics/item-stats", params=bp, timeout_s=eff_timeout
                )
                if isinstance(raw_ov, list):
                    ov = [r for r in raw_ov if isinstance(r, dict) and r.get("item_id") is not None]
            except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
                ov = []

            mn: list[dict[str, Any]] = []
            try:
                mp = dict(bp)
                mp["bucket"] = "game_time_min"
                raw_min = self._request_json(
                    "GET", "/v1/analytics/item-stats", params=mp, timeout_s=eff_timeout
                )
                if isinstance(raw_min, list):
                    mn = [r for r in raw_min if isinstance(r, dict) and r.get("item_id") is not None]
            except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
                mn = []

            pm: list[dict[str, Any]] = []
            try:
                pp: dict[str, Any] = {
                    "hero_id": hid,
                    "comb_size": 2,
                    "game_mode": gm_param,
                    "min_matches": 100,
                }
                if min_ts is not None and min_ts > 0:
                    pp["min_unix_timestamp"] = int(min_ts)
                raw_perm = self._request_json(
                    "GET", "/v1/analytics/item-permutation-stats", params=pp, timeout_s=eff_timeout
                )
                if isinstance(raw_perm, list):
                    pm = [r for r in raw_perm if isinstance(r, dict)]
            except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
                pm = []

            return (ov, mn, pm)

        now_s = int(time.time())
        effective_min_ts = patch_ts
        overall_rows, minute_rows, perm_rows = _fetch_patch_bundle(effective_min_ts)

        # Patch-day guard: if a brand-new patch just dropped (< 5,000 item purchases recorded yet),
        # widen to a rolling 14-day window so we never cache a noisy/empty model for 24 hours.
        cur_sample_m = sum(int(r.get("matches") or 0) for r in overall_rows) or sum(
            int(r.get("matches") or 0) for r in minute_rows
        )
        fallback_14d = now_s - 14 * 86400
        if (
            effective_min_ts is not None
            and effective_min_ts > fallback_14d
            and cur_sample_m < 5000
        ):
            fb_ov, fb_mn, fb_pm = _fetch_patch_bundle(fallback_14d)
            fb_sample_m = sum(int(r.get("matches") or 0) for r in fb_ov) or sum(
                int(r.get("matches") or 0) for r in fb_mn
            )
            if fb_sample_m > cur_sample_m:
                overall_rows, minute_rows, perm_rows = fb_ov, fb_mn, fb_pm
                effective_min_ts = fallback_14d

        # 4. Patch WPA (API caps time range at 62 days -> clamp to [now-60d, now-1h])
        wpa_rows: list[dict[str, Any]] = []
        try:
            wpa_min_ts = max(int(effective_min_ts or 0), now_s - 60 * 86400)
            wpa_min_ts = min(wpa_min_ts, now_s - 3600)
            raw_wpa = self._request_json(
                "GET",
                "/v1/analytics/item-wpa-stats",
                params={"hero_ids": str(hid), "min_unix_timestamp": wpa_min_ts},
                timeout_s=eff_timeout,
            )
            if isinstance(raw_wpa, list):
                wpa_rows = [r for r in raw_wpa if isinstance(r, dict) and r.get("item_id") is not None]
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            wpa_rows = []

        if not overall_rows and not minute_rows and not wpa_rows:
            # Fall back to any stale disk model rather than overwriting with empty data
            stale, _ = self.peek_cached_hero_patch_model_data(hid, gm, max_age_s=1e12)
            return stale

        items_out: dict[str, dict[str, Any]] = {}
        phase_totals_m = [0] * n_phases
        phase_totals_w = [0] * n_phases

        for row in overall_rows:
            iid_str = str(int(row["item_id"]))
            matches = int(row.get("matches") or 0)
            wins = int(row.get("wins") or 0)
            sold = int(row.get("sold") or 0)
            items_out[iid_str] = {
                "matches": matches,
                "wins": wins,
                "sold": sold,
                "avg_buy_time_s": round(float(row.get("avg_buy_time_s") or 0.0), 1),
                "avg_sell_time_s": round(float(row.get("avg_sell_time_s") or 0.0), 1),
                "phases": [[0, 0] for _ in range(n_phases)],
            }

        for row in minute_rows:
            iid_str = str(int(row["item_id"]))
            try:
                mb = int(row.get("bucket") or 0)
            except (TypeError, ValueError):
                continue
            p_idx = _phase_idx(mb)
            m = int(row.get("matches") or 0)
            w = int(row.get("wins") or 0)
            if m <= 0:
                continue
            entry = items_out.setdefault(
                iid_str,
                {
                    "matches": 0,
                    "wins": 0,
                    "sold": 0,
                    "avg_buy_time_s": 0.0,
                    "avg_sell_time_s": 0.0,
                    "phases": [[0, 0] for _ in range(n_phases)],
                },
            )
            entry["phases"][p_idx][0] += m
            entry["phases"][p_idx][1] += w
            phase_totals_m[p_idx] += m
            phase_totals_w[p_idx] += w

        # Backfill overall matches/wins if overall query failed but minute rows succeeded
        for entry in items_out.values():
            if entry["matches"] <= 0:
                entry["matches"] = sum(p[0] for p in entry["phases"])
                entry["wins"] = sum(p[1] for p in entry["phases"])

        # Compact pairwise co-occurrence index: keep top 16 highest-sample partners per item
        pair_lists: dict[str, list[list[int]]] = {}
        for row in perm_rows:
            iids = row.get("item_ids")
            if not isinstance(iids, list) or len(iids) != 2:
                continue
            try:
                a, b = int(iids[0]), int(iids[1])
            except (TypeError, ValueError):
                continue
            if a == b:
                continue
            m = int(row.get("matches") or 0)
            w = int(row.get("wins") or 0)
            if m <= 0:
                continue
            pair_lists.setdefault(str(a), []).append([b, m, w])
            pair_lists.setdefault(str(b), []).append([a, m, w])

        pairs_out: dict[str, list[list[int]]] = {}
        for k, plist in pair_lists.items():
            plist.sort(key=lambda t: t[1], reverse=True)
            pairs_out[k] = plist[:16]

        wpa_out: dict[str, dict[str, Any]] = {}
        for row in wpa_rows:
            iid_str = str(int(row["item_id"]))
            if row.get("wpa") is None:
                continue
            try:
                wpa_val = round(float(row["wpa"]), 4)
                se_val = round(float(row.get("standard_error") or 0.5), 4)
                purchases = int(row.get("purchases") or 0)
            except (TypeError, ValueError):
                continue
            wpa_out[iid_str] = {
                "wpa": wpa_val,
                "standard_error": se_val,
                "purchases": purchases,
            }

        total_m = sum(int(e["matches"]) for e in items_out.values())
        total_w = sum(int(e["wins"]) for e in items_out.values())
        base_wr = round(total_w / total_m, 5) if total_m > 0 else 0.50

        payload: dict[str, Any] = {
            "version": 1,
            "hero_id": hid,
            "game_mode": gm,
            "patch_ts": patch_ts,
            "total_item_purchases": total_m,
            "base_win_rate": base_wr,
            "phase_bounds": phase_bounds,
            "phase_totals": [[phase_totals_m[i], phase_totals_w[i]] for i in range(n_phases)],
            "items": items_out,
            "pairs": pairs_out,
            "wpa": wpa_out,
        }
        try:
            _atomic_write_json(model_path, payload)
        except OSError:
            pass
        return payload

    def get_patch_analytics(
        self,
        hero_id: int,
        game_mode: int = 1,
        *,
        force_refresh: bool = False,
        max_age_s: float = 3600.0,
    ) -> dict[str, Any]:
        """Fetch patch build, item WPA, and hero counter stats; never crashes on non-200."""
        hid = int(hero_id)
        gm = int(game_mode)
        gm_param = _GAME_MODE_API_NAMES.get(gm, "normal")
        analytics_dir = self.cache_dir / "analytics"
        errors: dict[str, str] = {}

        def _safe_fetch(
            cache_file: Path,
            endpoint: str,
            params: dict[str, Any] | None = None,
            *,
            label: str,
        ) -> Any:
            try:
                return self._cached_json(
                    cache_file,
                    endpoint,
                    params=params,
                    force_refresh=force_refresh,
                    max_age_s=max_age_s,
                )
            except (DeadlockAPIError, requests.RequestException, OSError, ValueError) as exc:
                errors[label] = str(exc)
                return []

        build_stats = _safe_fetch(
            analytics_dir / f"hero_build_stats_{hid}_{gm_param}.json",
            f"/v1/analytics/hero-build-stats/{hid}",
            params={"game_mode": gm_param},
            label="hero_build_stats",
        )
        if not isinstance(build_stats, list):
            build_stats = []

        item_wpa_raw = _safe_fetch(
            analytics_dir / f"item_wpa_stats_{hid}.json",
            "/v1/analytics/item-wpa-stats",
            params={"hero_ids": str(hid)},
            label="item_wpa_stats",
        )
        if not isinstance(item_wpa_raw, list):
            item_wpa_raw = []
        item_wpa_by_id: dict[int, dict[str, Any]] = {}
        for entry in item_wpa_raw:
            if isinstance(entry, dict) and entry.get("item_id") is not None:
                item_wpa_by_id[int(entry["item_id"])] = entry

        counters_raw = _safe_fetch(
            analytics_dir / f"hero_counter_stats_{gm_param}.json",
            "/v1/analytics/hero-counter-stats",
            params={"game_mode": gm_param},
            label="hero_counter_stats",
        )
        hero_counters: list[dict[str, Any]] = []
        hero_counters_by_enemy_id: dict[int, dict[str, Any]] = {}
        if isinstance(counters_raw, list):
            for row in counters_raw:
                if not isinstance(row, dict):
                    continue
                if row.get("hero_id") == hid:
                    hero_counters.append(row)
                    enemy_id = row.get("enemy_hero_id")
                    if enemy_id is not None:
                        hero_counters_by_enemy_id[int(enemy_id)] = row

        return {
            "hero_id": hid,
            "game_mode": gm,
            "game_mode_param": gm_param,
            "hero_build_stats": build_stats,
            "item_wpa_stats": item_wpa_raw,
            "item_wpa_by_id": item_wpa_by_id,
            "hero_counter_stats": hero_counters,
            "hero_counters_by_enemy_id": hero_counters_by_enemy_id,
            "errors": errors,
        }

    def get_player_ranks(
        self,
        account_ids: Iterable[int],
        *,
        force_refresh: bool = False,
        max_age_s: float = 3600.0,
    ) -> dict[int, dict[str, Any]]:
        """Fetch current ranked badge records for a batch of Steam account IDs."""
        clean_ids = sorted({int(a) for a in account_ids if a is not None and int(a) > 0})
        if not clean_ids:
            return {}
        csv_ids = ",".join(str(a) for a in clean_ids)
        digest = hashlib.sha256(csv_ids.encode("utf-8")).hexdigest()[:16]
        cache_path = self.cache_dir / "ranks" / f"players_rank_{digest}.json"
        try:
            raw = self._cached_json(
                cache_path,
                "/v1/players/rank",
                params={"account_ids": csv_ids},
                force_refresh=force_refresh,
                max_age_s=max_age_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            return {}
        out: dict[int, dict[str, Any]] = {}
        if isinstance(raw, list):
            for row in raw:
                if isinstance(row, dict) and row.get("account_id") is not None:
                    out[int(row["account_id"])] = row
        return out

    def search_steam_players(
        self,
        query: str,
        *,
        limit: int = 10,
        force_refresh: bool = False,
        max_age_s: float = 3600.0,
    ) -> list[dict[str, Any]]:
        """Search Deadlock players by Steam handle/persona name."""
        q = str(query or "").strip()
        if not q:
            return []
        digest = hashlib.sha256(f"{q.lower()}:{int(limit)}".encode("utf-8")).hexdigest()[:16]
        cache_path = self.cache_dir / "steam" / f"search_{digest}.json"
        raw = self._cached_json(
            cache_path,
            "/v1/players/steam-search",
            params={"search_query": q, "limit": int(limit)},
            force_refresh=force_refresh,
            max_age_s=max_age_s,
        )
        return raw if isinstance(raw, list) else []

    def get_steam_profiles(
        self,
        account_ids: Iterable[int],
        *,
        force_refresh: bool = False,
        max_age_s: float = 86400.0,
        timeout_s: float | None = None,
    ) -> dict[int, dict[str, Any]]:
        """Fetch Steam persona profiles for a batch of 32-bit account IDs."""
        clean_ids = sorted({int(a) for a in account_ids if a is not None and int(a) > 0})
        if not clean_ids:
            return {}
        csv_ids = ",".join(str(a) for a in clean_ids)
        digest = hashlib.sha256(csv_ids.encode("utf-8")).hexdigest()[:16]
        cache_path = self.cache_dir / "steam" / f"profiles_{digest}.json"
        try:
            raw = self._cached_json(
                cache_path,
                "/v1/players/steam",
                params={"account_ids": csv_ids},
                force_refresh=force_refresh,
                max_age_s=max_age_s,
                timeout_s=timeout_s,
            )
        except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
            return {}
        out: dict[int, dict[str, Any]] = {}
        if isinstance(raw, list):
            for row in raw:
                if isinstance(row, dict) and row.get("account_id") is not None:
                    out[int(row["account_id"])] = row
        return out

    def peek_cached_steam_profiles(
        self,
        account_ids: Iterable[int],
        *,
        max_age_s: float = 86400.0,
    ) -> tuple[dict[int, dict[str, Any]], bool]:
        """Read cached Steam persona profiles strictly from local disk (zero network I/O)."""
        clean_ids = sorted({int(a) for a in account_ids if a is not None and int(a) > 0})
        if not clean_ids:
            return ({}, True)
        csv_ids = ",".join(str(a) for a in clean_ids)
        digest = hashlib.sha256(csv_ids.encode("utf-8")).hexdigest()[:16]
        cache_path = self.cache_dir / "steam" / f"profiles_{digest}.json"
        if not cache_path.is_file():
            return ({}, False)
        try:
            age = time.time() - cache_path.stat().st_mtime
            raw = _read_json(cache_path)
        except (OSError, ValueError):
            return ({}, False)
        out: dict[int, dict[str, Any]] = {}
        if isinstance(raw, list):
            for row in raw:
                if isinstance(row, dict) and row.get("account_id") is not None:
                    out[int(row["account_id"])] = row
        return (out, age <= max_age_s)

    def resolve_account(
        self,
        account_or_name: int | str,
        *,
        force_refresh: bool = False,
    ) -> tuple[int, str | None]:
        """Resolve an account ID, SteamID64, Steam profile URL, or handle into `(account_id, personaname)`."""
        aid, query, is_vanity_url = parse_steam_account_input(account_or_name)
        if aid is not None:
            profiles = self.get_steam_profiles([aid], force_refresh=force_refresh)
            pname = (profiles.get(aid) or {}).get("personaname")
            return (aid, str(pname) if pname else None)

        assert query is not None
        matches = self.search_steam_players(query, limit=25, force_refresh=force_refresh)
        valid = [m for m in matches if isinstance(m, dict) and m.get("account_id") is not None]
        if not valid:
            raise ValueError(f"No Deadlock/Steam player found matching '{account_or_name}'.")

        q_low = query.lower()

        def _score(entry: dict[str, Any]) -> tuple[int, int]:
            pname = str(entry.get("personaname") or "").strip().lower()
            purl = str(entry.get("profileurl") or "").strip().lower().rstrip("/")
            vanity_slug = ""
            if "/id/" in purl:
                vanity_slug = purl.split("/id/", 1)[1].split("/", 1)[0]
            if vanity_slug == q_low:
                exact = 4
            elif pname == q_low:
                exact = 3
            elif not is_vanity_url and pname and (pname in q_low or q_low in pname):
                exact = 2
            elif vanity_slug and (vanity_slug in q_low or q_low in vanity_slug):
                exact = 1
            else:
                exact = 0
            recent = int(entry.get("matches_played_last_30d") or 0)
            return (exact, recent)

        best = max(valid, key=_score)
        aid = int(best["account_id"])
        pname = str(best.get("personaname") or query)
        return (aid, pname)

    def get_hero_rank_benchmarks(
        self,
        hero_id: int,
        *,
        game_mode: int = 1,
        min_badge: int | None = None,
        max_badge: int | None = None,
        duration_s: float | None = None,
        force_refresh: bool = False,
        max_age_s: float = 3600.0,
    ) -> dict[str, Any]:
        """Fetch duration-matched, rank-bracket hero benchmark averages from `/v1/analytics/hero-stats`."""
        hid = int(hero_id)
        gm = int(game_mode)
        gm_param = _GAME_MODE_API_NAMES.get(gm, "normal")
        analytics_dir = self.cache_dir / "analytics"

        def _query_hero_stats(
            min_b: int | None,
            max_b: int | None,
            min_dur: int | None,
            max_dur: int | None,
        ) -> dict[str, Any] | None:
            params: dict[str, Any] = {"game_mode": gm_param}
            if min_b is not None and min_b > 0:
                params["min_average_badge"] = int(min_b)
            if max_b is not None and max_b > 0:
                params["max_average_badge"] = int(max_b)
            if min_dur is not None and min_dur > 0:
                params["min_duration_s"] = int(min_dur)
            if max_dur is not None and max_dur > 0:
                params["max_duration_s"] = int(max_dur)

            key_parts = [
                gm_param,
                f"b{min_b or 0}-{max_b or 0}",
                f"d{min_dur or 0}-{max_dur or 0}",
            ]
            cache_path = analytics_dir / f"hero_stats_{'_'.join(key_parts)}.json"
            try:
                rows = self._cached_json(
                    cache_path,
                    "/v1/analytics/hero-stats",
                    params=params,
                    force_refresh=force_refresh,
                    max_age_s=max_age_s,
                )
            except (DeadlockAPIError, requests.RequestException, OSError, ValueError):
                return None
            if not isinstance(rows, list):
                return None
            for row in rows:
                if isinstance(row, dict) and row.get("hero_id") is not None and int(row["hero_id"]) == hid:
                    return row
            return None

        dur_window: tuple[int, int] | None = None
        if duration_s is not None and float(duration_s) > 0:
            raw_min = max(300, int(round((float(duration_s) * 0.85) / 60.0) * 60))
            raw_max = max(raw_min + 120, int(round((float(duration_s) * 1.15) / 60.0) * 60))
            dur_window = (raw_min, min(7000, raw_max))

        row = None
        used_dur_window = dur_window
        used_min_badge = min_badge
        used_max_badge = max_badge

        if dur_window is not None:
            cand = _query_hero_stats(min_badge, max_badge, dur_window[0], dur_window[1])
            if cand is not None and int(cand.get("matches") or 0) >= 200:
                row = cand

        if row is None:
            used_dur_window = None
            cand = _query_hero_stats(min_badge, max_badge, None, None)
            if cand is not None and int(cand.get("matches") or 0) >= 50:
                row = cand

        if row is None and (min_badge is not None or max_badge is not None):
            used_min_badge = None
            used_max_badge = None
            used_dur_window = dur_window
            cand = _query_hero_stats(
                None,
                None,
                dur_window[0] if dur_window else None,
                dur_window[1] if dur_window else None,
            )
            if cand is not None and int(cand.get("matches") or 0) >= 50:
                row = cand
            else:
                used_dur_window = None
                row = _query_hero_stats(None, None, None, None)

        if not row or int(row.get("matches") or 0) <= 0:
            return {}

        matches = int(row.get("matches") or 0)
        wins = int(row.get("wins") or 0)
        total_k = float(row.get("total_kills") or 0.0)
        total_d = float(row.get("total_deaths") or 0.0)
        total_a = float(row.get("total_assists") or 0.0)
        shots_hit = float(row.get("total_shots_hit") or 0.0)
        shots_missed = float(row.get("total_shots_missed") or 0.0)

        return {
            "hero_id": hid,
            "game_mode": gm,
            "game_mode_param": gm_param,
            "matches": matches,
            "winrate_pct": round(wins * 100.0 / matches, 1),
            "avg_kills": round(total_k / matches, 2),
            "avg_deaths": round(total_d / matches, 2),
            "avg_assists": round(total_a / matches, 2),
            "avg_kda": round((total_k + total_a) / max(1.0, total_d), 2),
            "avg_net_worth": round(float(row.get("total_net_worth") or 0.0) / matches, 1),
            "avg_last_hits": round(float(row.get("total_last_hits") or 0.0) / matches, 1),
            "avg_denies": round(float(row.get("total_denies") or 0.0) / matches, 1),
            "avg_player_damage": round(float(row.get("total_player_damage") or 0.0) / matches, 1),
            "avg_boss_damage": round(float(row.get("total_boss_damage") or 0.0) / matches, 1),
            "avg_accuracy_pct": round(
                shots_hit * 100.0 / max(1.0, shots_hit + shots_missed), 1
            ),
            "min_badge": used_min_badge,
            "max_badge": used_max_badge,
            "duration_window_s": list(used_dur_window) if used_dur_window else None,
        }

    def get_demo_schema(
        self,
        match_id: int,
        *,
        force_refresh: bool = False,
    ) -> dict[str, dict[str, str]]:
        """Fetch demo entity/event table schemas as `{table_name: {col_name: data_type}}`."""
        mid = int(match_id)
        cache_path = self.cache_dir / "matches" / f"match_{mid}_demo_schema.json"
        raw = self._cached_json(
            cache_path,
            "/v1/matches/demo/schema",
            params={"match_id": mid},
            force_refresh=force_refresh,
        )
        return self._normalize_demo_schema(raw)

    @staticmethod
    def _normalize_demo_schema(raw: Any) -> dict[str, dict[str, str]]:
        schema: dict[str, dict[str, str]] = {}
        if isinstance(raw, dict) and isinstance(raw.get("tables"), list):
            for table in raw["tables"]:
                if not isinstance(table, dict):
                    continue
                tname = table.get("name")
                cols = table.get("columns")
                if not isinstance(tname, str) or not isinstance(cols, list):
                    continue
                schema[tname] = {
                    str(col["name"]): str(col.get("data_type", ""))
                    for col in cols
                    if isinstance(col, dict) and "name" in col
                }
            return schema
        if isinstance(raw, dict):
            for tname, cols in raw.items():
                if isinstance(cols, dict):
                    schema[str(tname)] = {str(k): str(v) for k, v in cols.items()}
            return schema
        raise DeadlockAPIError(f"Unexpected demo schema response format: {type(raw).__name__}")

    def run_demo_queries(
        self,
        match_id: int,
        queries: list[str],
        poll_interval_s: float = 2.0,
        timeout_s: float = 240.0,
        *,
        force_refresh: bool = False,
    ) -> tuple[list[list[dict[str, Any]]], int]:
        """Execute a batched SQL query over a match demo, caching Parquet results locally.

        Returns `(results_per_query, cost_units)`. Cached replays return `cost_units = 0`.
        """
        mid = int(match_id)
        query_list = [str(q) for q in queries]
        if not query_list:
            return ([], 0)
        if len(query_list) > MAX_DEMO_BATCH_QUERIES:
            raise ValueError(
                f"Demo query batch exceeds maximum of {MAX_DEMO_BATCH_QUERIES} queries "
                f"(got {len(query_list)})"
            )

        qhash = _query_batch_hash(mid, query_list)
        manifest_path = self.cache_dir / "demo_queries" / f"{mid}_{qhash}.json"
        parquet_dir = self.cache_dir / "demo_parquet"

        if not force_refresh and manifest_path.exists():
            try:
                manifest = _read_json(manifest_path)
                rel_files = manifest.get("parquet_files", [])
                if (
                    isinstance(rel_files, list)
                    and len(rel_files) == len(query_list)
                    and all((parquet_dir / name).exists() for name in rel_files)
                ):
                    cached_rows = [_read_parquet_rows(parquet_dir / name) for name in rel_files]
                    return (cached_rows, 0)
            except Exception:
                pass

        submit_payload = {
            "match_id": mid,
            "format": "parquet",
            "queries": query_list,
        }
        job_data = self._request_json(
            "POST",
            "/v1/matches/demo/query",
            json_body=submit_payload,
            error_cls=DemoQueryError,
        )
        if not isinstance(job_data, dict) or not job_data.get("job_id"):
            raise DemoQueryError(f"Invalid demo query submission response: {job_data}")

        job_id = str(job_data["job_id"])
        status_data: dict[str, Any] = job_data
        status = str(status_data.get("status") or "queued")
        deadline = time.monotonic() + float(timeout_s)

        # POST /v1/matches/demo/query returns only {"job_id", "status"} even when
        # deduplicating to an already-finished job, so fetch the status payload once
        # immediately if status is already "done" without result URLs.
        if (
            status == "done"
            and not status_data.get("result_urls")
            and not status_data.get("result_url")
        ):
            status_data = self._request_json(
                "GET",
                f"/v1/matches/demo/query/{job_id}",
                error_cls=DemoQueryError,
            )
            if not isinstance(status_data, dict):
                raise DemoQueryError(f"Invalid demo query status response: {status_data}")
            status = str(status_data.get("status") or "")

        while status not in ("done", "failed"):
            if time.monotonic() >= deadline:
                raise DemoQueryError(
                    f"Demo query job {job_id} for match {mid} timed out after {timeout_s}s "
                    f"(last status: {status})"
                )
            if poll_interval_s > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DemoQueryError(
                        f"Demo query job {job_id} for match {mid} timed out after {timeout_s}s"
                    )
                time.sleep(min(float(poll_interval_s), remaining))
            status_data = self._request_json(
                "GET",
                f"/v1/matches/demo/query/{job_id}",
                error_cls=DemoQueryError,
            )
            if not isinstance(status_data, dict):
                raise DemoQueryError(f"Invalid demo query status response: {status_data}")
            status = str(status_data.get("status") or "")

        if status == "failed":
            err_msg = status_data.get("error") or status_data
            raise DemoQueryError(f"Demo query job {job_id} failed: {err_msg}")

        result_urls = status_data.get("result_urls")
        if not isinstance(result_urls, list) or not result_urls:
            single_url = status_data.get("result_url")
            result_urls = [single_url] if isinstance(single_url, str) and single_url else []

        if len(result_urls) != len(query_list):
            raise DemoQueryError(
                f"Demo query job {job_id} returned {len(result_urls)} result URLs "
                f"for {len(query_list)} queries"
            )

        cost_units = int(status_data.get("cost_units") or 0)
        parquet_filenames: list[str] = []
        results: list[list[dict[str, Any]]] = []

        for idx, url in enumerate(result_urls):
            if not isinstance(url, str) or not url:
                raise DemoQueryError(f"Demo query job {job_id} missing URL at index {idx}")
            filename = f"{job_id}-{idx}.parquet"
            local_path = parquet_dir / filename
            self._download_binary(url, local_path, force_refresh=True)
            parquet_filenames.append(filename)
            results.append(_read_parquet_rows(local_path))

        _atomic_write_json(
            manifest_path,
            {
                "match_id": mid,
                "job_id": job_id,
                "query_hash": qhash,
                "cost_units": cost_units,
                "parquet_files": parquet_filenames,
                "queries": query_list,
            },
        )
        return (results, cost_units)
