"""
Question-quality statistics and scoring.

Per-question counters live in the ``QuestionStats`` collection (``_id`` = ``qb_id``), separate from the
question documents so that a re-import of the question pool never wipes them (``qb_id`` is a stable
content hash, see ``maintenance/import_audita.py``).

Counters (all incremented with ``$inc``):

- ``plays``            games the question was played in
- ``exposures``        player-plays (sum of the number of players over those games)
- ``buzzes``           buzzes, correct or not
- ``correct``          correct answers
- ``converted``        plays in which somebody answered correctly
- ``correctPosSum`` /
  ``correctPosCount``  sum/count of where in the question correct buzzes happened (0 = first word, 1 = end)
- ``ratingSum`` /
  ``ratingCount``      1–5 star player ratings (individual ratings are in ``QuestionRatings``)

Everything here is pure (no database access) so it can be unit-tested.
"""
from typing import Any, Dict, List, Optional

# Score weights. They sum to 1; the final score is scaled to 0–100.
WEIGHTS = {
    "rating": 0.4,    # what players say
    "balance": 0.2,   # neither a giveaway nor unanswerable
    "pyramid": 0.2,   # correct buzzes come late, i.e. the early clues are hard (no "transparent" lead-in)
    "clarity": 0.2,   # few wrong buzzes, i.e. clues don't mislead
}

# Smoothing so a question with one or two data points is pulled toward a neutral value instead of
# topping (or bottoming) the board on a fluke.
PRIOR_RATING = 3.0          # neutral star rating
PRIOR_RATING_WEIGHT = 3     # counts as this many ratings
PRIOR_PLAYS = 2             # pseudo-plays for conversion rate and buzz position
TARGET_CONVERSION = 0.6     # share of plays that should end with a correct answer


def _flatten_players(players) -> List[str]:
    """``settings.players`` is a flat list in solo games and ``[team0, team1]`` in team games."""
    if not players:
        return []
    if all(isinstance(p, list) for p in players):
        return [p for team in players for p in team]
    return list(players)


def _position(remaining: Any, length: Optional[float], post_buzz: float) -> Optional[float]:
    """
    Convert "question time remaining at the buzz" into how far through the reading the buzz was (0–1).
    The question clock includes ``post_buzz`` seconds after the reading ends; buzzes in that window count as 1.
    """
    if length is None or not isinstance(remaining, (int, float)):
        return None
    reading = length - post_buzz
    if reading <= 0:
        return None
    return min(1.0, max(0.0, (length - remaining) / reading))


def session_increments(session: Dict[str, Any]) -> Dict[int, Dict[str, float]]:
    """
    Turn one finished game session (the document the socket server POSTs to ``/game``) into ``$inc``
    updates per ``qb_id``.

    Expected shape: ``questions`` is the flat play-order list ``[{id, qb_id, length?}]``;
    ``buzz_recording[round][question]`` holds ``["buzz", remaining, username]`` and
    ``["answer", correct, buzz_time_left, username]`` entries. ``length`` (seconds on the question clock)
    was added later, so older sessions just don't get buzz-position stats.
    """
    questions = session.get("questions") or []
    rounds = session.get("buzz_recording") or []
    settings = session.get("settings") or {}
    post_buzz = float(settings.get("post_buzz_time") or 0)
    n_players = len(_flatten_players(settings.get("players")))

    flat_events = [q_events for rnd in rounds for q_events in rnd]
    out: Dict[int, Dict[str, float]] = {}

    for i, question in enumerate(questions):
        qb_id = question.get("qb_id")
        if qb_id is None:
            continue
        events = flat_events[i] if i < len(flat_events) else []
        length = question.get("length")

        inc = out.setdefault(qb_id, {
            "plays": 0, "exposures": 0, "buzzes": 0, "correct": 0, "converted": 0,
            "correctPosSum": 0.0, "correctPosCount": 0,
        })
        inc["plays"] += 1
        inc["exposures"] += n_players

        last_buzz_remaining: Dict[str, Any] = {}
        any_correct = False
        for event in events:
            if not event:
                continue
            if event[0] == "buzz" and len(event) >= 3:
                inc["buzzes"] += 1
                last_buzz_remaining[event[2]] = event[1]
            elif event[0] == "answer" and len(event) >= 4 and event[1]:
                inc["correct"] += 1
                any_correct = True
                pos = _position(last_buzz_remaining.get(event[3]), length, post_buzz)
                if pos is not None:
                    inc["correctPosSum"] += pos
                    inc["correctPosCount"] += 1
        if any_correct:
            inc["converted"] += 1

    return out


def quality_score(stats: Dict[str, Any]) -> Dict[str, Any]:
    """
    Score a ``QuestionStats`` document. Returns the 0–100 ``score``, each 0–1 component, and the raw
    figures the leaderboard displays.
    """
    plays = stats.get("plays") or 0
    buzzes = stats.get("buzzes") or 0
    correct = stats.get("correct") or 0
    converted = stats.get("converted") or 0
    rating_sum = stats.get("ratingSum") or 0
    rating_count = stats.get("ratingCount") or 0
    pos_sum = stats.get("correctPosSum") or 0
    pos_count = stats.get("correctPosCount") or 0

    avg_rating = (rating_sum + PRIOR_RATING * PRIOR_RATING_WEIGHT) / (rating_count + PRIOR_RATING_WEIGHT)
    rating = (avg_rating - 1) / 4

    conversion = (converted + TARGET_CONVERSION * PRIOR_PLAYS) / (plays + PRIOR_PLAYS)
    balance = 1 - min(1.0, abs(conversion - TARGET_CONVERSION) / TARGET_CONVERSION)

    pyramid = (pos_sum + 0.5 * PRIOR_PLAYS) / (pos_count + PRIOR_PLAYS)

    negs = max(0, buzzes - correct)
    clarity = 1 - (negs + 0.25 * PRIOR_PLAYS) / (buzzes + PRIOR_PLAYS)

    components = {"rating": rating, "balance": balance, "pyramid": pyramid, "clarity": clarity}
    score = 100 * sum(WEIGHTS[k] * v for k, v in components.items())

    return {
        "score": round(score, 1),
        "components": {k: round(v, 3) for k, v in components.items()},
        "plays": plays,
        "buzzes": buzzes,
        "correct": correct,
        "conversionRate": round(converted / plays, 3) if plays else None,
        "avgCorrectBuzzPos": round(pos_sum / pos_count, 3) if pos_count else None,
        "avgRating": round(rating_sum / rating_count, 2) if rating_count else None,
        "ratingCount": rating_count,
    }


def recording_vote_score(audio: Dict[str, Any]) -> float:
    """Same Laplace-smoothed upvote ratio ``_pick_audio`` uses to choose which recording plays."""
    up = audio.get("upvotes") or 0
    down = audio.get("downvotes") or 0
    return (up + 1) / (up + down + 2)
