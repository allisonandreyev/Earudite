import argparse
import getpass
import subprocess
from pathlib import Path

from local_question_storage import list_batches
from human_reading_verifier import MODEL_PATH


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    pending = [
        row for row in list_batches("approved")
        if (
            not row.get("verification")
            or row.get("verifiedAt", 0) < row.get("reviewedAt", 0)
        )
    ]

    print("Ready local verification jobs:", len(pending))

    if not pending:
        return

    if not Path(MODEL_PATH).is_dir():
        raise RuntimeError("Cached verification model unavailable")

    if args.dry_run:
        print("DRY RUN: Would schedule a local worker")
        return

    jobs = subprocess.run([
        "squeue", "--noheader",
        "--user", getpass.getuser(),
        "--name", "earudite-local-verifier",
        "--format", "%i"
    ], capture_output=True, text=True, check=True, timeout=30)

    if jobs.stdout.strip():
        print("Local verification worker already scheduled")
        return

    script = Path(__file__).resolve().parent
    script = script / "local_reading_worker.sbatch"

    result = subprocess.run([
        "sbatch", "--parsable",
        "--dependency=singleton", str(script)
    ], capture_output=True, text=True, check=True, timeout=30)

    print("Local worker submitted:", result.stdout.strip())


if __name__ == "__main__":
    main()
