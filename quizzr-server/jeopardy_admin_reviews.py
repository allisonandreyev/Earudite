
"""Administrator review of filesystem-backed Jeopardy recordings."""

import fcntl
import json
import os
import re
import tempfile

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import jeopardy_question_bank as bank
import jeopardy_gameplay as gameplay
import jeopardy_candidate_pools as pools
import jeopardy_human_readings as readings


# JEOPARDY_ADMIN_REVIEW_V1

# These questions need further content review.
# They remain inspectable and rejectable in the admin UI.

TEXT_REVIEW_WARNINGS = {
    "1_5": "Answer wording requires additional review.",
    "11_1": "Spelling-dependent category: HOW-D.",
    "11_2": "Spelling-dependent category: HOW-D.",
    "11_3": "Spelling-dependent category: HOW-D.",
    "11_4": "Spelling-dependent category: HOW-D.",
    "11_5": "Spelling-dependent category: HOW-D."
}


class ReviewConflict(ValueError):
    pass


def utc_now():

    return datetime.now(timezone.utc).isoformat()


def validate_reading_id(reading_id):

    return (
        isinstance(reading_id, str)
        and re.fullmatch(r"[0-9a-f]{64}", reading_id)
        is not None
    )


def inventory():

    bank.verify_metadata()

    with bank.connect() as connection:

        rows = connection.execute("""
            SELECT qb_id, document_json
            FROM human_audio_links
            ORDER BY qb_id
        """).fetchall()

    output = {}

    for row in rows:

        link = json.loads(row["document_json"])

        if str(link["questionId"]) != str(row["qb_id"]):
            raise ReviewConflict("Recording question ID mismatch.")

        reading_id = readings.reading_id_for_link(link)

        if reading_id in output:
            raise ReviewConflict("Duplicate reading identity.")

        output[reading_id] = link

    return output


def get_link(reading_id):

    if not validate_reading_id(reading_id):
        return None

    return inventory().get(reading_id)


def review_warnings(question, link):

    warnings = []

    if question is None:

        return ["Canonical question is unavailable."]

    qid = question["qb_id"]

    if not pools.is_candidate(qid):
        warnings.append(
            "Question did not pass automated screening."
        )

    if not gameplay.get_gameplay_question(
        qid,
        reader_mode="tts"
    ):
        warnings.append(
            "Question is not currently eligible for computer gameplay."
        )

    if question.get("reuseAuthorizationConfirmed") is not True:
        warnings.append(
            "Question reuse authorization is unavailable."
        )

    if link.get("episodeProvenanceVerified") is not True:
        warnings.append(
            "Recording episode provenance is not verified."
        )

    if link.get("visualDependencyReviewRequired") is True:
        warnings.append(
            "Question may depend on visual information."
        )

    if link.get("additionalGameplayReviewRequired") is True:
        warnings.append(
            str(
                link.get("additionalGameplayReviewNote")
                or "Additional gameplay review is required."
            )
        )

    if question.get("exactClueTextRequired") is not False:
        warnings.append(
            "Question requires exact written presentation."
        )

    if question.get("possibleWordplayDependency") is True:
        warnings.append(
            "Question may depend on written wordplay."
        )

    instructions = question.get("categoryInstructions")

    if not isinstance(instructions, str) or instructions.strip():
        warnings.append(
            "Category instructions require additional review."
        )

    for field in ("transcript", "answer", "originalCategory"):

        value = question.get(field)

        if not isinstance(value, str) or not value.strip():

            warnings.append(
                f"Missing canonical field: {field}."
            )

    checks = {
        "canonicalReferenceId": question["canonicalReferenceId"],
        "canonicalTranscript": question["transcript"],
        "canonicalAnswer": question["answer"]
    }

    for field, expected in checks.items():

        if link.get(field) != expected:

            warnings.append(
                f"Recording reference mismatch: {field}."
            )

    note = TEXT_REVIEW_WARNINGS.get(link.get("audioId"))

    if note:
        warnings.append(note)

    return list(dict.fromkeys(warnings))



