"""Shared constants, coordinate/entity helpers, and forensics data contracts."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
import json
from typing import Any

DEFAULT_ACCOUNT_ID: int = 0
STEAM_ID64_BASE: int = 76561197960265728
MIDTOWN_MAP_RADIUS: float = 10752.0
DEMO_TICK_RATE: float = 64.0


def account_to_steam64(account_id: int) -> int:
    """Convert a 32-bit Steam account ID to a 64-bit SteamID64."""
    return STEAM_ID64_BASE + int(account_id)


def steam64_to_account(steam_id64: int) -> int:
    """Convert a 64-bit SteamID64 to a 32-bit Steam account ID."""
    val = int(steam_id64)
    if val < STEAM_ID64_BASE:
        raise ValueError(f"Invalid SteamID64 (below {STEAM_ID64_BASE}): {val}")
    return val - STEAM_ID64_BASE


def entity_index_from_handle(handle: int) -> int:
    """Extract the 14-bit Source 2 entity index from an entity handle."""
    return int(handle) & 0x3FFF


def world_from_cell(cell: int, vec: float) -> float:
    """Convert Source 2 Deadlock (citadel) cell coordinate + local offset to world units."""
    return (float(cell) - 64.0) * 512.0 + float(vec)


def minimap_uv(
    x: float,
    y: float,
    radius: float = MIDTOWN_MAP_RADIUS,
) -> tuple[float, float]:
    """Map world (x, y) coordinates onto normalized [0.0, 1.0] minimap UV coordinates."""
    span = 2.0 * float(radius)
    if span <= 0.0:
        raise ValueError(f"radius must be positive, got {radius}")
    u = (float(x) + float(radius)) / span
    v = 0.5 - float(y) / span
    u_clamped = max(0.0, min(1.0, u))
    v_clamped = max(0.0, min(1.0, v))
    return (u_clamped, v_clamped)


def decode_le_int(val: Any) -> int:
    """Decode an 8-byte little-endian enum blob (using low 4 bytes) or pass through int."""
    if val is None:
        return 0
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        return int.from_bytes(raw[:4], "little")
    return int(val)


def curtime_for_tick(tick: int, game_start_curtime: float) -> float:
    """Compute Source 2 server curtime for a demo tick given game_start_curtime."""
    return float(game_start_curtime) + float(tick) / DEMO_TICK_RATE


def _to_serializable(value: Any) -> Any:
    """Recursively convert dataclasses and nested containers into JSON-safe structures."""
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_serializable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {k: _to_serializable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_serializable(v) for v in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


class _SerializableDataclass:
    """Mixin adding recursive JSON-safe `.to_dict()` and `.to_json()` methods."""

    def to_dict(self) -> dict[str, Any]:
        return {f.name: _to_serializable(getattr(self, f.name)) for f in fields(self)}  # type: ignore[arg-type]

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


@dataclass
class PlayerRosterEntry(_SerializableDataclass):
    account_id: int
    steam_id64: int
    name: str
    team: int
    hero_id: int
    hero_name: str
    pawn_entindex: int | None = None
    controller_entindex: int | None = None
    player_slot: int | None = None
    is_target: bool = False
    rank_badge: int = 0
    rank_name: str = ""


@dataclass
class PlayerActorSnapshot(_SerializableDataclass):
    tick: int
    match_time_s: float
    entity_index: int
    hero_id: int
    hero_name: str
    team: int
    is_target: bool
    x: float
    y: float
    z: float
    health: int
    max_health: int
    yaw_deg: float = 0.0
    aim_target_bitvec: int = 0
    last_reveal_curtime: float | None = None
    in_shop: bool = False
    revealed_to_target_team: bool = False


@dataclass
class DamageChunk(_SerializableDataclass):
    tick: int
    match_time_s: float
    attacker_entindex: int
    victim_entindex: int
    attacker_name: str
    victim_name: str
    damage: float
    damage_absorbed: float = 0.0
    citadel_type: int = 0
    crit_damage: float = 0.0
    hitgroup_id: int = 0
    ability_id: int = 0
    ability_name: str = ""


@dataclass
class KeyMoment(_SerializableDataclass):
    moment_id: str
    kind: str
    match_time_s: float
    start_time_s: float
    end_time_s: float
    tick: int
    start_tick: int
    end_tick: int
    severity_score: float = 0.0
    headline: str = ""
    pos_xyz: tuple[float, float, float] = (0.0, 0.0, 0.0)
    unspent_souls: int = 0
    unused_actives: list[str] = field(default_factory=list)
    unused_abilities: list[str] = field(default_factory=list)
    minimap_warning_s: float | None = None
    melee_parry_notes: list[str] = field(default_factory=list)
    damage_taken_weapon: float = 0.0
    damage_taken_spirit: float = 0.0
    damage_taken_other: float = 0.0
    damage_dealt_total: float = 0.0
    headshot_crit_rate: float | None = None
    ttk_s: float | None = None
    killer_hero: str = ""
    ally_pings_pre_window: int = 0


@dataclass
class FightWindowTelemetry(_SerializableDataclass):
    moment_id: str
    frames_by_tick: dict[int, list[PlayerActorSnapshot]] = field(default_factory=dict)
    snapshots: list[PlayerActorSnapshot] = field(default_factory=list)
    damage_events: list[DamageChunk] = field(default_factory=list)
    ability_casts: list[dict[str, Any]] = field(default_factory=list)
    melee_parry_events: list[dict[str, Any]] = field(default_factory=list)
    pings: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MetaForensicsSummary(_SerializableDataclass):
    match_id: int
    game_mode: int
    game_mode_label: str
    duration_s: float
    won: bool
    target_player: dict[str, Any] = field(default_factory=dict)
    roster: list[PlayerRosterEntry] = field(default_factory=list)
    lane_summary: dict[str, Any] = field(default_factory=dict)
    economy_snapshots: list[dict[str, Any]] = field(default_factory=list)
    build_audit: dict[str, Any] = field(default_factory=dict)
    brawl_rounds: list[dict[str, Any]] = field(default_factory=list)
    enemy_damage_profile: dict[str, Any] = field(default_factory=dict)
    patch_benchmarks: dict[str, Any] = field(default_factory=dict)
    key_leaks: list[dict[str, Any]] = field(default_factory=list)
    lobby_benchmarks: dict[str, Any] = field(default_factory=dict)
    rank_benchmarks: dict[str, Any] = field(default_factory=dict)


@dataclass
class DemoForensicsSummary(_SerializableDataclass):
    match_id: int
    game_start_curtime: float = 0.0
    tick_offset: int = 0
    cost_units: int = 0
    query_count: int = 0
    roster: list[PlayerRosterEntry] = field(default_factory=list)
    net_worth_timeline: list[dict[str, Any]] = field(default_factory=list)
    unspent_souls_at_deaths: list[dict[str, Any]] = field(default_factory=list)
    unused_actives_summary: dict[str, Any] = field(default_factory=dict)
    minimap_awareness_summary: dict[str, Any] = field(default_factory=dict)
    combat_micro_summary: dict[str, Any] = field(default_factory=dict)
    melee_parry_summary: dict[str, Any] = field(default_factory=dict)
    ping_summary: dict[str, Any] = field(default_factory=dict)
    lobby_unspent_benchmark: dict[str, Any] = field(default_factory=dict)
    moments: list[KeyMoment] = field(default_factory=list)
    window_telemetry: dict[str, FightWindowTelemetry] = field(default_factory=dict)


@dataclass
class MatchForensicsReport(_SerializableDataclass):
    match_id: int
    account_id: int
    target_name: str
    target_hero: str
    game_mode: int
    game_mode_label: str
    duration_s: float
    won: bool
    meta: MetaForensicsSummary | None = None
    demo: DemoForensicsSummary | None = None
    salts: dict[str, Any] = field(default_factory=dict)
    generated_at: str = ""
