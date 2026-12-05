"""
Import the QANTA quiz bowl dataset (Rodriguez et al. 2019) into Earudite's question pool.

Source: the Hugging Face mirror `community-datasets/qanta`, config `mode=full,char_skip=25` — the
2018.04.18 release with 119,247 tossups from protobowl and quizdb.org. This is the clean text the
QBASR paper (github.com/DenisPeskoff/QBASR) built its ASR-noised copies from; QBASR's own data
bucket is gone, and what survives of it is ASR output, not playable questions.

How these questions play
------------------------
AUDITA questions are an audio clip plus a one-line prompt. QANTA questions are text only, so the
HLS server synthesises the whole question with the Piper voice and plays that reading as the
question's audio (hls_server.prepare_text_only_stream). Each question still gets one Audio document,
because the game flow keys everything on it — the stream ID, and the VTT that sets the question
clock — but that document is marked `textOnly: True` and has neither an `audioUrl` nor a stored
`vtt` (server.get_vtt generates one from the transcript).

The two pools sit side by side in RecordedQuestions, told apart by `dataset` ("audita" / "qanta").
The lobby's "Question set" setting filters on it (GET /question?dataset=...).

Usage
-----
    # Summarise and size the import; touches nothing.
    python import_qanta.py --dry-run

    # Back up, then (re)load QANTA. AUDITA rows and user recordings are never touched.
    CONNECTION_STRING=... python import_qanta.py --load

    # Use already-downloaded parquet files instead of fetching them (~130 MB).
    python import_qanta.py --dry-run --parquet-dir /path/to/qanta

Requires pyarrow (pip install pyarrow) to read the parquet files.
"""

import argparse
import glob
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone

import pymongo

# qanta_text lives one level up, in quizzr-server/, because server.get_vtt uses it too.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from qanta_text import estimated_duration, sentence_spans  # noqa: E402

HF_PARQUET_BASE = ("https://huggingface.co/datasets/community-datasets/qanta/resolve/"
                   "refs%2Fconvert%2Fparquet/mode=full,char_skip=25/{split}/0000.parquet")
# Every question appears in exactly one fold, so loading all six yields each once.
SPLITS = ("guesstrain", "buzztrain", "guessdev", "buzzdev", "guesstest", "buzztest")
COLUMNS = ["qanta_id", "full_question", "raw_answer", "answer", "page", "category", "subcategory",
           "difficulty", "tournament", "year", "dataset"]

DB_NAME = os.environ.get("DATABASE", "QuizzrDatabase")
SOURCE = "qanta"

# QANTA's difficulty labels -> the Easy/Medium/Hard scale import_audita.py uses, so difficultyNum
# filtering and question_categories.DIFFICULTY_TIERS treat both pools alike.
DIFFICULTY_MAP = {
    "MS": "Easy", "middle_school": "Easy",
    "HS": "Easy", "easy_high_school": "Easy", "regular_high_school": "Easy",
    "hard_high_school": "Medium", "national_high_school": "Medium",
    "easy_college": "Medium", "regular_college": "Medium", "College": "Medium",
    "hard_college": "Hard", "Open": "Hard", "open": "Hard",
}
DIFFICULTY_SCORES = {"Easy": 5.0, "Medium": 13.0, "Hard": 20.0}
DIFFICULTY_NUMS = {"Easy": 0, "Medium": 1, "Hard": 2}

# Power marks and similar packet markup that should be neither shown nor read.
POWER_MARK_RE = re.compile(r"\s*[\(\[]\s*\*\s*[\)\]]\s*")

# Answer-line clauses. Kept: alternates a player may give. Dropped: prompts, rejections and reader
# instructions, which the answer judge would otherwise take for accepted answers.
CLAUSE_RE = re.compile(r"\[([^\]]*)\]|\(([^)]*)\)")
ALT_LEAD_RE = re.compile(r"^(?:or|also accept|accept(?: either)?|either)\b[:\s]*", re.I)
DROP_CLAUSE_RE = re.compile(
    r"(?i)\b(prompt|do not|don'?t|not accept|reject|anti-?prompt|before|after|until|"
    r"specific|equivalent\w*|reasonable|buzz\w*|answers?\b|mention\w*|underlined|word forms|any of)\b")


def fix_mojibake(text: str) -> str:
    """Undo UTF-8 read as cp1252/latin-1 ("LÃ©vy" -> "Lévy"), present in ~1.1% of rows."""
    if not text or not any(m in text for m in ("Ã", "â€", "Â")):
        return text
    for enc in ("cp1252", "latin-1"):
        try:
            return text.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return text


def clean_question(text: str) -> str:
    text = fix_mojibake(text or "")
    text = re.sub(r"<[^>]*>", " ", text)
    text = POWER_MARK_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def page_title(page: str) -> str:
    """Wikipedia page id -> plain title: "Damages_(TV_series)" -> "Damages"."""
    title = fix_mojibake(page or "").replace("_", " ")
    return re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()


