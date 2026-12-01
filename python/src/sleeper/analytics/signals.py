"""News signals: sourced facts about a player that adjust his projected points.

A signal comes from a news source (Sleeper player news, an article, our own
usage deltas, Reddit) after a model or plain math turned the text into facts.
The model never ranks anyone. These rules are the only way a signal touches a
score, so the sheet's math stays in charge:

* ``out``       zero his points for the signal's weeks.
* ``returns``   no score change; the row says when he is back.
* ``role_up``   scale his points for those weeks by ``1 + magnitude``.
* ``role_down`` scale them by ``1 - |magnitude|``.
* ``steps_up``  same as ``role_up``, and he enters the candidate pool even
                when Sleeper projects nothing for him.
* ``buzz``      display only. Never changes a score.

Role scaling is capped at ``MAX_SCALE`` each way so one excited article can
not move a player more than a third. When signals for the same player and week
conflict, ``out`` wins, then the strongest role signal by confidence.

Signal JSON (one object per player fact)::

    {"player_id": "13311", "name": "Josh Cameron", "kind": "steps_up",
     "weeks": [13, 14], "magnitude": 0.25, "confidence": "high",
     "source": "fantasylife", "url": "https://...", "quote": "...",
     "because_of": "Parker Washington (shoulder)"}
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

#: Biggest share a role signal can add or remove from a week's projection.
MAX_SCALE = 0.35

#: Points a ``steps_up`` player gets in a week Sleeper did not project him,
#: by position, before the step-up scaling. A floor so the sheet can see him;
#: the lineup math still decides whether he starts.
STEP_UP_FLOOR = {"QB": 12.0, "RB": 7.0, "WR": 6.0, "TE": 4.5, "K": 6.0, "DEF": 5.0}

KINDS = frozenset({"out", "returns", "role_up", "role_down", "steps_up", "buzz"})
SCORING_KINDS = frozenset({"out", "role_up", "role_down", "steps_up"})
_CONFIDENCE = {"low": 1, "medium": 2, "high": 3}


@dataclass(frozen=True)
class Signal:
    player_id: str
    kind: str
    weeks: tuple[int, ...] = ()
    magnitude: float = 0.0
    confidence: str = "medium"
    source: str = ""
    url: str = ""
    quote: str = ""
    because_of: str = ""
    name: str = ""

    @property
    def rank(self) -> int:
        return _CONFIDENCE.get(self.confidence, 2)


@dataclass
class PlayerNews:
    """Every signal for one player, plus what they do to his points."""
    signals: list[Signal] = field(default_factory=list)

    def scale_for(self, week: int) -> Optional[float]:
        """Multiplier for one week: 0 when out, None when no scoring signal covers it."""
        here = [s for s in self.signals if s.kind in SCORING_KINDS and week in s.weeks]
        if not here:
            return None
        if any(s.kind == "out" for s in here):
            return 0.0
        best = max(here, key=lambda s: (s.rank, abs(s.magnitude)))
        mag = min(abs(best.magnitude), MAX_SCALE)
        return 1.0 - mag if best.kind == "role_down" else 1.0 + mag

    def headline(self) -> Optional[Signal]:
        """The signal to show on a sheet row: an injury fact first, then the strongest."""
        if not self.signals:
            return None
        order = {"out": 0, "returns": 1, "steps_up": 2, "role_up": 3, "role_down": 4, "buzz": 5}
        return min(self.signals, key=lambda s: (order.get(s.kind, 9), -s.rank))

    @property
    def steps_up(self) -> bool:
        """Any ``steps_up`` signal, which puts an unprojected player in the candidate pool."""
        return any(s.kind == "steps_up" for s in self.signals)

    def steps_up_in(self, week: int) -> bool:
        """A ``steps_up`` signal covers `week`, so an unprojected week gets the floor."""
        return any(s.kind == "steps_up" and week in s.weeks for s in self.signals)


def parse_signals(raw: Iterable[Mapping[str, Any]]) -> dict[str, PlayerNews]:
    """Group raw signal dicts by player id, dropping unknown kinds and id-less rows."""
    out: dict[str, PlayerNews] = {}
    for r in raw or ():
        pid = str(r.get("player_id") or "")
        kind = str(r.get("kind") or "")
        if not pid or kind not in KINDS:
            continue
        sig = Signal(
            player_id=pid, kind=kind,
            weeks=tuple(int(w) for w in (r.get("weeks") or ())),
            magnitude=float(r.get("magnitude") or 0.0),
            confidence=str(r.get("confidence") or "medium"),
            source=str(r.get("source") or ""), url=str(r.get("url") or ""),
            quote=str(r.get("quote") or ""), because_of=str(r.get("because_of") or ""),
            name=str(r.get("name") or ""),
        )
        out.setdefault(pid, PlayerNews()).signals.append(sig)
    return out


def apply_to_points(points: Mapping[int, float], news: Optional[PlayerNews], position: str,
                    weeks: Sequence[int]) -> dict[int, float]:
    """A player's per-week points after his signals. Weeks with no signal are unchanged."""
    out = dict(points)
    if news is None:
        return out
    for w in weeks:
        scale = news.scale_for(w)
        if scale is None:
            continue
        base = out.get(w, 0.0)
        if base <= 0 and scale > 0 and news.steps_up_in(w):
            base = STEP_UP_FLOOR.get(position, 0.0)
        out[w] = round(base * scale, 2)
    return out


def why_text(news: Optional[PlayerNews]) -> Optional[dict]:
    """Short sourced reason for a row, or None when the player has no news."""
    top = news.headline() if news else None
    if top is None:
        return None
    labels = {"out": "out", "returns": "returning", "steps_up": "stepping up",
              "role_up": "role growing", "role_down": "role shrinking", "buzz": "buzz"}
    text = labels.get(top.kind, top.kind)
    if top.because_of:
        text += f" ({top.because_of})"
    if top.kind in ("out", "returns") and top.weeks:
        text += f", weeks {top.weeks[0]}-{top.weeks[-1]}" if len(top.weeks) > 1 else f", week {top.weeks[0]}"
    return {"text": text, "kind": top.kind, "source": top.source, "url": top.url, "quote": top.quote}
