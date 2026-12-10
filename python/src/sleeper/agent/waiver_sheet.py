"""Fetch a league and build its waiver sheet.

Network glue only; the math is `analytics.waiver_sheet`. Two entry points:

* Sleeper: `afetch_waiver_sheet(league_id=, roster_id=)` reads the league.
* Any other platform: `afetch_external_waiver_sheet(league)` takes the
  league as plain JSON (slots, scoring, my roster, free agents) and scores it
  with Sleeper projections. The relay builds that JSON from OpenCLI Yahoo
  reads.

External league JSON:

    {
      "platform": "yahoo",
      "league": "The Vinal/Lewis Bowl 2024",
      "roster_slots": "QBx1,RBx2,WRx2,TEx1,W/R/Tx1,Kx1,DEFx1,BNx6",
      "stat_modifiers": "Passing Yards=0.04;Receptions=0.5;...",
      "uses_faab": false,
      "budget_remaining": null,
      "roster": [{"name": "...", "position": "QB", "team": "GB", "status": ""}],
      "free_agents": [{"name": "...", "position": "RB", "team": "NYG",
                       "waiver": false, "playerKey": "470.p.32417"}],
      "pending_claims": [{"transactionKey": "470.l.1.w.c.8_32417_40114", "add": "...",
                          "addKey": "470.p.32417", "addPosition": "K", "addTeam": "TB",
                          "dropKey": "470.p.40114", "faab": ""}]
    }

`pending_claims` (optional) is OpenCLI `yahoo-fantasy get-pending-claims` output.
Sleeper reads its own pending claims when `SLEEPER_TOKEN` is set. Either way a
pending add takes a roster spot, so later rows don't count the same open spot.

`playerKey` is optional. When present on a Yahoo row, the sheet links that
player to his Yahoo page; otherwise it links to his Sleeper page.

Both entry points take optional `signals` (see `analytics.signals`): sourced
news facts that zero injured weeks, scale role changes, and add players who
step up to the pool.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from sleeper.analytics.external_scoring import (
    YAHOO_SLOT_RENAME,
    parse_modifiers,
    yahoo_roster_positions,
    yahoo_scoring_settings,
)
from sleeper.analytics.league_model import starting_slots
from sleeper.analytics.lineup_fixes import lineup_fixes, lineup_holes, wire_hole_fills
from sleeper.analytics.name_match import Candidate, NameIndex, normalize_name
from sleeper.analytics.signals import PlayerNews, apply_to_points, parse_signals, why_text
from sleeper.analytics.start_sit import build_candidate
from sleeper.analytics.waiver_sheet import (
    SheetPlayer,
    build_plan,
    build_sheet,
    roster_capacity,
    waiver_state,
)
from sleeper.client import SleeperClient
from sleeper.enrichment.projections import score_projection

#: Last fantasy week counted in rest-of-season gain (playoffs end week 17).
LAST_WEEK = 17
TRENDING_LIMIT = 50
TRENDING_HOURS = 48
SHEET_POSITIONS = ("QB", "RB", "WR", "TE", "K", "DEF")
#: Rows per position on the posted sheet.
MAX_PER_POSITION = 2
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


async def _nfl_context(client: SleeperClient, week: Optional[int], today: Optional[str]) -> dict:
    """Season, weeks, schedule, players, projections and trending: league-independent."""
    state = await client.state.get_state()
    season, lock_week = str(state.season), int(state.week)
    schedule = await client.projections.get_schedule(season)
    lock_games = [g for g in schedule if int(g.get("week") or 0) == lock_week]
    recent_games = [g for g in schedule if lock_week - 1 <= int(g.get("week") or 0) <= lock_week]
    this_week = week or sheet_week(lock_week, lock_games, today or _today())
    weeks = list(range(this_week, LAST_WEEK + 1))
    players = await client.get_all_players()
    week_projs = await asyncio.gather(*(
        client.projections.get_week(season, w, position=SHEET_POSITIONS) for w in weeks
    ))
    trending = await client.players.get_trending("add", lookback_hours=TRENDING_HOURS, limit=TRENDING_LIMIT)
    ctx = {
        "season": season, "lock_week": lock_week, "lock_games": lock_games,
        "recent_games": recent_games,
        "this_week": this_week, "weeks": weeks, "players": players,
        "week_projs": week_projs, "trending": {t.player_id for t in trending},
    }
    ctx["name_index"] = _name_index(ctx)
    return ctx


def _points_by_week(ctx: Mapping[str, Any], scoring: Mapping[str, float]) -> dict[str, dict[int, float]]:
    """Projected points per player per week under one league's scoring."""
    points: dict[str, dict[int, float]] = {}
    for week, projs in zip(ctx["weeks"], ctx["week_projs"]):
        for proj in projs:
            if week == ctx["lock_week"]:
                # Games still to play this week: today's injury tag is for them.
                cand = build_candidate(proj, scoring)
                if cand.available:
                    points.setdefault(proj.player_id, {})[week] = cand.projected_points
            elif week == ctx["this_week"] and proj.injury_status in LONG_ABSENCE:
                # Next week: last week's Out/Doubtful says nothing yet, but IR does.
                continue
            elif proj.has_projection and not proj.is_bye and proj.team:
                # Sleeper stamps today's injury tag on every future week, so it
                # cannot be trusted past this week. Its projections can: it
                # publishes none while a player is expected out (A.J. Brown,
                # IR, resumes week 13; Spears week 15), so a week with a
                # projection is a week he is expected to play.
                points.setdefault(proj.player_id, {})[week] = score_projection(proj, scoring).points
    return points


