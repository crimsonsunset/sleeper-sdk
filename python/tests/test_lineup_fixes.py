from sleeper.analytics.lineup_fixes import lineup_fixes
from sleeper.analytics.waiver_sheet import SheetPlayer

W = 13


def _p(pid, pos, pts, status=None, depth=None):
    return SheetPlayer(player_id=pid, name=f"P{pid}", position=pos, points={W: pts}, injury_status=status,
                       depth=depth)


def test_benches_out_starter_and_promotes_bench_into_flex():
    roster = [_p("qb", "QB", 20), _p("rb1", "RB", 0, "Out", depth=1), _p("wr1", "WR", 12),
              _p("flex", "TE", 4), _p("rb2", "RB", 9, depth=2), _p("wr2", "WR", 3)]
    lineup = [("QB", "QB", "qb"), ("RB", "RB", "rb1"), ("WR", "WR", "wr1"), ("W/R/T", "FLEX", "flex")]
    fixes = lineup_fixes(roster, [], lineup, W)
    assert [(f["slot"], f["start_id"], f["bench_id"]) for f in fixes] == [("RB", "rb2", "rb1")]
    assert fixes[0]["gain"] == 9.0
    assert fixes[0]["reason"] == "Prb1 is Out"
    assert (fixes[0]["start_depth"], fixes[0]["bench_position"], fixes[0]["bench_depth"]) == (2, "RB", 1)
    assert fixes[0]["starters"] == ["qb", "rb2", "wr1", "flex"]


def test_fills_empty_slot_and_skips_coin_flips():
    roster = [_p("qb", "QB", 20), _p("qb2", "QB", 19.5), _p("k", "K", 8)]
    lineup = [("QB", "QB", "qb"), ("K", "K", None)]
    fixes = lineup_fixes(roster, [], lineup, W)
    assert [(f["slot"], f["start_id"], f["reason"]) for f in fixes] == [("K", "k", "empty slot")]
    assert fixes[0]["starters"] == ["qb", "k"]