def clean_answer(raw: str, page: str) -> str:
    """
    Turn a packet answer line into "Main [or Alt1; Alt2]" — the shape the BERT answer judge splits.

    "{Rhodophyta} or {red} algae [prompt on Florideophyceae after (*)]" -> "Rhodophyta or red algae"
    "{Hecatonchires} (accept {Centimani})"                              -> "Hecatonchires [or Centimani]"

    The page title is NOT added as an alternate: it names the question's topic, which is not always
    its answer (raw "Humbert Humbert" is filed under the page "Lolita").
    """
    text = fix_mojibake(raw or "")
    text = re.sub(r"<[^>]*>", " ", text)
    text = text.replace("{", "").replace("}", "")
    text = re.sub(r"[“”\"]", "", text)

    alternates = []
    for match in CLAUSE_RE.finditer(text):
        clause = match.group(1) if match.group(1) is not None else match.group(2)
        for part in re.split(r"[;,]\s*(?=(?:or|accept|also)\b)|;", clause):
            part = part.strip()
            if not part or DROP_CLAUSE_RE.search(part) or not ALT_LEAD_RE.match(part):
                continue
            alt = ALT_LEAD_RE.sub("", part).strip(" .,:;")
            if alt and len(alt) <= 160:
                alternates.append(alt)

    main = CLAUSE_RE.sub(" ", text)
    main = re.sub(r"[\[(][^\])]*$", " ", main)  # a clause the packet never closed: "X (accept reasonable"
    main = re.sub(r"\s+", " ", main).strip(" .,:;")
    if not main or len(main) > 120:
        main = page_title(page)

    seen = {main.lower()}
    alternates = [a for a in alternates if not (a.lower() in seen or seen.add(a.lower()))]
    return f"{main} [or {'; '.join(alternates)}]" if alternates else main


def stable_qb_id(qanta_id: int) -> int:
    """
    Deterministic 48-bit ID. Namespaced and hashed (not the raw qanta_id) so it can never collide
    with AUDITA's sha1-derived IDs or the old protobowl integers, and survives a reimport.
    """
    return int(hashlib.sha1(f"qanta-2018.04.18:{qanta_id}".encode()).hexdigest()[:12], 16)


def audio_doc_id(qb_id: int) -> str:
    return f"qanta-{qb_id:012x}"


def load_rows(parquet_dir: str = None) -> list:
    import pyarrow.parquet as pq

    if parquet_dir:
        files = sorted(glob.glob(os.path.join(parquet_dir, "*.parquet")))
    else:
        parquet_dir = tempfile.mkdtemp(prefix="qanta_")
        files = []
        for split in SPLITS:
            path = os.path.join(parquet_dir, f"{split}.parquet")
            print(f"Downloading {split} ...")
            urllib.request.urlretrieve(HF_PARQUET_BASE.format(split=split), path)
            files.append(path)
    rows = []
    for path in files:
        rows += pq.read_table(path, columns=COLUMNS).to_pylist()
    return rows


def build_documents(rows: list):
    questions, audios = [], []
    seen = set()
    skipped = duplicates = 0
    now = datetime.now(timezone.utc)

    for row in rows:
        text = clean_question(row.get("full_question"))
        answer = clean_answer(row.get("raw_answer") or row.get("answer"), row.get("page"))
        if not text or not answer:
            skipped += 1
            continue
        qb_id = stable_qb_id(row["qanta_id"])
        if qb_id in seen:
            duplicates += 1
            continue
        seen.add(qb_id)

        difficulty = DIFFICULTY_MAP.get(row.get("difficulty"), "Medium")
        spans = sentence_spans(text)
        aid = audio_doc_id(qb_id)

        questions.append({
            "qb_id": qb_id,
            "transcript": text,
            "answer": answer,
            "category": row.get("category") or "",
            "subcategory": row.get("subcategory") or "",
            "difficulty": difficulty,
            "difficultyNum": DIFFICULTY_NUMS[difficulty],
            "recDifficulty": DIFFICULTY_SCORES[difficulty],
            "dataset": SOURCE,
            "source": SOURCE,
            # No dataset clip: the HLS server reads the question aloud instead.
            "textOnly": True,
            "tokenizations": spans,
            # Nobody has recorded these yet. The Audio doc below is a text placeholder, not a
            # recording, so it is deliberately not listed here (unlike AUDITA's clips).
            "recordings": [],
            "qantaId": row["qanta_id"],
            "answerPage": row.get("page") or "",
            "rawAnswer": fix_mojibake(row.get("raw_answer") or ""),
            "sourceDifficulty": row.get("difficulty") or "",
            "tournament": row.get("tournament") or "",
            "year": row.get("year"),
            "sourceDataset": row.get("dataset") or "",
            "importedAt": now,
        })
        audios.append({
            "_id": aid,
            "qb_id": qb_id,
            "version": "qanta-2018.04.18",
            "recType": "normal",
            "source": SOURCE,
            "textOnly": True,
            # No stored "vtt": server.get_vtt builds it from the transcript (qanta_text.build_vtt),
            # which saves ~140 MB of duplicated text across the import.
            "duration": estimated_duration(text),
            "sentenceId": 0,
            "tokenizationId": 0,
            "batchUUID": aid,
            "score": {},
            "recordingScore": 1,
            "importedAt": now,
        })
    return questions, audios, duplicates, skipped


