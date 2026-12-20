
"""Independent verification utilities for human trivia narration."""

import hashlib
import json
import re
import unicodedata
import math

MODEL_NAME = "faster-whisper-large-v3"

MODEL_PATH = (
    "/fs/clip-scratch/tasnim/models/"
    "faster-whisper-large-v3"
)

MAX_FULL_WER = 0.10
MAX_SEGMENT_WER = 0.10
SCHEMA_VERSION = 1


def normalize_text(value):
    if not isinstance(value, str):
        return ""

    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"<[^>]+>", " ", value)

    return " ".join(
        re.findall(r"\w+", value.casefold())
    )


def text_hash(value):
    if not isinstance(value, str):
        return None

    return hashlib.sha256(
        normalize_text(value).encode("utf-8")
    ).hexdigest()


def audio_hash(raw_audio):
    if not isinstance(raw_audio, bytes) or not raw_audio:
        raise ValueError("Empty or invalid audio")

    return hashlib.sha256(raw_audio).hexdigest()


def audio_fingerprint(audio_hashes):
    """Detect exact duplicate batches independently of audio IDs."""

    if not audio_hashes:
        raise ValueError("No audio fingerprints")

    if not all(
        isinstance(h, str)
        and re.fullmatch(r"[0-9a-f]{64}", h)
        for h in audio_hashes
    ):
        raise ValueError("Invalid audio fingerprint")

    return hashlib.sha256(
        json.dumps(
            audio_hashes,
            separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def edit_distance(reference, hypothesis):
    previous = list(range(len(hypothesis) + 1))

    for i, ref_word in enumerate(reference, start=1):
        current = [i]

        for j, hyp_word in enumerate(hypothesis, start=1):
            current.append(min(
                current[j - 1] + 1,
                previous[j] + 1,
                previous[j - 1] + (
                    ref_word != hyp_word
                )
            ))

        previous = current

    return previous[-1]


def word_error_rate(reference, hypothesis):
    ref = normalize_text(reference).split()
    hyp = normalize_text(hypothesis).split()

    if not ref:
        return math.inf

    return edit_distance(ref, hyp) / len(ref)


def reference_segments(question):
    transcript = question.get("transcript")

    if not normalize_text(transcript):
        raise ValueError("Empty reference transcript")

    spans = question.get("tokenizations")

    if not spans:
        return [transcript]

    segments = []
    previous_end = 0

    for span in spans:
        if not isinstance(span, (list, tuple)):
            raise ValueError("Invalid sentence span")

        if len(span) != 2:
            raise ValueError("Invalid sentence span")

        start, end = span

        if type(start) is not int or type(end) is not int:
            raise ValueError("Invalid sentence offsets")

        if not (
            previous_end <= start < end <= len(transcript)
        ):
            raise ValueError("Invalid sentence boundaries")

        # Reject missing words between sentences.
        if normalize_text(transcript[previous_end:start]):
            raise ValueError("Missing reference words")

        segment = transcript[start:end]

        if not normalize_text(segment):
            raise ValueError("Empty reference sentence")

        segments.append(segment)
        previous_end = end

    if normalize_text(transcript[previous_end:]):
        raise ValueError("Incomplete reference coverage")

    if normalize_text(" ".join(segments)) != normalize_text(
        transcript
    ):
        raise ValueError("Sentence coverage mismatch")

    return segments


def evaluate_transcripts(question, recognized_segments):
    references = reference_segments(question)

    if len(references) != len(recognized_segments):
        return {
            "transcriptMatched": False,
            "completeRecording": False,
            "decision": "incomplete_recording"
        }

    if any(
        not normalize_text(segment)
        for segment in recognized_segments
    ):
        return {
            "transcriptMatched": False,
            "completeRecording": False,
            "decision": "empty_asr_transcript"
        }

    segment_wers = [
        word_error_rate(ref, hyp)
        for ref, hyp in zip(
            references,
            recognized_segments
        )
    ]

    full_wer = word_error_rate(
        question["transcript"],
        " ".join(recognized_segments)
    )

    matched = (
        full_wer <= MAX_FULL_WER
        and all(
            wer <= MAX_SEGMENT_WER
            for wer in segment_wers
        )
    )

    return {
        "transcriptMatched": matched,
        "completeRecording": True,
        "fullWER": full_wer,
        "segmentWERs": segment_wers,
        "decision": (
            "transcript_verified"
            if matched
            else "manual_review_required"
        )
    }


# ============================================================
# INDEPENDENT AUDIO TRANSCRIPTION
# ============================================================

class InvalidRecordingAudio(ValueError):
    pass


class HumanReadingASR:

    def __init__(self, cpu_threads=4):

        from faster_whisper import WhisperModel
        from pathlib import Path

        if not Path(MODEL_PATH).is_dir():
            raise FileNotFoundError(
                "Local verification model unavailable"
            )

        self.model = WhisperModel(
            MODEL_PATH,
            device="cpu",
            compute_type="int8",
            cpu_threads=cpu_threads,
            num_workers=1,
            local_files_only=True
        )

    @staticmethod
    def prepare_audio(raw_audio):

        import io
        import numpy as np
        from faster_whisper.audio import decode_audio

        if not isinstance(raw_audio, bytes) or not raw_audio:
            raise InvalidRecordingAudio("Empty audio")

        try:
            samples = decode_audio(
                io.BytesIO(raw_audio),
                sampling_rate=16000
            )
        except Exception as exc:
            raise InvalidRecordingAudio(
                "Audio decoding failed"
            ) from exc

        samples = np.asarray(
            samples,
            dtype=np.float32
        )

        if samples.ndim != 1 or samples.size == 0:
            raise InvalidRecordingAudio(
                "Invalid waveform dimensions"
            )

        if not np.all(np.isfinite(samples)):
            raise InvalidRecordingAudio(
                "Nonfinite audio samples"
            )

        duration = samples.size / 16000

        if duration < 0.10:
            raise InvalidRecordingAudio(
                "Recording is too short"
            )

        rms = float(np.sqrt(
            np.mean(samples.astype(np.float64) ** 2)
        ))

        peak = float(np.max(np.abs(samples)))

        if rms < 1e-7 or peak < 1e-6:
            raise InvalidRecordingAudio(
                "Silent recording"
            )

        gain = 1.0

        # Normalize quiet recordings for verification only.
        if rms < 0.03:
            gain = min(
                0.06 / rms,
                0.95 / peak,
                20.0
            )

            gain = max(1.0, gain)

            samples = np.clip(
                samples * gain,
                -1.0,
                1.0
            ).astype(np.float32)

        return samples, {
            "duration": round(duration, 4),
            "originalRMS": rms,
            "originalPeak": peak,
            "normalizationGain": gain,
            "normalized": gain > 1.0
        }

    def transcribe(self, raw_audio):

        samples, quality = self.prepare_audio(
            raw_audio
        )

        segments, info = self.model.transcribe(
            samples,
            language="en",
            beam_size=5,
            temperature=0.0,
            condition_on_previous_text=False,
            vad_filter=False,
            initial_prompt=None
        )

        recognized = " ".join(
            segment.text.strip()
            for segment in segments
            if segment.text.strip()
        ).strip()

        return {
            "transcript": recognized,
            "audioQuality": quality,
            "hasSpeech": bool(
                normalize_text(recognized)
            )
        }

    def verify(self, question, raw_recordings):

        references = reference_segments(question)

        if len(references) != len(raw_recordings):
            return {
                "transcriptMatched": False,
                "completeRecording": False,
                "decision": "incomplete_recording"
            }

        recognized = []
        quality = []
        hashes = []

        for raw_audio in raw_recordings:

            hashes.append(
                audio_hash(raw_audio)
            )

            result = self.transcribe(raw_audio)

            recognized.append(
                result["transcript"]
            )

            quality.append(
                result["audioQuality"]
            )

        evaluation = evaluate_transcripts(
            question,
            recognized
        )

        evaluation.update({
            "model": MODEL_NAME,
            "audioHashes": hashes,
            "audioFingerprint": audio_fingerprint(hashes),
            "audioQuality": quality
        })

        # Do not return or persist recognized participant speech.
        return evaluation


# ============================================================
# DATABASE VERIFICATION JOB VALIDATION
# ============================================================

class InvalidVerificationJob(ValueError):
    pass


def validate_verification_job(db, job):

    if job.get("schemaVersion") != SCHEMA_VERSION:
        raise InvalidVerificationJob(
            "unsupported_schema"
        )

    qid = job.get("questionId")
    contributor = job.get("contributorId")
    dataset = job.get("dataset")
    batch_id = job.get("batchId")
    audio_ids = job.get("audioIds")

    if qid is None or contributor is None:
        raise InvalidVerificationJob(
            "missing_question_or_contributor"
        )

    if dataset not in ("audita", "qanta", "jeopardy"):
        raise InvalidVerificationJob(
            "unsupported_dataset"
        )

    if not isinstance(batch_id, str) or not batch_id:
        raise InvalidVerificationJob(
            "invalid_batch_id"
        )

    if (
        not isinstance(audio_ids, list)
        or not audio_ids
        or not all(
            isinstance(aid, str) and aid
            for aid in audio_ids
        )
        or len(audio_ids) != len(set(audio_ids))
    ):
        raise InvalidVerificationJob(
            "invalid_audio_ids"
        )

    # --------------------------------------------------------
    # Validate current contributor account
    # --------------------------------------------------------

    profile = db.Users.find_one(
        {"_id": contributor},
        {"consented": 1, "permLevel": 1}
    )

    if (
        not profile
        or profile.get("consented") is not True
        or profile.get("permLevel") == "banned"
    ):
        raise InvalidVerificationJob(
            "contributor_not_eligible"
        )

    # --------------------------------------------------------
    # Resolve current reference question
    # --------------------------------------------------------

    from jeopardy_question_bank import (
        is_jeopardy_question_id
    )

    if dataset == "jeopardy":

        from jeopardy_recording import (
            get_recording_question
        )

        if not is_jeopardy_question_id(qid):
            raise InvalidVerificationJob(
                "invalid_jeopardy_question_id"
            )

        question = get_recording_question(qid)

        if question is None:
            raise InvalidVerificationJob(
                "jeopardy_recording_not_authorized"
            )

    else:

        if is_jeopardy_question_id(qid):
            raise InvalidVerificationJob(
                "question_dataset_mismatch"
            )

        questions = list(
            db.RecordedQuestions.find({
                "qb_id": qid,
                "dataset": dataset
            }).limit(2)
        )

        if len(questions) != 1:
            raise InvalidVerificationJob(
                "missing_or_ambiguous_question"
            )

        question = questions[0]

    if not normalize_text(question.get("transcript")):
        raise InvalidVerificationJob(
            "missing_reference_transcript"
        )

    if not normalize_text(question.get("answer")):
        raise InvalidVerificationJob(
            "missing_reference_answer"
        )

    if (
        text_hash(question.get("transcript"))
        != job.get("transcriptHash")
    ):
        raise InvalidVerificationJob(
            "reference_transcript_changed"
        )

    if (
        text_hash(question.get("answer"))
        != job.get("answerHash")
    ):
        raise InvalidVerificationJob(
            "reference_answer_changed"
        )

    references = reference_segments(question)

    if (
        len(references) != len(audio_ids)
        or len(references) != job.get("expectedSegments")
    ):
        raise InvalidVerificationJob(
            "incomplete_recording_batch"
        )

    # --------------------------------------------------------
    # Validate approval, ownership and segment order
    # --------------------------------------------------------

    recordings = list(db.Audio.find({
        "_id": {"$in": audio_ids},
        "recType": "normal",
        "reviewStatus": "approved",
        "userId": contributor,
        "source": {"$nin": ["audita", "qanta"]},
        "adminGameplayDisabled": {"$ne": True},
    }))

    if len(recordings) != len(audio_ids):
        raise InvalidVerificationJob(
            "missing_or_unapproved_recordings"
        )

    by_id = {
        doc["_id"]: doc
        for doc in recordings
    }

    ordered = [
        by_id[aid]
        for aid in audio_ids
    ]

    for index, doc in enumerate(ordered):

        if str(doc.get("qb_id")) != str(qid):
            raise InvalidVerificationJob(
                "recording_question_mismatch"
            )

        if str(
            doc.get("batchUUID") or doc["_id"]
        ) != batch_id:
            raise InvalidVerificationJob(
                "recording_batch_mismatch"
            )

        if (
            type(doc.get("tokenizationId")) is not int
            or doc["tokenizationId"] != index
        ):
            raise InvalidVerificationJob(
                "invalid_segment_order"
            )

    return question, ordered


def load_verified_job_audio(db, job):

    import gridfs
    from audio_storage import read_audio

    question, recordings = validate_verification_job(
        db, job
    )

    fs = gridfs.GridFS(
        db,
        collection="AudioBlobs"
    )

    raw_recordings = []

    # Conservative resource limits.
    max_segment_bytes = 32 * 1024 * 1024
    max_batch_bytes = 128 * 1024 * 1024

    total_bytes = 0

    for doc in recordings:

        aid = doc["_id"]

        try:
            raw_audio = read_audio(
                fs,
                aid,
                max_bytes=max_segment_bytes
            )
        except ValueError as exc:
            raise InvalidVerificationJob(
                "invalid_audio_blob_size"
            ) from exc

        if raw_audio is None:
            raise InvalidVerificationJob(
                "missing_audio_blob"
            )

        if not (0 < len(raw_audio) <= max_segment_bytes):
            raise InvalidVerificationJob(
                "invalid_audio_blob_size"
            )

        total_bytes += len(raw_audio)

        if total_bytes > max_batch_bytes:
            raise InvalidVerificationJob(
                "recording_batch_too_large"
            )

        if not raw_audio:
            raise InvalidVerificationJob(
                "empty_audio_blob"
            )

        raw_recordings.append(raw_audio)

    return question, raw_recordings


# ============================================================
# VERIFIED HUMAN READING REGISTRATION
# ============================================================

def build_verified_reading(job, question, evaluation):

    from datetime import datetime

    if evaluation.get("transcriptMatched") is not True:
        raise InvalidVerificationJob(
            "transcript_not_verified"
        )

    if evaluation.get("completeRecording") is not True:
        raise InvalidVerificationJob(
            "incomplete_recording"
        )

    if evaluation.get("model") != MODEL_NAME:
        raise InvalidVerificationJob(
            "unexpected_verification_model"
        )

    full_wer = evaluation.get("fullWER")
    segment_wers = evaluation.get("segmentWERs")

    if (
        not isinstance(full_wer, (int, float))
        or not math.isfinite(full_wer)
        or not 0 <= full_wer <= MAX_FULL_WER
    ):
        raise InvalidVerificationJob(
            "full_wer_threshold_failed"
        )

    audio_ids = job["audioIds"]
    hashes = evaluation.get("audioHashes")

    if (
        not isinstance(segment_wers, list)
        or len(segment_wers) != len(audio_ids)
        or not all(
            isinstance(w, (int, float))
            and math.isfinite(w)
            and 0 <= w <= MAX_SEGMENT_WER
            for w in segment_wers
        )
    ):
        raise InvalidVerificationJob(
            "segment_wer_threshold_failed"
        )

    if (
        not isinstance(hashes, list)
        or len(hashes) != len(audio_ids)
    ):
        raise InvalidVerificationJob(
            "missing_audio_hashes"
        )

    fingerprint = audio_fingerprint(hashes)

    if fingerprint != evaluation.get("audioFingerprint"):
        raise InvalidVerificationJob(
            "audio_fingerprint_mismatch"
        )

    qid = question["qb_id"]
    dataset = question["dataset"]

    reading_id = hashlib.sha256(
        json.dumps(
            [
                str(qid),
                audio_ids,
                hashes
            ],
            separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()

    duplicate_key = hashlib.sha256(
        json.dumps(
            [
                dataset,
                str(qid),
                fingerprint
            ],
            separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()

    now = datetime.utcnow()

    return {
        "_id": reading_id,
        "schemaVersion": SCHEMA_VERSION,

        "questionId": qid,
        "historicalQuestionId": job["questionId"],
        "dataset": dataset,

        "contributorId": job["contributorId"],
        "batchId": job["batchId"],

        "audioIds": audio_ids,
        "audioHashes": hashes,
        "audioFingerprint": fingerprint,
        "duplicateKey": duplicate_key,

        "transcriptHash": text_hash(
            question["transcript"]
        ),

        "answerHash": text_hash(
            question["answer"]
        ),

        "verification": {
            "model": MODEL_NAME,
            "referenceVersion": "current_database",
            "fullWER": full_wer,
            "segmentWERs": segment_wers,
            "transcriptMatched": True,
            "completeRecording": True,
            "verifiedAt": now
        },

        "reviewStatus": "approved",

        # Eligibility is confirmed against the current
        # contributor profile before database registration.
        "reuseConsentConfirmed": False,
        "gameplayEligible": False,

        "verificationJobId": job["_id"],
        "createdAt": now
    }


def register_verified_reading(
    db, job, evaluation, session=None
):

    from pymongo.errors import DuplicateKeyError
    from datetime import datetime

    # Recheck current database state after ASR processing.
    question, recordings = validate_verification_job(
        db, job
    )

    reading = build_verified_reading(
        job, question, evaluation
    )

    # The existing participant agreement covers gameplay
    # reuse, as confirmed by the project researcher.
    profile = db.Users.find_one(
        {
            "_id": job["contributorId"]
        },
        {
            "consented": 1,
            "permLevel": 1
        },
        session=session
    )

    if (
        not profile
        or profile.get("consented") is not True
        or profile.get("permLevel") == "banned"
    ):
        raise InvalidVerificationJob(
            "contributor_not_eligible"
        )

    reading["reuseConsentConfirmed"] = True
    reading["gameplayEligible"] = True

    reading["reuseConsentSource"] = (
        "existing_participant_agreement"
    )

    reading["eligibilityConfirmedAt"] = (
        datetime.utcnow()
    )

    collection = db.VerifiedHumanReadings

    # Detect duplicates including historical registrations
    # that predate the duplicateKey field.
    existing = collection.find_one({
        "questionId": reading["questionId"],
        "dataset": reading["dataset"],
        "audioHashes": reading["audioHashes"]
    }, session=session)

    if existing:

        if existing.get("adminGameplayDisabled") is True:

            return {
                "status": "duplicate_audio",
                "readingId": existing["_id"]
            }

        same_submission = (
            existing.get("audioIds") == reading["audioIds"]
            and existing.get("contributorId")
                == reading["contributorId"]
        )

        # Restore a previously rejected submission only
        # after fresh, successful independent verification.
        if (
            same_submission
            and existing.get("reviewRejected") is True
        ):

            if session is None:
                raise InvalidVerificationJob(
                    "review_restoration_requires_transaction"
                )

            result = collection.update_one(
                {
                    "_id": existing["_id"],
                    "reviewRejected": True,
                    "adminGameplayDisabled": {"$ne": True},
                    "audioIds": reading["audioIds"],
                    "contributorId": reading["contributorId"],
                    "batchId": reading["batchId"]
                },
                {
                    "$set": {
                        "reviewRejected": False,
                        "reviewStatus": "approved",
                        "gameplayEligible": True,
                        "reuseConsentConfirmed": True,
                        "reuseConsentSource":
                            reading["reuseConsentSource"],
                        "verification": reading["verification"],
                        "transcriptHash": reading["transcriptHash"],
                        "answerHash": reading["answerHash"],
                        "eligibilityConfirmedAt":
                            reading["eligibilityConfirmedAt"],
                        "verificationJobId": job["_id"]
                    },
                    "$push": {
                        "reviewEligibilityHistory": {
                            "action": "restored_after_verification",
                            "timestamp": datetime.utcnow(),
                            "verificationJobId": job["_id"]
                        }
                    }
                },
                session=session
            )

            if result.matched_count != 1:
                raise InvalidVerificationJob(
                    "review_restoration_conflict"
                )

            return {
                "status": "restored",
                "readingId": existing["_id"]
            }

        return {
            "status": (
                "already_registered"
                if same_submission
                else "duplicate_audio"
            ),
            "readingId": existing["_id"]
        }

    try:

        result = collection.update_one(
            {"_id": reading["_id"]},
            {"$setOnInsert": reading},
            upsert=True,
            session=session
        )

    except DuplicateKeyError:

        # A duplicate-key error can abort a transaction.
        # Let the caller retry using a new transaction.
        if session is not None:
            raise

        existing = collection.find_one({
            "duplicateKey": reading["duplicateKey"]
        })

        if not existing:
            raise

        same_submission = (
            existing.get("audioIds") == reading["audioIds"]
            and existing.get("contributorId")
                == reading["contributorId"]
        )

        return {
            "status": (
                "already_registered"
                if same_submission
                else "duplicate_audio"
            ),
            "readingId": existing["_id"]
        }

    return {
        "status": (
            "registered"
            if result.upserted_id is not None
            else "already_registered"
        ),
        "readingId": reading["_id"]
    }


# ============================================================
# PERSISTENT VERIFICATION QUEUE MANAGEMENT
# ============================================================

MAX_JOB_ATTEMPTS = 3
JOB_LEASE_SECONDS = 1800
RETRY_DELAY_SECONDS = 120


def claim_verification_job(db):

    from datetime import datetime, timedelta
    from pymongo import ReturnDocument
    import uuid

    now = datetime.utcnow()

    lease_token = uuid.uuid4().hex

    queue = db.HumanReadingVerificationQueue

    # Exhausted jobs whose workers disappeared are no
    # longer retried indefinitely.
    queue.update_many(
        {
            "status": "processing",
            "leaseExpiresAt": {"$lte": now},
            "attempts": {"$gte": MAX_JOB_ATTEMPTS}
        },
        {
            "$set": {
                "status": "failed",
                "failureReason": "retry_limit_exhausted",
                "updatedAt": now
            },
            "$unset": {
                "leaseToken": "",
                "leaseExpiresAt": ""
            }
        }
    )

    # Atomically claim one pending or interrupted job.
    return queue.find_one_and_update(
        {
            "schemaVersion": SCHEMA_VERSION,
            "attempts": {"$lt": MAX_JOB_ATTEMPTS},

            "$or": [
                {
                    "status": "pending",

                    "$or": [
                        {
                            "nextAttemptAt": {
                                "$exists": False
                            }
                        },
                        {
                            "nextAttemptAt": {
                                "$lte": now
                            }
                        }
                    ]
                },
                {
                    "status": "processing",

                    "leaseExpiresAt": {
                        "$lte": now
                    }
                }
            ]
        },
        {
            "$set": {
                "status": "processing",
                "leaseToken": lease_token,
                "leaseExpiresAt": (
                    now + timedelta(
                        seconds=JOB_LEASE_SECONDS
                    )
                ),
                "startedAt": now,
                "updatedAt": now
            },
            "$inc": {
                "attempts": 1
            },
            "$unset": {
                "nextAttemptAt": ""
            }
        },
        sort=[("createdAt", 1)],
        return_document=ReturnDocument.AFTER
    )


def renew_verification_lease(db, job):

    from datetime import datetime, timedelta

    now = datetime.utcnow()

    result = db.HumanReadingVerificationQueue.update_one(
        {
            "_id": job["_id"],
            "status": "processing",
            "leaseToken": job["leaseToken"],
            "leaseExpiresAt": {"$gt": now}
        },
        {
            "$set": {
                "leaseExpiresAt": (
                    now + timedelta(
                        seconds=JOB_LEASE_SECONDS
                    )
                ),
                "updatedAt": now
            }
        }
    )

    return result.matched_count == 1


def finish_verification_job(
    db,
    job,
    status,
    details=None,
    session=None
):

    from datetime import datetime

    allowed_statuses = (
        "verified",
        "manual_review_required",
        "duplicate_audio",
        "invalid",
        "failed"
    )

    if status not in allowed_statuses:
        raise ValueError(
            "Invalid verification completion status"
        )

    now = datetime.utcnow()

    fields = {
        "status": status,
        "updatedAt": now,
        "completedAt": now
    }

    # Explicitly whitelist non-transcript result fields.
    allowed_fields = {
        "readingId",
        "failureReason",
        "fullWER",
        "segmentWERs",
        "transcriptMatched",
        "completeRecording",
        "audioFingerprint",
        "registrationStatus"
    }

    if details:

        fields.update({
            key: value
            for key, value in details.items()
            if key in allowed_fields
        })

    result = db.HumanReadingVerificationQueue.update_one(
        {
            "_id": job["_id"],
            "status": "processing",
            "leaseToken": job["leaseToken"],
            "leaseExpiresAt": {"$gt": now}
        },
        {
            "$set": fields,
            "$unset": {
                "leaseToken": "",
                "leaseExpiresAt": "",
                "nextAttemptAt": ""
            }
        },
        session=session
    )

    return result.matched_count == 1


def retry_verification_job(db, job, reason):

    from datetime import datetime, timedelta

    if not isinstance(reason, str):
        raise ValueError("Invalid retry reason")

    # Do not persist exception messages that could contain
    # participant data, audio paths, or credentials.
    if not re.fullmatch(
        r"[A-Za-z0-9_]{1,100}", reason
    ):
        reason = "processing_error"

    if job.get("attempts", 0) >= MAX_JOB_ATTEMPTS:

        return finish_verification_job(
            db,
            job,
            "failed",
            {
                "failureReason": reason
            }
        )

    now = datetime.utcnow()

    result = db.HumanReadingVerificationQueue.update_one(
        {
            "_id": job["_id"],
            "status": "processing",
            "leaseToken": job["leaseToken"],
            "leaseExpiresAt": {"$gt": now}
        },
        {
            "$set": {
                "status": "pending",
                "failureReason": reason,
                "updatedAt": now,

                "nextAttemptAt": (
                    now + timedelta(
                        seconds=RETRY_DELAY_SECONDS
                    )
                )
            },
            "$unset": {
                "leaseToken": "",
                "leaseExpiresAt": ""
            }
        }
    )

    return result.matched_count == 1


# ============================================================
# COMPLETE VERIFICATION PROCESSING PIPELINE
# ============================================================

class VerificationLeaseLost(RuntimeError):
    pass


def require_verification_lease(db, job):

    if not renew_verification_lease(db, job):
        raise VerificationLeaseLost(
            "verification_lease_lost"
        )



def register_and_complete_verification(
    db, job, evaluation, details
):

    from datetime import datetime, timedelta

    def transaction_callback(session):

        now = datetime.utcnow()

        # Acquire a transactional write on the currently
        # owned queue document before registration.
        lease_result = (
            db.HumanReadingVerificationQueue.update_one(
                {
                    "_id": job["_id"],
                    "status": "processing",
                    "leaseToken": job["leaseToken"],
                    "leaseExpiresAt": {"$gt": now}
                },
                {
                    "$set": {
                        "updatedAt": now,
                        "leaseExpiresAt": (
                            now + timedelta(
                                seconds=JOB_LEASE_SECONDS
                            )
                        )
                    }
                },
                session=session
            )
        )

        if lease_result.matched_count != 1:
            raise VerificationLeaseLost(
                "verification_lease_lost"
            )

        registration = register_verified_reading(
            db,
            job,
            evaluation,
            session=session
        )

        final_details = dict(details)

        final_details.update({
            "readingId": registration["readingId"],
            "registrationStatus": registration["status"]
        })

        final_status = (
            "duplicate_audio"
            if registration["status"] == "duplicate_audio"
            else "verified"
        )

        completed = finish_verification_job(
            db,
            job,
            final_status,
            final_details,
            session=session
        )

        if not completed:
            raise VerificationLeaseLost(
                "verification_completion_failed"
            )

        return final_status

    with db.client.start_session() as session:

        return session.with_transaction(
            transaction_callback
        )


def process_verification_job(db, job, verifier):

    try:

        # ----------------------------------------------------
        # 1. VALIDATE JOB AND LOAD ORIGINAL AUDIO
        # ----------------------------------------------------

        require_verification_lease(db, job)

        question, raw_recordings = load_verified_job_audio(
            db, job
        )

        original_hashes = [
            audio_hash(raw)
            for raw in raw_recordings
        ]

        references = reference_segments(question)

        if len(references) != len(raw_recordings):

            finish_verification_job(
                db,
                job,
                "invalid",
                {
                    "failureReason": "incomplete_recording"
                }
            )

            return "invalid"

        # ----------------------------------------------------
        # 2. TRANSCRIBE EACH RECORDING INDEPENDENTLY
        # ----------------------------------------------------

        recognized = []

        for raw_audio in raw_recordings:

            require_verification_lease(db, job)

            result = verifier.transcribe(raw_audio)

            recognized.append(
                result["transcript"]
            )

            require_verification_lease(db, job)

        # ----------------------------------------------------
        # 3. EVALUATE COMPLETE QUESTION AND SENTENCES
        # ----------------------------------------------------

        evaluation = evaluate_transcripts(
            question,
            recognized
        )

        evaluation.update({
            "model": MODEL_NAME,
            "audioHashes": original_hashes,
            "audioFingerprint": audio_fingerprint(
                original_hashes
            )
        })

        # Recognized speech is never written to MongoDB.
        del recognized
        del result

        details = {
            key: evaluation[key]
            for key in (
                "fullWER",
                "segmentWERs",
                "transcriptMatched",
                "completeRecording",
                "audioFingerprint"
            )
            if key in evaluation
        }

        # ----------------------------------------------------
        # 4. HANDLE TRANSCRIPT MISMATCHES
        # ----------------------------------------------------

        if not evaluation.get("transcriptMatched"):

            details["failureReason"] = evaluation.get(
                "decision",
                "transcript_mismatch"
            )

            completed = finish_verification_job(
                db,
                job,
                "manual_review_required",
                details
            )

            if not completed:
                return "lease_lost"

            return "manual_review_required"

        # ----------------------------------------------------
        # 5. RECHECK ORIGINAL AUDIO BEFORE REGISTRATION
        # ----------------------------------------------------

        require_verification_lease(db, job)

        del raw_recordings

        current_question, current_recordings = (
            load_verified_job_audio(db, job)
        )

        current_hashes = [
            audio_hash(raw)
            for raw in current_recordings
        ]

        del current_recordings

        if current_hashes != original_hashes:

            finish_verification_job(
                db,
                job,
                "invalid",
                {
                    "failureReason": "audio_changed_during_verification"
                }
            )

            return "invalid"

        if (
            reference_segments(current_question)
            != references
        ):

            finish_verification_job(
                db,
                job,
                "invalid",
                {
                    "failureReason": "reference_segments_changed"
                }
            )

            return "invalid"

        # ----------------------------------------------------
        # 6. REGISTER VERIFIED READING
        # ----------------------------------------------------

        require_verification_lease(db, job)

        return register_and_complete_verification(
            db,
            job,
            evaluation,
            details
        )

    except VerificationLeaseLost:

        return "lease_lost"

    except (
        InvalidVerificationJob,
        InvalidRecordingAudio
    ):

        completed = finish_verification_job(
            db,
            job,
            "invalid",
            {
                "failureReason": "recording_validation_failed"
            }
        )

        return "invalid" if completed else "lease_lost"

    except Exception:

        retried = retry_verification_job(
            db,
            job,
            "verification_processing_error"
        )

        if not retried:
            return "lease_lost"

        if job.get("attempts", 0) >= MAX_JOB_ATTEMPTS:
            return "failed"

        return "retry_scheduled"


def process_next_verification_job(db, verifier):

    job = claim_verification_job(db)

    if job is None:
        return "no_pending_jobs"

    return process_verification_job(
        db,
        job,
        verifier
    )
