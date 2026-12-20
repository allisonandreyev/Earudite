
"""
Verified filesystem-backed Jeopardy human recordings.

Question approval and recording approval are separate.
No audio is available for gameplay unless both are authorized.
"""

import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import wave

from pathlib import Path

import jeopardy_question_bank as bank
import jeopardy_gameplay as gameplay


LOGGER = logging.getLogger(__name__)

DEFAULT_POLICY = Path(
    "/fs/clip-quiz/tasnim/jeopardy_dataset/"
    "sqlite_question_bank_v1/"
    "human_reading_eligibility_v1.json"
)

AUDIO_ROOT = Path(
    "/fs/clip-quiz/tasnim/earudite-new/"
    "quizzr-server/instance/"
    "private_qbasr_verification/jeopardy/prepared_audio"
)

MAX_AUDIO_BYTES = 12 * 1024 * 1024

REQUIRED_REVIEW_FLAGS = (
    "manualListeningCompleted",
    "recordingComplete",
    "recordingClearlyAudible",
    "recordingMatchesReference",
    "noUnwantedSpeech",
    "reuseAuthorizationConfirmed",
    "gameplayEligible",
)


def sha256_bytes(value):

    return hashlib.sha256(value).hexdigest()


def reading_id_for_link(link):

    identity = [
        "jeopardy",
        str(link["questionId"]),
        link["audioId"],
        link["canonicalReferenceId"],
        link["preparedAudioHash"],
    ]

    return sha256_bytes(
        json.dumps(
            identity,
            ensure_ascii=False,
            separators=(",", ":")
        ).encode("utf-8")
    )


def policy_path():

    return Path(
        os.environ.get(
            "EARUDITE_JEOPARDY_HUMAN_ELIGIBILITY",
            str(DEFAULT_POLICY)
        )
    ).expanduser().resolve()


def disabled_policy():

    return {
        "enabled": False,
        "approvedRecordings": {}
    }


def load_policy():

    try:

        policy = json.loads(
            policy_path().read_text(encoding="utf-8")
        )

        if not isinstance(policy, dict):
            raise ValueError("Invalid policy")

        if type(policy.get("schemaVersion")) is not int:
            raise ValueError("Invalid schema version")

        if policy["schemaVersion"] != 1:
            raise ValueError("Unsupported schema")

        if policy.get("dataset") != "jeopardy":
            raise ValueError("Invalid dataset")

        if policy.get("idMappingFingerprint") != (
            bank.ID_MAPPING_FINGERPRINT
        ):
            raise ValueError("ID mapping mismatch")

        if type(policy.get("enabled")) is not bool:
            raise ValueError("Invalid enabled flag")

        approvals = policy.get("approvedRecordings")

        if not isinstance(approvals, dict):
            raise ValueError("Invalid recording approvals")

        for reading_id, approval in approvals.items():

            if not re.fullmatch(
                r"[0-9a-f]{64}", reading_id
            ):
                raise ValueError("Invalid reading ID")

            if not isinstance(approval, dict):
                raise ValueError("Invalid approval")

            if not bank.is_jeopardy_question_id(
                approval.get("questionId")
            ):
                raise ValueError("Invalid question ID")

            for field in REQUIRED_REVIEW_FLAGS:

                if type(approval.get(field)) is not bool:
                    raise ValueError(
                        "Invalid recording review flag"
                    )

            for field in (
                "canonicalReferenceId",
                "preparedAudioHash"
            ):

                value = approval.get(field)

                if (
                    not isinstance(value, str)
                    or not re.fullmatch(
                        r"[0-9a-f]{64}", value
                    )
                ):
                    raise ValueError(
                        "Invalid recording fingerprint"
                    )

            if approval.get("recordingCreditEligible") is not False:
                raise ValueError(
                    "External recordings cannot receive credit"
                )

            if type(
                approval.get("adminGameplayDisabled", False)
            ) is not bool:
                raise ValueError(
                    "Invalid moderation state"
                )

        return policy

    except (OSError, ValueError, TypeError):

        LOGGER.warning(
            "Jeopardy human recording policy unavailable or invalid"
        )

        return disabled_policy()