# JEOPARDY_ADMIN_WARNING_OVERRIDE_V1


# JEOPARDY_ADMIN_PRESENTATION_OVERRIDE_V1

def presentation_requirements(question, link):

    if not isinstance(question, dict):
        return []

    requirements = []

    if question.get("exactClueTextRequired") is True:

        requirements.append(
            "Question requires exact written presentation."
        )

    if link.get("visualDependencyReviewRequired") is True:

        requirements.append(
            "Unresolved visual dependency."
        )

    return requirements


def suggested_additional_narration(question, link):

    # Suggestions only. Nothing is automatically approved.

    suggestions = {
        "3_1":
            "Rearrange these letters: F, I, N, E, F, A, C, E.",
        "3_2":
            "Rearrange these letters: C, A, N, D, Y, I, C, E, P, O, L, E.",
        "3_3":
            "Rearrange these letters: B, E, S, T, I, N, P, R, A, Y, E, R.",
        "3_4":
            "Rearrange these letters: S, A, U, N, A, S.",
        "3_5":
            "Rearrange these letters: B, E, L, L, T, H, R, E, A, T."
    }

    expected_ids = {
        "3_1": 84000000374683,
        "3_2": 84000000241980,
        "3_3": 84000000098569,
        "3_4": 84000000079933,
        "3_5": 84000000158477
    }

    if not isinstance(question, dict):
        return ""

    audio_id = link.get("audioId")

    if expected_ids.get(audio_id) != question.get("qb_id"):
        return ""

    if question.get("originalCategory") != "ANAGRAMS":
        return ""

    return suggestions.get(audio_id, "")


def validate_saved_presentation_override(
    question, link, approval
):

    override = approval.get("presentationOverride")

    requirements = presentation_requirements(
        question, link
    )

    if override is None:

        if requirements:
            raise ReviewConflict(
                "Presentation override is missing."
            )

        return

    gameplay.validate_presentation_override(override)

    if (
        question.get("exactClueTextRequired") is True
        and override["writtenDependencyResolved"] is not True
    ):
        raise ReviewConflict(
            "Written presentation dependency is unresolved."
        )

    if (
        link.get("visualDependencyReviewRequired") is True
        and override["visualDependencyResolved"] is not True
    ):
        raise ReviewConflict(
            "Visual dependency is unresolved."
        )

    question_approval = gameplay._current_policy()[
        "approvedQuestions"
    ].get(str(question["qb_id"]))

    if not question_approval:
        raise ReviewConflict(
            "Question presentation approval is unavailable."
        )

    if question_approval.get("presentationOverride") != override:
        raise ReviewConflict(
            "Question and recording presentation approvals differ."
        )


def mandatory_review_restrictions(question, link):

    restrictions = []

    if question is None:
        return ["Canonical question is unavailable."]

    if question.get("reuseAuthorizationConfirmed") is not True:
        restrictions.append(
            "Question reuse authorization is unavailable."
        )

    if link.get("episodeProvenanceVerified") is not True:
        restrictions.append(
            "Recording episode provenance is not verified."
        )

    if type(question.get("exactClueTextRequired")) is not bool:

        restrictions.append(
            "Invalid written presentation metadata."
        )

    # Written and visual dependencies now require explicit
    # administrator presentation review, not permanent blocking.

    instructions = question.get("categoryInstructions")

    if not isinstance(instructions, str) or instructions.strip():
        restrictions.append(
            "Category instructions require resolution."
        )

    for field in ("transcript", "answer", "originalCategory"):

        value = question.get(field)

        if not isinstance(value, str) or not value.strip():
            restrictions.append(
                f"Missing canonical field: {field}."
            )

    for link_field, question_field in (
        ("canonicalReferenceId", "canonicalReferenceId"),
        ("canonicalTranscript", "transcript"),
        ("canonicalAnswer", "answer")
    ):

        if link.get(link_field) != question.get(question_field):

            restrictions.append(
                f"Recording reference mismatch: {link_field}."
            )

    qid = question["qb_id"]

    if qid in gameplay._current_bulk_policy()["excludedQuestionIds"]:

        restrictions.append(
            "Question has been explicitly excluded from gameplay."
        )

    approval = gameplay._current_policy()[
        "approvedQuestions"
    ].get(str(qid))

    if approval is not None:

        if approval["gameplayEligible"] is not True:
            restrictions.append(
                "Question has been explicitly disabled."
            )

    return list(dict.fromkeys(restrictions))


