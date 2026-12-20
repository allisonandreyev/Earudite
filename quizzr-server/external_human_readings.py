
"""Validation helpers for external human-narrated trivia."""

import hashlib
import unicodedata
import re
import io
import wave
import math


QBASR_BASE_ID = 83000000000000

JEOPARDY_BASE_ID = 83100000000000
JEOPARDY_QUESTION_COUNT = 60
JEOPARDY_SPEAKER_INDEX = 100
JEOPARDY_EPISODE_DATE = "2018-09-26"

JEOPARDY_CATEGORIES = (
    "THE GREAT BRITISH COIN HUNT",
    "NAME THE NOVEL",
    "ANAGRAMS",
    "COLLEGE COURSES",
    "VIDEO GAMES",
    "IN OTTER NEWS",
    "GETTING COORDINATED",
    "MR. & MRS. SONGS",
    "OPERATION",
    "AROUND THE MANSION",
    '"HOW"-"D"',
    "PARDONER",
)
MAX_AUDIO_BYTES = 12 * 1024 * 1024


def is_external_question_id(question_id):

    if isinstance(question_id, bool):
        return False

    if not isinstance(question_id, (int, str)):
        return False

    if isinstance(question_id, str):
        if not question_id.isascii() or not question_id.isdigit():
            return False

    try:
        question_id = int(question_id)
    except (TypeError, ValueError):
        return False

    return (
        QBASR_BASE_ID <= question_id < QBASR_BASE_ID + 5
        or
        JEOPARDY_BASE_ID <= question_id
        < JEOPARDY_BASE_ID + JEOPARDY_QUESTION_COUNT
    )


def text_hash(value):

    if not isinstance(value, str):
        return None

    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"<[^>]+>", " ", value)

    value = " ".join(
        re.findall(r"\w+", value.casefold())
    )

    if not value:
        return None

    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()


def eligibility_query():

    return {
        "schemaVersion": 1,
        "dataset": "qbasr",
        "source": "QBASR",
        "sourceType": "external_research_dataset",
        "modality": "text",
        "reviewStatus": "approved",
        "manualReview.status": "approved",
        "verification.manualAudioValidated": True,
        "reuseAuthorizationConfirmed": True,
        "gameplayEligible": True,
        "adminGameplayDisabled": {"$ne": True},
        "recordingCreditEligible": False,
        "importStatus": "active"
    }


def validate_metadata(reading):

    if not isinstance(reading, dict):
        return False

    required = {
        "schemaVersion": 1,
        "dataset": "qbasr",
        "source": "QBASR",
        "sourceType": "external_research_dataset",
        "modality": "text",
        "reviewStatus": "approved",
        "importStatus": "active",
        "audioFormat": "wav",
        "sampleRate": 44100,
        "channels": 1
    }

    for key, value in required.items():

        if reading.get(key) != value:
            return False

    if reading.get("gameplayEligible") is not True:
        return False

    if reading.get("adminGameplayDisabled", False) is not False:
        return False

    if reading.get("reuseAuthorizationConfirmed") is not True:
        return False

    if reading.get("recordingCreditEligible") is not False:
        return False

    authorization = reading.get("reuseAuthorization")

    if not isinstance(authorization, dict):
        return False

    for key in ["basis", "reference"]:

        value = authorization.get(key)

        if not isinstance(value, str) or not value.strip():
            return False

    if authorization.get("publicGameplayPermitted") is not True:
        return False

    review = reading.get("manualReview")

    if not isinstance(review, dict):
        return False

    if review.get("status") != "approved":
        return False

    for key in [
        "complete_question",
        "clearly_audible",
        "correct_segment_order",
        "matches_reference",
        "no_unwanted_extra_speech"
    ]:

        if review.get(key) is not True:
            return False

    verification = reading.get("verification")

    if not isinstance(verification, dict):
        return False

    if verification.get("manualAudioValidated") is not True:
        return False

    source_index = reading.get("sourceQuestionIndex")
    speaker_index = reading.get("sourceSpeakerIndex")

    if type(source_index) is not int:
        return False

    if type(speaker_index) is not int:
        return False

    subset = reading.get("sourceSubset", "multispeaker")

    if subset == "multispeaker":

        if not 0 <= source_index < 5:
            return False

        if not 0 <= speaker_index < 10:
            return False

        if reading.get("questionId") != QBASR_BASE_ID + source_index:
            return False

    elif subset == "jeopardy":

        if not 0 <= source_index < JEOPARDY_QUESTION_COUNT:
            return False

        if speaker_index != JEOPARDY_SPEAKER_INDEX:
            return False

        if reading.get("questionId") != JEOPARDY_BASE_ID + source_index:
            return False

        if reading.get("episodeDate") != JEOPARDY_EPISODE_DATE:
            return False

        group = source_index // 5 + 1
        position = source_index % 5 + 1

        # This clue requires an unavailable visual.
        if (group, position) == (6, 4):
            return False

        if reading.get("sourceAudioId") != f"{group}_{position}":
            return False

        if reading.get("originalCategory") != JEOPARDY_CATEGORIES[group - 1]:
            return False

        expected_round = "J" if group <= 6 else "DJ"

        if reading.get("sourceRound") != expected_round:
            return False

        expected_value = position * (
            200 if expected_round == "J" else 400
        )

        if reading.get("sourceClueValue") != expected_value:
            return False

        if reading.get("referenceType") != "archived_episode_clue":
            return False

        if reading.get("displayOriginalCategory") is not True:
            return False

        if reading.get("exactClueTextRequired") is not (group == 3):
            return False

        for field in [
            "originalClue",
            "originalAnswer",
            "category",
        ]:

            value = reading.get(field)

            if not isinstance(value, str) or not value.strip():
                return False

        # Gameplay integration is not yet implemented.
        # Keep Jeopardy fail-closed until the required
        # category and exact-clue presentation is supported.
        return False

    else:
        return False

    for key in [
        "_id",
        "audioHash",
        "transcriptHash",
        "answerHash"
    ]:

        value = reading.get(key)

        if not isinstance(value, str):
            return False

        if not re.fullmatch(r"[0-9a-f]{64}", value):
            return False

    for field, hash_field in [
        ("transcript", "transcriptHash"),
        ("answer", "answerHash")
    ]:

        if text_hash(reading.get(field)) != reading.get(hash_field):
            return False

    duration = reading.get("duration")

    if not isinstance(duration, (int, float)):
        return False

    if not math.isfinite(duration) or duration <= 0:
        return False

    return True