def read_validated_audio(link):

    root = AUDIO_ROOT.resolve()

    path = Path(
        link["preparedAudioFile"]
    ).resolve()

    if not path.is_relative_to(root):

        raise ValueError(
            "Recording outside authorized audio directory"
        )

    if path.suffix.lower() != ".wav":

        raise ValueError("Invalid audio extension")

    if not path.is_file():

        raise FileNotFoundError(
            "Prepared recording unavailable"
        )

    with path.open("rb") as f:

        raw = f.read(MAX_AUDIO_BYTES + 1)

    if not raw or len(raw) > MAX_AUDIO_BYTES:

        raise ValueError("Invalid recording size")

    if sha256_bytes(raw) != link["preparedAudioHash"]:

        raise ValueError(
            "Recording fingerprint mismatch"
        )

    with wave.open(io.BytesIO(raw), "rb") as audio:

        if audio.getnchannels() != 1:
            raise ValueError("Recording must be mono")

        if audio.getsampwidth() != 2:
            raise ValueError("Recording must be PCM16")

        if audio.getframerate() != 44100:
            raise ValueError("Invalid sample rate")

        if audio.getcomptype() != "NONE":
            raise ValueError("Unexpected audio compression")

        frames = audio.getnframes()

        if frames <= 0:
            raise ValueError("Empty recording")

        pcm = audio.readframes(frames)

        if len(pcm) != frames * 2:
            raise ValueError("Incomplete recording")

        duration = frames / audio.getframerate()

    return raw, duration


def get_authorized_reading(question_id, reading_id=None):

    try:

        question = gameplay.get_gameplay_question(
            question_id,
            reader_mode="human"
        )

        if question is None:
            return None

        # JEOPARDY_PRESENTATION_OVERRIDE_V1
        if not gameplay.audio_presentation_compatible(question):
            return None

        policy = load_policy()

        if policy["enabled"] is not True:
            return None

        link = bank.get_human_audio_link(question_id)

        if link is None:
            return None

        if link.get("episodeProvenanceVerified") is not True:
            return None

        if link.get("visualDependencyReviewRequired") is True:

            override = question.get("presentationOverride")

            if not isinstance(override, dict):
                return None

            if override.get("visualDependencyResolved") is not True:
                return None

        if (
            link["canonicalReferenceId"]
            != question["canonicalReferenceId"]
        ):
            return None

        if link["canonicalTranscript"] != question["transcript"]:
            return None

        if link["canonicalAnswer"] != question["answer"]:
            return None

        expected_reading_id = reading_id_for_link(link)

        if (
            reading_id is not None
            and reading_id != expected_reading_id
        ):
            return None

        approval = policy["approvedRecordings"].get(
            expected_reading_id
        )

        if approval is None:
            return None

        if approval.get("adminGameplayDisabled", False):
            return None

        override = question.get("presentationOverride")

        recording_override = approval.get("presentationOverride")

        if override is not None or recording_override is not None:

            if override is None or recording_override is None:
                return None

            if recording_override != override:
                return None

            gameplay.validate_presentation_override(
                recording_override
            )

            if approval.get("warningOverrideConfirmed") is not True:
                return None

        if not all(
            approval[field] is True
            for field in REQUIRED_REVIEW_FLAGS
        ):
            return None

        if str(approval["questionId"]) != str(question["qb_id"]):
            return None

        if approval["canonicalReferenceId"] != (
            link["canonicalReferenceId"]
        ):
            return None

        if approval["preparedAudioHash"] != (
            link["preparedAudioHash"]
        ):
            return None

        raw, duration = read_validated_audio(link)

        return {
            "_id": expected_reading_id,
            "questionId": question["qb_id"],
            "dataset": "jeopardy",
            "sourceDataset": "QBASR",
            "sourceSubset": "jeopardy",
            "transcript": question["transcript"],
            "spokenReferenceTranscript":
                link["spokenReferenceTranscript"],
            "originalCategory":
                question["originalCategory"],
            "audioBytes": raw,
            "audioHash": link["preparedAudioHash"],
            "duration": duration,
            "presentationOverrideApplied": (
                override is not None
            ),
            "additionalNarration": (
                override["additionalNarration"].strip()
                if override is not None else ""
            ),
            "supplementalSyntheticNarration": bool(
                override is not None
                and override["additionalNarration"].strip()
            ),
            "gameplayEligible": True,
            "recordingCreditEligible": False,
        }

    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        EOFError,
        wave.Error,
        sqlite3.Error
    ):

        LOGGER.warning(
            "Jeopardy human recording validation failed"
        )

        return None


def prepare_human_reading(
    question_id,
    output_dir,
    reading_id
):

    if not isinstance(reading_id, str):
        return None

    reading = get_authorized_reading(
        question_id,
        reading_id
    )

    if reading is None:
        return None

    output = Path(output_dir)

    temporary_path = None

    try:

        output.mkdir(parents=True, exist_ok=True)

        with tempfile.NamedTemporaryFile(
            dir=output,
            suffix=".wav",
            delete=False
        ) as temporary:

            temporary_path = Path(temporary.name)

            temporary.write(reading["audioBytes"])

        temporary_path.chmod(0o600)

        destination = output / "reading_human.wav"

        temporary_path.replace(destination)

        temporary_path = None

        return str(destination)

    finally:

        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
