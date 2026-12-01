"""Usage deltas: recent snap and opportunity share vs a player's own earlier average."""
from sleeper.analytics.usage import (
    MIN_BASE_WEEKS,
    WeekUsage,
    risers_and_fallers,
    usage_deltas,
    usage_signals,
)


def weeks(pid, pos, snaps, opps, name=None):
    """WeekUsage rows for weeks 1..n from parallel snap and opportunity lists."""
    return [WeekUsage(sleeper_id=pid, name=name or pid, team="T", position=pos, week=i + 1,
                      snap_share=s, opp_share=o)
            for i, (s, o) in enumerate(zip(snaps, opps))]


def test_a_role_jump_is_a_riser():
    rows = weeks("rb", "RB", [0.35] * 5 + [0.95], [0.15] * 5 + [0.43])
    up, down = risers_and_fallers(usage_deltas(rows, 6, recent=1))
    assert [d.sleeper_id for d in up] == ["rb"] and down == []
    assert round(up[0].opp_move, 2) == 0.28


def test_small_moves_are_noise():
    rows = weeks("wr", "WR", [0.80] * 5 + [0.88], [0.20] * 5 + [0.24])
    assert risers_and_fallers(usage_deltas(rows, 6)) == ([], [])


def test_snaps_without_touches_is_not_a_riser():
    rows = weeks("wr", "WR", [0.20] * 5 + [0.70], [0.05] * 5 + [0.06])
    up, _ = risers_and_fallers(usage_deltas(rows, 6))
    assert up == []


def test_a_debut_has_no_baseline():
    rows = weeks("new", "RB", [0.10] * (MIN_BASE_WEEKS - 1) + [0.90], [0.05] * (MIN_BASE_WEEKS - 1) + [0.40])
    assert usage_deltas(rows, MIN_BASE_WEEKS) == []


def test_quarterbacks_are_left_out():
    rows = weeks("qb", "QB", [0.05] * 5 + [1.0], [0.0] * 6)
    assert usage_deltas(rows, 6) == []


def test_positions_are_interleaved():
    rows = (weeks("rb1", "RB", [0.3] * 5 + [0.9], [0.1] * 5 + [0.5])
            + weeks("rb2", "RB", [0.3] * 5 + [0.9], [0.1] * 5 + [0.45])
            + weeks("wr1", "WR", [0.3] * 5 + [0.8], [0.08] * 5 + [0.2]))
    up, _ = risers_and_fallers(usage_deltas(rows, 6), top=2)
    assert {d.position for d in up} == {"RB", "WR"}


def test_signals_cover_the_target_weeks_and_quote_the_numbers():
    rows = (weeks("rb", "RB", [0.35] * 5 + [0.95], [0.15] * 5 + [0.43], name="Emmett Johnson")
            + weeks("hurt", "TE", [0.87] * 5 + [0.09], [0.18] * 5 + [0.02], name="Colston Loveland"))
    sigs = usage_signals(usage_deltas(rows, 6, recent=1), [7, 8])
    up = next(s for s in sigs if s["kind"] == "role_up")
    down = next(s for s in sigs if s["kind"] == "role_down")
    assert up["weeks"] == [7, 8] and up["source"] == "usage" and up["player_id"] == "rb"
    assert "35%→95%" in up["quote"]
    # A snap-share collapse is likely an in-game injury, so it is low confidence.
    assert down["confidence"] == "low" and down["magnitude"] < 0


def test_missing_snap_data_is_not_a_collapse():
    from dataclasses import replace
    rows = weeks("wr", "WR", [0.8] * 6, [0.3] * 5 + [0.05], name="No Snaps")
    deltas = [replace(d, snap_now=None, snap_before=None) for d in usage_deltas(rows, 6, recent=1)]
    down = next(s for s in usage_signals(deltas, [7]) if s["kind"] == "role_down")
    assert down["confidence"] == "medium"
