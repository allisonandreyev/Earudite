
"""Persistent worker for independent human narration verification."""

import argparse
import os
import signal
import threading
import time
from datetime import datetime

from pymongo import MongoClient

from human_reading_verifier import (
    HumanReadingASR,
    claim_verification_job,
    process_verification_job,
    retry_verification_job
)


STOP_EVENT = threading.Event()


def request_shutdown(signum, frame):
    print(
        "[Verifier] Graceful shutdown requested",
        flush=True
    )

    STOP_EVENT.set()


def log(message):

    timestamp = datetime.utcnow().isoformat(
        timespec="seconds"
    )

    print(
        f"[{timestamp}Z] [Verifier] {message}",
        flush=True
    )


def run_worker(
    db,
    cpu_threads=4,
    poll_seconds=30,
    once=False,
    drain=False
):

    verifier = None

    processed = 0
    consecutive_errors = 0

    log("Worker started")

    while not STOP_EVENT.is_set():

        try:

            job = claim_verification_job(db)

            if job is None:

                consecutive_errors = 0

                if once or drain:
                    log("No pending verification jobs")
                    break

                STOP_EVENT.wait(poll_seconds)
                continue

            if STOP_EVENT.is_set():

                retry_verification_job(
                    db,
                    job,
                    "worker_shutdown"
                )

                break

            # Load the model only when a job exists.
            if verifier is None:

                log("Initializing local Large-v3 model")

                try:

                    verifier = HumanReadingASR(
                        cpu_threads=cpu_threads
                    )

                except Exception:

                    retry_verification_job(
                        db,
                        job,
                        "model_initialization_failed"
                    )

                    raise

                log("Local model initialized")

            status = process_verification_job(
                db,
                job,
                verifier
            )

            processed += 1
            consecutive_errors = 0

            log(
                f"Job result: {status}; "
                f"processed: {processed}"
            )

            if once:
                break

        except Exception as exc:

            consecutive_errors += 1

            # Do not expose database credentials,
            # participant IDs or audio paths.
            log(
                "Worker error: "
                + type(exc).__name__
            )

            if once or drain:
                return 1

            delay = min(
                300,
                10 * (
                    2 ** min(
                        consecutive_errors - 1,
                        5
                    )
                )
            )

            STOP_EVENT.wait(delay)

    log(
        f"Worker stopped; processed: {processed}"
    )

    return 0


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one available job"
    )

    parser.add_argument(
        "--drain",
        action="store_true",
        help="Process all currently available jobs and exit"
    )

    parser.add_argument(
        "--status",
        action="store_true",
        help="Show aggregate queue counts without processing"
    )

    parser.add_argument(
        "--cpu-threads",
        type=int,
        default=4
    )

    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=30
    )

    args = parser.parse_args()

    if not 1 <= args.cpu_threads <= 16:
        parser.error(
            "CPU threads must be between 1 and 16"
        )

    if not 5 <= args.poll_seconds <= 3600:
        parser.error(
            "Polling interval must be between 5 and 3600 seconds"
        )

    if sum([args.status, args.once, args.drain]) > 1:
        parser.error(
            "--status, --once and --drain are mutually exclusive"
        )

    uri = os.environ.get("CONNECTION_STRING")

    if not uri:
        raise RuntimeError(
            "MongoDB connection is not configured"
        )

    signal.signal(
        signal.SIGTERM,
        request_shutdown
    )

    signal.signal(
        signal.SIGINT,
        request_shutdown
    )

    client = MongoClient(
        uri,
        serverSelectionTimeoutMS=10000
    )

    try:

        client.admin.command("ping")

        db = client["QuizzrDatabase"]

        if args.status:

            queue = db.HumanReadingVerificationQueue

            for status in (
                "pending",
                "processing",
                "verified",
                "manual_review_required",
                "duplicate_audio",
                "invalid",
                "failed"
            ):

                print(
                    f"{status}: "
                    f"{queue.count_documents({'status': status})}"
                )

            print(
                "Gameplay-eligible readings:",
                db.VerifiedHumanReadings.count_documents({
                    "gameplayEligible": True,
                    "reuseConsentConfirmed": True
                })
            )

            return 0

        return run_worker(
            db,
            cpu_threads=args.cpu_threads,
            poll_seconds=args.poll_seconds,
            once=args.once,
            drain=args.drain
        )

    finally:

        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
