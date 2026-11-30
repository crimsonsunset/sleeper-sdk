"""Fetch a Sleeper league and build its waiver sheet.

Network glue only; the math is `analytics.waiver_sheet`. Works from a league
id plus roster id (what the relay passes) or a username plus league filter
(what a person types).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Optional

from sleeper.analytics.start_sit import build_candidate
from sleeper.enrichment.projections import score_projection
from sleeper.analytics.waiver_sheet import SheetPlayer, build_plan, build_sheet, waiver_state
from sleeper.client import SleeperClient

#: Last fantasy week counted in rest-of-season gain (Sleeper playoffs end week 17).
LAST_WEEK = 17
TRENDING_LIMIT = 50
TRENDING_HOURS = 48
SHEET_POSITIONS = ("QB", "RB", "WR", "TE", "K", "DEF")
#: Tags that still mean "not playing" a week later.
LONG_ABSENCE = frozenset({"IR", "PUP", "NA", "Suspended"})


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _today() -> str:
    """Today's date in US Eastern terms, which is how the NFL schedule is dated."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def sheet_week(lock_week: int, lock_games: list[dict], today: str) -> int:
    """The week the next waiver run feeds.

    Sleeper keeps `state.week` on the current week until Monday night ends,
    but waivers run Wednesday for next week. Once the week's main slate date
    (the date most of its games share, i.e. Sunday) has passed, or every game
    is final, the sheet is about next week.
    """
    if not lock_games:
        return lock_week
    dates = [g.get("date") or "" for g in lock_games]
    main_date = max(set(dates), key=dates.count)
    if all(g.get("status") == "complete" for g in lock_games) or today > main_date:
        return lock_week + 1
    return lock_week


def _kickoff_ms(date: str) -> int:
    """Schedule rows carry a date only; 17:00 UTC is the earliest Sunday kickoff."""
    return int(datetime.fromisoformat(f"{date}T17:00:00+00:00").timestamp() * 1000)


