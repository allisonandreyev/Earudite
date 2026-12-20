
"""
Read-only canonical Jeopardy question bank.

The SQLite database contains staged source documents.
Retrieval from this module does not establish gameplay
eligibility or recording approval.

Mutable eligibility and moderation must be evaluated
separately by the application.
"""

import hashlib
import json
import os
import random
import sqlite3

from pathlib import Path
from contextlib import contextmanager
from functools import lru_cache


JEOPARDY_BASE_ID = 84000000000000

JEOPARDY_QUESTION_COUNT = 552458

JEOPARDY_LAST_ID = (
    JEOPARDY_BASE_ID
    + JEOPARDY_QUESTION_COUNT
    - 1
)

ID_MAPPING_FINGERPRINT = (
    "952d6cac06444b3d29fdd9b15f2c2d3df"
    "559e6db701f930b3a87550e3d3388c5"
)

DEFAULT_DATABASE = Path(
    "/fs/clip-quiz/tasnim/jeopardy_dataset/"
    "sqlite_question_bank_v1/"
    "jeopardy_questions.sqlite3"
)

BROAD_CATEGORIES = (

    "History",
    "Politics & Government",
    "Geography",
    "Science & Technology",
    "Literature",
    "Fine Arts",
    "Music",
    "Movies & Television",
    "Pop Culture & Entertainment",
    "Sports & Games",
    "Religion",
    "Mythology & Folklore",
    "Language & Wordplay",
    "Business & Economics",
    "Food & Lifestyle",
    "General Knowledge",
    "Animals & Nature",
    "Philosophy",
    "Social Science",
    "Current Events",

)

DISABLED_FIELDS = (

    "gameplayEligible",
    "computerNarrationEligible",
    "humanNarrationEligible",
    "recordingContributionEligible",
    "recordingCreditEligible",

)


def parse_question_id(value):

    if isinstance(value, int) and not isinstance(value, bool):

        return int(value)

    if isinstance(value, str):

        if (
            value
            and value.isascii()
            and value.isdigit()
            and len(value) <= 16
        ):

            return int(value)

    return None


def is_jeopardy_question_id(value):

    qid = parse_question_id(value)

    return (
        qid is not None
        and JEOPARDY_BASE_ID <= qid <= JEOPARDY_LAST_ID
    )


def database_path():

    path = Path(
        os.environ.get(
            "EARUDITE_JEOPARDY_DATABASE",
            str(DEFAULT_DATABASE)
        )
    ).expanduser().resolve()

    if not path.is_file():

        raise FileNotFoundError(
            "Jeopardy question bank unavailable"
        )

    return path


@contextmanager
def connect():

    path = database_path()

    for suffix in ("-journal", "-wal", "-shm"):

        if Path(str(path) + suffix).exists():

            raise RuntimeError(
                "Question bank has unexpected SQLite sidecars"
            )

    uri = path.as_uri() + "?mode=ro&immutable=1"

    connection = sqlite3.connect(
        uri,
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

        "questionFormat": "single_clue",

        "totalQuestions":
            str(JEOPARDY_QUESTION_COUNT),

        "firstQuestionId":
            str(JEOPARDY_BASE_ID),

        "lastQuestionId":
            str(JEOPARDY_LAST_ID),

        "idMappingFingerprint":
            ID_MAPPING_FINGERPRINT,

        "gameplayActivated": "false",

    }

    for key, value in expected.items():

        if values.get(key) != value:

            raise RuntimeError(
                f"Invalid question bank metadata: {key}"
            )

    return True


def _decode_question(row):

    if row is None:

        return None

    document_json = row["document_json"]

    observed_hash = hashlib.sha256(
        document_json.encode("utf-8")
    ).hexdigest()

    if observed_hash != row["document_hash"]:

        raise RuntimeError(
            "Jeopardy question content hash mismatch"
        )

    document = json.loads(document_json)

    if document.get("qb_id") != row["qb_id"]:

        raise RuntimeError(
            "Jeopardy question ID mismatch"
        )

    if (
        document.get("canonicalReferenceId")
        != row["canonical_reference_id"]
    ):

        raise RuntimeError(
            "Jeopardy canonical reference mismatch"
        )

    if document.get("dataset") != "jeopardy":

        raise RuntimeError(
            "Unexpected question dataset"
        )

    if document.get("questionFormat") != "single_clue":

        raise RuntimeError(
            "Unexpected question format"
        )

    if document.get("importStatus") != "staged":

        raise RuntimeError(
            "Unexpected question import status"
        )

    for field in DISABLED_FIELDS:

        if document.get(field) is not False:

            raise RuntimeError(
                f"Unexpected question eligibility: {field}"
            )

    return document


QUESTION_PROJECTION = """
    qb_id,
    canonical_reference_id,
    document_json,
    document_hash
"""


def get_question(question_id):
    """
    Retrieve a staged canonical question.

    This function does not authorize gameplay.
    """

    if not is_jeopardy_question_id(question_id):

        return None

    qid = parse_question_id(question_id)

    with connect() as connection:

        row = connection.execute(
            f"""
            SELECT {QUESTION_PROJECTION}
            FROM questions
            WHERE qb_id = ?
            """,
            (qid,)
        ).fetchone()

        return _decode_question(row)