def warning_override_valid(approval, warnings):

    return (
        approval.get("warningOverrideConfirmed") is True
        and isinstance(
            approval.get("warningOverrideReason"), str
        )
        and bool(
            approval["warningOverrideReason"].strip()
        )
        and set(warnings).issubset(
            set(approval.get("overriddenWarnings", []))
        )
    )


def read_review_state():

    # Read and validate the current policy.
    # Do not silently overwrite missing or corrupt policy files.

    path = readings.policy_path()

    raw = json.loads(
        path.read_text(encoding="utf-8")
    )

    validated = readings.load_policy()

    if raw != validated:
        raise ReviewConflict(
            "Human recording policy could not be validated."
        )

    rejected = raw.get("rejectedRecordings", {})

    if not isinstance(rejected, dict):
        raise ReviewConflict("Invalid rejected recording state.")

    for reading_id, decision in rejected.items():

        if not validate_reading_id(reading_id):
            raise ReviewConflict("Invalid rejected reading ID.")

        if not isinstance(decision, dict):
            raise ReviewConflict("Invalid rejection record.")

        if decision.get("reviewStatus") != "rejected":
            raise ReviewConflict("Invalid rejection status.")

    if set(raw["approvedRecordings"]) & set(rejected):
        raise ReviewConflict(
            "Recording has conflicting review decisions."
        )

    return raw


def review_status(reading_id, policy):

    if reading_id in policy["approvedRecordings"]:
        return "approved"

    if reading_id in policy.get("rejectedRecordings", {}):
        return "rejected"

    return "pending"


