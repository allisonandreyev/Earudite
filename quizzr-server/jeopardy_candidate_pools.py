
"""
Indexed, immutable Jeopardy candidate sampling.

Candidate membership is not gameplay authorization.
All returned questions remain staged unless a separate
eligibility mechanism explicitly authorizes them.
"""

import os
import random
import sqlite3

from pathlib import Path
from contextlib import contextmanager

import jeopardy_question_bank as bank


DEFAULT_DATABASE = Path(
    "/fs/clip-quiz/tasnim/jeopardy_dataset/"
    "gameplay_candidate_pools_v1/"
    "jeopardy_candidate_pools.sqlite3"
)

EXPECTED_CANDIDATE_COUNT = 476259

SCREENING_VERSION = "jeopardy_quality_screening_v1"


def database_path():

    path = Path(
        os.environ.get(
            "EARUDITE_JEOPARDY_CANDIDATE_DATABASE",
            str(DEFAULT_DATABASE)
        )
    ).expanduser().resolve()

    if not path.is_file():

        raise FileNotFoundError(
            "Jeopardy candidate database unavailable"
        )

    return path


@contextmanager
def connect():

    path = database_path()

    for suffix in ("-journal", "-wal", "-shm"):

        if Path(str(path) + suffix).exists():

            raise RuntimeError(
                "Unexpected candidate database sidecar"
            )

    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro&immutable=1",
        uri=True,
        timeout=10
    )

    try:

        connection.execute("PRAGMA query_only=ON")

        connection.row_factory = sqlite3.Row

        yield connection

    finally:

        connection.close()


def metadata():

    with connect() as connection:

        return dict(
            connection.execute(
                "SELECT key, value FROM metadata"
            ).fetchall()
        )


def verify_metadata():

    values = metadata()

    expected = {

        "schemaVersion": "1",

        "dataset": "jeopardy",

        "screeningVersion": SCREENING_VERSION,

        "idMappingFingerprint":
            bank.ID_MAPPING_FINGERPRINT,

        "sourceQuestionCount":
            str(bank.JEOPARDY_QUESTION_COUNT),

        "candidateCount":
            str(EXPECTED_CANDIDATE_COUNT),

        "gameplayApprovedCount": "0",

        "gameplayActivated": "false",

    }

    for key, value in expected.items():

        if values.get(key) != value:

            raise RuntimeError(
                f"Invalid candidate metadata: {key}"
            )

    return True


def get_candidate(question_id):

    if not bank.is_jeopardy_question_id(question_id):

        return None

    qid = bank.parse_question_id(question_id)

    with connect() as connection:

        row = connection.execute("""
            SELECT
                qb_id,
                canonical_reference_id,
                broad_category,
                random_only,
                has_human_audio,
                gameplay_approved
            FROM candidates
            WHERE qb_id = ?
        """, (qid,)).fetchone()

    if row is None:

        return None

    if row["gameplay_approved"] != 0:

        raise RuntimeError(
            "Unexpected candidate approval state"
        )

    return {

        "qb_id": row["qb_id"],

        "canonicalReferenceId":
            row["canonical_reference_id"],

        "broadCategory":
            row["broad_category"],

        "randomOnly":
            bool(row["random_only"]),

        "hasHumanAudio":
            bool(row["has_human_audio"]),

        "screeningStatus":
            "no_automated_flags",

        "gameplayApproved": False,

    }


def is_candidate(question_id):

    return get_candidate(question_id) is not None


def pool_name(
    category=None,
    random_only=False,
    require_human_audio=False
):

    if type(random_only) is not bool:

        raise ValueError("Invalid random-only flag")

    if type(require_human_audio) is not bool:

        raise ValueError("Invalid human-audio flag")

    category = bank.normalize_category(category)

    if random_only and require_human_audio:

        raise ValueError("Incompatible pool filters")

    if category is not None and (
        random_only or require_human_audio
    ):

        raise ValueError("Incompatible category filters")

    if require_human_audio:

        return "human_audio_candidates"

    if random_only:

        return "random_only"

    if category is None:

        return "random"

    return "category:" + category


def pool_counts():

    with connect() as connection:

        return dict(
            connection.execute("""
                SELECT pool_name, candidate_count
                FROM pool_counts
            """).fetchall()
        )


def candidate_count(
    category=None,
    random_only=False,
    require_human_audio=False
):

    name = pool_name(
        category,
        random_only,
        require_human_audio
    )

    with connect() as connection:

        row = connection.execute("""
            SELECT candidate_count
            FROM pool_counts
            WHERE pool_name = ?
        """, (name,)).fetchone()

    return 0 if row is None else row[0]


