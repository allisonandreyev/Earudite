
"""
Explicit gameplay authorization for the immutable
Jeopardy canonical question bank.

Canonical retrieval is not equivalent to approval.

No question is available unless both the global policy
and the question-specific policy explicitly authorize it.
"""

import json
import os
import random
import re
import logging
import sqlite3

from pathlib import Path
from functools import lru_cache

import jeopardy_question_bank as bank


LOGGER = logging.getLogger(__name__)

DEFAULT_POLICY = Path(
    "/fs/clip-quiz/tasnim/jeopardy_dataset/"
    "sqlite_question_bank_v1/"
    "gameplay_eligibility_v1.json"
)

ALLOWED_READERS = (
    "human",
    "tts",
)

APPROVAL_FIELDS = (
    "gameplayEligible",
    "computerNarrationEligible",
    "humanNarrationEligible",
    "recordingContributionEligible",
    "standaloneAnswerabilityVerified",
    "presentationCompatibilityVerified",
)


def policy_path():

    return Path(
        os.environ.get(
            "EARUDITE_JEOPARDY_ELIGIBILITY",
            str(DEFAULT_POLICY)
        )
    ).expanduser().resolve()


def disabled_policy():

    return {
        "schemaVersion": 1,
        "dataset": "jeopardy",
        "idMappingFingerprint":
            bank.ID_MAPPING_FINGERPRINT,
        "enabled": False,
        "approvedQuestions": {},
    }



# JEOPARDY_PRESENTATION_OVERRIDE_V1

def validate_presentation_override(value):

    if not isinstance(value, dict):
        raise ValueError("Invalid presentation override")

    if type(value.get("schemaVersion")) is not int:
        raise ValueError("Invalid presentation override schema")

    if value["schemaVersion"] != 1:
        raise ValueError("Unsupported presentation override schema")

    if value.get("audioSuitabilityConfirmed") is not True:
        raise ValueError("Audio suitability must be confirmed")

    for field in (
        "writtenDependencyResolved",
        "visualDependencyResolved"
    ):

        if type(value.get(field)) is not bool:
            raise ValueError(
                f"Invalid presentation confirmation: {field}"
            )

    narration = value.get("additionalNarration")

    if not isinstance(narration, str):
        raise ValueError("Invalid additional narration")

    if len(narration) > 2000:
        raise ValueError("Additional narration is too long")

    for field in ("reason", "reviewedBy", "reviewedAt"):

        text = value.get(field)

        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 2000
        ):
            raise ValueError(
                f"Invalid presentation audit field: {field}"
            )

    return value


def audio_presentation_compatible(question):

    if not isinstance(question, dict):
        return False

    for field in (
        "transcript",
        "answer",
        "originalCategory"
    ):

        value = question.get(field)

        if not isinstance(value, str) or not value.strip():
            return False

    instructions = question.get("categoryInstructions")

    if not isinstance(instructions, str):
        return False

    if instructions.strip():
        return False

    override = question.get("presentationOverride")

    if override is not None:

        try:
            validate_presentation_override(override)
        except (ValueError, TypeError):
            return False

        if question.get("humanNarrationEligible") is not True:
            return False

        if question.get("computerNarrationEligible") is not False:
            return False

        if (
            question.get("recordingContributionEligible")
            is not False
        ):
            return False

    if question.get("exactClueTextRequired") is not False:

        if question.get("exactClueTextRequired") is not True:
            return False

        if override is None:
            return False

        if override["writtenDependencyResolved"] is not True:
            return False

    return True