def bson_megabytes(docs: list) -> float:
    import bson
    return sum(len(bson.encode(d)) for d in docs) / 1e6


def backup_collections(db, out_dir: str) -> None:
    import bson.json_util

    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for name in ("RecordedQuestions", "Audio"):
        # QANTA's own rows are reproducible from the dataset; back up everything else.
        docs = list(db.get_collection(name).find({"source": {"$ne": SOURCE}}))
        path = os.path.join(out_dir, f"{name}.pre-qanta.{stamp}.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(bson.json_util.dumps(docs))
        print(f"  backed up {len(docs):>6} docs -> {path}")


def insert_in_chunks(collection, docs: list, chunk: int = 5000) -> None:
    for i in range(0, len(docs), chunk):
        collection.insert_many(docs[i:i + chunk], ordered=False)
        print(f"    {collection.name}: {min(i + chunk, len(docs))}/{len(docs)}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--parquet-dir", help="Directory of already-downloaded QANTA parquet files")
    parser.add_argument("--dry-run", action="store_true", help="Build and summarise documents without writing")
    parser.add_argument("--load", action="store_true", help="Replace QANTA rows in Mongo (AUDITA untouched)")
    parser.add_argument("--limit", type=int, default=0, help="Only import the first N questions (testing)")
    parser.add_argument("--backup-dir", default="question_backups", help="Where to write the pre-load backup")
    parser.add_argument("--no-backup", action="store_true", help="Skip the backup (not recommended)")
    args = parser.parse_args()
    if not args.dry_run and not args.load:
        parser.error("pass --dry-run to preview, or --load to write")

    rows = load_rows(args.parquet_dir)
    rows.sort(key=lambda r: r["qanta_id"])
    if args.limit:
        rows = rows[:args.limit]
    print(f"Loaded {len(rows)} QANTA rows")

    questions, audios, duplicates, skipped = build_documents(rows)
    print(f"Built {len(questions)} questions / {len(audios)} audio docs "
          f"({duplicates} duplicates, {skipped} incomplete rows skipped)")

    for field in ("category", "difficulty"):
        counts = {}
        for q in questions:
            counts[q[field]] = counts.get(q[field], 0) + 1
        print(f"\n{field}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])))
    durations = sorted(a["duration"] for a in audios)
    print(f"\nEstimated reading time: median {durations[len(durations) // 2]:.0f}s, "
          f"p99 {durations[int(len(durations) * .99)]:.0f}s, max {durations[-1]:.0f}s")
    print(f"Distinct qb_ids: {len({q['qb_id'] for q in questions})} (must equal question count)")
    print(f"BSON size: questions {bson_megabytes(questions):.0f} MB, audio {bson_megabytes(audios):.0f} MB "
          "(before indexes and compression)")

    if args.dry_run:
        print("\nDry run — nothing written. Sample documents:")
        print(json.dumps(questions[0], indent=2, default=str))
        print(json.dumps(audios[0], indent=2, default=str))
        return 0

    connection_string = os.environ.get("CONNECTION_STRING")
    if not connection_string:
        print("ERROR: CONNECTION_STRING is not set", file=sys.stderr)
        return 1
    db = pymongo.MongoClient(connection_string, serverSelectionTimeoutMS=20000).get_database(DB_NAME)
    if not args.no_backup:
        print(f"\nBacking up to {args.backup_dir}/ ...")
        backup_collections(db, args.backup_dir)

    rec, audio = db.get_collection("RecordedQuestions"), db.get_collection("Audio")
    print("\nReplacing QANTA rows ...")
    print(f"  RecordedQuestions: deleted {rec.delete_many({'source': SOURCE}).deleted_count}")
    print(f"  Audio:             deleted {audio.delete_many({'source': SOURCE}).deleted_count}")
    insert_in_chunks(rec, questions)
    insert_in_chunks(audio, audios)

    rec.create_index("qb_id")
    rec.create_index("dataset")
    rec.create_index([("category", pymongo.ASCENDING), ("recDifficulty", pymongo.ASCENDING)])
    audio.create_index("qb_id")
    print("  indexes ensured on qb_id / dataset / category")
    print(f"\nDone. RecordedQuestions by dataset: "
          f"{ {d: rec.count_documents({'dataset': d}) for d in rec.distinct('dataset')} }")
    return 0


if __name__ == "__main__":
    sys.exit(main())
