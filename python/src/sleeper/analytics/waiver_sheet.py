"""Waiver sheet: which free agents would raise your best lineup, and by how much.

Platform-agnostic. Everything here takes plain data (slots, per-week points,
budget, recent drops), so a Sleeper league and a Yahoo league scored with
Sleeper projections go through the same code.

The gain of an add is a lineup delta, never a raw projection: try every legal
drop, solve the best lineup each week with the add, subtract the best lineup
without him, sum the weeks. Bench depth that never starts is worth nothing,
and a player who is out or on bye contributes zero that week (callers pass 0
points for those weeks).

Ideas adapted from prior art (no code copied from unlicensed repos):
the try-every-drop loop and FAAB bid rule from basmalik1/nfl-fantasy-optimizer
(MIT), the bid range from younim2837/fantasy-football-gm (MIT), the
per-game gain and waiver-held rules from Filip-Kin/sleeper-coach.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Mapping, Optional, Sequence

from sleeper.analytics.league_model import SLOT_ELIGIBILITY, starting_slots, slot_fill_order

#: Gains at or below this are noise and never make the sheet.
MIN_GAIN = 0.15

#: nfl-fantasy-optimizer scales per-game lineup gain to dollars by this.
BID_PER_POINT = 9

DAY_MS = 86_400_000


@dataclass(frozen=True)
class SheetPlayer:
    """One rosterable player with his projected points per remaining week.

    `points` is keyed by week; a missing week or 0.0 means he does not score
    that week (bye, out, no projection).
    """
    player_id: str
    name: str
    position: str
    team: Optional[str] = None
    points: Mapping[int, float] = field(default_factory=dict)
    injury_status: Optional[str] = None


@dataclass(frozen=True)
class WaiverRow:
    rank: int
    player_id: str
    name: str
    position: str
    team: Optional[str]
    action: str
    waiver_state: str
    drop: Optional[str]
    drop_id: Optional[str]
    gain_week: float
    gain_ros: float
    bid: Optional[dict]
    trending: bool
    reason: str

    def to_dict(self) -> dict:
        out = asdict(self)
        if out["bid"] is None:
            del out["bid"]
        return out


def best_lineup_total(players: Sequence[SheetPlayer], slots: Sequence[str], week: int) -> float:
    """Highest total the players can start in `week`, filling narrowest slots first."""
    used: set[str] = set()
    total = 0.0
    pool = sorted(players, key=lambda p: -p.points.get(week, 0.0))
    for i in slot_fill_order(slots):
        elig = SLOT_ELIGIBILITY.get(slots[i].upper())
        if not elig:
            continue
        pick = next((p for p in pool if p.player_id not in used and p.position in elig), None)
        if pick is not None:
            used.add(pick.player_id)
            total += pick.points.get(week, 0.0)
    return total


def _season_total(players: Sequence[SheetPlayer], slots: Sequence[str], weeks: Sequence[int]) -> float:
    return sum(best_lineup_total(players, slots, w) for w in weeks)


def faab_bid(per_game_gain: float, budget_remaining: int) -> Optional[dict]:
    """Suggested bid with a range, or None when the league has no budget.

    Preferred: `max(1, min(round(gain * 9), round(budget / 3)))` on per-game
    gain (nfl-fantasy-optimizer). Range and walk-away: preferred - 1, x1.25,
    x1.5 (fantasy-football-gm). Everything capped at the remaining budget.
    """
    if budget_remaining is None or budget_remaining <= 0:
        return None
    preferred = max(1, min(round(per_game_gain * BID_PER_POINT), round(budget_remaining / 3)))
    preferred = min(preferred, budget_remaining)
    high = min(budget_remaining, max(preferred, math.ceil(preferred * 1.25)))
    walk = min(budget_remaining, max(high, math.ceil(preferred * 1.5)))
    return {"preferred": preferred, "low": max(0, preferred - 1), "high": high, "walk_away": walk}


def waiver_state(
    *,
    dropped_at_ms: Optional[int],
    team_kickoff_ms: Optional[int],
    team_on_bye: bool,
    now_ms: int,
    last_waiver_run_ms: int,
    clear_days: int,
) -> str:
    """'free', 'waivers' (claim only), or 'locked' (nothing until waivers clear).

    A player dropped inside the league's waiver window is claim-only. So is
    one whose team has kicked off since the last waiver run; if his team is on
    bye he is locked instead. Rule from sleeper-coach `waiverState`.
    """
    if dropped_at_ms is not None and now_ms - dropped_at_ms < clear_days * DAY_MS:
        return "waivers"
    if team_kickoff_ms is not None and last_waiver_run_ms < team_kickoff_ms <= now_ms:
        return "locked" if team_on_bye else "waivers"
    return "free"


def _games_left(p: SheetPlayer, weeks: Sequence[int]) -> int:
    return max(1, sum(1 for w in weeks if p.points.get(w, 0.0) > 0))


def build_sheet(
    roster: Sequence[SheetPlayer],
    pool: Sequence[SheetPlayer],
    roster_positions: Sequence[str],
    weeks: Sequence[int],
    *,
    budget_remaining: Optional[int] = None,
    waiver_states: Optional[Mapping[str, str]] = None,
    trending: Optional[set[str]] = None,
    stash: Optional[Sequence[SheetPlayer]] = None,
    undroppable: Optional[set[str]] = None,
    top: int = 10,
) -> list[WaiverRow]:
    """Rank free agents by how much they raise the best lineup.

    Args:
        roster: Active roster (droppable bodies), not injured reserve.
        pool: Free agents to evaluate.
        roster_positions: League `roster_positions` (bench/IR are ignored).
        weeks: This week first, then the rest of the season.
        budget_remaining: FAAB left; None for leagues without FAAB.
        waiver_states: player_id -> 'free' | 'waivers' | 'locked'.
        trending: Player ids to flag with 🔥 (never changes the rank).
        stash: Injured-reserve players. They stay in the lineup math on both
            sides, so a backup is not credited for weeks the star returns.
        undroppable: Player ids never offered as the drop.
        top: Rows to return.
    """
    slots = starting_slots(roster_positions)
    weeks = list(weeks)
    if not weeks:
        return []
    this_week = weeks[0]
    stash = list(stash or [])
    waiver_states = waiver_states or {}
    trending = trending or set()
    undroppable = undroppable or set()

    base = list(roster) + stash
    base_week = best_lineup_total(base, slots, this_week)
    base_ros = _season_total(base, slots, weeks)

    rows: list[tuple[float, float, SheetPlayer, SheetPlayer]] = []
    for fa in pool:
        state = waiver_states.get(fa.player_id, "free")
        if state == "locked" or not any(fa.points.get(w, 0.0) > 0 for w in weeks):
            continue
        best: Optional[tuple[float, float, SheetPlayer]] = None
        best_key: Optional[tuple[float, float]] = None
        for drop in roster:
            if drop.player_id in undroppable:
                continue
            after = [p for p in base if p.player_id != drop.player_id] + [fa]
            gain_ros = _season_total(after, slots, weeks) - base_ros
            # Equal lineup gain: drop the player worth least on his own.
            key = (round(gain_ros, 6), -sum(drop.points.get(w, 0.0) for w in weeks))
            if best_key is None or key > best_key:
                gain_week = best_lineup_total(after, slots, this_week) - base_week
                best, best_key = (gain_ros, gain_week, drop), key
        if best is None or best[0] <= MIN_GAIN:
            continue
        rows.append((best[0], best[1], fa, best[2]))

    rows.sort(key=lambda r: -r[0])
    out: list[WaiverRow] = []
    for rank, (gain_ros, gain_week, fa, drop) in enumerate(rows[:top], start=1):
        state = waiver_states.get(fa.player_id, "free")
        action = "claim" if state == "waivers" else "free-add"
        per_game = gain_ros / _games_left(fa, weeks)
        bid = faab_bid(per_game, budget_remaining) if action == "claim" and budget_remaining is not None else None
        if gain_week > 0:
            reason = f"starts in week {this_week} (+{gain_week:.1f})"
        else:
            reason = f"sits in week {this_week}, starts later (+{gain_ros:.1f} over {len(weeks)} weeks)"
        out.append(WaiverRow(
            rank=rank, player_id=fa.player_id, name=fa.name, position=fa.position, team=fa.team,
            action=action, waiver_state=state, drop=drop.name, drop_id=drop.player_id,
            gain_week=round(gain_week, 1), gain_ros=round(gain_ros, 1), bid=bid,
            trending=fa.player_id in trending, reason=reason,
        ))
    return out