def validate_policy(policy):

    if not isinstance(policy, dict):
        raise ValueError("Invalid eligibility policy")

    if type(policy.get("schemaVersion")) is not int:
        raise ValueError("Invalid policy schema type")

    if policy["schemaVersion"] != 1:
        raise ValueError("Unsupported policy schema")

    if policy.get("dataset") != "jeopardy":
        raise ValueError("Invalid policy dataset")

    if (
        policy.get("idMappingFingerprint")
        != bank.ID_MAPPING_FINGERPRINT
    ):
        raise ValueError("Policy ID mapping mismatch")

    if type(policy.get("enabled")) is not bool:
        raise ValueError("Invalid global eligibility flag")

    approvals = policy.get("approvedQuestions")

    if not isinstance(approvals, dict):
        raise ValueError("Invalid question approvals")

    for key, approval in approvals.items():

        if not bank.is_jeopardy_question_id(key):
            raise ValueError("Invalid approved question ID")

        qid = bank.parse_question_id(key)

        if key != str(qid):
            raise ValueError("Noncanonical approval ID")

        if not isinstance(approval, dict):
            raise ValueError("Invalid approval document")

        for field in APPROVAL_FIELDS:

            if type(approval.get(field)) is not bool:

                raise ValueError(
                    f"Invalid approval flag: {field}"
                )

        reference = approval.get("canonicalReferenceId")

        if (
            not isinstance(reference, str)
            or not re.fullmatch(r"[0-9a-f]{64}", reference)
        ):

            raise ValueError(
                "Invalid approval canonical reference"
            )

        override = approval.get("presentationOverride")

        if override is not None:

            validate_presentation_override(override)

            if approval["gameplayEligible"] is not True:
                raise ValueError(
                    "Presentation override requires active question approval"
                )

            if approval["humanNarrationEligible"] is not True:
                raise ValueError(
                    "Presentation override requires human narration"
                )

            if approval["computerNarrationEligible"] is not False:
                raise ValueError(
                    "Presentation override is restricted to human gameplay"
                )

            if approval["recordingContributionEligible"] is not False:
                raise ValueError(
                    "Presentation override cannot authorize recording contributions"
                )

        if approval["gameplayEligible"]:

            if not approval["standaloneAnswerabilityVerified"]:
                raise ValueError(
                    "Standalone answerability not verified"
                )

            if not approval["presentationCompatibilityVerified"]:
                raise ValueError(
                    "Presentation compatibility not verified"
                )

        elif any(

            approval[field]

            for field in (
                "computerNarrationEligible",
                "humanNarrationEligible",
                "recordingContributionEligible",
            )

        ):

            raise ValueError(
                "Reader approved for disabled question"
            )

    return policy


@lru_cache(maxsize=2)
def _load_policy(path, device, inode, size, modified_ns):

    with Path(path).open(encoding="utf-8") as f:

        policy = json.load(f)

    return validate_policy(policy)


def _current_policy():

    try:

        path = policy_path()

        stat = path.stat()

        return _load_policy(
            str(path),
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns
        )

    except (OSError, ValueError, TypeError):

        LOGGER.warning(
            "Jeopardy eligibility manifest unavailable or invalid"
        )

        return disabled_policy()


def gameplay_enabled():

    return _current_policy()["enabled"] is True



# JEOPARDY_INDEXED_GAMEPLAY_V1

import jeopardy_candidate_pools as candidate_pools

BULK_POLICY_ENV = "EARUDITE_JEOPARDY_BULK_ELIGIBILITY"

DEFAULT_BULK_POLICY = Path(
    "/fs/clip-quiz/tasnim/jeopardy_dataset/"
    "sqlite_question_bank_v1/"
    "automated_gameplay_eligibility_v1.json"
)


def _disabled_bulk_policy():

    return {
        "enabled": False,
        "recordingContributionEnabled": False,
        "excludedQuestionIds": frozenset()
    }


@lru_cache(maxsize=2)
def _load_bulk_policy(path, device, inode, size, modified_ns):

    with Path(path).open(encoding="utf-8") as f:
        policy = json.load(f)

    if not isinstance(policy, dict):
        raise ValueError("Invalid automated policy")

    expected = {
        "schemaVersion": 1,
        "dataset": "jeopardy",
        "idMappingFingerprint": bank.ID_MAPPING_FINGERPRINT,
        "screeningVersion": candidate_pools.SCREENING_VERSION,
        "reviewMethod": "automated_screening",
        "computerNarrationOnly": True
    }

    for key, value in expected.items():

        if policy.get(key) != value:
            raise ValueError("Invalid automated policy metadata")

    if type(policy.get("enabled")) is not bool:
        raise ValueError("Invalid automated policy state")

    recording_enabled = policy.get(
        "recordingContributionEnabled", False
    )

    if type(recording_enabled) is not bool:
        raise ValueError("Invalid recording contribution policy")

    excluded = policy.get("excludedQuestionIds")

    if not isinstance(excluded, list):
        raise ValueError("Invalid automated exclusion list")

    parsed = set()

    for qid in excluded:

        if not bank.is_jeopardy_question_id(qid):
            raise ValueError("Invalid excluded question ID")

        parsed.add(bank.parse_question_id(qid))

    return {
        "enabled": policy["enabled"],
        "recordingContributionEnabled": recording_enabled,
        "excludedQuestionIds": frozenset(parsed)
    }


