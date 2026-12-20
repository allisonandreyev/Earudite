import random
import unicodedata


def narration_key(transcript):
    if not isinstance(transcript, str):
        return ""

    return " ".join(
        unicodedata.normalize("NFC", transcript).split()
    )


_SEGMENTS_OK = {}  # (qb_id, narration key, tokenizations) -> reference_segments() accepted the row


def sample_unique_narrations(
    rows, completed_texts, human_ids, count, pool=None,
    coverage_counts=None, pending_texts=()
):
    from human_reading_verifier import reference_segments

    groups = {}
    covered_ids = {str(qid) for qid in human_ids}

    for row in rows:
        key = narration_key(row.get("transcript"))

        if not key or key in completed_texts:
            continue

        # reference_segments() is pure CPU and took ~1 ms per row: 6 s for the whole AUDITA pool on
        # every "Start Recording". Its verdict depends only on the row's text and tokenizations.
        cache_key = (row.get("qb_id"), key, repr(row.get("tokenizations")))
        valid = _SEGMENTS_OK.get(cache_key)

        if valid is None:
            try:
                reference_segments(row)
                valid = True
            except ValueError:
                valid = False

            if len(_SEGMENTS_OK) > 300000:
                _SEGMENTS_OK.clear()

            _SEGMENTS_OK[cache_key] = valid

        if not valid:
            continue

        groups.setdefault(key, []).append(row)

    if pool == "coverage":
        counts = coverage_counts or {}
        pending = set(pending_texts)

        choices = [
            (key, candidates)
            for key, candidates in groups.items()
            if counts.get(key, 0) > 0
            or any(
                str(row["qb_id"]) in covered_ids
                for row in candidates
            )
        ]

        # Randomize equal-priority groups.
        random.shuffle(choices)

        choices.sort(
            key=lambda item: (
                counts.get(item[0], 0) > 0
                and item[0] not in pending,
                counts.get(item[0], 0) > 0,
                counts.get(item[0], 0)
            ),
            reverse=True
        )

        return [
            random.choice(candidates)
            for _, candidates in choices[:count]
        ]

    covered = []
    uncovered = []

    for candidates in groups.values():
        if any(
            str(row["qb_id"]) in covered_ids
            for row in candidates
        ):
            covered.append(candidates)
        else:
            uncovered.append(candidates)

    random.shuffle(covered)
    random.shuffle(uncovered)

    ordered = (
        covered + uncovered
        if pool == "recorded"
        else uncovered + covered
    )

    return [
        random.choice(candidates)
        for candidates in ordered[:count]
    ]


def original_audio_query():
    return {
        "source": "audita",
        "recType": "normal",
        "audioUrl": {"$type": "string", "$regex": r"\S"},
        "vtt": {"$type": "string", "$regex": r"\S"}
    }


def count_uncovered_audio_questions(db, human_ids):
    """Count additional playable questions unlocked by each prompt."""

    covered = {str(qid) for qid in human_ids}

    playable = {
        str(row["qb_id"])
        for row in db["Audio"].find(
            original_audio_query(), {"qb_id": 1}
        )
        if row.get("qb_id") is not None
    }

    counts = {}
    seen = set()

    for row in db["RecordedQuestions"].find(
        {
            "dataset": "audita",
            "audioUrl": {"$type": "string", "$regex": r"\S"}
        },
        {"qb_id": 1, "transcript": 1}
    ):
        if row.get("qb_id") is None:
            continue

        qid = str(row["qb_id"])
        key = narration_key(row.get("transcript"))

        if (
            not key
            or qid in covered
            or qid not in playable
            or qid in seen
        ):
            continue

        seen.add(qid)
        counts[key] = counts.get(key, 0) + 1

    return counts


def expand_audita_readings(db, readings):
    sources = {
        str(qid): [
            row for row in rows
            if row.get("dataset") == "audita"
            and str(row.get("_id", "")).startswith("local:")
        ]
        for qid, rows in readings.items()
    }

    if not any(sources.values()):
        return readings

    questions = list(db["RecordedQuestions"].find(
        {"dataset": "audita"},
        {"qb_id": 1, "transcript": 1, "audioUrl": 1}
    ))

    by_text = {}

    for question in questions:
        key = narration_key(question.get("transcript"))
        rows = sources.get(str(question.get("qb_id")), [])

        if key and rows:
            by_text.setdefault(key, []).extend(rows)

    playable_ids = {
        str(row["qb_id"])
        for row in db["Audio"].find(
            original_audio_query(), {"qb_id": 1}
        )
        if row.get("qb_id") is not None
    }

    for question in questions:
        qid = question["qb_id"]
        key = narration_key(question.get("transcript"))

        if (
            str(qid) not in playable_ids
            or not question.get("audioUrl")
            or key not in by_text
        ):
            continue

        target = readings.setdefault(qid, [])
        existing = {row["_id"] for row in target}

        for row in by_text[key]:
            if row["_id"] not in existing:
                target.append(row)
                existing.add(row["_id"])

    return readings


def can_share_audita_narration(db, source, target_qid):
    if source.get("dataset") != "audita":
        return False

    try:
        variants = [int(target_qid), str(target_qid)]
    except (ValueError, TypeError):
        return False

    target = db["RecordedQuestions"].find_one({
        "dataset": "audita",
        "qb_id": {"$in": variants}
    })

    if not target or not target.get("audioUrl"):
        return False

    key = narration_key(source.get("transcript"))

    if not key or key != narration_key(target.get("transcript")):
        return False

    query = original_audio_query()
    query["qb_id"] = {"$in": variants}

    return db["Audio"].find_one(query, {"_id": 1}) is not None