def get_question_by_reference(reference):

    if not isinstance(reference, str):

        return None

    if len(reference) != 64:

        return None

    if any(
        char not in "0123456789abcdef"
        for char in reference
    ):

        return None

    with connect() as connection:

        row = connection.execute(
            f"""
            SELECT {QUESTION_PROJECTION}
            FROM questions
            WHERE canonical_reference_id = ?
            """,
            (reference,)
        ).fetchone()

        return _decode_question(row)


def normalize_category(category):

    if category is None:

        return None

    if not isinstance(category, str):

        raise ValueError("Invalid category type")

    category = category.strip()

    if category.casefold() in ("random", "any", ""):

        return None

    for valid in BROAD_CATEGORIES:

        if valid.casefold() == category.casefold():

            return valid

    raise ValueError("Unknown Jeopardy category")


def category_counts():

    with connect() as connection:

        rows = connection.execute("""
            SELECT broad_category, COUNT(*)
            FROM questions
            WHERE topic_selection_eligible = 1
            GROUP BY broad_category
        """).fetchall()

        categorized = {

            row[0]: row[1]

            for row in rows

        }

        total = connection.execute(
            "SELECT COUNT(*) FROM questions"
        ).fetchone()[0]

        random_only = connection.execute("""
            SELECT COUNT(*)
            FROM questions
            WHERE random_only = 1
        """).fetchone()[0]

    return {

        "total": total,

        "categorized": sum(categorized.values()),

        "randomOnly": random_only,

        "categories": {

            category: categorized.get(category, 0)

            for category in BROAD_CATEGORIES

        }

    }


@lru_cache(maxsize=32)
def _candidate_ids(path, file_size, modified_ns,
                   category, allow_exact_text):
    """
    Cache immutable candidate ID pools.

    A changed file signature produces a different cache key.
    """

    conditions = []

    parameters = []

    if category is not None:

        conditions.append("broad_category = ?")

        parameters.append(category)

        conditions.append(
            "topic_selection_eligible = 1"
        )

    if not allow_exact_text:

        conditions.append(
            "exact_clue_text_required = 0"
        )

    where = ""

    if conditions:

        where = " WHERE " + " AND ".join(conditions)

    with connect() as connection:

        rows = connection.execute(
            "SELECT qb_id FROM questions"
            + where
            + " ORDER BY qb_id",
            parameters
        )

        return tuple(row[0] for row in rows)


def sample_questions(
    count,
    category=None,
    exclude_ids=None,
    allow_exact_text=True,
    rng=None
):
    """
    Sample distinct staged questions.

    Random includes categorized and random-only questions.

    Named categories exclude random-only questions.

    Excluding exact-text questions is a preliminary
    presentation filter, not a gameplay quality guarantee.
    """

    if type(count) is not int or not 0 <= count <= 100:

        raise ValueError(
            "Question count must be an integer from 0 to 100"
        )

    if type(allow_exact_text) is not bool:

        raise ValueError("Invalid presentation filter")

    category = normalize_category(category)

    if count == 0:

        return []

    excluded = set()

    for value in exclude_ids or ():

        if is_jeopardy_question_id(value):

            excluded.add(parse_question_id(value))

    path = database_path()

    stat = path.stat()

    # The permanent ID range is contiguous.
    # Avoid loading the entire ID pool for unrestricted
    # random sampling.

    if category is None and allow_exact_text:

        pool = range(
            JEOPARDY_BASE_ID,
            JEOPARDY_LAST_ID + 1
        )

    else:

        pool = _candidate_ids(
            str(path),
            stat.st_size,
            stat.st_mtime_ns,
            category,
            allow_exact_text
        )

    if excluded:

        pool = [
            qid for qid in pool
            if qid not in excluded
        ]

    generator = rng or random.SystemRandom()

    selected = generator.sample(
        pool,
        min(count, len(pool))
    )

    if not selected:

        return []

    placeholders = ",".join(
        "?" for _ in selected
    )

    with connect() as connection:

        rows = connection.execute(
            f"""
            SELECT {QUESTION_PROJECTION}
            FROM questions
            WHERE qb_id IN ({placeholders})
            """,
            selected
        ).fetchall()

        by_id = {

            row["qb_id"]: _decode_question(row)

            for row in rows

        }

    if len(by_id) != len(selected):

        raise RuntimeError(
            "Selected canonical question missing"
        )

    return [
        by_id[qid] for qid in selected
    ]


def get_human_audio_link(question_id):

    if not is_jeopardy_question_id(question_id):

        return None

    qid = parse_question_id(question_id)

    with connect() as connection:

        row = connection.execute("""
            SELECT
                qb_id,
                canonical_reference_id,
                review_status,
                gameplay_eligible,
                document_json
            FROM human_audio_links
            WHERE qb_id = ?
        """, (qid,)).fetchone()

    if row is None:

        return None

    link = json.loads(row["document_json"])

    if link.get("questionId") != qid:

        raise RuntimeError("Human audio question ID mismatch")

    if (
        link.get("canonicalReferenceId")
        != row["canonical_reference_id"]
    ):

        raise RuntimeError("Human audio reference mismatch")

    if (
        row["review_status"] != "pending"
        or row["gameplay_eligible"] != 0
        or link.get("reviewStatus") != "pending"
        or link.get("gameplayEligible") is not False
        or link.get("recordingCreditEligible") is not False
    ):

        raise RuntimeError(
            "Unexpected staged human audio eligibility"
        )

    return link


def human_audio_link_count():

    with connect() as connection:

        return connection.execute("""
            SELECT COUNT(*)
            FROM human_audio_links
        """).fetchone()[0]
