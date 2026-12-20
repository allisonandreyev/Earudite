import fcntl
import hashlib
import math
import io
import json
import os
import shutil
import tempfile
import time
import wave
from pathlib import Path


ROOT = (
    Path(__file__).resolve().parent.parent
    / "runtime_storage/private_research/question_recordings"
)

MAX_BATCH_BYTES = 64_000_000


def write_private(path, data):
    fd = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def save_batch(submissions, question):
    """Save one complete question recording locally."""

    expected = len(question.get("tokenizations") or [])

    if not expected or len(submissions) != expected:
        raise ValueError("Incomplete question recording")

    user_id = submissions[0][1]["userId"]
    qid = int(submissions[0][1]["qb_id"])

    clips = {}
    total = 0

    for recording, meta in submissions:
        if (
            meta["userId"] != user_id
            or int(meta["qb_id"]) != qid
            or meta["recType"] != "normal"
        ):
            raise ValueError("Inconsistent recording batch")

        index = int(meta.get(
            "tokenizationId", meta.get("sentenceId", 0)
        ))

        if index in clips or not 0 <= index < expected:
            raise ValueError("Invalid sentence index")

        recording.stream.seek(0)
        data = recording.stream.read(
            MAX_BATCH_BYTES - total + 1
        )

        total += len(data)

        if total > MAX_BATCH_BYTES:
            raise ValueError("Recording batch is too large")

        with wave.open(io.BytesIO(data), "rb") as wav:
            frames = wav.getnframes()
            expected_bytes = frames * wav.getsampwidth() * wav.getnchannels()

            if (
                frames < 0.1 * wav.getframerate()
                or len(wav.readframes(frames)) != expected_bytes
            ):
                raise ValueError("Empty or truncated recording")

        clips[index] = data

    fingerprint = hashlib.sha256(
        json.dumps([user_id, qid]).encode()
    )

    for index in sorted(clips):
        fingerprint.update(
            hashlib.sha256(clips[index]).digest()
        )

    batch_id = fingerprint.hexdigest()

    metadata = {
        "batchId": batch_id,
        "userId": user_id,
        "questionId": qid,
        "dataset": question.get("dataset"),
        "category": question.get("category"),
        "transcript": question.get("transcript"),
        "expectedAnswer": question.get("answer"),
        "tokenizations": question["tokenizations"],
        "submittedAt": time.time(),
        "reviewStatus": "pending",
        "sentenceCount": expected
    }

    payload = json.dumps(
        metadata, ensure_ascii=False, indent=2
    ).encode("utf-8")

    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    ROOT.chmod(0o700)

    target = ROOT / batch_id

    with open(ROOT / ".storage.lock", "a+b") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)

        # Identical retries return the existing submission.
        if (target / "batch.json").is_file():
            return batch_id

        required = total + len(payload)

        limit = float(os.environ.get(
            "EARUDITE_QUESTION_STORAGE_GB", "10"
        )) * 1e9


        if not math.isfinite(limit) or limit <= 0:
            raise OSError("Invalid local storage quota")

        used = sum(
            p.stat().st_size
            for p in ROOT.rglob("*") if p.is_file()
        )

        if used + required > limit:
            raise OSError("Local recording quota reached")

        if shutil.disk_usage(ROOT).free - required < 20e9:
            raise OSError("Insufficient free disk space")

        staging = Path(tempfile.mkdtemp(
            prefix=".pending-", dir=ROOT
        ))

        try:
            for index, data in clips.items():
                write_private(staging / f"{index}.wav", data)

            write_private(staging / "batch.json", payload)
            os.replace(staging, target)

        finally:
            if staging.exists():
                shutil.rmtree(staging)

    return batch_id


def completed_question_ids(user_id):
    completed = set()

    for path in ROOT.glob("*/batch.json"):
        if path.parent.name.startswith("."):
            continue

        try:
            data = json.loads(path.read_text())

            if data.get("userId") != user_id:
                continue

            if data.get("reviewStatus") not in (
                "pending", "approved", "rejected"
            ):
                continue

            count = data["sentenceCount"]

            if count <= 0 or not all(
                (path.parent / f"{i}.wav").is_file()
                for i in range(count)
            ):
                continue

            completed.add(int(data["questionId"]))

        except (OSError, ValueError, TypeError, KeyError):
            continue

    return completed


