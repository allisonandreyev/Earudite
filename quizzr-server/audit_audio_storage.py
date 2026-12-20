"""Read-only audit of Earudite audio storage."""

import os
from pathlib import Path
from pymongo import MongoClient
from audio_storage import storage_root


def main():
    client = MongoClient(os.environ["CONNECTION_STRING"])
    db = client["QuizzrDatabase"]
    root = storage_root()

    audio_ids = {
        doc["_id"]
        for doc in db["Audio"].find({}, {"_id": 1})
    }

    unprocessed_ids = {
        doc["_id"]
        for doc in db["UnprocessedAudio"].find({}, {"_id": 1})
    }

    known_ids = audio_ids | unprocessed_ids

    gridfs_ids = {
        doc["_id"]
        for doc in db["AudioBlobs.files"].find({}, {"_id": 1})
    }

    filesystem_ids = {
        path.stem
        for path in root.glob("*.wav")
        if path.is_file()
    }

    print("===== EARUDITE AUDIO STORAGE AUDIT =====")
    print("Storage root:", root)
    print("Audio documents:", len(audio_ids))
    print("Unprocessed documents:", len(unprocessed_ids))
    print("GridFS blobs:", len(gridfs_ids))
    print("Filesystem blobs:", len(filesystem_ids))

    groups = {
        "Potential GridFS orphans": gridfs_ids - known_ids,
        "Potential filesystem orphans": filesystem_ids - known_ids,
        "Duplicate storage IDs": gridfs_ids & filesystem_ids
    }

    for label, ids in groups.items():
        print(f"\n{label}: {len(ids)}")
        for aid in sorted(ids, key=str):
            print(" ", aid)

    print("\n===== MISSING FILESYSTEM RECORDINGS =====")

    missing = 0

    for doc in db["Audio"].find(
        {"storageBackend": "filesystem"},
        {"_id": 1}
    ):
        if doc["_id"] not in filesystem_ids:
            print("Missing:", doc["_id"])
            missing += 1

    print("Total missing:", missing)

    client.close()
    print("\nAudit complete. No data modified.")


if __name__ == "__main__":
    main()