def sleeper_player_url(player_id: str, name: str) -> str:
    """Sleeper's public player page, e.g. sleeper.com/nfl/players/caleb-douglas-13296."""
    slug = "-".join("".join(ch for ch in w.lower() if ch.isalnum()) for w in name.split())
    slug = "-".join(part for part in slug.split("-") if part)
    return f"https://sleeper.com/nfl/players/{slug}-{player_id}" if slug else f"https://sleeper.com/nfl/players/{player_id}"


def yahoo_player_url(player_key: str) -> Optional[str]:
    """Yahoo's player page from a key like `470.p.32417`. None when the key has no player id."""
    pid = str(player_key).rsplit(".p.", 1)[-1] if ".p." in str(player_key) else ""
    return f"https://sports.yahoo.com/nfl/players/{pid}/" if pid.isdigit() else None


def _sheet_player(ctx: Mapping[str, Any], points: Mapping[str, dict], pid: str,
                  news: Optional[Mapping[str, PlayerNews]] = None,
                  link: Optional[str] = None) -> Optional[SheetPlayer]:
    p = ctx["players"].get(pid)
    if p is None or p.position not in SHEET_POSITIONS:
        return None
    name = getattr(p, "full_name", None) or " ".join(x for x in (p.first_name, p.last_name) if x)
    name = name or pid
    mine = (news or {}).get(pid)
    why = why_text(mine)
    if why:
        why["links"] = _mentioned_players(ctx, why["text"])
    return SheetPlayer(
        player_id=pid, name=name, position=p.position, team=p.team,
        points=apply_to_points(points.get(pid, {}), mine, p.position, ctx["weeks"]),
        injury_status=getattr(p, "injury_status", None),
        link=link or sleeper_player_url(pid, name), why=why,
        depth=getattr(p, "depth_chart_order", None),
    )


def _mentioned_players(ctx: Mapping[str, Any], text: str) -> list[dict]:
    """Players named in a reason ("Erick All torn ACL"), each with his Sleeper page, so the
    message can link every name it shows. Only a two- or three-word run that matches exactly one
    active player counts; anything ambiguous stays plain text.

    ponytail: scans word runs against the name index; a nickname or last-name-only mention is
    not linked. Have the news dig return the teammate's id if that matters.
    """
    index = ctx.get("name_index") or _name_index(ctx)
    words = text.replace("(", " ").replace(")", " ").replace(",", " ").split()
    found: dict[str, dict] = {}
    for size in (3, 2):
        for i in range(len(words) - size + 1):
            shown = " ".join(words[i:i + size])
            active = [c for c in index.by_key.get(normalize_name(shown), []) if c.active]
            if len(active) == 1 and not any(shown in k for k in found):
                found[shown] = {"name": shown, "link": sleeper_player_url(active[0].player_id, active[0].name)}
    return list(found.values())