def read_batch(batch_id):
    if (
        len(batch_id) != 64
        or any(c not in "0123456789abcdef" for c in batch_id)
    ):
        raise FileNotFoundError("Invalid batch ID")

    path = ROOT / batch_id / "batch.json"

    return json.loads(path.read_text())


def list_batches(status):
    results = []

    for path in ROOT.glob("*/batch.json"):
        try:
            data = read_batch(path.parent.name)
            if data.get("reviewStatus") == status:
                results.append(data)
        except (OSError, ValueError):
            continue

    return sorted(
        results,
        key=lambda row: row["submittedAt"],
        reverse=True
    )



def human_approval_evidence(data):
    from human_reading_verifier import reference_segments

    references = reference_segments({
        "transcript": data["transcript"],
        "tokenizations": data["tokenizations"]
    })

    if len(references) != data["sentenceCount"]:
        raise ValueError("Incomplete reference coverage")

    hashes = []

    for index in range(data["sentenceCount"]):
        path = ROOT / data["batchId"] / f"{index}.wav"
        raw = path.read_bytes()

        try:
            with wave.open(io.BytesIO(raw), "rb") as w:
                frames = w.getnframes()
                expected = frames * w.getsampwidth() * w.getnchannels()

                if (
                    frames < 0.1 * w.getframerate()
                    or len(w.readframes(frames)) != expected
                ):
                    raise ValueError("Incomplete recording")
        except (wave.Error, EOFError) as exc:
            raise ValueError("Invalid WAV recording") from exc

        hashes.append(hashlib.sha256(raw).hexdigest())

    return {
        "method": "manual_review",
        "transcriptMatched": True,
        "completeRecording": True,
        "audioHashes": hashes
    }


def review_batch(
    batch_id, decision, reviewer, previous, reason="", legacy_job=None
):
    if decision not in ("approved", "rejected"):
        raise ValueError("Invalid decision")

    with open(ROOT / ".storage.lock", "a+b") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)

        data = read_batch(batch_id)

        if data["reviewStatus"] != previous:
            raise RuntimeError("Review status changed")

        if previous != "pending" and not reason.strip():
            raise ValueError("Reversal requires a reason")

        if decision == "approved":
            data["humanVerification"] = human_approval_evidence(data)
        else:
            data.pop("humanVerification", None)

        data.update({
            "reviewStatus": decision,
            "reviewedBy": reviewer,
            "reviewedAt": time.time(),
            "reviewReason": reason,
        })


        if legacy_job is not None:
            if (
                legacy_job["contributorId"] != data["userId"]
                or str(legacy_job["questionId"]) != str(data["questionId"])
                or len(legacy_job["audioIds"]) != data["sentenceCount"]
            ):
                raise ValueError("Legacy approval mismatch")

            data["legacyBatchId"] = legacy_job["batchId"]
            data["legacyAudioIds"] = legacy_job["audioIds"]

        target = ROOT / batch_id / "batch.json"

        fd, temporary = tempfile.mkstemp(dir=target.parent)

        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

        return data