def list_reviews(status="pending", page=1, limit=20):

    if status not in ("pending", "approved", "rejected"):
        raise ValueError("Invalid review status.")

    policy = read_review_state()

    links = inventory()

    selected = [
        (reading_id, link)
        for reading_id, link in links.items()
        if review_status(reading_id, policy) == status
    ]

    selected.sort(
        key=lambda item: tuple(
            int(part)
            for part in item[1]["audioId"].split("_")
        )
    )

    total = len(selected)

    offset = (page - 1) * limit

    results = []

    for reading_id, link in selected[offset:offset + limit]:

        qid = bank.parse_question_id(link["questionId"])

        question = bank.get_question(qid)

        warnings = review_warnings(question, link)

        restrictions = mandatory_review_restrictions(
            question, link
        )

        presentation_warnings = presentation_requirements(
            question, link
        )

        warnings = list(dict.fromkeys(
            warnings + presentation_warnings
        ))

        audio_available = False
        duration = None

        try:

            raw, duration = readings.read_validated_audio(link)

            audio_available = bool(raw)

            del raw

        except (
            OSError,
            ValueError,
            RuntimeError,
            TypeError,
            EOFError,
            KeyError,
            readings.wave.Error
        ):

            warnings.append(
                "Prepared audio failed integrity validation."
            )

            restrictions.append(
                "Prepared audio failed integrity validation."
            )

        approval = policy["approvedRecordings"].get(
            reading_id, {}
        )

        rejected = policy.get("rejectedRecordings", {}).get(
            reading_id, {}
        )

        disabled = approval.get(
            "adminGameplayDisabled", False
        ) is True

        eligible = False

        if status == "approved" and not disabled:

            reading = readings.get_authorized_reading(
                qid,
                reading_id
            )

            eligible = reading is not None

            del reading

        question = question or {}

        results.append({
            "batchId": "jeopardy:" + reading_id,
            "questionId": str(qid),
            "dataset": "jeopardy",
            "sourceDataset": "QBASR",
            "sourceType": "external_research_dataset",
            "sourceSubset": "jeopardy",
            "sourceAudioId": link["audioId"],
            "category": question.get("originalCategory"),
            "broadCategory": question.get("broadCategory"),
            "answer": question.get("answer"),
            "canonicalQuestion": question.get("transcript"),
            "reviewStatus": status,
            "reviewWarnings": warnings,
            "mandatoryRestrictions": restrictions,
            "presentationWarnings": presentation_warnings,
            "presentationOverrideRequired": bool(
                presentation_warnings and not restrictions
            ),
            "writtenDependencyReviewRequired": (
                question.get("exactClueTextRequired") is True
            ),
            "visualDependencyReviewRequired": (
                link.get("visualDependencyReviewRequired") is True
            ),
            "suggestedAdditionalNarration": (
                suggested_additional_narration(question, link)
            ),
            "presentationOverrideApplied": (
                isinstance(
                    approval.get("presentationOverride"),
                    dict
                )
            ),
            "additionalNarration": (
                (approval.get("presentationOverride") or {})
                .get("additionalNarration", "")
            ),
            "supplementalSyntheticNarration": bool(
                (approval.get("presentationOverride") or {})
                .get("additionalNarration", "").strip()
            ),
            "warningOverrideRequired": bool(
                warnings and not restrictions
            ),
            "approvalAvailable": (
                status == "pending"
                and audio_available
                and not restrictions
            ),
            "reviewReason": (
                approval.get("reviewReason")
                or rejected.get("reviewReason")
            ),
            "warningOverrideConfirmed": (
                approval.get("warningOverrideConfirmed") is True
            ),
            "warningOverrideReason": (
                approval.get("warningOverrideReason")
            ),
            "overriddenWarnings": (
                approval.get("overriddenWarnings", [])
            ),
            "gameplayEligible": eligible,
            "adminGameplayDisabled": disabled,
            "adminGameplayDisabledReason": (
                approval.get("adminGameplayDisabledReason")
                if disabled else None
            ),
            "gameplayModerationAvailable": status == "approved",
            "gameplayReadingId": reading_id,
            "gameplaySourceType": "jeopardy",
            "gameplayVerificationRegistered": status == "approved",
            "gameplayVerificationStatus": (
                "manual_review_completed"
                if status == "approved"
                else "pending_manual_listening"
            ),
            "recordingCreditEligible": False,
            "submittedAt": (
                link.get("preparedAt")
                or question.get("importPreparedAt")
            ),
            "difficulty": None,
            "sentenceCount": 1,
            "expectedSentenceCount": 1,
            "sentences": [{
                "audioId": reading_id,
                "audioSource": "jeopardy",
                "index": 0,
                "reference": (
                    link.get("spokenReferenceTranscript")
                    or question.get("transcript")
                    or ""
                ),
                "duration": duration,
                "audioAvailable": audio_available,
                "alignmentStatus": "pending_manual_review",
                "alignmentAccuracy": None
            }]
        })

    return {
        "results": results,
        "total": total,
        "page": page,
        "limit": limit
    }


def get_review_audio(reading_id):

    link = get_link(reading_id)

    if link is None:
        return None

    raw, duration = readings.read_validated_audio(link)

    return raw


