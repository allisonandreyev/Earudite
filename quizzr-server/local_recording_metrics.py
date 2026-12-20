from collections import defaultdict

from local_recording_credit import credit_date, linked_ids


def empty_metrics():
    return {
        "recordedCount": 0,
        "approvedRecordingCount": 0,
        "pendingRecordingCount": 0,
        "rejectedRecordingCount": 0,
        "positiveRatingCount": 0,
        "negativeRatingCount": 0
    }


def local_recording_metrics(
    db, period="alltime", selected_period=None,
    session=None, rows=None, rating_rows=None, eligible_voters=None
):
    if rows is None:
        from local_question_storage import list_batches

        rows = (
            list_batches("approved")
            + list_batches("pending")
            + list_batches("rejected")
        )

    rows = list(rows)

    ids = {
        aid
        for row in rows
        for aid in linked_ids(row)
    }

    legacy = {}

    if ids:
        legacy = {
            doc["_id"]: doc
            for doc in db["Audio"].find(
                {"_id": {"$in": list(ids)}},
                {
                    "userId": 1,
                    "qb_id": 1,
                    "submittedAt": 1
                },
                session=session
            )
        }

    results = defaultdict(empty_metrics)
    seen = set()
    approved_readings = {}

    for row in rows:
        batch_id = row.get("batchId")
        uid = row.get("userId")
        status = row.get("reviewStatus")

        if (
            not batch_id
            or batch_id in seen
            or uid is None
            or status not in ("approved", "pending", "rejected")
        ):
            continue

        seen.add(batch_id)

        links = linked_ids(row)

        if links:
            # Use original submission dates, not migration dates.
            dates = []

            for aid in links:
                doc = legacy.get(aid)

                if (
                    doc
                    and doc.get("userId") == uid
                    and str(doc.get("qb_id"))
                        == str(row.get("questionId"))
                ):
                    date = credit_date(doc.get("submittedAt"))

                    if date is not None:
                        dates.append((date.year, date.month))

            submission_period = min(dates) if dates else None

        else:
            date = credit_date(row.get("submittedAt"))

            submission_period = (
                (date.year, date.month)
                if date is not None else None
            )

        if (
            period == "monthly"
            and submission_period != selected_period
        ):
            continue

        entry = results[str(uid)]

        entry["recordedCount"] += 1

        field = {
            "approved": "approvedRecordingCount",
            "pending": "pendingRecordingCount",
            "rejected": "rejectedRecordingCount"
        }[status]

        entry[field] += 1

        if status == "approved":
            approved_readings["local:" + batch_id] = str(uid)

    if rating_rows is None:
        from local_reading_ratings import list_ratings
        rating_rows = list_ratings()

    seen_votes = set()

    for rating in rating_rows:

        reading_id = rating.get("readingId")
        voter_id = rating.get("voterId")
        vote = rating.get("vote")

        if not isinstance(voter_id, str) or not voter_id:
            continue

        owner = approved_readings.get(reading_id)

        if (
            owner is None
            or owner == voter_id
            or type(vote) is not int
            or vote not in (-1, 1)
            or (
                eligible_voters is not None
                and voter_id not in eligible_voters
            )
        ):
            continue

        pair = (reading_id, voter_id)

        if pair in seen_votes:
            continue

        seen_votes.add(pair)

        field = (
            "positiveRatingCount"
            if vote == 1
            else "negativeRatingCount"
        )

        results[owner][field] += 1

    return dict(results)
