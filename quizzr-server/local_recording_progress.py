import os
from decimal import Decimal, InvalidOperation

from local_gameplay_progress import count_completed_questions
from local_question_storage import ROOT, list_batches


def recording_ratio():
    try:
        ratio = Decimal(
            os.environ.get("EARUDITE_RECORDING_RATIO", "0.04")
        )
    except InvalidOperation as exc:
        raise ValueError("Invalid recording ratio") from exc

    if not ratio.is_finite() or not 0 <= ratio <= 1:
        raise ValueError("Invalid recording ratio")

    return ratio


def calculate_requirement(played, recorded, ratio):
    if type(played) is not int or played < 0:
        raise ValueError("Invalid gameplay count")

    if type(recorded) is not int or recorded < 0:
        raise ValueError("Invalid recording count")

    if not ratio.is_finite() or not 0 <= ratio <= 1:
        raise ValueError("Invalid recording ratio")

    numerator, denominator = ratio.as_integer_ratio()

    target = played * numerator // denominator

    return target, max(0, target - recorded)


def count_recording_credits(uid):
    counts = {"approved": 0, "pending": 0}
    seen = set()

    for status in ("approved", "pending"):
        for batch in list_batches(status):
            if batch.get("userId") != uid:
                continue

            batch_id = batch.get("batchId")
            count = batch.get("sentenceCount")

            if (
                not isinstance(batch_id, str)
                or len(batch_id) != 64
                or any(c not in "0123456789abcdef" for c in batch_id)
                or batch_id in seen
                or type(count) is not int
                or count <= 0
                or batch.get("reviewStatus") != status
            ):
                continue

            folder = ROOT / batch_id

            if not all(
                (folder / f"{i}.wav").is_file()
                for i in range(count)
            ):
                continue

            seen.add(batch_id)
            counts[status] += 1

    return counts


def get_recording_progress(uid):
    played = count_completed_questions(uid)
    counts = count_recording_credits(uid)

    recorded = counts["approved"] + counts["pending"]
    ratio = recording_ratio()

    target, remaining = calculate_requirement(
        played, recorded, ratio
    )

    return {
        "questionsPlayed": played,
        "recordedCount": recorded,
        "approvedCount": counts["approved"],
        "pendingCount": counts["pending"],
        "targetCount": target,
        "remainingCount": remaining,
        "ratio": float(ratio),
        "trackingScope": "since_tracking_started",
        "recordingCreditScope": "available_submission_history"
    }
