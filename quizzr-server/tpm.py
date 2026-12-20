import io
import logging
import os
import pprint
import random
from copy import deepcopy
from datetime import datetime
from itertools import chain
from typing import Dict, Any, List, Tuple, Optional, Union
# from secrets import token_urlsafe
from uuid import uuid4

import gridfs
from audio_storage import store_audio, read_audio, audio_path
import pyAesCrypt
import pymongo
from pymongo import UpdateOne
from pymongo.collection import Collection
from pymongo.database import Database

import firebase_admin
from firebase_admin import credentials, storage
from pymongo.results import InsertManyResult

from sv_errors import UsernameTakenError, ProfileNotFoundError, MalformedProfileError

AES_BUFFER_SIZE = 64 * 1024


# Consists of mostly helper methods.
class QuizzrTPM:
    """"Third Party Manager"; a class containing helper methods for managing the data"""

    G_PATH_DELIMITER = "/"

    def __init__(self, database_name: str, config: dict,
                 firebase_app_specifier: Union[str, firebase_admin.App], logger=None):
        """
        Create a MongoClient and initialize a Firebase app, or use an existing one if provided.

        :param database_name: The name of the MongoDB database to use
        :param config: The configuration to use
        :param firebase_app_specifier: A string specifying the path to the service account key or a Firebase app
        """
        self.logger = logger or logging.getLogger(__name__)
        self.config = config

        self.mongodb_client = pymongo.MongoClient(os.environ["CONNECTION_STRING"])
        if type(firebase_app_specifier) is str:
            cred = credentials.Certificate(firebase_app_specifier)
            self.app = firebase_admin.initialize_app(cred, {
                "storageBucket": "earudite-5aa9e.firebasestorage.app"
            })

        self.bucket = storage.bucket()

        self.database: Database = self.mongodb_client.get_database(database_name)

        # GridFS bucket for storing audio blobs directly in MongoDB (replaces dead Firebase Storage)
        self.fs = gridfs.GridFS(self.database, collection="AudioBlobs")

        self.users: Collection = self.database.Users
        self.rec_questions: Collection = self.database.RecordedQuestions
        self.unrec_questions: Collection = self.database.UnrecordedQuestions
        self.audio: Collection = self.database.Audio
        self.unproc_audio: Collection = self.database.UnprocessedAudio
        self.games: Collection = self.database.Games
        self.leaderboard_archive: Collection = self.database.LeaderboardArchive
        self.leaderboard: Collection = self.database.Leaderboard
        # Question-quality leaderboard (see question_quality.py). Keyed by qb_id / "<qb_id>:<userId>".
        self.question_stats: Collection = self.database.QuestionStats
        self.question_ratings: Collection = self.database.QuestionRatings

        self.rec_question_ids = self.get_ids(self.rec_questions)
        self.unrec_question_ids = self.get_ids(self.unrec_questions)
        self.user_ids = self.get_ids(self.users)

    def update_processed_audio(self, arguments: Dict[str, Any]) -> List[Tuple[str, str]]:
        """
        Attach the given arguments to one unprocessed audio document and move it to the Audio collection. Additionally,
        update the recording history of the associated question and user.

        :param arguments: The _id of the audio document to update along with the fields to add to it
        :return: A list of tuples each containing an error type and the cause.
        """
        errs = []
        self._debug_variable("arguments", arguments)
        self.logger.debug("Retrieving arguments...")
        blob_name = arguments.get("_id")
        self._debug_variable("blob_name", blob_name, include_type=True)
        if blob_name is None:
            self.logger.warning("File ID not specified in arguments. Skipping")
            errs.append(("bad_args", "undefined_blob_name"))
            return errs

        audio_doc = self.unproc_audio.find_one({"_id": blob_name})
        self._debug_variable("audio_doc", audio_doc)
        if audio_doc is None:
            self.logger.warning("Could not find audio document. Skipping")
            errs.append(("bad_args", "invalid_blob_name"))
            return errs

        self.logger.debug("Updating audio document with results from processing...")
        proc_audio_entry = audio_doc.copy()
        proc_audio_entry.update(arguments)

        # Review status must be controlled by the server,
        # not supplied through legacy processing arguments.
        requires_review = audio_doc.get("recType") == "normal"

        if requires_review:
            from uuid import uuid4

            for field in (
                "reviewedAt",
                "reviewedBy",
                "reviewReason",
                "recordingCreditAwarded",
                "recordingCreditAwardedAt"
            ):
                proc_audio_entry.pop(field, None)

            proc_audio_entry["recType"] = "normal"
            proc_audio_entry["userId"] = audio_doc.get("userId")
            proc_audio_entry["qb_id"] = audio_doc.get("qb_id")
            proc_audio_entry["_id"] = audio_doc["_id"]
            proc_audio_entry["reviewStatus"] = "pending"
            proc_audio_entry["submittedAt"] = datetime.utcnow()
            proc_audio_entry["recordingScore"] = 0
            proc_audio_entry["batchUUID"] = (
                audio_doc.get("batchUUID") or str(uuid4())
            )
            proc_audio_entry["tokenizationId"] = (
                audio_doc.get("tokenizationId", 0)
            )

        self._debug_variable("proc_audio_entry", proc_audio_entry)

        self.audio.insert_one(proc_audio_entry)
        self.unproc_audio.delete_one({"_id": blob_name})

        # TODO: Embed difficulty type in document
        qid = audio_doc.get("qb_id")
        sid = audio_doc.get("sentenceId")

        rec_doc = {"id": audio_doc["_id"], "recType": audio_doc["recType"]}

        if not requires_review:
            err = self.add_rec_to_question(qid, rec_doc, sid)
            if err:
                errs.append(err)

        user_id = audio_doc.get("userId")
        err = self.add_rec_to_user(user_id, rec_doc)
        if err:
            errs.append(err)

        return errs

    def add_rec_to_question(self, qid: int, rec_doc: dict, sid: int = None) -> Tuple[str, str]:
        """
        Append a recording document to the ``"recordedAudios"`` field of a question

        :param qid: The ID of the question
        :param rec_doc: The recording document to append. Should contain the audio ID and recording type
        :param sid: (optional) The ID of the sentence. Use for segmented questions.
        :return: A tuple containing the error type and reason, or None if no error occurred.
        """
        if qid is None:
            self.logger.warning("Missing question ID. Skipping")
            return "internal_error", "undefined_question_id"
        query = {"qb_id": qid}

        if sid is not None:
            query["sentenceId"] = sid

        self.logger.debug("Retrieving question from unrecorded collection...")
        question = self.unrec_questions.find_one(query)
        self._debug_variable("question", question)
        unrecorded = question is not None
        if unrecorded:
            self.logger.debug("Unrecorded question not found")
        else:
            self.logger.debug("Found unrecorded question")

        self.logger.debug("Updating question...")
        if unrecorded:
            question["recordings"] = [rec_doc]
            self.rec_questions.insert_one(question)
            self.unrec_questions.delete_one(query)
        else:
            results = self.rec_questions.update_one(query, {"$push": {"recordings": rec_doc}})
            if results.matched_count == 0:
                self.logger.warning(f"Could not update question with ID {qid}")
                return "internal_error", "question_update_failure"

    def add_recs_to_questions(self, qid2rec_docs: Dict[int, List[dict]]):
        """
        Push multiple recording documents to the ``"recordedAudios"`` field of each user.

        :param qid2rec_docs: A dictionary mapping a question ID to the recording documents to append
        :return: An array of tuples each containing the type of error and the reason
        """
        errs = []

        for qid, rec_docs in qid2rec_docs.items():
            for rec_doc in rec_docs:
                err = self.add_rec_to_question(qid, rec_doc)
                if err:
                    errs.append(err)

        return errs

    def add_rec_to_user(self, user_id: str, rec_doc: dict) -> Optional[Tuple[str, str]]:
        """
        Push one recording document to the ``"recordedAudios"`` field of one user.

        :param user_id: The internal ID of a user, defined by the _id field of a profile document
        :param rec_doc: The recording document to append. Should contain the audio ID and recording type
        :return: A tuple containing the type of error and the reason, or None if no error was encountered
        """
        self.logger.debug("Updating user information...")
        if user_id is None:
            self.logger.warning("Parameter 'user_id' is undefined. Skipping update")
            return "internal_error", "undefined_user_id"
        results = self.users.update_one({"_id": user_id}, {"$push": {"recordedAudios": rec_doc}})
        if results.matched_count == 0:
            self.logger.warning(f"Could not update user with ID {user_id}")
            return "internal_error", "user_update_failure"

    def add_recs_to_users(self, uid2rec_docs: Dict[str, List[dict]]):
        """
        Push multiple recording documents to the ``"recordedAudios"`` field of each user.

        :param uid2rec_docs: A dictionary mapping a user ID to the recording documents to append
        :return: An array of tuples each containing the type of error and the reason
        """
        update_batch = []
        errs = []
        self.logger.debug("Updating user information...")
        for user_id, rec_docs in uid2rec_docs.items():
            if user_id is None:
                self.logger.warning("Parameter 'user_id' is undefined. Skipping update")
                errs.append(("internal_error", "undefined_user_id"))
                continue
            for rec_doc in rec_docs:
                update_batch.append(UpdateOne({"_id": user_id}, {"$push": {"recordedAudios": rec_doc}}))
        if not update_batch:
            return errs

        results = self.users.bulk_write(update_batch)
        # FIXME: Message does not count the number of user documents updated, rather the number of successful updates.
        self.logger.info(f"Successfully updated {results.matched_count} of {len(uid2rec_docs)} user documents")
        missed_results = len(uid2rec_docs) - results.matched_count
        # if missed_results == 1:
        #     errs.append(("internal_error", "user_update_failure"))
        # elif missed_results > 1:
        #     errs.append(("internal_error", f"user_update_failure_x{missed_results}"))
        errs += [("internal_error", "user_update_failure")] * missed_results
        return errs

    def get_recording_history(self, user_id: str, start: int = None, end: int = None) -> Optional[List[dict]]:
        """
        Retrieve a user's recording history (both self-read questions and in-game answers), most recent
        first, enriched with the question text and whichever score applies to each recording type
        (``avgRating`` for question readings, ``correct``/``transcript``/``expectedAnswer`` for answers).

        :param user_id: The internal ID of the user
        :param start: (optional) Index of the first recording to include, after reversing to most-recent-first
        :param end: (optional) Index one past the last recording to include
        :return: A list of recording history entries, or None if the user has no profile
        """
        profile = self.users.find_one({"_id": user_id}, {"recordedAudios": 1})
        if not profile:
            return None

        rec_docs = list(reversed(profile.get("recordedAudios") or []))
        if not rec_docs:
            return []

        audio_ids = [rec_doc["id"] for rec_doc in rec_docs]
        audio_docs = {
            doc["_id"]: doc
            for doc in self.audio.find(
                {"_id": {"$in": audio_ids}},
                {
                    "qb_id": 1,
                    "correct": 1,
                    "expectedAnswer": 1,
                    "transcript": 1,
                    "reviewStatus": 1,
                    "batchUUID": 1,
                    "recordingScore": 1,
                    "potentialRecordingScore": 1
                }
            )
        }

        qb_ids = [doc["qb_id"] for doc in audio_docs.values() if doc.get("qb_id") is not None]
        questions = {
            doc["qb_id"]: doc["transcript"]
            for doc in self.rec_questions.find({"qb_id": {"$in": qb_ids}}, {"qb_id": 1, "transcript": 1})
        }

        # Retrieve Jeopardy question references from SQLite.
        # Do not duplicate canonical questions in MongoDB.
        from jeopardy_question_bank import (
            is_jeopardy_question_id
        )
        from jeopardy_recording import (
            get_recording_question
        )

        for qb_id in set(qb_ids):

            if not is_jeopardy_question_id(qb_id):
                continue

            # Reserved Jeopardy IDs must never use MongoDB
            # question documents as a fallback.
            questions.pop(qb_id, None)

            question = get_recording_question(qb_id)

            if question is not None:
                questions[qb_id] = question["transcript"]

        history = []
        seen_qb_ids = set()
        for rec_doc in rec_docs:
            audio_doc = audio_docs.get(rec_doc["id"], {})
            qb_id = audio_doc.get("qb_id")
            rec_type = rec_doc.get("recType")

            # A question read in multiple parts (segmented by sentenceId) produces one recording per
            # sentence but should surface as a single history entry.
            if rec_type == "normal" and qb_id is not None:
                submission_key = (
                    qb_id,
                    audio_doc.get("batchUUID") or "legacy"
                )
                if submission_key in seen_qb_ids:
                    continue
                seen_qb_ids.add(submission_key)

            entry = {
                "id": rec_doc["id"],
                "recType": rec_type,
                "qb_id": qb_id,
                "question": questions.get(qb_id),
            }
            if rec_type == "answer":
                entry["correct"] = audio_doc.get("correct")
                entry["transcript"] = audio_doc.get("transcript")
                entry["expectedAnswer"] = audio_doc.get("expectedAnswer")
            else:
                entry["avgRating"] = rec_doc.get("avgRating")
                entry["reviewStatus"] = audio_doc.get(
                    "reviewStatus", "unreviewed"
                )

                batch_id = audio_doc.get("batchUUID")

                if batch_id and entry["reviewStatus"] == "approved":
                    entry["recordingPoints"] = sum(
                        doc.get("recordingScore", 0) or 0
                        for doc in audio_docs.values()
                        if doc.get("batchUUID") == batch_id
                        and doc.get("reviewStatus") == "approved"
                    )
                elif entry["reviewStatus"] == "approved":
                    entry["recordingPoints"] = (
                        audio_doc.get("recordingScore", 0) or 0
                    )
                else:
                    entry["recordingPoints"] = 0
            history.append(entry)

        return history[start:end]

    def store_answer_audio(self, wav_bytes: bytes, metadata: dict) -> str:
        """
        Store a game answer/buzz recording's WAV bytes in GridFS and its metadata in the Audio collection.

        :param wav_bytes: The raw bytes of the WAV file
        :param metadata: The recording metadata (recType, userId, qb_id, transcript, correct, expectedAnswer, ...)
        :return: The generated audio ID (also the GridFS file _id and the Audio document _id)
        """
        audio_id = str(uuid4())
        storage_backend = store_audio(
            self.fs,
            audio_id,
            wav_bytes,
            recType=metadata.get("recType"),
        )
        entry = {"_id": audio_id, "version": self.config["VERSION"]}
        for k, v in metadata.items():
            if not k.startswith("__"):
                entry[k] = v
        entry["storageBackend"] = storage_backend
        self.audio.insert_one(entry)
        self.logger.info(f"Stored answer recording '{audio_id}' in {storage_backend} + Audio collection")

        uid = metadata.get("userId")
        if uid:
            self.add_rec_to_user(uid, {"id": audio_id, "recType": metadata.get("recType", "answer")})
        return audio_id

    def get_gridfs_audio(self, audio_id: str):
        """
        Retrieve a GridFS-stored audio blob as an in-memory bytes buffer.

        :param audio_id: The audio ID (GridFS file _id)
        :return: An io.BytesIO handle positioned at the start, or None if the blob is not in GridFS
        """
        raw = read_audio(self.fs, audio_id)
        if raw is None:
            return None
        return io.BytesIO(raw)

    def get_file_blob(self, blob_path: str):
        """
        Retrieve an encrypted file from Firebase Storage and store it in-memory decrypted.

        :param blob_path: The canonical blob name
        :return: An in-memory bytes buffer handler for the file
        """
        blob_name = "/".join([self.config["BLOB_ROOT"], blob_path])
        self._debug_variable("blob_name", blob_name)
        blob = self.bucket.blob(blob_name)
        file_bytes = blob.download_as_bytes()
        fh_aes = io.BytesIO(file_bytes)
        fh = io.BytesIO()
        pyAesCrypt.decryptStream(fh_aes, fh, os.environ["DF_SERVER_AUDIO_PSWD"], AES_BUFFER_SIZE, len(fh_aes.getvalue()))
        fh.seek(0)  # Reset BytesIO to beginning
        return fh

    def delete_file_blob(self, blob_path: str):
        blob_name = "/".join([self.config["BLOB_ROOT"], blob_path])
        self._debug_variable("blob_name", blob_name)
        blob = self.bucket.blob(blob_name)
        blob.delete()

    def find_best_audio_doc(self,
                            id_list: List[str],
                            required_fields: List[str] = None,
                            optional_fields: List[str] = None,
                            excluded_fields: List[str] = None) -> Optional[dict]:
        """
        Find and return the (processed) audio document with the best evaluation, applying a given projection.

        :param id_list: The list of IDs to query by
        :param required_fields: The fields that must be included in the audio document
        :param optional_fields: The fields to include if present
        :param excluded_fields: The fields to omit
        :return: The audio document with the best evaluation with the given projection applied
        """
        query = {"_id": {"$in": id_list}, "version": self.config["VERSION"]}
        if self.audio.count_documents(query) == 0:
            self.logger.error("No audio documents found")
            return

        projection = {}
        if required_fields:
            for field in required_fields:
                projection[field] = 1
        if optional_fields:
            for field in optional_fields:
                projection[field] = 1
        if excluded_fields:
            for field in excluded_fields:
                projection[field] = 0

        audio_cursor = self.audio.find(
            query,
            projection=projection,
            sort=[("score.wer", pymongo.ASCENDING)]
        )

        for audio_doc in audio_cursor:
            self._debug_variable("audio_doc", audio_doc)
            if all(field in audio_doc for field in required_fields):
                return audio_doc
            self.logger.warning(f"Audio document is missing at least one required field: {', '.join(required_fields)}. Skipping")

        self.logger.error("Failed to find a viable audio document")

    def find_questions(self, qids: list = None, **kwargs):
        """
        Generator function for getting questions from both collections.

        :param qids: The list of question IDs to search through
        :param kwargs: Pass in any additional arguments for the find() function.
        :return: A generator that can be iterated through to get each result from UnrecordedQuestions and
                 RecordedQuestions.
        """
        kwargs_c = deepcopy(kwargs)

        # Overrides _id argument in filter.
        if qids:
            if "filter" not in kwargs_c:
                kwargs_c["filter"] = {}
            kwargs_c["filter"]["qb_id"] = {"$in": qids}

        self.logger.info("Finding unrecorded questions...")
        unrec_cursor = self.unrec_questions.find(**kwargs_c)
        found_unrec_qids = []
        for i, question in enumerate(unrec_cursor):
            self._debug_variable(f"question {i}", question)
            found_unrec_qids.append(question["qb_id"])
            yield question
        self.logger.info(f"Found {len(found_unrec_qids)} unrecorded question(s)")

        if qids:
            rec_qids = [qid for qid in qids if qid not in found_unrec_qids]
            if not rec_qids:
                self.logger.info("Found all questions. Skipping finding recorded questions")
                return
            kwargs_c["filter"]["qb_id"] = {"$in": rec_qids}
            self.logger.info(f"Finding {len(rec_qids)} of {len(qids)} recorded question(s)...")
        else:
            self.logger.info("Finding recorded questions...")

        rec_count = self.rec_questions.count_documents(**kwargs_c)
        rec_cursor = self.rec_questions.find(**kwargs_c)
        for i, question in enumerate(rec_cursor):
            self._debug_variable(f"question {i}", question)
            yield question
        self.logger.info(f"Found {rec_count} recorded question(s)")

    def pick_random_question(self,
                             question_ids: List[int],
                             required_fields: List[str]):
        """
        Pick a random question from a list of question IDs and find it. Alias for ``pick_random_questions`` without a
        ``batch_size`` argument.

        :param question_ids: The list of question IDs to select from
        :param required_fields: Require these fields to be present in the returned document.
        :return: A randomly selected question
        """
        return self.pick_random_questions(question_ids, required_fields)

    def pick_random_questions(self, question_ids: List[int],
                              required_fields: List[str],
                              batch_size: int = 1):
        """
        Search for multiple questions from a shuffled list of question IDs.

        :param question_ids: The list of question IDs to select from
        :param required_fields: Require these fields to be present in the returned documents.
        :param batch_size: The number of questions to retrieve
        :return: A list of randomly selected questions
        """
        qids_pool = question_ids.copy()
        random.shuffle(qids_pool)
        next_batch_size = batch_size
        sentences = []
        errors = []
        while qids_pool:
            if len(qids_pool) >= next_batch_size:
                next_id_batch = qids_pool[:next_batch_size]
                qids_pool = qids_pool[next_batch_size:]
            else:
                next_id_batch = qids_pool.copy()
                qids_pool = []
            self._debug_variable("next_id_batch", next_id_batch)
            self._debug_variable("qids_pool", qids_pool)
            questions_cursor = chain(
                self.unrec_questions.find({"qb_id": {"$in": next_id_batch}}),
                self.rec_questions.find({"qb_id": {"$in": next_id_batch}})
            )
            found = set()
            for doc in questions_cursor:
                self._debug_variable("doc", doc)
                valid_doc = True
                for field in required_fields:
                    if field not in doc:
                        valid_doc = False
                        self.logger.warning(f"Question does not contain required field '{field}'. Ignoring")
                        errors.append({"questionId": repr(doc["_id"]), "reason": f"missing_{field}"})
                        break
                if valid_doc:
                    sentences.append(doc)
                    found.add(doc["qb_id"])
            next_batch_size -= len(found)
            if next_batch_size == 0:
                self.logger.info("Found all questions requested. Returning results")
                return sentences, errors
            self.logger.info(f"Found {len(found)} of {batch_size} questions requested. Searching for {next_batch_size} more...")
        if not qids_pool:
            self.logger.info("Could not find any more valid questions. Returning results")
        if sentences:
            return sentences, errors
        self.logger.error("Failed to find any viable questions. Aborting")
        return None, errors

    # Utility methods for automatically updating the cached ID list.
    def insert_unrec_question(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.unrec_questions.insert_one(*args, **kwargs)
        self.unrec_question_ids.append(results.inserted_id)
        return results

    def insert_unrec_questions(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.unrec_questions.insert_many(*args, **kwargs)
        self.unrec_question_ids += results.inserted_ids
        return results

    def delete_unrec_question(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.unrec_questions.delete_one(*args, **kwargs)
        self.unrec_question_ids = self.get_ids(self.unrec_questions)
        return results

    def delete_unrec_questions(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.unrec_questions.delete_many(*args, **kwargs)
        self.unrec_question_ids = self.get_ids(self.unrec_questions)
        return results

    def insert_rec_question(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.rec_questions.insert_one(*args, **kwargs)
        self.rec_question_ids.append(results.inserted_id)
        return results

    def insert_rec_questions(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.rec_questions.insert_many(*args, **kwargs)
        self.rec_question_ids += results.inserted_ids
        return results

    def delete_rec_question(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.rec_questions.delete_one(*args, **kwargs)
        self.rec_question_ids = self.get_ids(self.rec_questions)
        return results

    def delete_rec_questions(self, *args, **kwargs):
        """**DEPRECATED!** Wrapper method that updates the cached ID list to reflect the results of the operation."""
        results = self.rec_questions.delete_many(*args, **kwargs)
        self.rec_question_ids = self.get_ids(self.rec_questions)
        return results

    def upload_many(self, file_paths: List[str], subdir: str) -> Dict[str, str]:
        """
        Store multiple audio files in MongoDB GridFS (``AudioBlobs`` collection). The returned blob name (a UUID) is
        used as the GridFS file ``_id`` so it matches the ``_id`` inserted into the Audio/UnprocessedAudio collections,
        letting ``get_audio()`` serve the bytes back via ``get_gridfs_audio()``.

        (Previously uploaded encrypted blobs to Firebase Cloud Storage, whose bucket is now dead.)

        :param file_paths: The paths of the files to upload
        :param subdir: The subdirectory the recording belongs to (kept for metadata compatibility)
        :return: A dictionary mapping file names to blob names
        """
        file2blob = {}

        self.logger.info(f"Storing {len(file_paths)} audio file(s)...")
        upload_count = 0
        for file_path in file_paths:
            file_name = os.path.basename(file_path)
            with open(file_path, "rb") as f:
                wav_bytes = f.read()
            blob_name = str(uuid4())
            store_audio(
                self.fs,
                blob_name,
                wav_bytes,
                subdir=subdir,
            )
            file2blob[file_name] = blob_name
            upload_count += 1
            self.logger.debug(f"{upload_count}/{len(file_paths)}")

        return file2blob

    def get_blob_path(self, blob_name: str, subdir: str) -> str:
        """
        Form a path from a base name in the format ``<BLOB_ROOT>/<subdir>/<blob_name>``.

        :param blob_name: The base name of the blob
        :param subdir: The directory/ies to put the file in
        :return: A blob "path"
        """
        return "/".join([self.config["BLOB_ROOT"], subdir, blob_name])

    def upload_one(self, file_path: str, subdir: str) -> str:
        """
        Upload one audio file to Firebase Cloud Storage.

        :param file_path: The path of the file to upload
        :param subdir: The subdirectory to put the file in
        :return: The name of the resulting blob
        """
        # TODO: Actual BrokenPipeError handling
        file_name = os.path.basename(file_path)
        return self.upload_many([file_path], subdir)[file_name]

    def mongodb_insert_submissions(
            self,
            sub2blob: Dict[str, str],
            sub2meta: Dict[str, Dict[str, Any]],
            sub2vtt: Dict[str, str],
            sub2score: Dict[str, Dict[str, float]]
    ) -> Tuple[InsertManyResult, InsertManyResult]:
        """
        Upload submission metadata to MongoDB.

        :param sub2blob: A dictionary mapping submissions to blob names
        :param sub2meta: A dictionary mapping submissions to metadata to use. Fields that start with '__' are not
                         included.
        :param sub2vtt: A dictionary mapping submissions to VTTs.
        :param sub2score: A dictionary mapping submissions to ASR scores.
        :return: A tuple containing the results from inserting to the Audio and UnprocessedAudio collections
                 respectively.
        """
        processing_list = ["normal"]
        question_audio_batch = []
        other_audio_batch = []
        uid2rec_docs = {}
        qid2rec_docs = {}
        user_batch_uuids = {}
        user_cumulative_scores = {}
        self.logger.info("Preparing document entries...")
        for submission, audio_id in sub2blob.items():
            entry = {
                "_id": audio_id,
                "version": self.config["VERSION"]
            }
            metadata = sub2meta[submission]
            uid = metadata["userId"]
            for k, v in metadata.items():
                if not k.startswith("__"):
                    entry[k] = v
            stored_path = audio_path(audio_id)

            if stored_path is not None and stored_path.is_file():
                entry["storageBackend"] = "filesystem"
            elif self.fs.exists(audio_id):
                entry["storageBackend"] = "gridfs"
            else:
                raise RuntimeError(
                    f"Missing stored audio: {audio_id}"
                )

            if metadata["recType"] in processing_list:
                entry["reviewStatus"] = "pending"
                entry["submittedAt"] = datetime.utcnow()
                entry["vtt"] = sub2vtt[submission]
                entry["score"] = sub2score[submission]
                # TODO: Support for questions segmented into multiple documents
                if metadata["qb_id"] not in qid2rec_docs:
                    qid2rec_docs[metadata["qb_id"]] = []
                qid2rec_docs[metadata["qb_id"]].append({"id": audio_id, "recType": metadata["recType"]})

                # Preserve potential recording credit, but do not
                # award it until the submission is manually approved.
                rec_score = self.calculate_rec_score(metadata["qb_id"])
                entry["potentialRecordingScore"] = rec_score
                entry["recordingScore"] = 0
            if metadata["recType"] not in processing_list:
                other_audio_batch.append(entry)
            else:
                question_audio_batch.append(entry)

            if uid not in uid2rec_docs:
                uid2rec_docs[uid] = []
            uid2rec_docs[uid].append({"id": audio_id, "recType": metadata["recType"]})

            self._debug_variable("entry", entry)

        self._debug_variable("question_audio_batch", question_audio_batch)
        self._debug_variable("other_audio_batch", other_audio_batch)

        if not question_audio_batch:
            self.logger.info("No question recordings to insert into the Audio collection. Skipping")
            question_rec_results = None
        else:
            question_rec_results = self.audio.insert_many(question_audio_batch)

            # Recordings remain pending until a human reviewer approves them.
            # Do not associate pending recordings with playable questions.
            self.logger.info(
                "Question recordings stored for manual review"
            )
            self.logger.info(f"Inserted {len(question_rec_results.inserted_ids)} question recording(s) into the Audio collection")

        if not other_audio_batch:
            self.logger.info("No buzz or answer recordings to insert into the Audio collection. Skipping")
            proc_results = None
        else:
            proc_results = self.audio.insert_many(other_audio_batch)
            self.logger.info(f"Inserted {len(proc_results.inserted_ids)} buzz and/or answer recording(s) into the Audio collection")
        self.add_recs_to_users(uid2rec_docs)

        leaderboard_update = []
        for uid, cumulative_score in user_cumulative_scores.items():
            leaderboard_update.append(({"_id": uid}, cumulative_score))

        self.change_audio_leaderboard_entries(leaderboard_update)

        return question_rec_results, proc_results

    def change_game_leaderboard_entries(self, leaderboard_update):
        """
        Modify the game scores of multiple users and run leaderboard maintenance tasks.

        :param leaderboard_update: A list of tuples each containing a MongoDB filter and the amount by which the score
                                   of the selected user is changed (accepts negative values)
        """
        if not leaderboard_update:
            return

        self.rollover_game_leaderboard()
        update_batch = []
        now = datetime.now().isoformat()
        for filter_, score in leaderboard_update:
            update_batch.append(UpdateOne(filter_, {"$inc": {"gameScore": score}, "$set": {"lastGameUpdate": now}}))

        self.leaderboard.bulk_write(update_batch)
        self.rank_game_leaderboard()

    def change_game_leaderboard_entry(self, filter_, score):
        """
        Modify the game score of a single user and run leaderboard maintenance tasks.

        :param filter_: A mongoDB filter to find the user to modify
        :param score: The amount by which the user's score is changed. Accepts negative values
        """
        self.rollover_game_leaderboard()
        now = datetime.now().isoformat()
        self.leaderboard.update_one(filter_, {"$inc": {"gameScore": score}, "$set": {"lastGameUpdate": now}})
        self.rank_game_leaderboard()

    def rank_game_leaderboard(self):
        """
        Update the ranks of each user in the game leaderboard.
        """
        update_batch = []
        cursor = self.leaderboard.find(
            {"gameScore": {"$exists": True}},
            sort=[("gameScore", pymongo.DESCENDING)],
            projection={"_id": 1, "gameScore": 1}
        )

        for i, entry in enumerate(cursor):
            rank = i + 1 if entry["gameScore"] > 0 else None
            update_batch.append(UpdateOne({"_id": entry["_id"]}, {"$set": {"gameRank": rank}}))

        self.leaderboard.bulk_write(update_batch)

    def rollover_game_leaderboard(self, session=None):
        """Archive expired gameplay scores atomically."""
        return self._rollover_leaderboard(
            "gameplay",
            "gameScore",
            "gameRank",
            "lastGameUpdate",
            session=session
        )

    def change_audio_leaderboard_entries(self, leaderboard_update):
        """
        Modify the audio scores of multiple users and run leaderboard maintenance tasks.

        :param leaderboard_update: A list of tuples each containing a MongoDB filter and the amount by which the score
                                   of the selected user is changed (accepts negative values)
        """
        self.rollover_audio_leaderboard()
        if not leaderboard_update:
            return

        update_batch = []
        now = datetime.now().isoformat()
        for filter_, score in leaderboard_update:
            update_batch.append(UpdateOne(filter_, {"$inc": {"audioScore": score}, "$set": {"lastAudioUpdate": now}}))

        self.leaderboard.bulk_write(update_batch)
        self.rank_audio_leaderboard()

    def change_audio_leaderboard_entry(self, filter_, score, session=None):
        """
        Modify the audio score of a single user and run leaderboard maintenance tasks.

        :param filter_: A mongoDB filter to find the user to modify
        :param score: The amount by which the user's score is changed. Accepts negative values
        """
        self.rollover_audio_leaderboard(session=session)
        now = datetime.now().isoformat()

        result = self.leaderboard.update_one(
            filter_,
            {
                "$inc": {"audioScore": score},
                "$set": {"lastAudioUpdate": now}
            },
            session=session
        )

        if session is not None and result.matched_count != 1:
            raise RuntimeError("Recording leaderboard profile not found")

        self.rank_audio_leaderboard(session=session)

    def revoke_recording_credit(
            self, user_id, score, awarded_at, session
    ):
        """Revoke recording credit from its original award month."""

        if session is None:
            raise RuntimeError("Credit reversal requires a transaction")

        if score <= 0:
            raise ValueError("Invalid recording credit")

        if not isinstance(awarded_at, datetime):
            raise ValueError("Missing or invalid credit award timestamp")

        self.rollover_audio_leaderboard(session=session)

        now = datetime.now()

        # Existing recording award timestamps are stored in UTC.
        if awarded_at.tzinfo is None:
            from datetime import timezone
            awarded_at = awarded_at.replace(tzinfo=timezone.utc)

        awarded_at = awarded_at.astimezone()

        award_period = (awarded_at.year, awarded_at.month)
        current_period = (now.year, now.month)

        if award_period > current_period:
            raise RuntimeError("Recording credit has a future timestamp")

        if award_period < current_period:
            raise RuntimeError(
                "Historical recording credit requires manual reconciliation"
            )

        if award_period == current_period:

            profile = self.leaderboard.find_one(
                {"_id": user_id},
                session=session
            )

            if not profile or profile.get("audioScore", 0) < score:
                raise RuntimeError(
                    "Insufficient current recording credit"
                )

            self.change_audio_leaderboard_entry(
                {"_id": user_id},
                -score,
                session=session
            )

            return

        months = [
            "Jan", "Feb", "Mar", "Apr",
            "May", "Jun", "Jul", "Aug",
            "Sep", "Oct", "Nov", "Dec"
        ]

        archive_filter = {
            "type": "recording",
            "year": awarded_at.year,
            "month": months[awarded_at.month - 1]
        }

        archives = list(
            self.leaderboard_archive.find(
                archive_filter,
                session=session
            )
        )

        if len(archives) != 1:
            raise RuntimeError(
                "Missing or ambiguous recording leaderboard archive"
            )

        archive = archives[0]
        entries = archive.get("leaderboard", [])

        matching = [
            entry for entry in entries
            if entry["userId"] == user_id
        ]

        if len(matching) != 1:
            raise RuntimeError(
                "Archived recording credit not found"
            )

        if matching[0]["score"] < score:
            raise RuntimeError(
                "Insufficient archived recording credit"
            )

        matching[0]["score"] -= score

        ranked = sorted(
            entries,
            key=lambda entry: (
                -entry["score"],
                entry["username"].casefold(),
                str(entry["userId"])
            )
        )

        previous_score = None
        previous_rank = None

        for index, entry in enumerate(ranked, start=1):

            if entry["score"] <= 0:
                entry["rank"] = None
                continue

            if entry["score"] != previous_score:
                previous_rank = index

            entry["rank"] = previous_rank
            previous_score = entry["score"]

        result = self.leaderboard_archive.update_one(
            {"_id": archive["_id"]},
            {"$set": {"leaderboard": ranked}},
            session=session
        )

        if result.matched_count != 1:
            raise RuntimeError("Archived credit reversal failed")

    def rank_audio_leaderboard(self, session=None):
        """
        Update the ranks of each user in the game leaderboard.
        """
        update_batch = []
        cursor = self.leaderboard.find(
            {"audioScore": {"$exists": True}},
            sort=[("audioScore", pymongo.DESCENDING)],
            projection={"_id": 1, "audioScore": 1},
            session=session
        )

        for i, entry in enumerate(cursor):
            rank = i + 1 if entry["audioScore"] > 0 else None
            update_batch.append(UpdateOne({"_id": entry["_id"]}, {"$set": {"audioRank": rank}}))

        if update_batch:
            self.leaderboard.bulk_write(
                update_batch,
                session=session
            )

    def rollover_audio_leaderboard(self, session=None):
        """Archive expired recording scores atomically."""
        return self._rollover_leaderboard(
            "recording",
            "audioScore",
            "audioRank",
            "lastAudioUpdate",
            session=session
        )

    def _rollover_leaderboard(
        self,
        kind,
        score_field,
        rank_field,
        date_field,
        session=None
    ):
        """Archive each expired month separately."""

        if session is None:
            with self.mongodb_client.start_session() as own_session:
                return own_session.with_transaction(
                    lambda active_session:
                        self._rollover_leaderboard(
                            kind,
                            score_field,
                            rank_field,
                            date_field,
                            session=active_session
                        )
                )

        now = datetime.now()
        current_period = (now.year, now.month)

        groups = {}
        expired = []

        cursor = self.leaderboard.find(
            {date_field: {"$exists": True}},
            {
                "_id": 1,
                "username": 1,
                date_field: 1,
                score_field: 1,
                rank_field: 1
            },
            session=session
        )

        for profile in cursor:
            timestamp = profile.get(date_field)

            try:
                last_update = (
                    timestamp
                    if isinstance(timestamp, datetime)
                    else datetime.fromisoformat(timestamp)
                )
            except (TypeError, ValueError):
                raise RuntimeError(
                    "Invalid leaderboard timestamp"
                )

            previous_period = (
                last_update.year,
                last_update.month
            )

            if previous_period >= current_period:
                continue

            score = profile.get(score_field, 0) or 0

            if score != 0:
                groups.setdefault(
                    previous_period, []
                ).append({
                    "userId": profile["_id"],
                    "username": profile["username"],
                    "score": score,
                    "rank": None
                })

            expired.append(profile["_id"])

        months = [
            "Jan", "Feb", "Mar", "Apr",
            "May", "Jun", "Jul", "Aug",
            "Sep", "Oct", "Nov", "Dec"
        ]

        for (year, month), entries in groups.items():
            archive_filter = {
                "type": kind,
                "year": year,
                "month": months[month - 1]
            }

            archives = list(
                self.leaderboard_archive.find(
                    archive_filter,
                    session=session
                )
            )

            if len(archives) > 1:
                raise RuntimeError(
                    "Duplicate leaderboard archives detected"
                )

            merged = {}

            if archives:
                for entry in archives[0].get(
                    "leaderboard", []
                ):
                    uid = entry["userId"]

                    if uid in merged:
                        raise RuntimeError(
                            "Duplicate archived participant"
                        )

                    merged[uid] = dict(entry)

            for entry in entries:
                uid = entry["userId"]

                if uid in merged:
                    raise RuntimeError(
                        "Overlapping current and archived scores"
                    )

                merged[uid] = entry

            ranked = sorted(
                merged.values(),
                key=lambda entry: (
                    -entry["score"],
                    entry["username"].casefold(),
                    str(entry["userId"])
                )
            )

            previous_score = None
            previous_rank = None

            for index, entry in enumerate(
                ranked, start=1
            ):
                if entry["score"] <= 0:
                    entry["rank"] = None
                    continue

                if entry["score"] != previous_score:
                    previous_rank = index

                entry["rank"] = previous_rank
                previous_score = entry["score"]

            self.leaderboard_archive.update_one(
                archive_filter,
                {"$set": {"leaderboard": ranked}},
                upsert=True,
                session=session
            )

        if expired:
            result = self.leaderboard.update_many(
                {"_id": {"$in": expired}},
                {
                    "$set": {
                        score_field: 0,
                        rank_field: None,
                        date_field: now.isoformat()
                    }
                },
                session=session
            )

            if result.matched_count != len(expired):
                raise RuntimeError(
                    "Incomplete leaderboard rollover"
                )

    def get_profile(self, user_id: str, visibility: str) -> Optional[dict]:
        """
        Retrieve a User document from the associated MongoDB collection.

        :param user_id: The internal ID of the User document
        :param visibility: How much of the profile to show. Valid values are "basic", "public", and "private"
        :return: A document from the MongoDB Users collection
        """
        visibility_configs = self.config["VISIBILITY_CONFIGS"]
        config = visibility_configs[visibility]
        return self.database.get_collection(config["collection"]).find_one(user_id, config["projection"])

    def create_profile(self, user_id: str, pfp: List[str], username: str, consented: bool):
        """
        Create a profile stub from the given parameters and overwrite the existing profile corresponding to the given
        ID.

        :param user_id: The internal ID of a user, defined by the _id field of a profile document
        :param pfp: Freeform array for the profile. Potential values can be for color, the types of images to use, etc.
        :param username: The public name of the user. Must not conflict with any existing usernames
        :param consented: Whether the user has consented to taking part in this platform
        :return: A pymongo InsertOneResult object. See documentation for further details
        :raise UserExistsError: When there is an existing user profile with the given username
        :raise pymongo.errors.DuplicateKeyError: When a user of the given ID already exists
        """
        if self.users.find_one({"username": username, "_id": {"$ne": user_id}}) is not None:
            raise UsernameTakenError(username)
        profile = {
            "_id": user_id,
            "pfp": pfp,
            "username": username,
            "usernameSpecs": '',
            "totalQuestionsPlayed": 0,
            "totalGames": 0,
            "coins": 0,
            "coinsCumulative": 0,
            "activityOverview": [],
            "recordedAudios": [],
            "permLevel": "normal",
            "playTime": 0,
            "creationDate": datetime.now().isoformat(),
            "recVotes": [],
            "consented": consented
        }
        leaderboard_profile = {
            "_id": user_id,
            "username": username,
            "gameScore": 0,
            "audioScore": 0,
            "gameRank": None,
            "audioRank": None
        }
        return (self.users.replace_one({"_id": user_id}, profile, upsert=True),
                self.leaderboard.replace_one({"_id": user_id}, leaderboard_profile, upsert=True))

    def modify_profile(self, user_id: str, update_args: Dict[str, Any]):
        """
        Modify a user profile.

        :param user_id: The internal ID of a user, defined by the _id field of a profile document
        :param update_args: The fields to replace and their corresponding values
        :return: A pymongo UpdateResult object. See documentation for further details
        """
        username = update_args.get("username")
        if username and self.users.find_one({"username": username}) is not None:
            raise UsernameTakenError(username)
        return self.users.update_one({"_id": user_id}, {"$set": update_args})

    def delete_profile(self, user_id: str):
        """
        Delete a user profile.

        :param user_id: The internal ID of a user, defined by the _id field of a profile document
        :return: A pymongo DeleteResult object. See documentation for further details
        """
        return self.users.delete_one({"_id": user_id})

    def get_user_role(self, user_id: str) -> str:
        """
        Get the permission level of the user associated with the given ID.

        :param user_id: The internal ID of a user, defined by the _id field of a profile document
        :return: The role of the user
        :raise ProfileNotFoundError: When the profile associated with the given ID does not exist
        :raise MalformedProfileError: When the profile associated with the given ID is missing the permission level
        """
        profile = self.users.find_one({"_id": user_id}, {"permLevel": 1})
        if not profile:
            raise ProfileNotFoundError(f"'{user_id}'")
        if "permLevel" not in profile:
            raise MalformedProfileError(f"Field 'permLevel' not found in profile for user '{user_id}'")
        return profile["permLevel"]

    def add_rec_rating(self, audio_id: str, user_id: str, rating: float):
        """
        Push a rating for a given audio recording by a given user and call the ``set_avg_rec_rating`` method.

        :param audio_id: The ID of the audio document to be rated
        :param user_id: The ID of the user who is rating the audio document
        :param rating: The rating the user is leaving
        """
        audio_doc = self.audio.find_one_and_update({"_id": audio_id}, {
            "$set": {
                f"ratings.{user_id}": rating
            }
        }, return_document=pymongo.ReturnDocument.AFTER)
        total_rating = 0
        for rating_ in audio_doc["ratings"].values():
            total_rating += rating_
        avg_rating = total_rating / len(audio_doc["ratings"])
        self.set_avg_rec_rating(audio_id, avg_rating)

    def set_avg_rec_rating(self, audio_id: str, rating: float):
        """
        Set the average recording rating of an audio recording and update the stats of the associated user.

        :param audio_id: The ID of the recording to set
        :param rating: The average rating to set
        :raise ProfileNotFoundError: If the user of the audio recording does not exist
        :raise MalformedProfileError: If the user of the audio recording does not have it embedded in their profile
        """
        audio_doc = self.audio.find_one_and_update({"_id": audio_id}, {
            "$set": {
                "avgRating": rating
            }
        })
        self._debug_variable("audio_doc", audio_doc)
        user_id = audio_doc["userId"]
        profile = self.users.find_one({"_id": user_id})
        self._debug_variable("profile", profile)
        if not profile:
            raise ProfileNotFoundError(f"'{user_id}'")
        rec_index = QuizzrTPM.index_of_rec(profile["recordedAudios"], audio_id)
        self._debug_variable("rec_index", rec_index)
        if rec_index is None:
            raise MalformedProfileError(f"Expected recording with ID '{audio_id}' in user profile with ID '{user_id}'")

        question = self.rec_questions.find_one({"qb_id": audio_doc["qb_id"]})
        self._debug_variable("question", question)
        difficulty = self.get_difficulty_type(question["recDifficulty"])
        self._debug_variable("difficulty", difficulty)
        total_ratings_all = rating
        total_ratings_diff = rating
        num_rated_recs_all = 1
        num_rated_recs_diff = 1
        for i, rec_doc in enumerate(profile["recordedAudios"]):
            if "avgRating" not in rec_doc or i == rec_index:
                continue
            total_ratings_all += rec_doc["avgRating"]
            num_rated_recs_all += 1
            # TODO: Use embedded recording difficulty type
            rec_doc_lookup = self.audio.find_one({"_id": rec_doc["id"]}, {"qb_id": 1})
            self._debug_variable("rec_doc_lookup", rec_doc_lookup)
            rec_doc_question = self.rec_questions.find_one({"qb_id": rec_doc_lookup["qb_id"]})
            self._debug_variable("rec_doc_question", rec_doc_question)
            rec_doc_difficulty = self.get_difficulty_type(rec_doc_question["recDifficulty"])
            self._debug_variable("rec_doc_difficulty", rec_doc_difficulty)
            if rec_doc_difficulty == difficulty:
                total_ratings_diff += rec_doc["avgRating"]
                num_rated_recs_diff += 1

        avg_rating_all = total_ratings_all / num_rated_recs_all
        avg_rating_diff = total_ratings_diff / num_rated_recs_diff
        self.users.update_one({"_id": user_id}, {
            "$set": {
                f"recordedAudios.{rec_index}.avgRating": rating,
                "stats.recordings.avgRating.all": avg_rating_all,
                f"stats.recordings.avgRating.{difficulty}": avg_rating_diff
            }
        })

    def get_difficulty_type(self, rec_difficulty: float) -> Optional[int]:
        """
        Get the difficulty type from the recording difficulty.

        :param rec_difficulty: The recDifficulty field from a question
        :return: The difficulty type, or None if not applicable
        """
        difficulty_limits = self.config["DIFFICULTY_LIMITS"]
        for difficulty, upper_bound in enumerate(difficulty_limits):
            lower_bound = difficulty_limits[difficulty - 1] if difficulty > 0 else None
            if (not lower_bound or lower_bound <= rec_difficulty) and (not upper_bound or rec_difficulty < upper_bound):
                return difficulty

    @staticmethod
    def calculate_recording_points(transcript):
        """Calculate recording credit based on reference word count."""
        import re
        import math

        if not isinstance(transcript, str):
            return 0

        clean_text = re.sub(r"<[^>]+>", " ", transcript)
        word_count = len(clean_text.split())

        if word_count == 0:
            return 0

        return 2 + math.ceil(word_count / 5)

    def calculate_rec_score(self, qb_id):
        """Calculate recording credit independently of trivia difficulty."""

        from jeopardy_question_bank import is_jeopardy_question_id

        if is_jeopardy_question_id(qb_id):
            from jeopardy_recording import get_recording_question

            question = get_recording_question(qb_id)

            if question is None:
                raise ValueError(
                    "Jeopardy recording reference not authorized"
                )

            return self.calculate_recording_points(
                question["transcript"]
            )

        doc = self.unrec_questions.find_one(
            {"qb_id": qb_id},
            {"transcript": 1}
        )

        if doc is None:
            doc = self.rec_questions.find_one(
                {"qb_id": qb_id},
                {"transcript": 1}
            )

        if doc is None:
            raise ValueError("Reference question not found")

        return self.calculate_recording_points(
            doc.get("transcript", "")
        )

    def _debug_variable(self, name: str, v, include_type=False):
        """
        Send a variable's name and value to the given logger.

        :param name: The name of the variable to display in the logger
        :param v: The value of the variable
        :param include_type: Whether to include the type() of the variable
        """
        if include_type:
            prefix = f"{type(v)} "
        else:
            prefix = ""
        val_pp = pprint.pformat(v)
        self.logger.debug(f"{prefix}{name} = {val_pp}")

    @staticmethod
    def get_difficulty_query_op(difficulty_limits: list, difficulty: int) -> dict:
        """
        Given the list of difficulty limits and a difficulty type, return the boundaries as a MongoDB filter
        operator.

        :param difficulty_limits: The upper bound for each difficulty level
        :param difficulty: The difficulty level to choose
        :return: The boundaries as a MongoDB filter operator
        """
        lower_bound = difficulty_limits[difficulty - 1] if difficulty > 0 else None
        upper_bound = difficulty_limits[difficulty]
        query_op = {}
        if lower_bound:
            query_op["$gte"] = lower_bound
        if upper_bound:
            query_op["$lt"] = upper_bound
        return query_op

    @staticmethod
    def get_ids(collection: pymongo.collection.Collection, query: dict = None) -> list:
        """
        Return a list of all document IDs based on a query.

        :param collection: pymongo Collection object
        :param query: MongoDB filter argument
        :return: The _ids of every document found
        """
        ids = []
        id_cursor = collection.find(query, {"_id": 1})
        for i, doc in enumerate(id_cursor):
            ids.append(doc["_id"])
        return ids

    @staticmethod
    def index_of_rec(recordings: List[dict], target_id: str) -> Optional[int]:
        """
        Get the index of an embedded recording document in a profile.

        :param recordings: The list of embedded recording documents to search through
        :param target_id: The target audio ID
        :return: The index of the recording in the list, or None if not found
        """
        for i, rec_doc in enumerate(recordings):
            if rec_doc["id"] == target_id:
                return i