@contextmanager
def policy_lock():

    # Serialize admin review and moderation writes.
    # The lock file must remain at a stable path.

    path = readings.policy_path()

    lock_path = path.with_name(
        "jeopardy_admin_review.lock"
    )

    with os.fdopen(
        os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR,
            0o600
        ),
        "r+"
    ) as lock:

        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)

        try:
            yield

        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def atomic_write_json(path, document):

    path = Path(path)

    temporary_path = None

    try:

        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=path.name + ".",
            suffix=".tmp",
            mode="w",
            encoding="utf-8",
            delete=False
        ) as temporary:

            temporary_path = Path(temporary.name)

            os.chmod(temporary_path, 0o600)

            json.dump(
                document,
                temporary,
                indent=2,
                ensure_ascii=False
            )

            temporary.flush()

            os.fsync(temporary.fileno())

        os.replace(temporary_path, path)

        temporary_path = None

    finally:

        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def authorize_question(question, presentation_override=None):

    path = gameplay.policy_path()

    policy = gameplay.validate_policy(
        json.loads(path.read_text(encoding="utf-8"))
    )

    if policy["enabled"] is not True:
        raise ReviewConflict("Question gameplay is disabled.")

    qid = str(question["qb_id"])

    previous = policy["approvedQuestions"].get(qid)

    if previous is not None:

        if previous["gameplayEligible"] is not True:
            raise ReviewConflict(
                "Question is explicitly disabled."
            )

        if previous["canonicalReferenceId"] != (
            question["canonicalReferenceId"]
        ):
            raise ReviewConflict(
                "Question approval reference mismatch."
            )

        approval = dict(previous)

    else:

        approval = {
            "canonicalReferenceId":
                question["canonicalReferenceId"],
            "gameplayEligible": True,
            "computerNarrationEligible": True,
            "humanNarrationEligible": False,
            "recordingContributionEligible": False,
            "standaloneAnswerabilityVerified": True,
            "presentationCompatibilityVerified": True
        }

    approval["humanNarrationEligible"] = True

    if presentation_override is not None:

        gameplay.validate_presentation_override(
            presentation_override
        )

        # Presentation overrides apply to human gameplay only.

        approval["computerNarrationEligible"] = False

        approval["recordingContributionEligible"] = False

        approval["presentationOverride"] = dict(
            presentation_override
        )

    elif approval.get("presentationOverride") is not None:

        raise ReviewConflict(
            "Existing presentation approval requires matching review."
        )

    approval["questionReviewMethod"] = (
        "administrator_audio_presentation_review"
    )

    approval["questionReviewedAt"] = utc_now()

    policy["approvedQuestions"][qid] = approval

    gameplay.validate_policy(policy)

    atomic_write_json(path, policy)

    gameplay._load_policy.cache_clear()