def _team_kickoffs(ctx: Mapping[str, Any]) -> tuple[dict[str, int], set[str]]:
    """Each team's latest kickoff this week or last, and the teams playing this week.

    Last week's games count: a player whose team played after the last waiver run stays
    claim-only until the next run, even once the NFL week has rolled over.
    """
    playing: set[str] = set()
    for g in ctx["lock_games"]:
        playing.update((g["home"], g["away"]))
    kickoff: dict[str, int] = {}
    for g in ctx.get("recent_games", ctx["lock_games"]):
        if g.get("status") == "pre_game":
            continue
        for side in ("home", "away"):
            kickoff[g[side]] = max(kickoff.get(g[side], 0), _kickoff_ms(g["date"]))
    return kickoff, playing


def _last_waiver_run_ms(now_ms: int, weekday: int) -> int:
    """The latest weekly waiver run at or before `now_ms`: `weekday` (Monday 0) at 3am ET, DST-aware."""
    from zoneinfo import ZoneInfo
    now = datetime.fromtimestamp(now_ms / 1000, ZoneInfo("America/New_York"))
    at = now.replace(hour=3, minute=0, second=0, microsecond=0)
    at -= timedelta(days=(now.weekday() - weekday) % 7)
    if at > now:
        at -= timedelta(days=7)
    return int(at.timestamp() * 1000)


def _next_waiver_run_ms(now_ms: int, weekday: int) -> int:
    """The next weekly waiver run after `now_ms`: `weekday` (Monday 0) at 3am ET, DST-aware."""
    from zoneinfo import ZoneInfo
    now = datetime.fromtimestamp(now_ms / 1000, ZoneInfo("America/New_York"))
    at = now.replace(hour=3, minute=0, second=0, microsecond=0)
    at += timedelta(days=(weekday - now.weekday()) % 7)
    if at <= now:
        at += timedelta(days=7)
    return int(at.timestamp() * 1000)


def _name_index(ctx: Mapping[str, Any]) -> NameIndex:
    return NameIndex.build(
        Candidate(player_id=pid, name=getattr(p, "full_name", None) or "", position=p.position or "",
                  team=p.team, active=bool(p.team))
        for pid, p in ctx["players"].items()
        if p.position in SHEET_POSITIONS
    )


def resolve_signals(ctx: Mapping[str, Any], signals: Optional[list],
                    index: Optional[NameIndex] = None) -> tuple[list[dict], list[dict]]:
    """Give every signal a Sleeper id. Articles name players; the matcher that resolves Yahoo
    names resolves these too. Returns (signals with ids, names that matched nobody)."""
    if not signals:
        return [], []
    index = index or ctx.get("name_index") or _name_index(ctx)
    resolved: list[dict] = []
    unmatched: list[dict] = []
    for s in signals:
        if s.get("player_id"):
            resolved.append(s)
            continue
        pid, why = index.resolve(s.get("name") or "", s.get("position") or "", s.get("team") or "")
        if pid is None:
            unmatched.append({"name": s.get("name"), "team": s.get("team"), "source": s.get("source"),
                              "reason": why})
            continue
        resolved.append({**s, "player_id": pid})
    return resolved, unmatched


def _with_step_ups(points: Mapping[str, dict], news: Mapping[str, PlayerNews]) -> dict[str, dict]:
    """Points keyed by player, plus an empty entry for anyone news says is stepping up,
    so he is considered even when Sleeper projects nothing for him."""
    out = dict(points)
    for pid, n in news.items():
        if n.steps_up and pid not in out:
            out[pid] = {}
    return out