def sample_candidate_ids(
    count,
    category=None,
    exclude_ids=None,
    random_only=False,
    require_human_audio=False,
    rng=None
):

    if type(count) is not int or not 0 <= count <= 1000:

        raise ValueError(
            "Candidate count must be from 0 to 1000"
        )

    name = pool_name(
        category,
        random_only,
        require_human_audio
    )

    if count == 0:

        return []

    excluded = {

        bank.parse_question_id(value)

        for value in (exclude_ids or ())

        if bank.is_jeopardy_question_id(value)

    }

    generator = rng if rng is not None else random.SystemRandom()

    with connect() as connection:

        row = connection.execute("""
            SELECT candidate_count
            FROM pool_counts
            WHERE pool_name = ?
        """, (name,)).fetchone()

        if row is None:

            return []

        total = row[0]

        if total <= 0:

            return []

        # Resolve excluded IDs to indexed sampling slots.
        # This uses the UNIQUE(pool_name, qb_id) index.

        excluded_slots = set()

        excluded_list = list(excluded)

        for start in range(0, len(excluded_list), 500):

            chunk = excluded_list[start:start + 500]

            placeholders = ",".join(
                "?" for _ in chunk
            )

            rows = connection.execute(
                f"""
                SELECT slot
                FROM sampling_slots
                WHERE pool_name = ?
                  AND qb_id IN ({placeholders})
                """,
                (name, *chunk)
            )

            excluded_slots.update(
                row[0] for row in rows
            )

        available_count = total - len(excluded_slots)

        target = min(count, available_count)

        if target <= 0:

            return []

        # Sample ranks in the remaining population,
        # then translate each rank into its original slot.
        #
        # This avoids loading all candidate IDs into memory
        # and avoids unbounded rejection sampling.

        import bisect

        blocked = sorted(excluded_slots)

        ranks = generator.sample(
            range(available_count),
            target
        )

        selected_slots = []

        for rank in ranks:

            low = rank

            high = rank + len(blocked)

            while low < high:

                middle = (low + high) // 2

                blocked_before = bisect.bisect_right(
                    blocked,
                    middle
                )

                available_before = (
                    middle + 1 - blocked_before
                )

                if available_before >= rank + 1:

                    high = middle

                else:

                    low = middle + 1

            slot = low

            if slot in excluded_slots or slot >= total:

                raise RuntimeError(
                    "Invalid sampling slot"
                )

            selected_slots.append(slot)

        by_slot = {}

        for start in range(0, len(selected_slots), 500):

            chunk = selected_slots[start:start + 500]

            placeholders = ",".join(
                "?" for _ in chunk
            )

            rows = connection.execute(
                f"""
                SELECT slot, qb_id
                FROM sampling_slots
                WHERE pool_name = ?
                  AND slot IN ({placeholders})
                """,
                (name, *chunk)
            )

            by_slot.update(
                (row[0], row[1])
                for row in rows
            )

        if len(by_slot) != target:

            raise RuntimeError(
                "Candidate sampling slot missing"
            )

        selected = [

            by_slot[slot]

            for slot in selected_slots

        ]

        if len(set(selected)) != target:

            raise RuntimeError(
                "Duplicate candidate selected"
            )

        if excluded.intersection(selected):

            raise RuntimeError(
                "Excluded candidate selected"
            )

        return selected


def sample_candidate_questions(
    count,
    category=None,
    exclude_ids=None,
    random_only=False,
    require_human_audio=False,
    rng=None
):

    if type(count) is not int or not 0 <= count <= 100:

        raise ValueError(
            "Question count must be from 0 to 100"
        )

    ids = sample_candidate_ids(
        count=count,
        category=category,
        exclude_ids=exclude_ids,
        random_only=random_only,
        require_human_audio=require_human_audio,
        rng=rng
    )

    if not ids:

        return []

    placeholders = ",".join(
        "?" for _ in ids
    )

    # Retrieve candidate identities in one query.

    with connect() as connection:

        rows = connection.execute(
            f"""
            SELECT
                qb_id,
                canonical_reference_id,
                broad_category,
                random_only,
                has_human_audio,
                gameplay_approved
            FROM candidates
            WHERE qb_id IN ({placeholders})
            """,
            ids
        ).fetchall()

        candidates = {

            row["qb_id"]: dict(row)

            for row in rows

        }

    # Retrieve canonical documents in one query.

    with bank.connect() as connection:

        rows = connection.execute(
            f"""
            SELECT {bank.QUESTION_PROJECTION}
            FROM questions
            WHERE qb_id IN ({placeholders})
            """,
            ids
        ).fetchall()

        questions = {

            row["qb_id"]: bank._decode_question(row)

            for row in rows

        }

    if len(candidates) != len(ids):

        raise RuntimeError(
            "Candidate metadata missing"
        )

    if len(questions) != len(ids):

        raise RuntimeError(
            "Canonical candidate question missing"
        )

    output = []

    for qid in ids:

        candidate = candidates[qid]

        question = questions[qid]

        if candidate["gameplay_approved"] != 0:

            raise RuntimeError(
                "Unexpected candidate approval"
            )

        if question["canonicalReferenceId"] != (
            candidate["canonical_reference_id"]
        ):

            raise RuntimeError(
                "Candidate canonical reference mismatch"
            )

        if question["broadCategory"] != (
            candidate["broad_category"]
        ):

            raise RuntimeError(
                "Candidate category mismatch"
            )

        if question["randomOnly"] != bool(
            candidate["random_only"]
        ):

            raise RuntimeError(
                "Candidate random-only mismatch"
            )

        if question.get("exactClueTextRequired") is not False:

            raise RuntimeError(
                "Unexpected exact-text candidate"
            )

        if question.get("gameplayEligible") is not False:

            raise RuntimeError(
                "Unexpected canonical gameplay eligibility"
            )

        output.append(question)

    return output
