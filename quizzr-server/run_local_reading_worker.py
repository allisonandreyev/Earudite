import argparse

from human_reading_verifier import HumanReadingASR
from local_question_storage import list_batches, verify_local_batch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cpu-threads", type=int, default=2)
    parser.add_argument("--drain", action="store_true")
    args = parser.parse_args()

    pending = [
        row for row in list_batches("approved")
        if (
            not row.get("verification")
            or row.get("verifiedAt", 0) < row.get("reviewedAt", 0)
        )
    ]

    print("Local recordings awaiting verification:", len(pending))

    if not pending:
        return

    verifier = HumanReadingASR(cpu_threads=args.cpu_threads)

    for row in pending:
        try:
            result = verify_local_batch(row["batchId"], verifier)
            print(row["batchId"], result["decision"], flush=True)
        except Exception as exc:
            print(
                "Verification failed:",
                row["batchId"],
                type(exc).__name__,
                flush=True
            )


if __name__ == "__main__":
    main()
