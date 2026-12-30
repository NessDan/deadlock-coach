"""100% local Steam client & Deadlock keybind auto-discovery.

Reads the currently logged-in Steam user's account ID, live display name(s), and
Deadlock shop-tab keybinds directly from local Steam metadata (Windows Registry +
`localconfig.vdf` / `loginusers.vdf` / `citadelkeys_personal.lst`) with zero user
configuration, zero network calls, and graceful fallbacks when Steam is absent.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
from typing import Any

from deadlock.contracts import steam64_to_account

DEADLOCK_APP_ID = 1422450

_DEFAULT_SHOP_TAB_META: dict[str, tuple[str, str]] = {
    "weapon": ("ORANGE", ""),
    "spirit": ("PURPLE", ""),
    "vitality": ("GREEN", ""),
}

_LOGINUSER_BLOCK_RE = re.compile(r'"(7656\d{13})"\s*\{([^\}]*)\}')
_VDF_KV_RE = re.compile(r'"([^"]+)"\s+"([^"]*)"')
_QUOTED_STR_RE = re.compile(r'"([^"]*)"')
_FRIENDS_HEADER_RE = re.compile(r'"friends"\s*\{', re.IGNORECASE)


@dataclass(frozen=True)
class LocalSteamIdentity:
    """Locally discovered Steam account & display names (never requires user input)."""

    account_id: int | None = None
    persona_names: frozenset[str] = frozenset()
    steam_path: Path | None = None


def _read_windows_steam_registry() -> tuple[Path | None, int | None, str]:
    """Read `(steam_path, active_account_id, last_game_name)` from HKCU Steam keys."""
    if sys.platform != "win32":
        return (None, None, "")
    try:
        import winreg
    except ImportError:
        return (None, None, "")

    steam_path: Path | None = None
    active_user: int | None = None
    last_game_name = ""

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            for val_name in ("SteamPath", "SteamExe"):
                try:
                    raw = str(winreg.QueryValueEx(key, val_name)[0] or "").strip()
                except OSError:
                    continue
                if raw:
                    cand = Path(raw)
                    if val_name == "SteamExe":
                        cand = cand.parent
                    steam_path = cand
                    break
            try:
                last_game_name = str(winreg.QueryValueEx(key, "LastGameNameUsed")[0] or "").strip()
            except OSError:
                last_game_name = ""
    except OSError:
        pass

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as akey:
            raw_uid = int(winreg.QueryValueEx(akey, "ActiveUser")[0])
            if 0 < raw_uid < 0xFFFFFFFF:
                active_user = raw_uid
    except (OSError, TypeError, ValueError):
        active_user = None

    return (steam_path, active_user, last_game_name)


def _default_steam_candidate_paths() -> list[Path]:
    home = Path.home()
    cands: list[Path] = []
    if sys.platform == "win32":
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        cands.extend([Path(pf86) / "Steam", Path(pf) / "Steam"])
    elif sys.platform == "darwin":
        cands.append(home / "Library" / "Application Support" / "Steam")
    else:
        cands.extend([home / ".local" / "share" / "Steam", home / ".steam" / "steam"])
    return cands


def _parse_loginusers_vdf(vdf_path: Path) -> list[dict[str, Any]]:
    """Parse Steam `config/loginusers.vdf` user entries safely."""
    if not vdf_path.is_file():
        return []
    try:
        txt = vdf_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    users: list[dict[str, Any]] = []
    for m in _LOGINUSER_BLOCK_RE.finditer(txt):
        try:
            acct_id = steam64_to_account(int(m.group(1)))
        except ValueError:
            continue
        body = m.group(2)
        persona_name = ""
        most_recent = False
        timestamp = 0
        for km in _VDF_KV_RE.finditer(body):
            k_low = km.group(1).strip().lower()
            v_str = km.group(2).strip()
            if k_low == "personaname":
                persona_name = v_str
            elif k_low == "mostrecent":
                most_recent = v_str == "1"
            elif k_low == "timestamp":
                try:
                    timestamp = int(v_str)
                except ValueError:
                    timestamp = 0
        users.append(
            {
                "account_id": acct_id,
                "persona_name": persona_name,
                "most_recent": most_recent,
                "timestamp": timestamp,
            }
        )
    return users


def _parse_localconfig_self_personas(vdf_path: Path, account_id: int) -> set[str]:
    """Extract only the local player's own display name(s) from `localconfig.vdf`.

    Strictly scopes to the top-level `"PersonaName"` inside `"friends"` and the
    user's own `"<account_id>"` sub-block so Steam friends' names are never read.
    """
    if not vdf_path.is_file():
        return set()
    try:
        txt = vdf_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()

    m_friends = _FRIENDS_HEADER_RE.search(txt)
    if not m_friends:
        return set()

    target_id_str = str(int(account_id))
    found: set[str] = set()
    depth = 1
    pending_section: str | None = None
    in_self_block = False

    tail = txt[m_friends.end() :]
    for raw_line in tail.splitlines():
        parts = _QUOTED_STR_RE.findall(raw_line)
        if depth == 1:
            if len(parts) == 2 and parts[0].strip().lower() == "personaname":
                val = parts[1].strip()
                if val:
                    found.add(val)
            elif len(parts) == 1:
                pending_section = parts[0].strip()
        elif depth == 2 and in_self_block:
            if len(parts) == 2 and parts[0].strip().lower() == "name":
                val = parts[1].strip()
                if val:
                    found.add(val)

        # Track structural braces outside quoted strings so symbols inside usernames never confuse depth
        unquoted = _QUOTED_STR_RE.sub("", raw_line)
        for ch in unquoted:
            if ch == "{":
                depth += 1
                if depth == 2:
                    in_self_block = pending_section == target_id_str
                pending_section = None
            elif ch == "}":
                depth -= 1
                if depth < 2:
                    in_self_block = False
                if depth <= 0:
                    return found
    return found


def discover_local_steam_identity(
    *,
    account_id_override: int | None = None,
    steam_path_override: Path | None = None,
) -> LocalSteamIdentity:
    """Auto-discover the active local Steam account ID and persona name(s)."""
    reg_path: Path | None = None
    reg_active_user: int | None = None
    reg_last_name = ""

    if steam_path_override is not None:
        steam_path: Path | None = Path(steam_path_override)
    else:
        reg_path, reg_active_user, reg_last_name = _read_windows_steam_registry()
        steam_path = reg_path
        if steam_path is None or not steam_path.is_dir():
            steam_path = None
            for cand in _default_steam_candidate_paths():
                if cand.is_dir():
                    steam_path = cand
                    break

    valid_steam_path = steam_path if (steam_path is not None and steam_path.is_dir()) else None
    login_users = (
        _parse_loginusers_vdf(valid_steam_path / "config" / "loginusers.vdf")
        if valid_steam_path is not None
        else []
    )

    account_id: int | None = None
    if account_id_override is not None and int(account_id_override) > 0:
        account_id = int(account_id_override)
    elif reg_active_user is not None and reg_active_user > 0:
        account_id = int(reg_active_user)
    elif login_users:
        most_recent = [u for u in login_users if u.get("most_recent")]
        chosen = (
            max(most_recent, key=lambda u: int(u.get("timestamp") or 0))
            if most_recent
            else max(login_users, key=lambda u: int(u.get("timestamp") or 0))
        )
        account_id = int(chosen["account_id"])

    raw_names: set[str] = set()
    if valid_steam_path is not None and account_id is not None:
        lcfg_path = valid_steam_path / "userdata" / str(account_id) / "config" / "localconfig.vdf"
        raw_names.update(_parse_localconfig_self_personas(lcfg_path, account_id))
        for u in login_users:
            if int(u["account_id"]) == account_id and u.get("persona_name"):
                raw_names.add(str(u["persona_name"]))

    if reg_last_name and (
        account_id_override is None
        or (reg_active_user is not None and account_id == reg_active_user)
    ):
        raw_names.add(reg_last_name)

    personas = frozenset(
        name.strip().lower()
        for name in raw_names
        if len(name.strip()) >= 2
    )
    return LocalSteamIdentity(
        account_id=account_id,
        persona_names=personas,
        steam_path=valid_steam_path,
    )


def _format_deadlock_key_label(raw_key: str) -> str:
    cleaned = str(raw_key or "").strip()
    if not cleaned or cleaned.upper() == "NONE":
        return ""
    if cleaned.upper().startswith("KEY_"):
        cleaned = cleaned[4:]
    return cleaned.upper()


def discover_shop_tab_meta(
    *,
    steam_path: Path | None = None,
    account_id: int | None = None,
) -> dict[str, tuple[str, str]]:
    """Read the active user's Deadlock shop-tab keybinds from Steam userdata, or defaults."""
    meta = dict(_DEFAULT_SHOP_TAB_META)
    if steam_path is None or account_id is None:
        return meta

    key_file = (
        Path(steam_path)
        / "userdata"
        / str(int(account_id))
        / str(DEADLOCK_APP_ID)
        / "remote"
        / "cfg"
        / "citadelkeys_personal.lst"
    )
    if not key_file.is_file():
        return meta

    try:
        txt = key_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return meta

    action_map = (
        ("weapon", "ShopTabWeapon", "ORANGE"),
        ("spirit", "ShopTabSpirit", "PURPLE"),
        ("vitality", "ShopTabVitality", "GREEN"),
    )
    for slot_type, action_name, color_label in action_map:
        m = re.search(rf'"{re.escape(action_name)}"\s*\{{([^\}}]*)\}}', txt, re.IGNORECASE)
        if not m:
            continue
        body = m.group(1)
        keys: dict[str, str] = {}
        for km in _VDF_KV_RE.finditer(body):
            keys[km.group(1).strip().lower()] = km.group(2).strip()
        k1 = _format_deadlock_key_label(keys.get("key", ""))
        k2 = _format_deadlock_key_label(keys.get("key2", ""))
        meta[slot_type] = (color_label, k1 or k2)

    return meta
