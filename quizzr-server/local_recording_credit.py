from datetime import datetime
from math import isfinite


def credit_date(value):
    try:
        if isinstance(value, datetime):
            return value

        if type(value) in (int, float) and isfinite(value):
            return datetime.fromtimestamp(value)

        if isinstance(value, str):
            return datetime.fromisoformat(value)

    except (ValueError, TypeError, OverflowError, OSError):
        pass

    return None


def linked_ids(row):
    return set(
        row.get("legacyAudioIds", []) +
        row.get("legacyAliasAudioIds", [])
    )


def local_credit_events(db, calculate_points, session=None, rows=None):
    """
    Return recording-credit adjustments without database writes.

    Each event contains contributor, points and credit date.
    """

    if rows is None:
        from local_question_storage import list_batches

        rows = (
            list_batches("approved") +
            list_batches("rejected")
        )

    rows = list(rows)

    ids = {
        aid for row in rows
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
                    "recordingCreditAwarded": 1,
                    "recordingScore": 1,
                    "recordingCreditAwardedAt": 1
                },
                session=session
            )
        }

    events = []
    revoked = set()

    for row in rows:
        status = row.get("reviewStatus")

        if status not in ("approved", "rejected"):
            continue

        uid = row["userId"]

        linked = linked_ids(row)

        credited = [
            legacy[aid]
            for aid in linked
            if aid in legacy
            and legacy[aid].get("userId") == uid
            and str(legacy[aid].get("qb_id"))
                == str(row["questionId"])
            and legacy[aid].get("recordingCreditAwarded") is True
        ]

        if status == "approved":

            # Never award a second set of legacy points.
            if credited:
                continue

            original = row.get("legacyOriginalStatus")

            if original == "approved":
                continue

            # Ambiguous migrated credit requires reconciliation,
            # rather than assuming that nothing was awarded.
            if linked and original not in ("pending", "rejected"):
                continue

            points = calculate_points(row.get("transcript"))
            date = credit_date(row.get("reviewedAt"))

            if points > 0 and date is not None:
                events.append((uid, points, date))

        else:
            # Reverse previously awarded legacy credit locally.
            for record in credited:

                if record["_id"] in revoked:
                    continue

                points = record.get("recordingScore", 0)

                if (
                    type(points) in (int, float)
                    and isfinite(points)
                    and points > 0
                ):
                    events.append((
                        uid,
                        -points,
                        credit_date(
                            record.get("recordingCreditAwardedAt")
                        )
                    ))

                    revoked.add(record["_id"])

    return events
