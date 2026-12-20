import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile

from datetime import datetime, timezone
from pathlib import Path


ROOT = (
    Path(__file__).resolve().parent.parent
    / "runtime_storage/private_research/reading_ratings"
)

MAX_STORAGE_BYTES = 100_000_000
MIN_FREE_BYTES = 20_000_000_000
MAX_VOTE_BYTES = 16_384


def rating_id(reading_id, voter_id):
    return hashlib.sha256(
        json.dumps(
            [reading_id, voter_id],
            separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def save_rating(target, voter_id, vote):

    reading_id = target.get("readingId")

    if (
        not isinstance(reading_id, str)
        or not re.fullmatch(
            r"(?:local:)?[0-9a-f]{64}", reading_id
        )
        or not isinstance(voter_id, str)
        or not voter_id
        or type(vote) is not int
        or vote not in (-1, 1)
    ):
        raise ValueError("Invalid rating")

    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    ROOT.chmod(0o700)

    identifier = rating_id(reading_id, voter_id)
    path = ROOT / (identifier + ".json")

    with open(ROOT / ".storage.lock", "a+b") as lock:

        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)

        previous = None

        if path.exists():
            if path.stat().st_size > MAX_VOTE_BYTES:
                raise ValueError("Invalid stored rating")

            previous = json.loads(path.read_text())

            if (
                previous.get("readingId") != reading_id
                or previous.get("voterId") != voter_id
            ):
                raise ValueError("Stored rating identity mismatch")

            if previous.get("vote") == vote:
                return previous

        now = datetime.now(timezone.utc).isoformat()

        record = {
            "schemaVersion": 1,
            "readingId": reading_id,
            "voterId": voter_id,
            "vote": vote,
            "createdAt": (
                previous["createdAt"] if previous else now
            ),
            "updatedAt": now,
            "questionId": target["questionId"],
            "dataset": target["dataset"],
            "gameId": target["gameId"],
            "streamId": target["streamId"]
        }

        payload = json.dumps(
            record, separators=(",", ":")
        ).encode("utf-8")

        if len(payload) > MAX_VOTE_BYTES:
            raise ValueError("Rating is too large")

        used = sum(
            p.stat().st_size
            for p in ROOT.glob("*.json")
            if p.is_file()
        )

        existing_size = path.stat().st_size if path.exists() else 0

        if used - existing_size + len(payload) > MAX_STORAGE_BYTES:
            raise OSError("Rating storage quota reached")

        if shutil.disk_usage(ROOT).free - len(payload) < MIN_FREE_BYTES:
            raise OSError("Insufficient free disk space")

        fd, temporary = tempfile.mkstemp(dir=ROOT)

        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(temporary, path)

        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

        return record


def list_ratings():

    if not ROOT.is_dir():
        return []

    results = []

    for path in ROOT.glob("*.json"):

        try:
            if path.stat().st_size > MAX_VOTE_BYTES:
                continue

            row = json.loads(path.read_text())

            if (
                row.get("schemaVersion") == 1
                and type(row.get("vote")) is int
                and row["vote"] in (-1, 1)
                and path.stem == rating_id(
                    row["readingId"], row["voterId"]
                )
            ):
                results.append(row)

        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue

    return results


class RatingNotAllowed(ValueError):
    pass


def authorize_rating(db, target, voter_id):

    reading_id = target["readingId"]

    if not reading_id.startswith("local:"):

        # Preserve legacy and external narration feedback.
        legacy = db["VerifiedHumanReadings"].find_one(
            {"_id": reading_id},
            {"contributorId": 1}
        )

        if (
            legacy
            and str(legacy.get("contributorId")) == str(voter_id)
        ):
            raise RatingNotAllowed(
                "You cannot rate your own recording."
            )

        return

    from local_question_storage import eligible_batch

    batch_id = reading_id[6:]

    source = eligible_batch(db, batch_id)

    if source is None:
        raise RatingNotAllowed(
            "This recording is no longer eligible."
        )

    if str(source["userId"]) == str(voter_id):
        raise RatingNotAllowed(
            "You cannot rate your own recording."
        )

    if source["dataset"] != target["dataset"]:
        raise RatingNotAllowed("Recording dataset mismatch.")

    if str(source["questionId"]) == str(target["questionId"]):
        return

    # Shared AUDITA narration may belong to another question
    # with the same spoken prompt.
    from audita_narration_groups import can_share_audita_narration

    if (
        source["dataset"] == "audita"
        and can_share_audita_narration(
            db, source, target["questionId"]
        )
    ):
        return

    raise RatingNotAllowed("Recording question mismatch.")