def _drop_option(p: SheetPlayer) -> dict:
    return {"id": p.player_id, "name": p.name, "position": p.position, "team": p.team,
            "depth": p.depth, "link": p.link}


def _finish(ctx, *, header: dict, roster, pool, stash, roster_positions, budget_remaining,
            states, top: int, unmatched: list, signal_count: int = 0,
            signals_unmatched: Optional[list] = None,
            lineup: Optional[list] = None,
            pending_claims: Optional[list[dict]] = None,
            pending_adds: Optional[list[SheetPlayer]] = None) -> dict:
    """Sheet rows, plan, and (when `lineup` is given) this week's lineup fixes as one payload.

    `lineup` is the current starting lineup as (slot label, slot kind, player id) rows,
    see `analytics.lineup_fixes`.

    `pending_claims` are claims already placed (output shape, each with `add_id` and
    `drop_id`), `pending_adds` the claimed players. Waiver rows score against the roster as it
    will be if they clear: each add takes a spot and is never offered as a drop, each drop
    frees one (a dropped reserve player leaves the stash too). That way a second drop-less claim
    can't count the same open spot. Lineup fixes stay on today's roster and stash, since nobody
    pending can start yet.
    """
    pending_claims = pending_claims or []
    pending_adds = pending_adds or []
    leaving = {c["drop_id"] for c in pending_claims if c.get("drop_id")}
    coming = {p.player_id for p in pending_adds}
    after = [p for p in roster if p.player_id not in leaving] + pending_adds
    pool = [p for p in pool if p.player_id not in coming]
    stash_after = [p for p in stash if p.player_id not in leaving]
    rows = build_sheet(
        after, pool, roster_positions, ctx["weeks"],
        budget_remaining=budget_remaining, waiver_states=states,
        trending=ctx["trending"], stash=stash_after, undroppable=set(coming), top=top,
        max_per_position=MAX_PER_POSITION,
    )
    plan = build_plan(after, pool, roster_positions, ctx["weeks"], waiver_states=states,
                      stash=stash_after, undroppable=set(coming))
    droppable = sorted((p for p in after if p.player_id not in coming),
                       key=lambda p: sum(p.points.get(w, 0.0) for w in ctx["weeks"]))
    fixes = lineup_fixes(roster, stash, lineup, ctx["this_week"]) if lineup else []
    holes = lineup_holes(roster, stash, lineup, ctx["this_week"], fixes=fixes) if lineup else []
    fills = wire_hole_fills(
        holes, pool, after, stash_after, roster_positions, ctx["weeks"],
        waiver_states=states, budget_remaining=budget_remaining,
    ) if lineup and holes else []
    return {
        **header,
        "week": ctx["this_week"],
        "weeks": ctx["weeks"],
        "budget_remaining": budget_remaining,
        "rows": [r.to_dict() for r in rows],
        "plan": plan,
        "pending_claims": pending_claims,
        "open_spots": max(0, roster_capacity(roster_positions) - len(after)),
        # Who a claim could drop, least rest-of-season value first: the drop menu.
        "drop_options": [_drop_option(p) for p in droppable],
        "lineup_fixes": fixes,
        "lineup_holes": holes,
        "hole_fills": fills,
        "unmatched": unmatched,
        "signals_used": signal_count,
        "signals_unmatched": signals_unmatched or [],
        # Who is on the team, so a news reader can watch them too.
        "roster": [{"player_id": p.player_id, "name": p.name, "position": p.position, "team": p.team}
                   for p in list(roster) + list(stash)],
        # Ids a news reader can call "free in this league".
        "free_agent_ids": [p.player_id for p in pool],
    }


# ---------------------------------------------------------------------------
# Sleeper
# ---------------------------------------------------------------------------

