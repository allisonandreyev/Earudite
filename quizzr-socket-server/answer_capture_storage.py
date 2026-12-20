import os
import json
import math
import wave
import shutil
import tempfile
import fcntl
import re

from pathlib import Path
from contextlib import contextmanager

import numpy as np


PROJECT_ROOT = Path(__file__).resolve().parent.parent

STORAGE_ROOT = (
    PROJECT_ROOT
    / "runtime_storage"
    / "private_research"
    / "answer_recordings"
)

AUDIO_DIR = STORAGE_ROOT / "audio"
METADATA_DIR = STORAGE_ROOT / "metadata"
ANNOTATIONS_DIR = STORAGE_ROOT / "annotations"

LOCK_FILE = STORAGE_ROOT / ".storage.lock"

GB = 1_000_000_000


class AnswerStorageError(RuntimeError):
    pass


def _read_limit(name, default):
    value = float(os.environ.get(name, default))

    if not math.isfinite(value) or value <= 0:
        raise AnswerStorageError(
            f"Invalid storage setting: {name}"
        )

    return int(value * GB)


def storage_limit_bytes():
    return _read_limit(
        "EARUDITE_ANSWER_STORAGE_GB", 10
    )


def minimum_free_bytes():
    return _read_limit(
        "EARUDITE_ANSWER_MIN_FREE_GB", 20
    )


@contextmanager
def storage_lock():
    fd = os.open(
        LOCK_FILE,
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )

    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def storage_used_bytes():
    total = 0

    for directory, _, filenames in os.walk(STORAGE_ROOT):
        for filename in filenames:
            path = Path(directory) / filename
            total += path.lstat().st_size

    return total


def _atomic_write(path, writer):
    path = Path(path)

    fd, temporary = tempfile.mkstemp(
        prefix=".tmp_",
        dir=str(path.parent),
    )

    try:
        with os.fdopen(fd, "wb") as handle:
            writer(handle)
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(temporary, path)

    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _json_bytes(data):
    return json.dumps(
        data,
        ensure_ascii=False,
        allow_nan=False,
        indent=2,
    ).encode("utf-8")


def _pcm16_bytes(pcm):
    pcm = np.asarray(pcm, dtype=np.float32)

    if pcm.ndim != 1:
        raise AnswerStorageError("Expected mono audio")

    if not np.isfinite(pcm).all():
        raise AnswerStorageError("Invalid audio samples")

    samples = np.clip(pcm, -1.0, 1.0)
    samples = np.rint(samples * 32768.0)
    samples = np.clip(samples, -32768, 32767)

    return samples.astype("<i2").tobytes()


def _write_wav(handle, pcm_bytes, sample_rate):
    with wave.open(handle, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm_bytes)


def _ensure_capacity(required_bytes):
    if required_bytes < 0:
        raise AnswerStorageError("Invalid storage size")

    used = storage_used_bytes()
    limit = storage_limit_bytes()

    if used + required_bytes > limit:
        raise AnswerStorageError(
            "Answer recording storage limit reached"
        )

    free = shutil.disk_usage(STORAGE_ROOT).free

    if free - required_bytes < minimum_free_bytes():
        raise AnswerStorageError(
            "Insufficient shared filesystem space"
        )


def _validate_recording_id(recording_id):
    if not isinstance(recording_id, str):
        raise AnswerStorageError("Invalid recording ID")

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", recording_id):
        raise AnswerStorageError("Invalid recording ID")

    return recording_id


def _sanitize_metadata(metadata):
    allowed_fields = {
        "attemptId",
        "buzzId",
        "sessionId",
        "qid",
        "round",
        "question",
        "attemptNumber",
        "startedAt",
        "endedAt",
        "outcome",
        "durationSeconds",
        "sampleCount",
        "sampleRate",
        "truncated",
        "answer",
        "correct",
        "rawASRTranscript",
        "asrSource",
        "retryTrigger",
    }

    return {
        key: value
        for key, value in metadata.items()
        if key in allowed_fields
    }


def _recording_paths(recording_id):
    recording_id = _validate_recording_id(recording_id)

    return {
        "audio": AUDIO_DIR / f"{recording_id}.wav",
        "metadata": METADATA_DIR / f"{recording_id}.json",
        "annotation": ANNOTATIONS_DIR / f"{recording_id}.json",
    }


def _validate_capture(pcm, metadata):
    if metadata.get("sampleRate") != 16000:
        raise AnswerStorageError("Unexpected sample rate")

    if pcm.ndim != 1:
        raise AnswerStorageError("Expected mono audio")

    if pcm.size != metadata.get("sampleCount"):
        raise AnswerStorageError("Sample count mismatch")

    if pcm.size > 16000 * 60:
        raise AnswerStorageError("Capture exceeds 60 seconds")


def _prepare_recording(pcm, metadata):
    pcm = np.asarray(pcm, dtype=np.float32)
    metadata = _sanitize_metadata(metadata)

    _validate_capture(pcm, metadata)

    recording_id = _validate_recording_id(
        metadata.get("attemptId")
    )

    paths = _recording_paths(recording_id)
    pcm_bytes = _pcm16_bytes(pcm)
    metadata_bytes = _json_bytes(metadata)

    return paths, pcm_bytes, metadata_bytes


def _check_recording_capacity(paths, pcm_bytes, metadata_bytes):
    for path in paths.values():
        if os.path.lexists(path):
            raise AnswerStorageError(
                "Recording ID already exists"
            )

    required_bytes = (
        44 + len(pcm_bytes) + len(metadata_bytes)
    )

    _ensure_capacity(required_bytes)


def save_recording(pcm, metadata):
    paths, pcm_bytes, metadata_bytes = (
        _prepare_recording(pcm, metadata)
    )

    with storage_lock():
        _check_recording_capacity(
            paths, pcm_bytes, metadata_bytes
        )

        _atomic_write(
            paths["audio"],
            lambda handle: _write_wav(
                handle, pcm_bytes, 16000
            ),
        )

        try:
            _atomic_write(
                paths["metadata"],
                lambda handle: handle.write(metadata_bytes),
            )
        except Exception:
            paths["audio"].unlink(missing_ok=True)
            raise

    return metadata["attemptId"]


def find_incomplete_recordings():
    with storage_lock():
        audio_ids = {
            p.stem for p in AUDIO_DIR.glob("*.wav")
        }

        metadata_ids = {
            p.stem for p in METADATA_DIR.glob("*.json")
        }

        return {
            "audio_only": sorted(audio_ids - metadata_ids),
            "metadata_only": sorted(metadata_ids - audio_ids),
        }
