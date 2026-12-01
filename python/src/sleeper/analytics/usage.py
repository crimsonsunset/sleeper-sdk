"""Usage deltas: who is gaining or losing a role, from snap and opportunity share.

Plain math on nflverse data, no model. For each player, compare his latest
week (or two) against his own earlier average:

* snap share: offensive snaps / team offensive snaps (PFR snap counts)
* opportunity share, by position: carries + targets over team carries + targets
  for a running back, targets over team targets for a WR or TE (a receiver's
  share of all plays is small and hides his rise), and none for a QB
* expected points: nflverse `ff_opportunity` expected fantasy points

A big rise is a `role_up` signal, a big fall a `role_down` signal, in the
same shape `analytics.signals` reads, keyed by Sleeper id. Role changes show
up in usage a week or two before they show up in projections, which is the
gap this closes.

The math functions take plain rows so they test without network; `load_usage`
is the only part that touches nflreadpy.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Optional, Sequence

#: A share must move at least this many points (0.15 = 15 points) to count.
MIN_SHARE_MOVE = 0.15
#: A player needs this many earlier weeks for a fair baseline.
MIN_BASE_WEEKS = 3
#: Signal magnitude per point of opportunity-share move, capped later by signals.MAX_SCALE.
MAGNITUDE_PER_SHARE = 1.0
#: A riser also needs his opportunity share up this much: snaps without touches is noise.
MIN_RISER_OPP_MOVE = 0.05
#: Quarterbacks are left out: a backup filling in for one game is a starter change
#: that news covers better, and a QB has no opportunity share to read.
USAGE_POSITIONS = ("RB", "WR", "TE")


@dataclass(frozen=True)
class WeekUsage:
    """One player's usage in one week."""
    sleeper_id: str
    name: str
    team: str
    position: str
    week: int
    snap_share: Optional[float] = None
    opp_share: Optional[float] = None
    exp_points: Optional[float] = None


@dataclass(frozen=True)
class UsageDelta:
    sleeper_id: str
    name: str
    team: str
    position: str
    recent_weeks: tuple[int, ...]
    snap_now: Optional[float]
    snap_before: Optional[float]
    opp_now: Optional[float]
    opp_before: Optional[float]
    exp_now: Optional[float]
    exp_before: Optional[float]

    @property
    def snap_move(self) -> float:
        return _diff(self.snap_now, self.snap_before)

    @property
    def opp_move(self) -> float:
        return _diff(self.opp_now, self.opp_before)

    def as_dict(self) -> dict:
        return {
            "player_id": self.sleeper_id, "name": self.name, "team": self.team,
            "position": self.position, "recent_weeks": list(self.recent_weeks),
            "snap_share": _pair(self.snap_now, self.snap_before),
            "opp_share": _pair(self.opp_now, self.opp_before),
            "exp_points": _pair(self.exp_now, self.exp_before),
        }


def _diff(now: Optional[float], before: Optional[float]) -> float:
    return 0.0 if now is None or before is None else now - before


def _pair(now: Optional[float], before: Optional[float]) -> dict:
    r = lambda v: None if v is None else round(v, 3)  # noqa: E731
    return {"now": r(now), "before": r(before), "move": round(_diff(now, before), 3)}


