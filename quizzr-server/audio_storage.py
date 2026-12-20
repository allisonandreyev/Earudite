"""Shared filesystem and legacy GridFS audio storage."""

import os
import fcntl
import uuid
import shutil
import tempfile
import stat
from pathlib import Path


DEFAULT_ROOT = "/fs/clip-quiz/tasnim/earudite_audio"

# Stop accepting filesystem writes when shared free space
# falls below this threshold.
MIN_FREE_BYTES = 50 * 1024**3

# Configurable application-level audio storage budget.
DEFAULT_MAX_STORAGE_BYTES = 5 * 1024**3


def max_storage_bytes():
    limit = int(os.environ.get(
        "EARUDITE_AUDIO_MAX_BYTES",
        str(DEFAULT_MAX_STORAGE_BYTES)
    ))

    if limit <= 0:
        raise ValueError("Invalid audio storage budget")

    return limit


def current_storage_bytes(root):
    return sum(
        entry.stat(follow_symlinks=False).st_size
        for entry in os.scandir(root)
        if entry.is_file(follow_symlinks=False)
    )



def storage_root():
    return Path(
        os.environ.get("EARUDITE_AUDIO_ROOT", DEFAULT_ROOT)
    )


def filesystem_writes_enabled():
    return os.environ.get(
        "EARUDITE_AUDIO_BACKEND", "gridfs"
    ).lower() == "filesystem"


def audio_path(audio_id):
    """Resolve a UUID-based audio filename safely."""

    try:
        canonical_id = str(uuid.UUID(str(audio_id)))
    except (ValueError, TypeError, AttributeError):
        return None

    if canonical_id != str(audio_id):
        return None

    return storage_root() / (canonical_id + ".wav")


def validate_storage_root():
    root = storage_root()

    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("Audio storage directory unavailable")

    info = root.stat()

    if info.st_uid != os.getuid():
        raise PermissionError("Incorrect audio storage ownership")

    if stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError("Audio storage must have mode 700")

    return root


def store_audio(fs, audio_id, wav_bytes, **metadata):
    """Store audio using the configured write backend."""

    if not wav_bytes:
        raise ValueError("Cannot store empty audio")

    if not filesystem_writes_enabled():
        fs.put(
            wav_bytes,
            _id=audio_id,
            filename=audio_id + ".wav",
            contentType="audio/wav",
            **metadata
        )
        return "gridfs"

    root = validate_storage_root()

    lock_path = root / ".storage.lock"

    lock_fd = os.open(
        lock_path,
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600
    )

    with os.fdopen(lock_fd, "r+b") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)


        if current_storage_bytes(root) + len(wav_bytes) > max_storage_bytes():
            raise RuntimeError(
                "Earudite audio storage budget exceeded"
            )

        target = audio_path(audio_id)

        if target is None:
            raise ValueError("Invalid audio ID")

        if shutil.disk_usage(root).free < (
            MIN_FREE_BYTES + len(wav_bytes)
        ):
            raise RuntimeError("Insufficient shared audio storage")

        fd, temp_name = tempfile.mkstemp(
            prefix=".upload-",
            dir=root
        )

        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(wav_bytes)
                handle.flush()
                os.fsync(handle.fileno())

            # Publish atomically without overwriting an existing file.
            os.link(temp_name, target)

        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

        return "filesystem"


def read_audio(fs, audio_id, max_bytes=None):
    """Retrieve filesystem audio or fall back to legacy GridFS."""

    target = audio_path(audio_id)

    if target is not None:
        try:
            fd = os.open(
                target,
                os.O_RDONLY | os.O_NOFOLLOW
            )
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())

                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Invalid audio file")

                if info.st_uid != os.getuid():
                    raise PermissionError("Incorrect audio ownership")

                if stat.S_IMODE(info.st_mode) != 0o600:
                    raise PermissionError("Incorrect audio permissions")

                if info.st_size <= 0:
                    raise ValueError("Empty audio file")

                if max_bytes is not None and info.st_size > max_bytes:
                    raise ValueError("Audio exceeds size limit")

                raw = handle.read(
                    max_bytes + 1 if max_bytes is not None else -1
                )

                if max_bytes is not None and len(raw) > max_bytes:
                    raise ValueError("Audio exceeds size limit")

                return raw

    if fs is None or not fs.exists(audio_id):
        return None

    with fs.get(audio_id) as blob:
        if max_bytes is not None and blob.length > max_bytes:
            raise ValueError("Audio exceeds size limit")

        return blob.read()


def audio_exists(fs, audio_id):
    """Check audio availability without loading its contents."""

    target = audio_path(audio_id)

    if target is not None:
        try:
            info = target.lstat()
        except FileNotFoundError:
            pass
        else:
            return (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_size > 0
            )

    return fs is not None and fs.exists(audio_id)


def delete_audio_blob(fs, audio_id):
    """Delete an audio blob from filesystem or legacy GridFS."""

    target = audio_path(audio_id)

    if target is not None:
        try:
            info = target.lstat()
        except FileNotFoundError:
            pass
        else:
            validate_storage_root()

            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Invalid audio file")

            if info.st_uid != os.getuid():
                raise PermissionError("Incorrect audio ownership")

            if stat.S_IMODE(info.st_mode) != 0o600:
                raise PermissionError("Incorrect audio permissions")

            if fs is not None and fs.exists(audio_id):
                raise RuntimeError(
                    "Audio exists in both storage backends"
                )

            target.unlink()
            return True

    if fs is not None and fs.exists(audio_id):
        fs.delete(audio_id)
        return True

    return False
