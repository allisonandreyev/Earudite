"""Signed authorizations for human narration feedback."""

import base64
import hashlib
import hmac
import json
import os
import re
import time

TOKEN_VERSION = 1
TOKEN_LIFETIME_SECONDS = 3600
KEY_ENV = "EARUDITE_READING_RATING_KEY"


def _key():
    value = os.environ.get(KEY_ENV, "")
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise RuntimeError("Rating signing key is not configured")
    return bytes.fromhex(value)


def _encode(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode(value):
    return base64.urlsafe_b64decode(
        value + "=" * (-len(value) % 4)
    )


def _validate(payload):
    if not isinstance(payload, dict):
        raise ValueError("Invalid rating payload")

    if payload.get("version") != TOKEN_VERSION:
        raise ValueError("Unsupported token version")

    if not re.fullmatch(
        r"(?:local:)?[0-9a-f]{64}", str(payload.get("readingId", ""))
    ):
        raise ValueError("Invalid reading ID")

    if payload.get("dataset") not in (
        "jeopardy", "qanta", "audita", "qbasr"
    ):
        raise ValueError("Invalid dataset")

    for field in ("questionId", "streamId", "gameId"):
        value = payload.get(field)
        if not isinstance(value, str) or not value or len(value) > 200:
            raise ValueError("Invalid " + field)

    players = payload.get("listeners")

    if (
        not isinstance(players, list)
        or not players
        or len(players) > 100
        or not all(
            isinstance(p, str) and 0 < len(p) <= 200
            for p in players
        )
    ):
        raise ValueError("Invalid eligible listeners")

    if type(payload.get("issuedAt")) is not int:
        raise ValueError("Invalid issuance time")

    return payload


def issue_rating_token(
    reading_id,
    question_id,
    dataset,
    stream_id,
    game_id,
    listeners
):
    payload = {
        "version": TOKEN_VERSION,
        "readingId": str(reading_id),
        "questionId": str(question_id),
        "dataset": dataset,
        "streamId": str(stream_id),
        "gameId": str(game_id),
        "listeners": sorted(set(listeners)),
        "issuedAt": int(time.time())
    }

    _validate(payload)

    encoded = _encode(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":")
        ).encode("utf-8")
    )

    signature = _encode(
        hmac.new(
            _key(),
            encoded.encode("ascii"),
            hashlib.sha256
        ).digest()
    )

    return encoded + "." + signature


def verify_rating_token(token, listener):
    if (
        not isinstance(token, str)
        or len(token) > 32768
        or token.count(".") != 1
    ):
        raise ValueError("Invalid rating token")

    encoded, signature = token.split(".", 1)

    expected = _encode(
        hmac.new(
            _key(),
            encoded.encode("ascii"),
            hashlib.sha256
        ).digest()
    )

    if not hmac.compare_digest(signature, expected):
        raise ValueError("Invalid rating signature")

    payload = _validate(
        json.loads(_decode(encoded))
    )

    age = int(time.time()) - payload["issuedAt"]

    if age < -30 or age > TOKEN_LIFETIME_SECONDS:
        raise ValueError("Rating authorization expired")

    if listener not in payload["listeners"]:
        raise ValueError("Listener is not authorized")

    return payload
