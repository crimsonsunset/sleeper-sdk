"""Lineup fixes: start a bench player over a starter who scores less in his slot.

Platform-agnostic, like `waiver_sheet`: the caller passes the current lineup as
(slot label, slot kind, player id) rows. The label is what the platform calls
the slot (Yahoo `W/R/T`), the kind is the Sleeper vocabulary used for
eligibility (`FLEX`).
"""
from __future__ import annotations

from typing import Mapping, Optional, Sequence

from sleeper.analytics.league_model import SLOT_ELIGIBILITY
from sleeper.analytics.waiver_sheet import SheetPlayer

#: A swap must gain at least this many points this week. Projections that
#: differ by less are a coin flip, not a fix.
MIN_SWAP_GAIN = 1.0
#: Starters below this projection count as an uncovered slot for wire fills.
MIN_PLAYABLE = 0.5
NON_PLAY = frozenset({"Out", "IR", "Doubtful"})


def _why(starter: Optional[SheetPlayer], start_pts: float, cur_pts: float) -> str:
    """One-line reason for a swap: empty slot, starter not playing, or the projection gap."""
    if starter is None:
        return "empty slot"
    if cur_pts <= 0:
        return f"{starter.name} is {starter.injury_status}" if starter.injury_status \
            else f"{starter.name} is not projected to play (bye or out)"
    return f"projects {start_pts:.1f} vs {cur_pts:.1f}"


def lineup_fixes(
    roster: Sequence[SheetPlayer],
    stash: Sequence[SheetPlayer],
    lineup: Sequence[tuple[str, str, Optional[str]]],
    week: int,
) -> list[dict]:
    """Swaps that raise this week's lineup, best first.

    Each fix benches one starter (or fills an empty slot) with one bench player
    eligible for that slot, and no two fixes share a player, so any one of them
    can be applied alone. `starters` is the whole lineup (ids in slot order,
    "0" for empty) with just that swap made, for Sleeper's lineup-set.

    ponytail: one-for-one swaps only. A chain (bench RB into FLEX, FLEX WR into
    the WR slot) is not found; the re-rank after each tap catches most of it.
    """
    by_id = {p.player_id: p for p in [*roster, *stash]}
    starting = {pid for _, _, pid in lineup if pid}
    bench = [p for p in roster if p.player_id not in starting]

    def pts(pid: Optional[str]) -> float:
        return by_id[pid].points.get(week, 0.0) if pid in by_id else 0.0

    used_slots: set[int] = set()
    taken: set[str] = set()
    fixes: list[dict] = []
    while True:
        best: Optional[tuple[float, int, SheetPlayer]] = None
        for i, (_, kind, pid) in enumerate(lineup):
            if i in used_slots:
                continue
            elig = SLOT_ELIGIBILITY.get(kind.upper(), frozenset())
            for b in bench:
                if b.player_id in taken or b.position not in elig:
                    continue
                gain = b.points.get(week, 0.0) - pts(pid)
                if gain >= MIN_SWAP_GAIN and (best is None or gain > best[0]):
                    best = (gain, i, b)
        if best is None:
            return fixes
        gain, i, b = best
        label, _, pid = lineup[i]
        starter = by_id.get(pid) if pid else None
        used_slots.add(i)
        taken.add(b.player_id)
        fixes.append({
            "slot": label,
            "start_id": b.player_id, "start": b.name, "start_position": b.position,
            "start_link": b.link, "start_depth": b.depth,
            "bench_id": pid, "bench": starter.name if starter else None,
            "bench_link": starter.link if starter else None,
            "bench_position": starter.position if starter else None,
            "bench_depth": starter.depth if starter else None,
            "gain": round(gain, 1),
            "reason": _why(starter, b.points.get(week, 0.0), pts(pid)),
            "starters": [b.player_id if j == i else (p or "0") for j, (_, _, p) in enumerate(lineup)],
        })


def _pts(by_id: Mapping[str, SheetPlayer], pid: Optional[str], week: int) -> float:
    return by_id[pid].points.get(week, 0.0) if pid in by_id else 0.0


def _unplayable(starter: Optional[SheetPlayer], week_pts: float) -> bool:
    if starter and starter.injury_status in NON_PLAY:
        return True
    return week_pts < MIN_PLAYABLE


def lineup_holes(
    roster: Sequence[SheetPlayer],
    stash: Sequence[SheetPlayer],
    lineup: Sequence[tuple[str, str, Optional[str]]],
    week: int,
    *,
    fixes: Optional[Sequence[dict]] = None,
) -> list[dict]:
    """Starting slots still empty for this week after bench swaps.

    A hole is a starter who is out, on bye, or otherwise not expected to score,
    with no `lineup_fixes` swap available from the bench.
    """
    if fixes is None:
        fixes = lineup_fixes(roster, stash, lineup, week)
    fixed_slots = {f["slot"] for f in fixes}
    by_id = {p.player_id: p for p in [*roster, *stash]}
    holes: list[dict] = []
    for label, kind, pid in lineup:
        if label in fixed_slots:
            continue
        starter = by_id.get(pid) if pid else None
        cur = _pts(by_id, pid, week)
        if not _unplayable(starter, cur):
            continue
        holes.append({
            "slot": label,
            "kind": kind,
            "player_id": pid,
            "name": starter.name if starter else None,
            "reason": _why(starter, 0.0, cur),
        })
    return holes


def wire_hole_fills(
    holes: Sequence[dict],
    pool: Sequence[SheetPlayer],
    roster: Sequence[SheetPlayer],
    stash: Sequence[SheetPlayer],
    roster_positions: Sequence[str],
    weeks: Sequence[int],
    *,
    waiver_states: Optional[Mapping[str, str]] = None,
    budget_remaining: Optional[int] = None,
    top: int = 10,
) -> list[dict]:
    """Free agents ranked to cover `lineup_holes`, best `gain_week` first.

    Uses the same lineup delta as `build_sheet`, but only returns rows that
    help this week and fit at least one open hole's eligibility.
    """
    if not holes or not weeks:
        return []
    # ponytail: import here so `waiver_sheet` can import `lineup_holes` without a cycle.
    from sleeper.analytics.waiver_sheet import build_sheet

    hole_kinds = {str(h["kind"]).upper() for h in holes}
    elig: set[str] = set()
    for kind in hole_kinds:
        elig |= set(SLOT_ELIGIBILITY.get(kind, frozenset()))
    rows = build_sheet(
        list(roster), list(pool), roster_positions, list(weeks),
        budget_remaining=budget_remaining, waiver_states=waiver_states or {},
        stash=list(stash), top=50,
    )
    this_week = weeks[0]
    out: list[dict] = []
    for row in rows:
        if row.position not in elig or row.gain_week < MIN_SWAP_GAIN:
            continue
        if row.waiver_state == "locked":
            continue
        fills = [
            h["slot"] for h in holes
            if row.position in SLOT_ELIGIBILITY.get(str(h["kind"]).upper(), frozenset())
        ]
        payload = row.to_dict()
        payload["fills_slots"] = fills
        payload["fill_week"] = this_week
        out.append(payload)
    out.sort(key=lambda r: (-r["gain_week"], -r["gain_ros"]))
    return out[:top]
