"""News signals: how sourced facts change points, the pool, links and the row's why."""
from sleeper.agent.waiver_sheet import sleeper_player_url, yahoo_player_url
from sleeper.analytics.signals import (
    MAX_SCALE,
    STEP_UP_FLOOR,
    apply_to_points,
    parse_signals,
    why_text,
)
from sleeper.analytics.waiver_sheet import SheetPlayer, build_sheet

W = [13, 14, 15]


def news_for(*raw):
    return parse_signals(raw)


def test_out_zeroes_only_its_weeks():
    news = news_for({"player_id": "k", "kind": "out", "weeks": [13]})["k"]
    assert apply_to_points({13: 8.1, 14: 8.0, 15: 7.9}, news, "RB", W) == {13: 0.0, 14: 8.0, 15: 7.9}


def test_role_up_scales_its_weeks():
    news = news_for({"player_id": "c", "kind": "role_up", "weeks": [13, 14], "magnitude": 0.25})["c"]
    assert apply_to_points({13: 8.0, 14: 8.0, 15: 8.0}, news, "WR", W) == {13: 10.0, 14: 10.0, 15: 8.0}


def test_role_change_is_capped_both_ways():
    up = news_for({"player_id": "a", "kind": "role_up", "weeks": [13], "magnitude": 0.8})["a"]
    down = news_for({"player_id": "b", "kind": "role_down", "weeks": [13], "magnitude": -0.8})["b"]
    assert apply_to_points({13: 10.0}, up, "WR", [13])[13] == round(10 * (1 + MAX_SCALE), 2)
    assert apply_to_points({13: 10.0}, down, "WR", [13])[13] == round(10 * (1 - MAX_SCALE), 2)


def test_out_beats_a_role_signal_in_the_same_week():
    news = news_for(
        {"player_id": "x", "kind": "role_up", "weeks": [13], "magnitude": 0.3, "confidence": "high"},
        {"player_id": "x", "kind": "out", "weeks": [13], "confidence": "low"},
    )["x"]
    assert apply_to_points({13: 9.0}, news, "RB", [13])[13] == 0.0


def test_steps_up_with_no_projection_gets_a_floor():
    news = news_for({"player_id": "s", "kind": "steps_up", "weeks": [13], "magnitude": 0.2})["s"]
    assert apply_to_points({}, news, "WR", [13])[13] == round(STEP_UP_FLOOR["WR"] * 1.2, 2)


def test_steps_up_with_no_magnitude_still_gets_the_floor():
    news = news_for({"player_id": "s", "kind": "steps_up", "weeks": [13]})["s"]
    assert apply_to_points({}, news, "WR", [13])[13] == STEP_UP_FLOOR["WR"]


def test_role_up_never_gets_the_floor_or_joins_the_pool():
    news = news_for({"player_id": "r", "kind": "role_up", "weeks": [13], "magnitude": 0.2})["r"]
    assert apply_to_points({}, news, "WR", [13])[13] == 0.0
    assert not news.steps_up


def test_steps_up_floor_only_in_its_weeks():
    news = news_for(
        {"player_id": "s", "kind": "steps_up", "weeks": [14]},
        {"player_id": "s", "kind": "role_up", "weeks": [13], "magnitude": 0.2},
    )["s"]
    assert apply_to_points({}, news, "WR", [13, 14]) == {13: 0.0, 14: STEP_UP_FLOOR["WR"]}


def test_buzz_and_returns_change_nothing():
    news = news_for(
        {"player_id": "r", "kind": "buzz", "weeks": [13], "magnitude": 0.9},
        {"player_id": "r", "kind": "returns", "weeks": [14]},
    )["r"]
    assert apply_to_points({13: 5.0, 14: 6.0}, news, "RB", [13, 14]) == {13: 5.0, 14: 6.0}


def test_unknown_kinds_and_idless_rows_are_dropped():
    news = parse_signals([{"player_id": "", "kind": "out"}, {"player_id": "z", "kind": "maybe"}])
    assert news == {}