async def afetch_waiver_sheet(
    *,
    league_id: Optional[str] = None,
    roster_id: Optional[int] = None,
    username: Optional[str] = None,
    league_filter: Optional[str] = None,
    top: int = 10,
    week: Optional[int] = None,
    today: Optional[str] = None,
    signals: Optional[list] = None,
) -> dict:
    """Build the waiver sheet for one Sleeper team.

    Pass `league_id` and `roster_id`, or `username` (plus `league_filter` when
    the user has several leagues). `week` overrides the target week; by
    default it is the week the next waiver run feeds (see `sheet_week`).
    `signals` are sourced news facts (`analytics.signals`) applied to points.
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
        ctx = await _nfl_context(client, week, today)
        lock_week = ctx["lock_week"]
        transactions = [t for w in range(max(1, lock_week - 2), lock_week + 1)
                        for t in await client.leagues.get_transactions(league_id, w)]

    resolved, sig_unmatched = resolve_signals(ctx, signals)
    news = parse_signals(resolved)
    points = _with_step_ups(_points_by_week(ctx, league.scoring_settings or {}), news)
    reserve = set(mine.reserve or [])
    roster = [sp for pid in mine.players
              if pid not in reserve and (sp := _sheet_player(ctx, points, pid, news))]
    stash = [sp for pid in reserve if (sp := _sheet_player(ctx, points, pid, news))]
    rostered = {pid for r in rosters for pid in (r.players or [])}
    pool = [sp for pid in points if pid not in rostered and (sp := _sheet_player(ctx, points, pid, news))]

    settings = league.settings or {}
    clear_days = int(settings.get("waiver_clear_days") or 2)
    budget_total = settings.get("waiver_budget")
    used = mine.settings.waiver_budget_used if mine.settings else 0
    budget_remaining = int(budget_total) - used if settings.get("waiver_type") == 2 and budget_total else None

    now = _now_ms()
    # ponytail: a failed claim can be rejected on the spot (player already playing), so only a
    # completed claim marks a waiver run. A run where every claim failed is missed, which errs
    # toward "claim"; read the league's waiver schedule if that ever bites.
    last_run = max((t.status_updated or 0 for t in transactions
                    if t.type == "waiver" and t.status == "complete"), default=0)
    dropped_at: dict[str, int] = {}
    for t in transactions:
        if t.status == "complete":
            for pid in (t.drops or {}):
                dropped_at[pid] = max(dropped_at.get(pid, 0), t.status_updated or t.created or 0)
    kickoff, playing = _team_kickoffs(ctx)
    states = {
        sp.player_id: waiver_state(
            dropped_at_ms=dropped_at.get(sp.player_id),
            team_kickoff_ms=kickoff.get(sp.team or ""),
            team_on_bye=bool(sp.team) and sp.team not in playing,
            now_ms=now, last_waiver_run_ms=last_run, clear_days=clear_days,
        )
        for sp in pool
    }
    slots = starting_slots(league.roster_positions or [])
    starters = list(mine.starters or [])
    lineup = [(s, s, starters[i] if i < len(starters) and starters[i] != "0" else None)
              for i, s in enumerate(slots)]
    header = {"platform": "sleeper", "league": league.name, "league_id": league_id,
              "roster_id": mine.roster_id, "owner_id": mine.owner_id,
              "waiver_position": mine.settings.waiver_position if mine.settings else None,
              "next_waiver_run": _next_waiver_run_ms(now, int(settings.get("waiver_day_of_week") or 2))}
    claims: list[dict] = []
    adds: list[SheetPlayer] = []
    if os.environ.get("SLEEPER_TOKEN"):
        try:
            raw = await asyncio.to_thread(_read_pending_waivers, league_id, mine.roster_id)
        except Exception as e:  # noqa: BLE001 - any auth/API failure only costs the pending view
            header["pending_error"] = str(e)
        else:
            by_id = {p.player_id: p for p in roster + stash}
            claims, adds = _sleeper_pending(ctx, points, news, raw, by_id)
    return _finish(
        ctx,
        header=header,
        roster=roster, pool=pool, stash=stash, roster_positions=league.roster_positions or [],
        budget_remaining=budget_remaining, states=states, top=top, unmatched=[],
        signal_count=sum(len(n.signals) for n in news.values()), signals_unmatched=sig_unmatched,
        lineup=lineup, pending_claims=claims, pending_adds=adds,
    )


def _read_pending_waivers(league_id: str, roster_id: int) -> list[dict]:
    from sleeper.auth import SleeperAuthClient
    with SleeperAuthClient() as auth:
        return auth.get_pending_waivers(league_id, roster_id)


def _claim(txn: str, leg: Optional[int], add: SheetPlayer, drop: Optional[SheetPlayer],
           bid: Optional[int]) -> dict:
    """One pending claim in the sheet payload."""
    out = {"transaction_id": txn, "leg": leg, "bid": bid,
           "add": add.name, "add_id": add.player_id, "add_link": add.link,
           "add_position": add.position, "add_team": add.team, "add_depth": add.depth}
    if drop:
        out.update({"drop": drop.name, "drop_id": drop.player_id, "drop_link": drop.link,
                    "drop_position": drop.position, "drop_team": drop.team, "drop_depth": drop.depth})
    return out


def _sleeper_pending(ctx, points, news, raw: list[dict],
                     by_id: Mapping[str, SheetPlayer]) -> tuple[list[dict], list[SheetPlayer]]:
    """Pending Sleeper claims as payload rows plus the claimed players. A claim whose player
    the sheet can't place (no position it tracks) is skipped."""
    claims: list[dict] = []
    adds: list[SheetPlayer] = []
    for t in raw:
        for pid in t["adds"]:
            add = _sheet_player(ctx, points, pid, news)
            if add is None:
                continue
            drop = next((by_id[d] for d in t["drops"] if d in by_id), None)
            claims.append(_claim(t["transaction_id"], t.get("leg"), add, drop, t.get("bid")))
            adds.append(add)
    return claims, adds


