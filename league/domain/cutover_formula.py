"""Starting ratings from public match stats, for the cutover from NeatQueue elo to OpenSkill.

Pure: rows of deadlock-api hero stats in, a starting (mu, sigma) per player out. Never a rank or
badge: only how players play. The scale is relative to the server's own players, since public
matchmaking stats measure general Deadlock skill and the server's spread is what matters here.

1. Each player's rows (one per hero) are added up, weighted by matches.
2. Win rate is pulled towards 50% (`win_prior` matches of 50%), so 5-0 doesn't beat 300-200.
3. Each stat becomes a robust z-score across the players: (x - median) / (1.4826 MAD), clipped
   to +/-3.
4. A weighted sum of those, standardised again, is the player's score S.
5. mu = default mu + spread * S, clamped to +/- 2 spread; sigma shrinks from the default as the
   matches behind it grow, down to `sigma_floor_share` of it at `matches_full`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import sqrt
from statistics import median
from typing import Any

METRICS = ("win_rate", "kda", "damage", "souls", "objectives")


@dataclass(frozen=True, slots=True)
class FormulaParams:
    weights: Mapping[str, float]
    spread: float = 3.0  # Skill points (mu) per standard deviation of the score.
    min_matches: int = 20  # Fewer than this, and the player starts at the default.
    win_prior: float = 10.0
    matches_full: int = 100
    sigma_floor_share: float = 0.6

    @classmethod
    def default(cls) -> FormulaParams:
        return cls(weights=dict(DEFAULT_WEIGHTS))


DEFAULT_WEIGHTS = {
    "win_rate": 0.35,
    "kda": 0.20,
    "damage": 0.20,
    "souls": 0.15,
    "objectives": 0.10,
}


@dataclass(frozen=True, slots=True)
class PlayerStats:
    matches: int
    wins: int
    kda: float
    damage: float  # Player damage per minute.
    souls: float  # Net worth per minute.
    objectives: float  # Objective damage per minute.

    def value(self, metric: str, params: FormulaParams) -> float:
        if metric == "win_rate":
            return (self.wins + params.win_prior * 0.5) / (self.matches + params.win_prior)
        return float(getattr(self, metric))

    def as_dict(self) -> dict[str, Any]:
        return {
            "matches": self.matches,
            "wins": self.wins,
            "kda": round(self.kda, 3),
            "damage": round(self.damage, 1),
            "souls": round(self.souls, 1),
            "objectives": round(self.objectives, 1),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PlayerStats:
        return cls(
            matches=int(data.get("matches", 0)),
            wins=int(data.get("wins", 0)),
            kda=float(data.get("kda", 0.0)),
            damage=float(data.get("damage", 0.0)),
            souls=float(data.get("souls", 0.0)),
            objectives=float(data.get("objectives", 0.0)),
        )


def _number(row: Mapping[str, Any], key: str) -> float:
    value = row.get(key)
    return float(value) if isinstance(value, int | float) else 0.0


def aggregate(rows: Iterable[Mapping[str, Any]]) -> PlayerStats:
    """One player's hero rows, added up: per-minute stats weighted by each hero's matches."""
    matches = wins = 0
    kills = deaths = assists = 0.0
    sums = {"damage": 0.0, "souls": 0.0, "objectives": 0.0}
    keys = {
        "damage": "damage_per_min",
        "souls": "networth_per_min",
        "objectives": "obj_damage_per_min",
    }
    for row in rows:
        played = int(_number(row, "matches_played"))
        if played <= 0:
            continue
        matches += played
        wins += int(_number(row, "wins"))
        kills += _number(row, "kills")
        deaths += _number(row, "deaths")
        assists += _number(row, "assists")
        for name, key in keys.items():
            sums[name] += _number(row, key) * played
    if matches == 0:
        return PlayerStats(0, 0, 0.0, 0.0, 0.0, 0.0)
    return PlayerStats(
        matches=matches,
        wins=wins,
        kda=(kills + assists) / max(deaths, 1.0),
        damage=sums["damage"] / matches,
        souls=sums["souls"] / matches,
        objectives=sums["objectives"] / matches,
    )


def _robust_z(values: Mapping[int, float]) -> dict[int, float]:
    if not values:
        return {}
    middle = median(values.values())
    mad = median(abs(value - middle) for value in values.values())
    scale = 1.4826 * mad
    if scale == 0:
        return dict.fromkeys(values, 0.0)
    return {key: max(-3.0, min(3.0, (value - middle) / scale)) for key, value in values.items()}


def _standardise(values: Mapping[int, float]) -> dict[int, float]:
    if len(values) < 2:
        return dict.fromkeys(values, 0.0)
    mean = sum(values.values()) / len(values)
    spread = sqrt(sum((value - mean) ** 2 for value in values.values()) / len(values))
    if spread == 0:
        return dict.fromkeys(values, 0.0)
    return {key: (value - mean) / spread for key, value in values.items()}


@dataclass(frozen=True, slots=True)
class Seed:
    score: float
    mu: float
    sigma: float


def seeds(
    stats: Mapping[int, PlayerStats],
    params: FormulaParams,
    *,
    default_mu: float,
    default_sigma: float,
) -> dict[int, Seed]:
    """A seed for each player with at least `min_matches`; the rest are left out and start at
    the default. The same stats and params always give the same seeds."""
    eligible = {pid: row for pid, row in stats.items() if row.matches >= params.min_matches}
    total_weight = sum(abs(params.weights.get(metric, 0.0)) for metric in METRICS) or 1.0
    raw = dict.fromkeys(eligible, 0.0)
    for metric in METRICS:
        weight = params.weights.get(metric, 0.0) / total_weight
        if not weight:
            continue
        zs = _robust_z({pid: row.value(metric, params) for pid, row in eligible.items()})
        for pid, z in zs.items():
            raw[pid] += weight * z
    scores = _standardise(raw)
    out = {}
    for pid, score in scores.items():
        mu = default_mu + max(-2.0, min(2.0, score)) * params.spread
        share = sqrt(params.matches_full / max(eligible[pid].matches, 1))
        sigma = default_sigma * max(params.sigma_floor_share, min(1.0, share))
        out[pid] = Seed(score=score, mu=mu, sigma=sigma)
    return out