def validate_audio(reading):

    if not validate_metadata(reading):
        return False

    raw = reading.get("audioBytes")

    if not isinstance(raw, bytes):
        return False

    if not 0 < len(raw) < MAX_AUDIO_BYTES:
        return False

    if hashlib.sha256(raw).hexdigest() != reading["audioHash"]:
        return False

    try:

        with wave.open(io.BytesIO(raw), "rb") as audio:

            if audio.getnchannels() != 1:
                return False

            if audio.getsampwidth() != 2:
                return False

            if audio.getframerate() != 44100:
                return False

            frames = audio.getnframes()

            if frames <= 0:
                return False

            duration = frames / audio.getframerate()

            if abs(duration - reading["duration"]) > 0.05:
                return False

            if len(audio.readframes(frames)) != frames * 2:
                return False

    except (wave.Error, EOFError, ValueError, OSError):
        return False

    return True



def get_consistent_external_readings(
    collection,
    question_id,
    expected_transcript=None
):
    """Retrieve a consistent group of eligible external narrations."""

    if isinstance(question_id, bool):
        return []

    if not isinstance(question_id, (int, str)):
        return []

    if isinstance(question_id, str):
        if not question_id.isascii() or not question_id.isdigit():
            return []

    try:
        question_id = int(question_id)
    except (TypeError, ValueError):
        return []

    if not is_external_question_id(question_id):
        return []

    expected_hash = None

    if expected_transcript is not None:

        if not isinstance(expected_transcript, str):
            return []

        expected_hash = text_hash(expected_transcript)

        if not expected_hash:
            return []

    query = eligibility_query()
    query["questionId"] = question_id

    valid = []
    reference_signature = None

    for reading in collection.find(query):

        if not validate_audio(reading):
            continue

        category = reading.get("category")

        if not isinstance(category, str) or not category.strip():
            return []

        signature = (
            reading["transcriptHash"],
            reading["answerHash"],
            category
        )

        if reference_signature is None:
            reference_signature = signature

        elif reference_signature != signature:
            # Reject the entire question rather than choosing
            # an arbitrary reference.
            return []

        valid.append(reading)

    if not valid:
        return []

    if (
        expected_hash is not None
        and reference_signature[0] != expected_hash
    ):
        return []

    return valid


def get_selected_external_reading(
    collection,
    question_id,
    reading_id,
    expected_transcript=None
):
    """Retrieve only the selected, consistently verified narration."""

    if not isinstance(reading_id, str):
        return None

    if len(reading_id) != 64:
        return None

    if any(
        char not in "0123456789abcdef"
        for char in reading_id
    ):
        return None

    readings = get_consistent_external_readings(
        collection,
        question_id,
        expected_transcript=expected_transcript
    )

    matches = [
        reading
        for reading in readings
        if reading["_id"] == reading_id
    ]

    if len(matches) != 1:
        return None

    return matches[0]