def fetch_waiver_sheet(**kw) -> dict:
    return asyncio.run(afetch_waiver_sheet(**kw))


# ---------------------------------------------------------------------------
# External (Yahoo and anything else that can describe its league as JSON)
# ---------------------------------------------------------------------------

#: Roster statuses that mean the player is on injured reserve, not active.
_IR_STATUSES = frozenset({"IR", "IR-R", "PUP", "NA", "SUSP", "O-IR"})
#: Yahoo slots that are not part of the starting lineup.
_NON_LINEUP_SLOTS = frozenset({"BN", "IR", "IR+", "NA"})


async def afetch_external_waiver_sheet(
    league: Mapping[str, Any],
    *,
    top: int = 10,
    week: Optional[int] = None,
    today: Optional[str] = None,
    signals: Optional[list] = None,
) -> dict:
    """Waiver sheet for a non-Sleeper league described as JSON (see module docstring)."""
    async with SleeperClient() as client:
        ctx = await _nfl_context(client, week, today)

    modifiers = parse_modifiers(league.get("stat_modifiers") or "")
    scoring, unmapped_stats = yahoo_scoring_settings(modifiers)
    if not scoring:
        raise ValueError("League JSON has no stat_modifiers to score with")
    roster_positions = yahoo_roster_positions(league.get("roster_slots") or "")
    index = ctx["name_index"]
    resolved, sig_unmatched = resolve_signals(ctx, signals, index)
    news = parse_signals(resolved)
    points = _with_step_ups(_points_by_week(ctx, scoring), news)
    unmatched: list[dict] = []

    def match(row: Mapping[str, Any], source: str) -> Optional[SheetPlayer]:
        pid, why = index.resolve(row.get("name") or "", row.get("position") or "", row.get("team") or "")
        if pid is None:
            unmatched.append({"name": row.get("name"), "position": row.get("position"),
                              "team": row.get("team"), "source": source, "reason": why})
            return None
        link = yahoo_player_url(row["playerKey"]) if row.get("playerKey") else None
        return _sheet_player(ctx, points, pid, news, link)

    roster: list[SheetPlayer] = []
    stash: list[SheetPlayer] = []
    lineup: list[tuple[str, str, Optional[str]]] = []
    keys: dict[str, str] = {}
    for row in league.get("roster") or []:
        sp = match(row, "roster")
        slot = str(row.get("slot") or "").upper()
        kind = YAHOO_SLOT_RENAME.get(slot, slot)
        if kind and kind not in _NON_LINEUP_SLOTS:
            lineup.append((slot, kind, sp.player_id if sp else None))
        if sp is None:
            continue
        if row.get("playerKey"):
            keys[sp.player_id] = row["playerKey"]
        status = str(row.get("status") or "").upper()
        (stash if status in _IR_STATUSES else roster).append(sp)
    mine = {p.player_id for p in roster + stash}
    pool: list[SheetPlayer] = []
    states: dict[str, str] = {}
    kickoff, playing = _team_kickoffs(ctx)
    now = _now_ms()
    # ponytail: Yahoo's free-agent list does not say who is on waivers, so a player whose team
    # kicked off since the last Wednesday run (Yahoo's default, ~3am ET) counts as a claim.
    # Leagues with another waiver day need that day in the league JSON.
    last_run = _last_waiver_run_ms(now, 2)
    for row in league.get("free_agents") or []:
        sp = match(row, "free_agents")
        if sp is None or sp.player_id in mine:
            continue
        if row.get("playerKey"):
            keys[sp.player_id] = row["playerKey"]
        pool.append(sp)
        if "waiver" in row:
            states[sp.player_id] = "waivers" if row["waiver"] else "free"
            continue
        states[sp.player_id] = waiver_state(
            dropped_at_ms=None, team_kickoff_ms=kickoff.get(sp.team or ""),
            team_on_bye=bool(sp.team) and sp.team not in playing,
            now_ms=now, last_waiver_run_ms=last_run, clear_days=0,
        )

    claims: list[dict] = []
    adds: list[SheetPlayer] = []
    id_by_key = {key: pid for pid, key in keys.items()}
    by_id = {p.player_id: p for p in roster + stash}
    for row in league.get("pending_claims") or []:
        add = match({"name": row.get("add"), "position": row.get("addPosition"),
                     "team": row.get("addTeam"), "playerKey": row.get("addKey")}, "pending_claims")
        if add is None:
            continue
        keys[add.player_id] = row.get("addKey") or ""
        drop = by_id.get(id_by_key.get(row.get("dropKey") or "", ""))
        faab = str(row.get("faab") or "")
        claim = _claim(row.get("transactionKey") or "", None, add, drop,
                       int(faab) if faab.isdigit() else None)
        claim["add_key"] = row.get("addKey")
        if drop:
            claim["drop_key"] = row.get("dropKey")
        claims.append(claim)
        adds.append(add)

    budget = league.get("budget_remaining") if league.get("uses_faab") else None
    out = _finish(
        ctx,
        header={"platform": league.get("platform") or "external", "league": league.get("league"),
                "next_waiver_run": _next_waiver_run_ms(now, 2)},
        roster=roster, pool=pool, stash=stash, roster_positions=roster_positions,
        budget_remaining=budget, states=states, top=top, unmatched=unmatched,
        signal_count=sum(len(n.signals) for n in news.values()), signals_unmatched=sig_unmatched,
        lineup=lineup, pending_claims=claims, pending_adds=adds,
    )
    # Yahoo writes take Yahoo player keys, not the Sleeper ids the math runs on.
    for fix in out["lineup_fixes"]:
        fix["start_key"] = keys.get(fix["start_id"])
        fix["bench_key"] = keys.get(fix["bench_id"]) if fix["bench_id"] else None
    for r in out["rows"]:
        r["key"] = keys.get(r["player_id"])
        r["drop_key"] = keys.get(r["drop_id"]) if r.get("drop_id") else None
    for o in out["drop_options"]:
        o["key"] = keys.get(o["id"])
    if unmapped_stats:
        out["unmapped_stats"] = unmapped_stats
    return out


def fetch_external_waiver_sheet(league: Mapping[str, Any], **kw) -> dict:
    return asyncio.run(afetch_external_waiver_sheet(league, **kw))
