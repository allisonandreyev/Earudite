import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile

from pathlib import Path


ROOT = (
    Path(__file__).resolve().parent.parent
    / "runtime_storage/private_research/gameplay_progress"
)

MAX_STORAGE_BYTES = 100_000_000
MIN_FREE_BYTES = 20_000_000_000
MAX_QUESTIONS = 1000
MAX_RECORD_BYTES = 16384


def user_directory(uid):
    if not isinstance(uid, str) or not uid:
        raise ValueError("Invalid participant ID")

    return ROOT / hashlib.sha256(
        uid.encode("utf-8")
    ).hexdigest()


def read_game(path):

    if path.stat().st_size > MAX_RECORD_BYTES:
        raise ValueError("Invalid game progress record")

    row = json.loads(path.read_text())

    indices = row.get("completedQuestions")

    if (
        row.get("schemaVersion") != 1
        or row.get("gameId") != path.stem
        or not isinstance(indices, list)
        or len(indices) != len(set(indices))
        or not all(
            type(index) is int and 0 <= index < MAX_QUESTIONS
            for index in indices
        )
    ):
        raise ValueError("Invalid game progress record")

    return indices


def complete_question(game_id, question_index, participant_ids):

    if (
        not isinstance(game_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", game_id)
        or type(question_index) is not int
        or not 0 <= question_index < MAX_QUESTIONS
    ):
        raise ValueError("Invalid completed question")

    directories = {
        user_directory(uid)
        for uid in participant_ids
    }

    if not directories:
        return 0

    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    ROOT.chmod(0o700)

    with open(ROOT / ".storage.lock", "a+b") as lock:

        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)

        updates = []

        for directory in directories:

            path = directory / (game_id + ".json")

            indices = set(
                read_game(path) if path.exists() else []
            )

            if question_index in indices:
                continue

            indices.add(question_index)

            payload = json.dumps({
                "schemaVersion": 1,
                "gameId": game_id,
                "completedQuestions": sorted(indices)
            }, separators=(",", ":")).encode("utf-8")

            if len(payload) > MAX_RECORD_BYTES:
                raise ValueError("Game progress record is too large")

            updates.append((directory, path, payload))

        if not updates:
            return 0

        used = sum(
            path.stat().st_size
            for path in ROOT.rglob("*.json")
            if path.is_file()
        )

        additional = sum(
            len(payload) - (
                path.stat().st_size if path.exists() else 0
            )
            for _, path, payload in updates
        )

        if used + additional > MAX_STORAGE_BYTES:
            raise OSError("Gameplay progress quota reached")

        if shutil.disk_usage(ROOT).free - additional < MIN_FREE_BYTES:
            raise OSError("Insufficient free disk space")

        for directory, path, payload in updates:

            directory.mkdir(exist_ok=True, mode=0o700)
            directory.chmod(0o700)

            fd, temporary = tempfile.mkstemp(dir=directory)

            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())

                os.replace(temporary, path)

            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)

        return len(updates)


def count_completed_questions(uid):

    directory = user_directory(uid)

    if not directory.is_dir():
        return 0

    return sum(
        len(read_game(path))
        for path in directory.glob("*.json")
    )