def _current_bulk_policy():

    import os

    try:

        path = Path(
            os.environ.get(
                BULK_POLICY_ENV,
                str(DEFAULT_BULK_POLICY)
            )
        ).expanduser().resolve()

        stat = path.stat()

        return _load_bulk_policy(
            str(path),
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns
        )

    except (OSError, ValueError, TypeError):

        return _disabled_bulk_policy()


def _automated_question_projection(question, bulk):

    if not bulk["enabled"]:
        return None

    if not isinstance(question, dict):
        return None

    qid = question.get("qb_id")

    if not bank.is_jeopardy_question_id(qid):
        return None

    if qid in bulk["excludedQuestionIds"]:
        return None

    if question.get("dataset") != "jeopardy":
        return None

    if question.get("reuseAuthorizationConfirmed") is not True:
        return None

    if question.get("exactClueTextRequired") is not False:
        return None

    if question.get("possibleWordplayDependency") is True:
        return None

    for field in ("transcript", "answer", "originalCategory"):

        value = question.get(field)

        if not isinstance(value, str) or not value.strip():
            return None

    instructions = question.get("categoryInstructions")

    if not isinstance(instructions, str) or instructions.strip():
        return None

    result = dict(question)

    result.update({
        "gameplayEligible": True,
        "computerNarrationEligible": True,
        "humanNarrationEligible": False,
        "recordingContributionEligible": (
            bulk.get("recordingContributionEnabled") is True
        ),
        "recordingCreditEligible": False,
        "standaloneAnswerabilityVerified": False,
        "presentationCompatibilityVerified": False,
        "automatedScreeningCompleted": True,
        "manualReviewCompleted": False,
        "gameplayQualityReviewStatus": "automatically_screened",
        "importStatus": "active"
    })

    return result


def _get_automated_question(qid, bulk):

    if not bulk["enabled"]:
        return None

    if qid in bulk["excludedQuestionIds"]:
        return None

    try:

        candidate_pools.verify_metadata()

        candidate = candidate_pools.get_candidate(qid)

        if candidate is None:
            return None

        question = bank.get_question(qid)

        if question is None:
            return None

        if candidate["canonicalReferenceId"] != (
            question["canonicalReferenceId"]
        ):
            return None

        if candidate["broadCategory"] != question["broadCategory"]:
            return None

        if candidate["randomOnly"] != question["randomOnly"]:
            return None

        return _automated_question_projection(question, bulk)

    except (OSError, ValueError, RuntimeError, sqlite3.Error):

        LOGGER.warning("Automated Jeopardy lookup failed")

        return None


def _sample_automated_questions(
    count,
    category,
    excluded,
    policy,
    bulk,
    rng
):

    if not bulk["enabled"] or count <= 0:
        return []

    # Explicit approvals and disapprovals take precedence.
    # They continue to be processed by the original adapter.
    excluded = set(excluded)

    excluded.update(bulk["excludedQuestionIds"])

    excluded.update(
        int(key)
        for key in policy["approvedQuestions"]
    )

    selected = []

    try:

        candidate_pools.verify_metadata()

        # Indexed batch sampling. Rejected IDs are excluded
        # from subsequent attempts.
        for _ in range(10):

            remaining = count - len(selected)

            if remaining <= 0:
                break

            batch = candidate_pools.sample_candidate_questions(
                count=min(100, max(remaining * 2, 10)),
                category=category,
                exclude_ids=excluded,
                rng=rng
            )

            if not batch:
                break

            for question in batch:

                qid = question["qb_id"]

                excluded.add(qid)

                result = _automated_question_projection(
                    question, bulk
                )

                if result is None:
                    continue

                if category is not None:

                    if result.get("topicSelectionEligible") is not True:
                        continue

                    if result["broadCategory"] != category:
                        continue

                selected.append(result)

                if len(selected) >= count:
                    break

    except (OSError, ValueError, RuntimeError, sqlite3.Error):

        LOGGER.warning("Automated Jeopardy sampling failed")

        return []

    return selected