async def afetch_waiver_sheet(
    *,
    league_id: Optional[str] = None,
    roster_id: Optional[int] = None,
    username: Optional[str] = None,
    league_filter: Optional[str] = None,
    top: int = 10,
    week: Optional[int] = None,
    today: Optional[str] = None,
) -> dict:
    """Build the waiver sheet for one Sleeper team.

    Pass `league_id` and `roster_id`, or `username` (plus `league_filter` when
    the user has several leagues). `week` overrides the target week; by
    default it is the week the next waiver run feeds (see `sheet_week`).
    """
    from sleeper.agent.helpers import _resolve_user_and_league

    async with SleeperClient() as client:
        if league_id is None:
            if not username:
                raise ValueError("Pass league_id and roster_id, or a username")
            user, league, _ = await _resolve_user_and_league(client, username, league_filter)
            league_id = league.league_id
        else:
            league = await client.leagues.get_league(league_id)
            user = None
        rosters = await client.leagues.get_rosters(league_id)
        if roster_id is None:
            mine = next((r for r in rosters if user and r.owner_id == user.user_id), None)
        else:
            mine = next((r for r in rosters if r.roster_id == int(roster_id)), None)
        if mine is None:
            raise ValueError(f"No roster found in {league.name}")

        state = await client.state.get_state()
        season, lock_week = str(state.season), int(state.week)
        schedule = await client.projections.get_schedule(season)
        lock_games = [g for g in schedule if int(g.get("week") or 0) == lock_week]
        this_week = week or sheet_week(lock_week, lock_games, today or _today())
        weeks = list(range(this_week, LAST_WEEK + 1))
        players = await client.get_all_players()
        week_projs = await asyncio.gather(*(
            client.projections.get_week(season, w, position=SHEET_POSITIONS) for w in weeks
        ))
        transactions = await client.leagues.get_transactions(league_id, max(1, lock_week - 1))
        transactions += await client.leagues.get_transactions(league_id, lock_week)
        trending = await client.players.get_trending("add", lookback_hours=TRENDING_HOURS, limit=TRENDING_LIMIT)

    scoring = league.scoring_settings or {}
    points: dict[str, dict[int, float]] = {}
    for week, projs in zip(weeks, week_projs):
        for proj in projs:
            if week == lock_week:
                # Games still to play this week: today's injury tag is for them.
                cand = build_candidate(proj, scoring)
                if cand.available:
                    points.setdefault(proj.player_id, {})[week] = cand.projected_points
            elif week == this_week and proj.injury_status in LONG_ABSENCE:
                # Next week: last week's Out/Doubtful says nothing yet, but IR does.
                continue
            elif proj.has_projection and not proj.is_bye and proj.team:
                # Sleeper stamps today's injury tag on every future week, so it
                # cannot be trusted past this week. Its projections can: it
                # publishes none while a player is expected out (A.J. Brown,
                # IR, resumes week 13; Spears week 15), so a week with a
                # projection is a week he is expected to play.
                points.setdefault(proj.player_id, {})[week] = score_projection(proj, scoring).points

    def sheet_player(pid: str) -> Optional[SheetPlayer]:
        p = players.get(pid)
        if p is None or p.position not in SHEET_POSITIONS:
            return None
        name = getattr(p, "full_name", None) or " ".join(x for x in (p.first_name, p.last_name) if x)
        return SheetPlayer(
            player_id=pid, name=name or pid, position=p.position, team=p.team,
            points=points.get(pid, {}), injury_status=getattr(p, "injury_status", None),
        )

    reserve = set(mine.reserve or [])
    roster = [sp for pid in mine.players if pid not in reserve and (sp := sheet_player(pid))]
    stash = [sp for pid in reserve if (sp := sheet_player(pid))]
    rostered = {pid for r in rosters for pid in (r.players or [])}
    pool = [sp for pid in points if pid not in rostered and (sp := sheet_player(pid))]

    settings = league.settings or {}
    clear_days = int(settings.get("waiver_clear_days") or 2)
    budget_total = settings.get("waiver_budget")
    used = mine.settings.waiver_budget_used if mine.settings else 0
    budget_remaining = int(budget_total) - used if settings.get("waiver_type") == 2 and budget_total else None

    now = _now_ms()
    last_run = max((t.status_updated or 0 for t in transactions
                    if t.type == "waiver" and t.status in ("complete", "failed")), default=0)
    dropped_at: dict[str, int] = {}
    for t in transactions:
        if t.status == "complete":
            for pid in (t.drops or {}):
                dropped_at[pid] = max(dropped_at.get(pid, 0), t.status_updated or t.created or 0)
    kickoff: dict[str, int] = {}
    playing: set[str] = set()
    for g in lock_games:
        for side in ("home", "away"):
            playing.add(g[side])
            if g.get("status") != "pre_game":
                kickoff[g[side]] = _kickoff_ms(g["date"])
    states = {
        sp.player_id: waiver_state(
            dropped_at_ms=dropped_at.get(sp.player_id),
            team_kickoff_ms=kickoff.get(sp.team or ""),
            team_on_bye=bool(sp.team) and sp.team not in playing,
            now_ms=now, last_waiver_run_ms=last_run, clear_days=clear_days,
        )
        for sp in pool
    }

    rows = build_sheet(
        roster, pool, league.roster_positions or [], weeks,
        budget_remaining=budget_remaining, waiver_states=states,
        trending={t.player_id for t in trending}, stash=stash, top=top,
    )
    plan = build_plan(
        roster, pool, league.roster_positions or [], weeks,
        waiver_states=states, stash=stash,
    )
    return {
        "platform": "sleeper",
        "league": league.name,
        "league_id": league_id,
        "roster_id": mine.roster_id,
        "week": this_week,
        "weeks": weeks,
        "budget_remaining": budget_remaining,
        "rows": [r.to_dict() for r in rows],
        "plan": plan,
        "unmatched": [],
    }


def fetch_waiver_sheet(**kw) -> dict:
    return asyncio.run(afetch_waiver_sheet(**kw))
