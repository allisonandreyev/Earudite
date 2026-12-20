"""Authorized canonical references for Jeopardy recordings."""

import jeopardy_gameplay as gameplay
import jeopardy_question_bank as bank



def recording_candidates_available():
    """Check whether any recording authorization path is enabled."""

    policy = gameplay._current_policy()

    if policy.get("enabled") is not True:
        return False

    bulk = gameplay._current_bulk_policy()

    if (
        bulk.get("enabled") is True
        and bulk.get("recordingContributionEnabled") is True
    ):
        return True

    return any(
        approval.get("gameplayEligible") is True
        and approval.get("recordingContributionEligible") is True
        for approval in policy.get("approvedQuestions", {}).values()
    )


def get_recording_question(question_id):
    """Return an authorized single-clue recording reference."""

    if not bank.is_jeopardy_question_id(question_id):
        return None

    question = gameplay.get_gameplay_question(
        question_id,
        require_recording=True
    )

    if question is None:
        return None

    if question.get("recordingContributionEligible") is not True:
        return None

    if question.get("reuseAuthorizationConfirmed") is not True:
        return None

    if question.get("presentationOverrideApplied") is True:
        return None

    if question.get("exactClueTextRequired") is not False:
        return None

    if question.get("possibleWordplayDependency") is True:
        return None

    instructions = question.get("categoryInstructions")

    if not isinstance(instructions, str) or instructions.strip():
        return None

    transcript = question.get("transcript")
    answer = question.get("answer")
    category = question.get("originalCategory")

    if not all(
        isinstance(value, str) and value.strip()
        for value in (transcript, answer, category)
    ):
        return None

    result = dict(question)

    result.update({
        "dataset": "jeopardy",
        "modality": "text",
        "questionFormat": "single_clue",
        "category": question["broadCategory"],
        "tokenizations": [[0, len(transcript)]]
    })

    return result


def sample_recording_questions(
    count,
    category="any",
    exclude_ids=None
):
    """Sample authorized Jeopardy recording candidates."""

    if type(count) is not int or not 0 <= count <= 100:
        raise ValueError("Invalid recording candidate count")

    if count == 0 or not recording_candidates_available():
        return []

    excluded = {
        bank.parse_question_id(value)
        for value in (exclude_ids or ())
        if bank.is_jeopardy_question_id(value)
    }

    import random

    selected = []

    policy = gameplay._current_policy()
    bulk = gameplay._current_bulk_policy()

    individual_ids = [
        qid
        for qid, approval in policy["approvedQuestions"].items()
        if approval.get("gameplayEligible") is True
        and approval.get("recordingContributionEligible") is True
    ]

    random.shuffle(individual_ids)

    normalized_category = (
        bank.normalize_category(category)
        if category not in (None, "any")
        else None
    )

    if category not in (None, "any") and normalized_category is None:
        return []

    for qid in individual_ids:
        qid = bank.parse_question_id(qid)

        if qid in excluded:
            continue

        question = get_recording_question(qid)

        if question is None:
            continue

        if normalized_category is not None and (
            question.get("topicSelectionEligible") is not True
            or question.get("broadCategory") != normalized_category
        ):
            continue

        selected.append(question)
        excluded.add(qid)

        if len(selected) >= count:
            return selected

    if not (
        bulk.get("enabled") is True
        and bulk.get("recordingContributionEnabled") is True
    ):
        return selected

    for _ in range(10):

        remaining = count - len(selected)

        if remaining <= 0:
            break

        candidates = gameplay.sample_gameplay_questions(
            count=min(100, max(remaining * 2, 10)),
            category=category,
            reader_mode="tts",
            exclude_ids=excluded,
            allow_exact_text=False
        )

        if not candidates:
            break

        for candidate in candidates:

            qid = candidate["qb_id"]

            if qid in excluded:
                continue

            excluded.add(qid)

            if candidate.get(
                "recordingContributionEligible"
            ) is not True:
                continue

            question = get_recording_question(qid)

            if question is None:
                continue

            selected.append(question)

            if len(selected) >= count:
                break

    return selected
