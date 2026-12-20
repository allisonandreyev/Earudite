"""Private ASR retry research telemetry."""

import os
import json
import time
import hashlib
import hmac
import secrets
import stat
import math
from pathlib import Path

ROOT = (
    Path(__file__).resolve().parent.parent
    / "runtime_storage"
    / "private_research"
)

LOG_PATH = ROOT / "asr_retry_events.jsonl"
KEY_PATH = ROOT / ".participant_key"

ALLOWED_EVENTS = {
    "buzz_accepted",
    "retry_requested",
    "retry_granted",
    "retry_rejected",
    "microphone_resumed",
    "answer_correct",
    "answer_incorrect",
    "answer_timeout",
    "answer_evaluation_failed",
}

ALLOWED_TRIGGERS = {
    "speechend",
    "nomatch",
    "no_speech",
    "microphone_activity",
    "empty_answer_timeout",
    "unknown",
}

ALLOWED_REASONS = {
    "inactive_game",
    "inactive_buzz",
    "inactive_question",
    "active_gap",
    "wrong_player",
    "buzz_owner_mismatch",
    "round_mismatch",
    "question_mismatch",
    "already_used",
    "evaluation_in_progress",
    "timer_expired",
    "invalid_request",
    "not_eligible",
    "granted",
    "unknown",
}


ALLOWED_FIELDS = {
    "trigger",
    "remaining_before",
    "remaining_after",
    "extension_seconds",
    "reason",
    "score_delta",
    "retry_used",
    "attempt_number",
}


def _participant_key():
    ROOT.mkdir(mode=0o700, exist_ok=True)

    try:
        fd = os.open(
            KEY_PATH,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | os.O_NOFOLLOW,
            0o600
        )
    except FileExistsError:
        fd = None

    if fd is not None:
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))

    fd = os.open(KEY_PATH, os.O_RDONLY | os.O_NOFOLLOW)

    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())

        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("Invalid participant key file")

        if info.st_mode & 0o077:
            raise RuntimeError("Participant key permissions are unsafe")

        key = f.read()

    if len(key) != 32:
        raise RuntimeError("Invalid participant key")

    return key


def participant_id(username):
    return hmac.new(
        _participant_key(),
        str(username).encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def record_event(event, session_id, username,
                 round_num, question_num,
                 question_id, **fields):

    try:
        if event not in ALLOWED_EVENTS:
            return False

        payload = {
            "schema_version": 1,
            "timestamp": time.time(),
            "event": event,
            "session_id": str(session_id),
            "participant_id": participant_id(username),
            "round": int(round_num),
            "question": int(question_num),
            "question_id": str(question_id),
        }

        for name, value in fields.items():
            if name not in ALLOWED_FIELDS:
                continue

            if name == "trigger":
                payload[name] = (
                    value
                    if isinstance(value, str)
                    and value in ALLOWED_TRIGGERS
                    else "unknown"
                )

            elif name == "reason":
                payload[name] = (
                    value
                    if isinstance(value, str)
                    and value in ALLOWED_REASONS
                    else "unknown"
                )

            elif name in {
                "remaining_before",
                "remaining_after",
                "extension_seconds",
            }:
                if (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or abs(value) > 3600
                ):
                    return False

                if name == "extension_seconds" and value < 0:
                    return False

                payload[name] = float(value)

            elif name == "score_delta":
                if type(value) is not int or value not in {-5, 0, 10}:
                    return False

                payload[name] = value

            elif name == "retry_used":
                if type(value) is not bool:
                    return False

                payload[name] = value

            elif name == "attempt_number":
                if type(value) is not int or not 1 <= value <= 10000:
                    return False

                payload[name] = value

        line = (
            json.dumps(payload, allow_nan=False)
            + "\n"
        ).encode("utf-8")

        fd = os.open(
            LOG_PATH,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND
            | os.O_NOFOLLOW,
            0o600
        )

        try:
            info = os.fstat(fd)

            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError("Invalid research log")

            if info.st_mode & 0o077:
                raise RuntimeError("Unsafe research log permissions")

            written = os.write(fd, line)

            if written != len(line):
                raise RuntimeError("Incomplete research log write")
        finally:
            os.close(fd)

        return True

    except Exception as exc:
        print(
            "ASR research logging failed:",
            type(exc).__name__,
            flush=True
        )
        return False