def _mean(values: Iterable[Optional[float]]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def usage_deltas(rows: Sequence[WeekUsage], last_week: int, recent: int = 2) -> list[UsageDelta]:
    """Each player's recent usage vs his own earlier average.

    `recent` latest weeks (ending at `last_week`) against every earlier week he
    played. Players without `MIN_BASE_WEEKS` earlier weeks are skipped, so a
    rookie's debut or a return from IR is not read as a role change.
    """
    by_player: dict[str, list[WeekUsage]] = {}
    for r in rows:
        if r.position in USAGE_POSITIONS and r.week <= last_week:
            by_player.setdefault(r.sleeper_id, []).append(r)
    recent_set = set(range(last_week - recent + 1, last_week + 1))
    out: list[UsageDelta] = []
    for pid, weeks in by_player.items():
        now = [w for w in weeks if w.week in recent_set]
        base = [w for w in weeks if w.week not in recent_set]
        if not now or len(base) < MIN_BASE_WEEKS:
            continue
        latest = max(weeks, key=lambda w: w.week)
        out.append(UsageDelta(
            sleeper_id=pid, name=latest.name, team=latest.team, position=latest.position,
            recent_weeks=tuple(sorted(w.week for w in now)),
            snap_now=_mean(w.snap_share for w in now), snap_before=_mean(w.snap_share for w in base),
            opp_now=_mean(w.opp_share for w in now), opp_before=_mean(w.opp_share for w in base),
            exp_now=_mean(w.exp_points for w in now), exp_before=_mean(w.exp_points for w in base),
        ))
    return out


def _move(d: UsageDelta) -> float:
    """One number per player: the larger of his opportunity-share and snap-share moves."""
    return max(d.opp_move, d.snap_move, key=abs)


def risers_and_fallers(deltas: Sequence[UsageDelta], top: int = 15) -> tuple[list[UsageDelta], list[UsageDelta]]:
    """Biggest movers past the noise floor, at most `top` each way.

    Ranked per position, then interleaved, so a big week for running backs
    does not push every receiver off the list (a WR's target share moves in
    smaller steps than an RB's share of all plays).
    """
    def pick(sign: int) -> list[UsageDelta]:
        by_pos: dict[str, list[UsageDelta]] = {}
        for d in deltas:
            if abs(_move(d)) < MIN_SHARE_MOVE or _move(d) * sign <= 0:
                continue
            if sign > 0 and d.opp_move < MIN_RISER_OPP_MOVE:
                continue
            by_pos.setdefault(d.position, []).append(d)
        for pos in by_pos:
            by_pos[pos].sort(key=lambda d: abs(_move(d)), reverse=True)
        merged: list[UsageDelta] = []
        while len(merged) < top and any(by_pos.values()):
            for pos in USAGE_POSITIONS:
                if by_pos.get(pos) and len(merged) < top:
                    merged.append(by_pos[pos].pop(0))
        return merged

    return pick(1), pick(-1)


def usage_signals(deltas: Sequence[UsageDelta], target_weeks: Sequence[int], top: int = 15) -> list[dict]:
    """Risers and fallers as `analytics.signals` dicts for the weeks ahead.

    A faller whose snap share collapsed (likely hurt in-game, not benched) is
    reported as `role_down` with low confidence; the injury itself should come
    from a news source, which outranks this.
    """
    up, down = risers_and_fallers(deltas, top)
    out: list[dict] = []
    for d, kind in [(x, "role_up") for x in up] + [(x, "role_down") for x in down]:
        move = _move(d)
        collapsed = kind == "role_down" and d.snap_now is not None and d.snap_now < 0.25
        out.append({
            "player_id": d.sleeper_id, "name": d.name, "kind": kind,
            "weeks": list(target_weeks), "magnitude": round(move * MAGNITUDE_PER_SHARE, 3),
            "confidence": "low" if collapsed else "medium", "source": "usage",
            "url": "", "quote": _quote(d),
        })
    return out


def _quote(d: UsageDelta) -> str:
    parts = []
    if d.snap_now is not None and d.snap_before is not None:
        parts.append(f"snaps {d.snap_before:.0%}→{d.snap_now:.0%}")
    if d.opp_now is not None and d.opp_before is not None:
        parts.append(f"opportunity share {d.opp_before:.0%}→{d.opp_now:.0%}")
    weeks = "-".join(str(w) for w in (d.recent_weeks[0], d.recent_weeks[-1])) if len(d.recent_weeks) > 1 \
        else str(d.recent_weeks[0])
    return f"{', '.join(parts)} (week {weeks} vs his earlier average)"


def load_usage(season: int, last_week: Optional[int] = None) -> tuple[list[WeekUsage], int]:
    """Weekly usage rows from nflverse, keyed by Sleeper id, plus the last week with data."""
    import nflreadpy as nfl  # optional dependency: sleeper-sdk[nfl-data]

    ids = nfl.load_ff_playerids()
    pfr_to_sleeper: dict[str, str] = {}
    gsis_to_sleeper: dict[str, str] = {}
    for row in ids.iter_rows(named=True):
        sid = row.get("sleeper_id")
        if sid is None:
            continue
        sid = str(int(sid)) if isinstance(sid, float) else str(sid)
        if row.get("pfr_id"):
            pfr_to_sleeper[row["pfr_id"]] = sid
        if row.get("gsis_id"):
            gsis_to_sleeper[row["gsis_id"]] = sid

    snaps: dict[tuple[str, int], float] = {}
    for r in nfl.load_snap_counts(season).iter_rows(named=True):
        sid = pfr_to_sleeper.get(r.get("pfr_player_id") or "")
        if sid and r.get("game_type") in (None, "REG") and r.get("offense_pct") is not None:
            snaps[(sid, int(r["week"]))] = float(r["offense_pct"])

    rows: list[WeekUsage] = []
    seen: set[tuple[str, int]] = set()
    for r in nfl.load_ff_opportunity(season, stat_type="weekly").iter_rows(named=True):
        sid = gsis_to_sleeper.get(r.get("player_id") or "")
        if not sid or r.get("week") is None:
            continue
        week = int(r["week"])
        position = r.get("position") or ""
        rows.append(WeekUsage(
            sleeper_id=sid, name=r.get("full_name") or sid, team=r.get("posteam") or "",
            position=position, week=week,
            snap_share=snaps.get((sid, week)),
            opp_share=_opp_share(r, position),
            exp_points=r.get("total_fantasy_points_exp"),
        ))
        seen.add((sid, week))
    latest = last_week or max((w.week for w in rows), default=0)
    return rows, latest


def _opp_share(r: Mapping, position: str) -> Optional[float]:
    """Share of the team's opportunities that fit his position (see module docstring)."""
    if position == "RB":
        team = (r.get("rush_attempt_team") or 0) + (r.get("rec_attempt_team") or 0)
        mine = (r.get("rush_attempt") or 0) + (r.get("rec_attempt") or 0)
    elif position in ("WR", "TE"):
        team, mine = r.get("rec_attempt_team") or 0, r.get("rec_attempt") or 0
    else:
        return None
    return mine / team if team else None