def decide(
    reading_id,
    decision,
    reason,
    reviewer_id,
    manual_listening_confirmed=False,
    question_suitability_confirmed=False,
    warning_override_confirmed=False,
    warning_override_reason="",
    presentation_override_confirmed=False,
    additional_narration=""
):

    if decision not in ("approved", "rejected"):
        raise ValueError("Invalid review decision.")

    if not isinstance(reason, str) or len(reason) > 2000:
        raise ValueError("Invalid reviewer notes.")

    if decision == "approved":

        if manual_listening_confirmed is not True:
            raise ValueError(
                "Confirm that you listened to the complete recording."
            )

        if question_suitability_confirmed is not True:
            raise ValueError(
                "Confirm that the clue is suitable for audio-only gameplay."
            )

    if (
        not isinstance(warning_override_reason, str)
        or len(warning_override_reason) > 2000
    ):
        raise ValueError("Invalid warning override explanation.")

    if (
        not isinstance(additional_narration, str)
        or len(additional_narration) > 2000
    ):
        raise ValueError("Invalid additional narration.")

    additional_narration = additional_narration.strip()

    with policy_lock():

        link = get_link(reading_id)

        if link is None:
            raise KeyError("Recording not found.")

        policy = read_review_state()

        if review_status(reading_id, policy) != "pending":

            raise ReviewConflict(
                "Recording is no longer pending review."
            )

        qid = bank.parse_question_id(link["questionId"])

        now = utc_now()

        if decision == "rejected":

            policy.setdefault(
                "rejectedRecordings", {}
            )[reading_id] = {
                "questionId": qid,
                "reviewStatus": "rejected",
                "reviewedAt": now,
                "reviewedBy": reviewer_id,
                "reviewReason": reason.strip(),
                "recordingCreditEligible": False,
                "gameplayEligible": False
            }

            atomic_write_json(
                readings.policy_path(),
                policy
            )

            return {
                "reviewStatus": "rejected",
                "gameplayEligible": False,
                "recordingPointsAwarded": 0
            }

        question = bank.get_question(qid)

        warnings = review_warnings(question, link)

        restrictions = mandatory_review_restrictions(
            question, link
        )

        if restrictions:

            raise ReviewConflict(
                "Approval blocked: " + "; ".join(restrictions)
            )

        if warnings:

            if warning_override_confirmed is not True:

                raise ReviewConflict(
                    "Confirm that you manually reviewed the warnings."
                )

            if not warning_override_reason.strip():

                raise ValueError(
                    "Provide a reason for overriding the warnings."
                )

        presentation_warnings = presentation_requirements(
            question, link
        )

        presentation_override = None

        if presentation_warnings or additional_narration:

            if presentation_override_confirmed is not True:

                raise ReviewConflict(
                    "Confirm that the chosen presentation is suitable "
                    "for audio-only gameplay."
                )

            if warning_override_confirmed is not True:

                raise ReviewConflict(
                    "Confirm that presentation warnings were reviewed."
                )

            if not warning_override_reason.strip():

                raise ValueError(
                    "Provide a presentation override explanation."
                )

            presentation_override = {
                "schemaVersion": 1,
                "audioSuitabilityConfirmed": True,
                "writtenDependencyResolved": (
                    question.get("exactClueTextRequired") is True
                ),
                "visualDependencyResolved": (
                    link.get("visualDependencyReviewRequired") is True
                ),
                "additionalNarration": additional_narration,
                "reason": warning_override_reason.strip(),
                "reviewedBy": reviewer_id,
                "reviewedAt": now
            }

            gameplay.validate_presentation_override(
                presentation_override
            )

            warnings = list(dict.fromkeys(
                warnings + presentation_warnings
            ))

        raw, duration = readings.read_validated_audio(link)

        del raw

        if duration <= 0:
            raise ReviewConflict("Invalid recording duration.")

        approval = {
            "questionId": qid,
            "canonicalReferenceId":
                link["canonicalReferenceId"],
            "preparedAudioHash":
                link["preparedAudioHash"],
            "reviewStatus": "approved",
            "reviewedAt": now,
            "reviewedBy": reviewer_id,
            "reviewReason": reason.strip(),
            "manualListeningCompleted": True,
            "recordingComplete": True,
            "recordingClearlyAudible": True,
            "recordingMatchesReference": True,
            "noUnwantedSpeech": True,
            "reuseAuthorizationConfirmed": True,
            "gameplayEligible": True,
            "recordingCreditEligible": False,
            "adminGameplayDisabled": False,
            "warningOverrideConfirmed": bool(
                warnings or presentation_override is not None
            ),
            "warningOverrideReason": (
                warning_override_reason.strip()
                if warnings or presentation_override is not None
                else ""
            ),
            "overriddenWarnings": list(warnings),
            "warningOverrideReviewedBy": (
                reviewer_id
                if warnings or presentation_override is not None
                else None
            ),
            "warningOverrideReviewedAt": (
                now
                if warnings or presentation_override is not None
                else None
            )
        }

        # Publish question approval first.
        # A question approval alone cannot expose human audio:
        # the recording policy must separately authorize it.

        if presentation_override is not None:

            approval["presentationOverride"] = dict(
                presentation_override
            )

        authorize_question(
            question,
            presentation_override=presentation_override
        )

        policy["approvedRecordings"][reading_id] = approval

        policy["enabled"] = True

        atomic_write_json(
            readings.policy_path(),
            policy
        )

        verified = readings.get_authorized_reading(
            qid,
            reading_id
        )

        if verified is None:

            # Fail closed if the final cross-policy check fails.

            policy["approvedRecordings"].pop(
                reading_id, None
            )

            policy["enabled"] = bool(
                policy["approvedRecordings"]
            )

            atomic_write_json(
                readings.policy_path(),
                policy
            )

            raise ReviewConflict(
                "Final recording authorization failed."
            )

        del verified

        return {
            "reviewStatus": "approved",
            "gameplayEligible": True,
            "recordingPointsAwarded": 0
        }


