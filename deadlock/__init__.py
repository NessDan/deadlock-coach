"""Deadlock match forensics and coaching toolkit."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from deadlock.api_client import (
        DEFAULT_RANKS_BY_TIER,
        DeadlockAPIClient,
        DeadlockAPIError,
        DeadlockRateLimitError,
        DemoQueryError,
        format_rank_badge,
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
    world_from_cell,
)

_LAZY_API_EXPORTS: frozenset[str] = frozenset({
    "DEFAULT_RANKS_BY_TIER",
    "DeadlockAPIClient",
    "DeadlockAPIError",
    "DeadlockRateLimitError",
    "DemoQueryError",
    "format_rank_badge",
})


def __getattr__(name: str) -> Any:
    """Lazily import `deadlock.api_client` (and `requests`) only when actually requested."""
    if name in _LAZY_API_EXPORTS:
        from deadlock import api_client

        val = getattr(api_client, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "DEFAULT_ACCOUNT_ID",
    "DEFAULT_RANKS_BY_TIER",
    "DEMO_TICK_RATE",
    "MIDTOWN_MAP_RADIUS",
    "STEAM_ID64_BASE",
    "DamageChunk",
    "DeadlockAPIClient",
    "DeadlockAPIError",
    "DeadlockRateLimitError",
    "DemoForensicsSummary",
    "DemoQueryError",
    "FightWindowTelemetry",
    "KeyMoment",
    "MatchForensicsReport",
    "MetaForensicsSummary",
    "PlayerActorSnapshot",
    "PlayerRosterEntry",
    "account_to_steam64",
    "curtime_for_tick",
    "decode_le_int",
    "entity_index_from_handle",
    "format_rank_badge",
    "minimap_uv",
    "world_from_cell",
]