def _authorized_question(
    question_id,
    policy,
    reader_mode=None,
    require_recording=False
):

    if reader_mode is not None:

        if reader_mode not in ALLOWED_READERS:
            raise ValueError("Invalid reader mode")

    if type(require_recording) is not bool:
        raise ValueError("Invalid recording flag")

    if policy["enabled"] is not True:
        return None

    if not bank.is_jeopardy_question_id(question_id):
        return None

    qid = bank.parse_question_id(question_id)

    bulk = _current_bulk_policy()

    if qid in bulk["excludedQuestionIds"]:
        return None

    approval = policy["approvedQuestions"].get(str(qid))

    if not approval:

        if reader_mode == "human":
            return None

        if reader_mode not in (None, "tts"):
            return None

        question = _get_automated_question(qid, bulk)

        if require_recording and (
            question is None
            or question.get("recordingContributionEligible") is not True
        ):
            return None

        return question

    if approval["gameplayEligible"] is not True:
        return None

    if (
        reader_mode == "tts"
        and approval["computerNarrationEligible"] is not True
    ):
        return None

    if (
        reader_mode == "human"
        and approval["humanNarrationEligible"] is not True
    ):
        return None

    if (
        require_recording
        and approval["recordingContributionEligible"] is not True
    ):
        return None

    try:

        question = bank.get_question(qid)

    except (OSError, RuntimeError, ValueError, sqlite3.Error):

        LOGGER.warning(
            "Authorized Jeopardy question could not be retrieved"
        )

        return None

    if question is None:
        return None

    if question["canonicalReferenceId"] != (
        approval["canonicalReferenceId"]
    ):
        return None

    if question.get("reuseAuthorizationConfirmed") is not True:
        return None

    # Return a separate runtime document.
    # Never mutate the stored canonical document.

    result = dict(question)

    for field in APPROVAL_FIELDS:

        result[field] = approval[field]

    override = approval.get("presentationOverride")

    if override is not None:

        # Do not expose administrator identities or review notes
        # in the runtime question.

        result["presentationOverride"] = dict(override)

        result["additionalNarration"] = (
            override["additionalNarration"].strip()
        )

        result["presentationOverrideApplied"] = True

        result["supplementalSyntheticNarration"] = bool(
            result["additionalNarration"]
        )

        if not audio_presentation_compatible(result):
            return None

    result["importStatus"] = "active"

    result["recordingCreditEligible"] = False

    result["gameplayQualityReviewStatus"] = "approved"

    return result


def get_gameplay_question(
    question_id,
    reader_mode=None,
    require_recording=False
):

    return _authorized_question(
        question_id,
        _current_policy(),
        reader_mode,
        require_recording
    )


def sample_gameplay_questions(
    count,
    category=None,
    reader_mode="tts",
    exclude_ids=None,
    allow_exact_text=True,
    rng=None
):

    if type(count) is not int or not 0 <= count <= 100:
        raise ValueError("Invalid question count")

    if reader_mode not in ALLOWED_READERS:
        raise ValueError("Invalid reader mode")

    if type(allow_exact_text) is not bool:
        raise ValueError("Invalid presentation flag")

    category = bank.normalize_category(category)

    policy = _current_policy()

    if not policy["enabled"] or count == 0:
        return []

    excluded = {
        bank.parse_question_id(value)
        for value in (exclude_ids or ())
        if bank.is_jeopardy_question_id(value)
    }

    bulk = _current_bulk_policy()

    excluded.update(bulk["excludedQuestionIds"])

    generator = rng or random.SystemRandom()

    automated = []

    if reader_mode == "tts" and bulk["enabled"]:

        automated = _sample_automated_questions(
            count=count,
            category=category,
            excluded=excluded,
            policy=policy,
            bulk=bulk,
            rng=generator
        )

        if len(automated) >= count:
            return automated[:count]

        excluded.update(
            question["qb_id"]
            for question in automated
        )

    candidates = []

    for key, approval in policy["approvedQuestions"].items():

        qid = int(key)

        if qid in excluded:
            continue

        if approval["gameplayEligible"] is not True:
            continue

        reader_field = (
            "humanNarrationEligible"
            if reader_mode == "human"
            else "computerNarrationEligible"
        )

        if approval[reader_field] is not True:
            continue

        candidates.append(qid)

    generator = rng or random.SystemRandom()

    generator.shuffle(candidates)

    selected = list(automated)

    for qid in candidates:

        question = _authorized_question(
            qid,
            policy,
            reader_mode
        )

        if question is None:
            continue

        if category is not None:

            if question.get("topicSelectionEligible") is not True:
                continue

            if question["broadCategory"] != category:
                continue

        if (
            not allow_exact_text
            and question.get("exactClueTextRequired") is True
        ):
            continue

        selected.append(question)

        if len(selected) == count:
            break

    return selected