def moderate(
    reading_id,
    action,
    reason,
    reviewer_id
):

    if action not in ("disable", "restore"):
        raise ValueError("Invalid moderation action.")

    if not isinstance(reason, str) or len(reason) > 2000:
        raise ValueError("Invalid moderation reason.")

    reason = reason.strip()

    if action == "disable" and not reason:
        raise ValueError("A removal reason is required.")

    with policy_lock():

        policy = read_review_state()

        approval = policy["approvedRecordings"].get(
            reading_id
        )

        if approval is None:
            raise KeyError("Approved recording not found.")

        disabled = approval.get(
            "adminGameplayDisabled", False
        )

        if action == "disable" and disabled:
            raise ReviewConflict("Recording is already disabled.")

        if action == "restore" and not disabled:
            raise ReviewConflict("Recording is not disabled.")

        if action == "restore":

            link = get_link(reading_id)

            if link is None:
                raise ReviewConflict("Recording reference missing.")

            qid = approval["questionId"]

            question = bank.get_question(qid)

            warnings = review_warnings(question, link)

            restrictions = mandatory_review_restrictions(
                question, link
            )

            if restrictions:

                raise ReviewConflict(
                    "Restoration blocked: "
                    + "; ".join(restrictions)
                )

            validate_saved_presentation_override(
                question,
                link,
                approval
            )

            warnings = list(dict.fromkeys(
                warnings + presentation_requirements(
                    question, link
                )
            ))

            if warnings and not warning_override_valid(
                approval, warnings
            ):

                raise ReviewConflict(
                    "Restoration requires review of unresolved warnings: "
                    + "; ".join(warnings)
                )

            if gameplay.get_gameplay_question(
                qid,
                reader_mode="human"
            ) is None:

                raise ReviewConflict(
                    "Human question authorization is unavailable."
                )

            if not all(
                approval.get(field) is True
                for field in readings.REQUIRED_REVIEW_FLAGS
            ):

                # gameplayEligible is false while disabled.
                for field in readings.REQUIRED_REVIEW_FLAGS:

                    if field == "gameplayEligible":
                        continue

                    if approval.get(field) is not True:

                        raise ReviewConflict(
                            "Recording review requirements not satisfied."
                        )

            if approval["preparedAudioHash"] != (
                link["preparedAudioHash"]
            ):

                raise ReviewConflict(
                    "Recording fingerprint mismatch."
                )

            if approval["canonicalReferenceId"] != (
                link["canonicalReferenceId"]
            ):

                raise ReviewConflict(
                    "Canonical reference mismatch."
                )

            raw, duration = readings.read_validated_audio(link)

            del raw

        target_disabled = action == "disable"

        approval["adminGameplayDisabled"] = target_disabled

        approval["gameplayEligible"] = not target_disabled

        if target_disabled:

            approval["adminGameplayDisabledReason"] = reason

        approval.setdefault(
            "gameplayModerationHistory", []
        ).append({
            "action": action,
            "reason": reason,
            "reviewedBy": reviewer_id,
            "reviewedAt": utc_now()
        })

        atomic_write_json(
            readings.policy_path(),
            policy
        )

        return {
            "readingId": reading_id,
            "sourceType": "jeopardy",
            "reviewStatus": "approved",
            "gameplayEligible": not target_disabled,
            "adminGameplayDisabled": target_disabled,
            "recordingPointsChanged": 0
        }
