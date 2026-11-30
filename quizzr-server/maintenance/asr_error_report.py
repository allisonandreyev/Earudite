"""
Report ASR error on recorded in-game spoken answers, and backfill it for older recordings.

The server scores every spoken game answer as it is stored (``asrError`` on its ``Audio``
document; see asr_error.py). Recordings stored before that have no score: ``--backfill`` adds
it, looking up each question's answer by ``qb_id``.

The report splits answers by the checker's verdict, because WER against the expected answer
mixes two things: ASR mishearing a right answer, and a player saying a wrong one.

* **judged correct, WER > 0**: ASR error the checker tolerated.
* **judged wrong but close** (``phoneticMatch``, or CER at or under ``--close-cer``): likely a
  right answer rejected *because* of ASR error. These are the ones to listen to. Their audio IDs
  go in the CSV (``--csv``) and can be fetched from ``/audio/<id>``.

Usage
-----
    CONNECTION_STRING=... python asr_error_report.py                       # report only
    CONNECTION_STRING=... python asr_error_report.py --backfill --dry-run   # count what's missing
    CONNECTION_STRING=... python asr_error_report.py --backfill            # score older recordings
    CONNECTION_STRING=... python asr_error_report.py --csv answer_asr_errors.csv
"""

import argparse
import collections
import csv
import os
import statistics
import sys

import pymongo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import asr_error  # noqa: E402
import bert_matcher  # noqa: E402
from import_audita import DB_NAME  # noqa: E402

QUERY = {"recType": "answer", "transcript": {"$exists": True, "$ne": ""}}


def backfill(db, dry_run: bool) -> None:
    audio = db.get_collection("Audio")
    questions = db.get_collection("RecordedQuestions")
    missing = list(audio.find({**QUERY, "asrError": {"$exists": False}, "qb_id": {"$exists": True}},
                              {"qb_id": 1, "transcript": 1}))
    print(f"{len(missing)} answer recordings have no asrError")
    if dry_run or not missing:
        return
    answers = {q["qb_id"]: q.get("answer") for q in questions.find(
        {"qb_id": {"$in": list({d["qb_id"] for d in missing})}}, {"qb_id": 1, "answer": 1})}
    updates, no_question = [], 0
    for doc in missing:
        expected = answers.get(doc["qb_id"])
        if not expected:
            no_question += 1
            continue
        score = asr_error.answer_asr_error(doc["transcript"], expected, bert_matcher.alternates(expected))
        updates.append(pymongo.UpdateOne({"_id": doc["_id"]}, {"$set": {"asrError": score}}))
        # expectedAnswer is only filled in where the uploader didn't send one.
        updates.append(pymongo.UpdateOne({"_id": doc["_id"], "expectedAnswer": {"$exists": False}},
                                         {"$set": {"expectedAnswer": expected}}))
    if updates:
        audio.bulk_write(updates, ordered=False)
    print(f"Scored {len(updates) // 2}; skipped {no_question} whose question is no longer in the pool")


def report(db, close_cer: float, csv_path: str = None) -> None:
    docs = list(db.get_collection("Audio").find({**QUERY, "asrError": {"$exists": True}},
                                                 {"transcript": 1, "expectedAnswer": 1, "correct": 1,
                                                  "asrError": 1, "qb_id": 1, "userId": 1}))
    if not docs:
        print("No scored answer recordings yet (run with --backfill to score older ones)")
        return

    def stats(group):
        wers = [d["asrError"]["wer"] for d in group]
        cers = [d["asrError"]["cer"] for d in group]
        return (f"{len(group):>6}  mean WER {statistics.mean(wers):.2f}  "
                f"median WER {statistics.median(wers):.2f}  mean CER {statistics.mean(cers):.2f}")

    right = [d for d in docs if d.get("correct") is True]
    wrong = [d for d in docs if d.get("correct") is False]
    tolerated = [d for d in right if d["asrError"]["wer"] > 0]
    close = [d for d in wrong if d["asrError"].get("phoneticMatch") or d["asrError"]["cer"] <= close_cer]

    print(f"Spoken answer recordings scored: {len(docs)}\n")
    print(f"  all               {stats(docs)}")
    if right:
        print(f"  judged correct    {stats(right)}")
    if wrong:
        print(f"  judged wrong      {stats(wrong)}")
    print(f"\n  judged correct despite ASR error (WER > 0):   {len(tolerated):>5}"
          f"  ({len(tolerated) / max(len(right), 1):.1%} of correct)")
    print(f"  judged wrong but close (likely ASR-caused):   {len(close):>5}"
          f"  ({len(close) / max(len(wrong), 1):.1%} of wrong)")

    confusions = collections.Counter(tuple(c) for d in docs for c in d["asrError"].get("confusions", []))
    if confusions:
        print("\nMost common word confusions (expected -> heard):")
        for (ref, hyp), n in confusions.most_common(15):
            print(f"  {n:>4}  {ref} -> {hyp}")

    if close:
        print(f"\nExamples judged wrong but close (CER <= {close_cer} or same Soundex):")
        for d in close[:10]:
            print(f"  {d['_id']}  said {d['transcript']!r}  expected {d['asrError']['reference']!r}"
                  f"  CER {d['asrError']['cer']:.2f}")

    if csv_path:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["audio_id", "qb_id", "transcript", "expected_answer", "closest_alternate",
                             "judged_correct", "wer", "cer", "phonetic_match", "likely_asr_rejection"])
            close_ids = {d["_id"] for d in close}
            for d in docs:
                e = d["asrError"]
                writer.writerow([d["_id"], d.get("qb_id"), d["transcript"], d.get("expectedAnswer"),
                                 e.get("reference"), d.get("correct"), e["wer"], e["cer"],
                                 e.get("phoneticMatch"), d["_id"] in close_ids])
        print(f"\nWrote {len(docs)} rows to {csv_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backfill", action="store_true", help="Score recordings that have no asrError")
    parser.add_argument("--dry-run", action="store_true", help="With --backfill: count, don't write")
    parser.add_argument("--close-cer", type=float, default=0.3,
                        help="A wrong-judged answer at or under this CER counts as 'close'")
    parser.add_argument("--csv", help="Write every scored recording to this CSV")
    args = parser.parse_args()

    connection_string = os.environ.get("CONNECTION_STRING")
    if not connection_string:
        print("ERROR: CONNECTION_STRING is not set", file=sys.stderr)
        return 1
    db = pymongo.MongoClient(connection_string, serverSelectionTimeoutMS=20000).get_database(DB_NAME)

    if args.backfill:
        backfill(db, args.dry_run)
        print()
    report(db, args.close_cer, args.csv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