def verify_local_batch(batch_id, verifier):
    data = read_batch(batch_id)

    if data.get("reviewStatus") != "approved":
        raise ValueError("Manual approval required")

    folder = ROOT / batch_id

    recordings = [
        (folder / f"{i}.wav").read_bytes()
        for i in range(data["sentenceCount"])
    ]

    question = {
        "transcript": data["transcript"],
        "answer": data["expectedAnswer"],
        "tokenizations": data["tokenizations"]
    }

    result = verifier.verify(question, recordings)

    with open(ROOT / ".storage.lock", "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        current = read_batch(batch_id)

        if (
            current["reviewStatus"] != "approved"
            or current.get("reviewedAt") != data.get("reviewedAt")
        ):
            raise RuntimeError("Review changed during verification")

        current["verification"] = result
        current["verifiedAt"] = time.time()

        fd, temporary = tempfile.mkstemp(dir=folder)

        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(current, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(temporary, folder / "batch.json")
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    return result


def eligible_batch(db, batch_id, qid=None, snapshot=None):
    try:
        data = read_batch(batch_id)
        verification = data.get("humanVerification", {})
        question_id = int(data["questionId"])
        count = data["sentenceCount"]

        if qid is not None and str(qid) != str(question_id):
            return None

        if (
            data["reviewStatus"] != "approved"
            or data.get("adminGameplayDisabled", False)
            or verification.get("transcriptMatched") is not True
            or verification.get("completeRecording") is not True
        ):
            return None

        hashes = verification.get("audioHashes", [])

        if (
            count <= 0
            or len(hashes) != count

            or not all(
                isinstance(h, str)
                and len(h) == 64
                and all(c in "0123456789abcdef" for c in h)
                for h in hashes
            )
            or not all(
                (ROOT / batch_id / f"{i}.wav").is_file()
                for i in range(count)
            )
        ):
            return None


        profile = snapshot["profiles"].get(data["userId"]) if (
            snapshot is not None
        ) else db["Users"].find_one(
            {"_id": data["userId"]},
            {"consented": 1, "permLevel": 1}
        )

        if not profile or profile.get("consented") is not True:
            return None

        if profile.get("permLevel") == "banned":
            return None


        if data.get("legacyBatchId"):
            ids = data.get("legacyAudioIds", [])

            if len(ids) != count:
                return None


            allowed = {
                data.get("legacyOriginalStatus", "approved"),
                "approved"
            }

            if snapshot is None:
                active = db["Audio"].count_documents({
                    "_id": {"$in": ids},
                    "userId": data["userId"],
                    "recType": "normal",
                    "reviewStatus": {"$in": list(allowed)},
                    "adminGameplayDisabled": {"$ne": True}
                })

                blocked = db["VerifiedHumanReadings"].find_one({
                    "batchId": data["legacyBatchId"],
                    "contributorId": data["userId"],
                    "adminGameplayDisabled": True
                })
            else:
                active = sum(
                    1 for aid in set(ids)
                    if snapshot["legacy_audio"].get(aid, {}).get("userId")
                       == data["userId"]
                    and snapshot["legacy_audio"].get(aid, {}).get("reviewStatus")
                       in allowed
                )

                blocked = (
                    data["legacyBatchId"], data["userId"]
                ) in snapshot["disabled"]

            if active != count or blocked:
                return None

        if data["dataset"] == "jeopardy":
            from jeopardy_recording import get_recording_question
            question = get_recording_question(question_id)
        elif data["dataset"] in ("qanta", "audita"):

            question = snapshot["questions"].get(
                (data["dataset"], str(question_id))
            ) if snapshot is not None else db["RecordedQuestions"].find_one({
                "qb_id": {"$in": [question_id, str(question_id)]},
                "dataset": data["dataset"]
            })
        else:
            return None

        if not question:
            return None

        if (
            question.get("transcript") != data["transcript"]
            or question.get("answer") != data["expectedAnswer"]
        ):
            return None

        return data

    except (OSError, ValueError, TypeError, KeyError):
        return None


def assemble_local_reading(db, batch_id, qid, output_dir):
    import subprocess

    data = eligible_batch(db, batch_id)

    if data is not None and str(data["questionId"]) != str(qid):
        from audita_narration_groups import can_share_audita_narration

        if not can_share_audita_narration(db, data, qid):
            return None

    if data is None:
        return None

    hashes = data["humanVerification"]["audioHashes"]
    output = Path(output_dir) / "reading_human.wav"

    with tempfile.TemporaryDirectory(dir=output_dir) as temporary:
        folder = Path(temporary)
        combined = folder / "combined.wav"

        with wave.open(str(combined), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(44100)

            for index, expected_hash in enumerate(hashes):
                raw = (
                    ROOT / batch_id / f"{index}.wav"
                ).read_bytes()

                if hashlib.sha256(raw).hexdigest() != expected_hash:
                    raise ValueError("Audio fingerprint mismatch")

                source = folder / "source.wav"
                normalized = folder / "normalized.wav"
                source.write_bytes(raw)

                subprocess.run([
                    "ffmpeg", "-nostdin", "-y",
                    "-i", str(source),
                    "-vn", "-ac", "1", "-ar", "44100",
                    "-c:a", "pcm_s16le", str(normalized)
                ], check=True, capture_output=True, timeout=60)

                with wave.open(str(normalized), "rb") as reader:
                    frames = reader.readframes(reader.getnframes())

                if not frames:
                    raise ValueError("Empty narration segment")

                if index:
                    writer.writeframes(b"\0" * 13230)

                writer.writeframes(frames)

        os.chmod(combined, 0o600)
        os.replace(combined, output)

    return str(output)


def link_legacy_source(batch_id, source_id, audio_ids, original_status):
    with open(ROOT / ".storage.lock", "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        data = read_batch(batch_id)

        if len(audio_ids) != data["sentenceCount"]:
            raise ValueError("Incomplete legacy source")

        if data.get("legacyBatchId"):
            aliases = set(data.get("legacyAliasAudioIds", []))
            aliases.update(set(audio_ids) - set(data["legacyAudioIds"]))
            data["legacyAliasAudioIds"] = sorted(aliases)
        else:
            data["legacyBatchId"] = str(source_id)
            data["legacyAudioIds"] = audio_ids
            data["legacyOriginalStatus"] = original_status

        folder = ROOT / batch_id
        fd, temporary = tempfile.mkstemp(dir=folder)

        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(temporary, folder / "batch.json")
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def linked_legacy_audio_ids():
    ids = set()

    for status in ("pending", "approved", "rejected"):
        for row in list_batches(status):
            ids.update(row.get("legacyAudioIds", []))
            ids.update(row.get("legacyAliasAudioIds", []))

    return list(ids)


def local_review_cards(status, rows=None, db=None):
    import datetime

    results = []

    for row in (list_batches(status) if rows is None else rows):
        batch_id = row["batchId"]
        sentences = []

        for index, (start, end) in enumerate(row["tokenizations"]):
            path = ROOT / batch_id / f"{index}.wav"
            duration = None

            if path.is_file():
                try:
                    with wave.open(str(path), "rb") as w:
                        duration = w.getnframes() / w.getframerate()
                except (OSError, wave.Error):
                    pass

            sentences.append({
                "audioId": f"local:{batch_id}:{index}",
                "audioSource": "local",
                "batchId": batch_id,
                "index": index,
                "reference": row["transcript"][start:end],
                "duration": duration,
                "audioAvailable": path.is_file()
            })

        results.append({
            "batchId": "local:" + batch_id,
            "dataset": row.get("dataset"),
            "category": row.get("category"),
            "questionId": row["questionId"],
            "answer": row["expectedAnswer"],
            "submittedAt": datetime.datetime.fromtimestamp(
                row["submittedAt"], datetime.timezone.utc
            ).isoformat(),
            "reviewStatus": row["reviewStatus"],
            "reviewReason": row.get("reviewReason", ""),
            "reviewReversalAvailable": True,
            "gameplayEligible": (
                bool(eligible_batch(db, batch_id))
                if db is not None and status == "approved"
                else False
            ),
            "humanVerified": bool(row.get("humanVerification")),
            "asrQualityStatus": (
                "pending" if not row.get("verification")
                else "passed" if row["verification"].get("transcriptMatched")
                else "mismatch"
            ),

            "sentenceCount": len(sentences),
            "expectedSentenceCount": row["sentenceCount"],
            "sentences": sentences
        })

    return results


def prefetch_local_eligibility(db, rows):
    users = {row["userId"] for row in rows}
    qids = {int(row["questionId"]) for row in rows}
    audio_ids = {
        aid
        for row in rows
        for aid in row.get("legacyAudioIds", [])
    }
    legacy_batches = {
        row["legacyBatchId"]
        for row in rows
        if row.get("legacyBatchId")
    }

    profiles = {
        row["_id"]: row
        for row in db["Users"].find(
            {"_id": {"$in": list(users)}},
            {"consented": 1, "permLevel": 1}
        )
    }

    questions = {}

    for row in db["RecordedQuestions"].find({
        "qb_id": {"$in": list(qids) + [str(q) for q in qids]},
        "dataset": {"$in": ["audita", "qanta"]}
    }, {
        "qb_id": 1, "dataset": 1,
        "transcript": 1, "answer": 1
    }):
        questions.setdefault(
            (row["dataset"], str(row["qb_id"])), row
        )

    legacy_audio = {
        row["_id"]: row
        for row in db["Audio"].find({
            "_id": {"$in": list(audio_ids)},
            "recType": "normal",
            "adminGameplayDisabled": {"$ne": True}
        }, {"userId": 1, "reviewStatus": 1})
    }

    disabled = {
        (row["batchId"], row["contributorId"])
        for row in db["VerifiedHumanReadings"].find({
            "batchId": {"$in": list(legacy_batches)},
            "adminGameplayDisabled": True
        }, {"batchId": 1, "contributorId": 1})
    }

    return {
        "profiles": profiles,
        "questions": questions,
        "legacy_audio": legacy_audio,
        "disabled": disabled
    }