def test_why_prefers_the_injury_fact_and_keeps_the_source():
    news = news_for(
        {"player_id": "k", "kind": "buzz", "source": "reddit"},
        {"player_id": "k", "kind": "out", "weeks": [13], "because_of": "back",
         "source": "rotowire", "url": "https://x", "quote": "ruled out"},
    )["k"]
    why = why_text(news)
    assert why["kind"] == "out" and why["source"] == "rotowire" and why["url"] == "https://x"
    assert why["text"] == "out (back), week 13"


def _fa(pid, pos, pts, **kw):
    return SheetPlayer(player_id=pid, name=pid, position=pos, points=dict(zip(W, pts)), **kw)


def test_an_out_signal_drops_the_player_off_the_sheet():
    """Knight, Nov 30: tagged Out, still projected 8.1. With an out signal for the
    target week only, his remaining gain falls below a healthy add's."""
    slots = ["RB", "RB", "WR", "BN", "BN"]
    roster = [_fa("rb1", "RB", [14, 14, 14]), _fa("rb2", "RB", [5, 5, 5]), _fa("wr1", "WR", [10, 10, 10]),
              _fa("bn1", "WR", [1, 1, 1]), _fa("bn2", "WR", [1, 1, 1])]
    knight_pts = {13: 8.1, 14: 8.1, 15: 8.1}
    healthy = _fa("healthy", "RB", [7.5, 7.5, 7.5])

    plain = build_sheet(roster, [_fa("knight", "RB", [8.1] * 3), healthy], slots, W, top=2)
    assert plain[0].player_id == "knight"

    news = news_for({"player_id": "knight", "kind": "out", "weeks": [13, 14]})["knight"]
    hurt = SheetPlayer(player_id="knight", name="knight", position="RB",
                       points=apply_to_points(knight_pts, news, "RB", W), why=why_text(news))
    after = build_sheet(roster, [hurt, healthy], slots, W, top=2)
    assert after[0].player_id == "healthy"
    row = next(r for r in after if r.player_id == "knight")
    assert row.why["kind"] == "out"


def test_rows_carry_link_and_why_into_json():
    p = _fa("13296", "WR", [9, 9, 9], link="https://sleeper.com/nfl/players/caleb-douglas-13296",
            why={"text": "stepping up", "kind": "steps_up", "source": "pff", "url": "u", "quote": "q"})
    roster = [_fa("w1", "WR", [3, 3, 3])]
    row = build_sheet(roster, [p], ["WR", "BN"], W, top=1)[0].to_dict()
    assert row["link"].endswith("caleb-douglas-13296")
    assert row["why"]["source"] == "pff"
    bare = build_sheet(roster, [_fa("x", "WR", [9, 9, 9])], ["WR", "BN"], W, top=1)[0].to_dict()
    assert "link" not in bare and "why" not in bare


def test_player_urls():
    assert sleeper_player_url("13296", "Caleb Douglas") == "https://sleeper.com/nfl/players/caleb-douglas-13296"
    assert sleeper_player_url("8136", "Rachaad White Jr.") == "https://sleeper.com/nfl/players/rachaad-white-jr-8136"
    assert sleeper_player_url("4017", "Ja'Marr Chase") == "https://sleeper.com/nfl/players/jamarr-chase-4017"
    assert yahoo_player_url("470.p.32417") == "https://sports.yahoo.com/nfl/players/32417/"
    assert yahoo_player_url("garbage") is None


class _P:
    def __init__(self, name, pos, team):
        self.full_name, self.position, self.team = name, pos, team


def test_signals_without_ids_are_resolved_by_name():
    from sleeper.agent.waiver_sheet import resolve_signals
    ctx = {"players": {"13311": _P("Josh Cameron", "WR", "JAX"), "8122": _P("Zonovan Knight", "RB", "ARI")}}
    resolved, unmatched = resolve_signals(ctx, [
        {"name": "Josh Cameron", "team": "JAX", "kind": "steps_up"},
        {"name": "Bam Knight", "team": "ARI", "position": "RB", "kind": "out"},
        {"player_id": "999", "name": "Has Id", "kind": "buzz"},
        {"name": "Nobody Real", "kind": "buzz", "source": "reddit"},
    ])
    assert [s["player_id"] for s in resolved] == ["13311", "8122", "999"]
    assert unmatched == [{"name": "Nobody Real", "team": None, "source": "reddit", "reason": "no player with that name"}]
