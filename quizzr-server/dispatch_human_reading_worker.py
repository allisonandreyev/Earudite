
"""Submit a Slurm verification worker only when work is available."""

import argparse
import fcntl
import os
import subprocess
import getpass

from datetime import datetime
from pathlib import Path
from pymongo import MongoClient

ROOT = Path(__file__).resolve().parent

JOB_NAME = "earudite-verifier"

BATCH_SCRIPT = ROOT / "human_reading_worker.sbatch"

LOCK_PATH = (
    ROOT / "instance" / "worker_logs" / "dispatcher.lock"
)


def dispatch(db, dry_run=False):

    now = datetime.utcnow()

    queue = db.HumanReadingVerificationQueue

    ready_query = {
        "$or": [
            {
                "schemaVersion": 1,
                "status": "pending",
                "attempts": {"$lt": 3},
                "$or": [
                    {"nextAttemptAt": {"$exists": False}},
                    {"nextAttemptAt": {"$lte": now}}
                ]
            },
            {
                "status": "processing",
                "leaseExpiresAt": {"$lte": now}
            }
        ]
    }

    ready_count = queue.count_documents(ready_query)

    print("Ready verification jobs:", ready_count)

    if ready_count == 0:
        print("No verification work required")
        return 0

    result = subprocess.run(
        [
            "squeue",
            "--noheader",
            "--user", getpass.getuser(),
            "--name", JOB_NAME,
            "--format", "%i"
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30
    )

    existing_jobs = result.stdout.strip().splitlines()

    if existing_jobs:
        print("Verification worker already scheduled")
        return 0

    if dry_run:
        print("DRY RUN: Would submit verification worker")
        return 0

    result = subprocess.run(
        [
            "sbatch",
            "--parsable",
            "--dependency=singleton",
            str(BATCH_SCRIPT)
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30
    )

    print("Verification worker submitted:", result.stdout.strip())

    return 0


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    args = parser.parse_args()

    os.umask(0o077)

    LOCK_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700
    )

    with LOCK_PATH.open("a") as lock:

        try:
            fcntl.flock(
                lock,
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )

        except BlockingIOError:
            print("Another dispatcher is active")
            return 0

        client = None

        try:
            client = MongoClient(
                os.environ["CONNECTION_STRING"],
                serverSelectionTimeoutMS=10000
            )

            client.admin.command("ping")

            return dispatch(
                client["QuizzrDatabase"],
                dry_run=args.dry_run
            )

        except Exception as exc:
            print(
                "Dispatcher failed:",
                type(exc).__name__
            )

            return 1

        finally:
            if client is not None:
                client.close()


if __name__ == "__main__":
    raise SystemExit(main())
