import argparse
import io
import json
import logging
import logging.handlers
import multiprocessing
import os
import pprint
import queue
import random
import re
import string
import threading
import time
from copy import deepcopy
from sys import exit
from datetime import datetime, timedelta
from http import HTTPStatus
from secrets import token_urlsafe
from typing import List, Union, Tuple, Dict, Any, Optional

import google.api_core.exceptions
import jsonschema.exceptions
import pymongo.errors
from firebase_admin.auth import UserNotFoundError

import vtt_conversion
import werkzeug.datastructures
from firebase_admin import auth
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from fuzzywuzzy import fuzz

import bson.json_util
from flask import Flask, request, render_template, send_file, make_response
from flask_cors import CORS
from openapi_schema_validator import validate
from pydub import AudioSegment
from pymongo import UpdateOne
from werkzeug.exceptions import abort

from ratelimiter import RateLimiter
from mail_lib import Mailer
import question_categories
import rec_processing
import soundex
import asr_error
import asr_noise
import bert_matcher
import dan_judge
import question_quality
import sv_util
from sv_api import QuizzrAPISpec
from tpm import QuizzrTPM
import pymongo.monitoring


class _SlowMongoLogger(pymongo.monitoring.CommandListener):
    """Logs every MongoDB command slower than 0.3 s, so a slow page can be traced to its query."""

    def started(self, event):
        pass

    def succeeded(self, event):
        if event.duration_micros > 300_000:
            reply = event.reply.get("cursor", {}) if isinstance(event.reply, dict) else {}
            ns = reply.get("ns", "")
            n = len(reply.get("firstBatch") or reply.get("nextBatch") or [])
            logging.getLogger("server.slow_mongo").warning(
                f"slow mongo: {event.command_name} {ns} {event.duration_micros / 1e6:.1f}s ({n} docs)")

    def failed(self, event):
        pass


pymongo.monitoring.register(_SlowMongoLogger())
from audio_storage import audio_exists, read_audio, delete_audio_blob
from sv_errors import UsernameTakenError, ProfileNotFoundError, MalformedProfileError

logging.basicConfig(level=os.environ.get("QUIZZR_LOG") or "INFO")

DEV_ENV_NAME = "development"
PROD_ENV_NAME = "production"
TEST_ENV_NAME = "testing"


# TODO: Re-implement QuizzrWatcher through the Celery framework for Flask.
def create_app(test_overrides: dict = None, test_inst_path: str = None, test_storage_root: str = None):
    """
    App factory function for the data flow server

    :param test_overrides: A set of overrides to merge on top of the server's configuration
    :param test_inst_path: The instance path of the server. Has the highest overriding priority
    :param test_storage_root: The root directory to use in place of the "storage" directory
    :return: The data flow server as a Flask app
    """

    app_attributes = {}

    instance_path = test_inst_path or os.environ.get("Q_INST_PATH")\
        or os.path.expanduser(os.path.join("~", "quizzr_server"))
    app = Flask(
        __name__,
        instance_relative_config=True,
        instance_path=instance_path
    )
    storage_root = test_storage_root or os.environ.get("Q_STG_ROOT") or os.path.join(app.instance_path, "storage")
    log_dir = os.path.join(storage_root, "logs")
    if not os.path.exists(log_dir):
        os.makedirs(log_dir)
    log_path = os.path.join(log_dir, "sv_log.log")
    handler = logging.handlers.TimedRotatingFileHandler(log_path, when='h', interval=12, backupCount=13)
    formatter = logging.Formatter("[%(asctime)s] %(levelname)s - %(name)s: %(message)s")
    handler.setFormatter(formatter)
    app.logger.addHandler(handler)
    app.logger.info(f"Instantiated server with instance path '{instance_path}'")
    CORS(app)
    app.logger.info("Creating instance directory...")
    server_dir = os.path.dirname(__file__)
    os.makedirs(app.instance_path, exist_ok=True)
    app.logger.info("Created instance directory")
    app.logger.info("Configuring server instance...")
    default_config = {
        "UNPROC_FIND_LIMIT": 32,
        "DATABASE": "QuizzrDatabase",
        "BLOB_ROOT": "production",
        # "BLOB_NAME_LENGTH": 32,
        "Q_ENV": PROD_ENV_NAME,
        "SUBMISSION_FILE_TYPES": ["wav", "json", "vtt", "wav.aes"],
        # "DIFFICULTY_LIMITS": [3, 6, None],
        "DIFFICULTY_DIST": [0.6, 0.3, 0.1],
        "VERSION": "0.2.0",
        "MIN_ANSWER_SIMILARITY": 85,
        # Fallback phonetic (Soundex) comparison for answers that sound right but are
        # spelled/transcribed wrong. Set MIN_ANSWER_PHONETIC_SIMILARITY to None to disable.
        "MIN_ANSWER_PHONETIC_SIMILARITY": 90,
        # BERT answer judging (bert_matcher.judge): an answer counts when it names every part the
        # question asks for (the work for "Name the piece", both for "song and who made it") AND
        # the model scores it equivalent at MIN_ANSWER_BERT_SCORE (0-1) or above. Raise the score
        # to be stricter. MIN_ANSWER_BERT_SIMILARITY is the string match a person's name needs.
        # The two thresholds above are only used while the model loads or if it fails to. Set
        # MIN_ANSWER_BERT_SCORE to None to disable the model entirely.
        "MIN_ANSWER_BERT_SIMILARITY": 90,
        "MIN_ANSWER_BERT_SCORE": 0.5,
        # Spoken answers: when the judge above rejects the top transcript, the confidence-weighted
        # DAN (dan_judge.py) looks at all of the recognizer's alternative transcripts, forced-decodes
        # the low-confidence words (asr_noise.py), and may rescue it. Its threshold was calibrated
        # on held-out data for a low false-accept rate. False disables it.
        "DAN_ANSWER_RESCUE": True,
        "PROC_CONFIG": {
            "checkUnk": True,
            "unkToken": "<unk>",
            "minAccuracy": 0.5,
            "queueLimit": 32,
            "timeout": 60,
            "standardizedSampleRate": 44100,
            "convertToMono": True
        },
        "DEV_UID": "dev",
        "LOG_PRIVATE_DATA": False,
        "VISIBILITY_CONFIGS": {
            "basic": {
                "projection": {"pfp": 1, "username": 1, "usernameSpecs": 1},
                "collection": "Users"
            },
            "leaderboard": {
                "projection": {"username": 1, "gameScore": 1, "gameRank": 1},
                "collection": "Leaderboard"
            },
            "leaderboardAudio": {
                "projection": {"username": 1, "audioScore": 1, "audioRank": 1},
                "collection": "Leaderboard"
            },
            "public": {
                "projection": {"pfp": 1, "username": 1, "usernameSpecs": 1},
                "collection": "Users"
            },
            "private": {
                "projection": None,
                "collection": "Users"
            }
        },
        "USE_ID_TOKENS": True,
        "MAX_LEADERBOARD_SIZE": 200,
        "DEFAULT_LEADERBOARD_SIZE": 10,
        "MAX_USERNAME_LENGTH": 16,
        "USERNAME_CHAR_SET": string.ascii_letters + string.digits,
        "DEFAULT_RATE_LIMITS": [],
        "ENDPOINT_RATE_LIMITS": {
            "/audio POST": {"maxCalls": 1, "unitTime": 20}
        },
        "REGISTRATION_EMAIL": {
            "enabled": True,
            "subject": None,
            "textBodyPath": None,
            "htmlBodyPath": None,
            "sender": {
                "display": None,
                "email": None
            }
        }
    }

    config_dir = os.path.join(app.instance_path, "config")
    if not os.path.exists(config_dir):
        os.mkdir(config_dir)
    conf_name = os.environ.get("Q_CONFIG_NAME") or "sv_config.json"
    app.logger.info(f"Using config with name '{conf_name}'")
    conf_path = os.path.join(config_dir, conf_name)

    app_conf = default_config
    if os.path.exists(conf_path):
        with open(conf_path, "r") as config_f:
            config = json.load(config_f)
        sv_util.deep_update(app_conf, config)
    else:
        app.logger.info(f"Config at path '{conf_path}' not found")

    # env_cfg = {}
    #
    # for key in app_conf:
    #     # if type(app_conf[var]) is not str and var in os.environ:
    #     #     app.logger.critical(f"Cannot override non-string config field '{var}' through environment variable")
    #     #     exit(1)
    #     env_key = "DF_CFG_" + key
    #     if env_key in os.environ:
    #         env_cfg_val = os.environ.get(env_key)
    #         if env_cfg_val:
    #             try:
    #                 env_cfg[key] = json.loads(env_cfg_val)
    #             except json.decoder.JSONDecodeError:
    #                 env_cfg[key] = env_cfg_val
    # app_conf.update(env_cfg)
    if test_overrides:
        app_conf.update(test_overrides)

    rec_dir = os.path.join(storage_root, "recordings")
    if not os.path.exists(rec_dir):
        os.makedirs(rec_dir)

    queue_dir = os.path.join(rec_dir, "queue")
    error_dir = os.path.join(rec_dir, "_error")

    secret_dir = os.path.join(app.instance_path, "secrets")
    if not os.path.exists(secret_dir):
        os.makedirs(secret_dir)

    app_conf["REC_DIR"] = rec_dir
    api = QuizzrAPISpec(os.path.join(server_dir, "reference", "backend.yaml"))

    app.config.from_mapping(app_conf)

    # Validate configuration values
    if app.config["DEFAULT_LEADERBOARD_SIZE"] > app.config["MAX_LEADERBOARD_SIZE"]:
        app.logger.critical("Configured default leaderboard size must not exceed maximum leaderboard size.")
        exit(1)

    for percentage in app.config["DIFFICULTY_DIST"]:
        if not (0 <= percentage <= 1):
            app.logger.critical("Configured DIFFICULTY_DIST percentages must be between 0 and 1.")
            exit(1)

    app.logger.info("Finished configuring server instance")

    app.logger.info("Initializing third-party services...")
    app.logger.info(f"MongoDB Database Name = '{app_conf['DATABASE']}'")
    app.logger.info(f"Firebase Blob Root = '{app_conf['BLOB_ROOT']}'")
    app.logger.info(f"Environment set to '{app_conf['Q_ENV']}'")
    qtpm = QuizzrTPM(app_conf["DATABASE"], app_conf, os.path.join(secret_dir, "firebase_storage_key.json"),
                     app.logger.getChild("qtpm"))
    app.logger.info("Initialized third-party services")

    app.logger.debug("Instantiating process...")
    mp_ctx = multiprocessing.get_context("fork")
    prescreen_results_queue = mp_ctx.Queue()
    qw_process = mp_ctx.Process(target=rec_processing.start_watcher, kwargs={
        "db_name": app_conf["DATABASE"],
        "tpm_config": app_conf,
        "firebase_app_specifier": qtpm.app,
        "rec_dir": rec_dir,
        "queue_dir": queue_dir,
        "error_dir": error_dir,
        "proc_config": app_conf["PROC_CONFIG"],
        "submission_file_types": app_conf["SUBMISSION_FILE_TYPES"],
        "queue": prescreen_results_queue,
        "logger": app.logger.getChild("prescreen")
    })
    qw_process.daemon = True
    app.logger.debug("Finished instantiating process")
    app.logger.debug("Starting process...")

    app_attributes["qwStartTime"] = time.time()
    qw_process.start()
    app_attributes["qwPid"] = qw_process.pid
    app.logger.debug(f"qwPid = {app_attributes['qwPid']}")
    app.logger.info("Started pre-screening program")

    # Loaded only after the fork above: torch's thread pools don't survive fork(), so loading
    # it first could hang the pre-screening process.
    if app_conf.get("MIN_ANSWER_BERT_SCORE") is not None:
        bert_matcher.start_loading(app.logger.getChild("bert_matcher"))
    if app_conf.get("DAN_ANSWER_RESCUE"):
        dan_judge.load(app.logger.getChild("dan_judge"))

    # System to send email addresses to new users.
    def _initialize_mailer():
        # Upfront error handling
        registration_email = app.config["REGISTRATION_EMAIL"]
        if not registration_email["subject"]:
            app.logger.error("Could not start mailer: 'subject' not configured")
            return

        if not registration_email["sender"]["display"]:
            app.logger.error("Could not start mailer: Sender display name not configured")
            return

        if not registration_email["sender"]["email"]:
            app.logger.error("Could not start mailer: Sender email address not configured")
            return

        # Cache registration email bodies
        app.logger.info("Caching registration email bodies...")
        text_email_path = registration_email["textBodyPath"]
        if text_email_path and os.path.exists(text_email_path):
            with open(text_email_path) as f:
                registration_email["textBody"] = f.read()
        else:
            registration_email["textBody"] = None

        html_email_path = registration_email["htmlBodyPath"]
        if html_email_path and os.path.exists(html_email_path):
            with open(html_email_path) as f:
                registration_email["htmlBody"] = f.read()
        else:
            registration_email["htmlBody"] = None

        if not (registration_email["textBody"] or registration_email["htmlBody"]):
            app.logger.error("Could not start mailer: Failed to load email body. This could be due to neither the path"
                             " to the HTML body nor the text body being properly defined.")
            return

        app.logger.info("Registration email bodies cached")

        # Initialize the mailer
        app.logger.info("Initializing mailer...")
        email_cred_path = os.path.join(secret_dir, "email_credentials.json")

        try:
            with open(email_cred_path) as f:
                email_cred = json.load(f)
        except FileNotFoundError as e:
            app.logger.error(f"Could not start mailer: {e}")
            return

        mailer = Mailer(
            app.logger.getChild("mailer"),
            (registration_email["sender"]["display"], registration_email["sender"]["email"]),
            "smtp.gmail.com",
            587,
            [email_cred]
        )
        app.logger.info("Finished initializing mailer")
        return mailer

    mailer = None
    if app.config["REGISTRATION_EMAIL"]["enabled"]:
        mailer = _initialize_mailer()
    else:
        app.logger.info("Mailer not enabled. Skipping mailer initialization")

    # Global rate limiter
    rate_limits = app.config["DEFAULT_RATE_LIMITS"]
    if rate_limits:
        app.logger.info("Initializing global rate limiter...")
        limiter = Limiter(app, key_func=get_remote_address, default_limits=rate_limits)
        app.logger.info("Finished initializing global rate limiter")
    else:
        app.logger.info("No default rate limits defined. Skipping global rate limiter initialization")

    # Rate limiter for multiple events on a per-user basis. Events are recorded explicitly in code.
    app.logger.info("Initializing per-user rate limiter...")
    rate_limiter = RateLimiter()
    user_rate_limits = app.config["ENDPOINT_RATE_LIMITS"]
    for event, parameters in user_rate_limits.items():
        rate_limiter.create_event(event, max_calls=parameters["maxCalls"], unit_time=parameters["unitTime"])

    rate_limiter.create_event(
        "/audio POST local-question",
        max_calls=4,
        unit_time=20
    )
    app.logger.info("Finished initializing per-user rate limiter")

    secret_keys = {}
    prescreen_statuses = []
    pprinter = pprint.PrettyPrinter()

    app.logger.info("Completed initialization")

    @app.route("/audio", methods=["GET", "POST", "PATCH"])
    def audio_resource():
        """
        GET: Get a batch of at most ``UNPROC_FIND_LIMIT`` documents from the UnprocessedAudio collection in the MongoDB
        Atlas.

        POST: Submit one or more recordings for pre-screening and upload them to the database if they all pass. The
        arguments for each recording correspond to an index. If providing any values for an argument, represent empty
        arguments with an empty string.

        PATCH: Attach the given arguments to multiple unprocessed audio documents and move them to the Audio collection.
        Additionally, update the recording history of the associated questions and users.
        """
        if request.method == "GET":
            # return get_unprocessed_audio()
            abort(HTTPStatus.NOT_FOUND)
        elif request.method == "POST":
            decoded = _verify_id_token()
            user_id = decoded['uid']

            # Abort if the user is banned or has not consented.
            _block_users(user_id)

            recordings = request.files.getlist("audio")
            qb_ids = request.form.getlist("qb_id")
            sentence_ids = request.form.getlist("sentenceId")
            diarization_metadata_list = request.form.getlist("diarMetadata")
            rec_types = request.form.getlist("recType")

            event = (
                "/audio POST local-question"
                if rec_types and all(x == "normal" for x in rec_types)
                else "/audio POST"
            )

            if not rate_limiter.valid_call(event, user_id):
                abort(HTTPStatus.TOO_MANY_REQUESTS)

            expected_answers = request.form.getlist("expectedAnswer")
            transcripts = request.form.getlist("transcript")
            correct_flags = request.form.getlist("correct")
            # ASR model the client used/preferred for this recording. Not transcribed against yet —
            # tagged onto the metadata now so a future accuracy pipeline can find recordings by model
            # without needing to reprocess anything.
            preferred_models = request.form.getlist("preferredModel")

            _debug_variable("recordings", recordings)
            _debug_variable("qb_ids", qb_ids)
            _debug_variable("sentence_ids", sentence_ids)
            _debug_variable("diarization_metadata_list", diarization_metadata_list)
            _debug_variable("rec_types", rec_types)
            _debug_variable("expected_answers", expected_answers)
            _debug_variable("transcripts", transcripts)
            _debug_variable("correct_flags", correct_flags)
            _debug_variable("preferred_models", preferred_models)

            if not (len(recordings) == len(rec_types)
                    and (not qb_ids or len(recordings) == len(qb_ids))
                    and (not sentence_ids or len(recordings) == len(sentence_ids))
                    and (not diarization_metadata_list or len(recordings) == len(diarization_metadata_list))
                    and (not expected_answers or len(recordings) == len(expected_answers))
                    and (not transcripts or len(recordings) == len(transcripts))
                    and (not correct_flags or len(recordings) == len(correct_flags))
                    and (not preferred_models or len(recordings) == len(preferred_models))):
                return _make_err_response(
                    "Received incomplete form batch",
                    "incomplete_batch",
                    HTTPStatus.BAD_REQUEST,
                    log_msg=True
                )

            return pre_screen(recordings, rec_types, user_id, qb_ids, sentence_ids, diarization_metadata_list,
                              expected_answers, transcripts, correct_flags, preferred_models)
        elif request.method == "PATCH":
            abort(HTTPStatus.NOT_FOUND)
            # arguments_batch = request.get_json()
            # return handle_processing_results(arguments_batch)

    def get_unprocessed_audio():
        """
        Get a batch of at most ``UNPROC_FIND_LIMIT`` documents from the UnprocessedAudio collection in the MongoDB
        Atlas.

        :return: A dictionary containing an array of dictionaries under the key "results"
        """
        max_docs = app.config["UNPROC_FIND_LIMIT"]
        errs = []
        results_projection = ["_id", "diarMetadata"]  # In addition to the transcript

        app.logger.info(f"Finding a batch ({max_docs} max) of unprocessed audio documents...")
        audio_cursor = qtpm.unproc_audio.find(limit=max_docs)
        id2entries = {}
        qids = []
        audio_doc_count = 0
        for audio_doc in audio_cursor:
            _debug_variable("audio_doc", audio_doc)

            qid = audio_doc.get("qb_id")
            sentence_id = audio_doc.get("sentenceId")
            if qid is None:
                app.logger.warning("Audio document does not contain question ID")
                errs.append(("internal_error", "undefined_qb_id"))
                continue
            id_key = "_".join([str(qid), str(sentence_id)]) if sentence_id else str(qid)
            if id_key not in id2entries:
                id2entries[id_key] = []
            entry = {}
            for field in results_projection:
                if field in audio_doc:
                    entry[field] = audio_doc[field]
            if "tokenizationId" in audio_doc:
                entry["tokenizationId"] = audio_doc["tokenizationId"]
            id2entries[id_key].append(entry)
            qids.append(qid)
            audio_doc_count += 1

        if audio_doc_count == 0:
            app.logger.error("Could not find any audio documents")
            return _make_err_response(
                "Could not find any audio documents",
                "empty_unproc_audio",
                HTTPStatus.NOT_FOUND
            )

        _debug_variable("id2entries", id2entries)
        app.logger.info(f"Found {audio_doc_count} unprocessed audio document(s)")
        if not qids:
            app.logger.error("No audio documents contain question IDs")
            return _make_err_response(
                "No audio documents contain question IDs",
                "empty_qid2entries",
                HTTPStatus.NOT_FOUND
            )

        question_gen = qtpm.find_questions(qids)
        for question in question_gen:
            _debug_variable("question", question)
            qid = question["qb_id"]
            sentence_id = question.get("sentenceId")
            id_key = "_".join([str(qid), str(sentence_id)]) if sentence_id else str(qid)
            orig_transcript = question.get("transcript")
            if orig_transcript:
                entries = id2entries[id_key]
                for entry in entries:
                    if "tokenizations" in question and "tokenizationId" in entry:
                        slice_start, slice_end = question["tokenizations"][entry.pop("tokenizationId")]
                        transcript = orig_transcript[slice_start:slice_end]
                    else:
                        transcript = orig_transcript
                    entry["transcript"] = transcript

        _debug_variable("id2entries", id2entries)

        results = []
        for entries in id2entries.values():
            results += entries
        app.logger.debug(f"Final Results: {results!r}")
        response = {"results": results}
        if errs:
            response["errors"] = [{"type": err[0], "reason": err[1]} for err in errs]
        return response

    def _save_local_question_submissions(submissions):
        from local_question_storage import save_batch
        from jeopardy_question_bank import is_jeopardy_question_id
        from wave import Error as WaveError

        qid = submissions[0][1]["qb_id"]

        if is_jeopardy_question_id(qid):
            from jeopardy_recording import get_recording_question

            question = get_recording_question(qid)

            if not question:
                abort(HTTPStatus.FORBIDDEN)

            question = dict(question)
            question["dataset"] = "jeopardy"
            question["category"] = question.get("broadCategory")
            question["tokenizations"] = [[
                0, len(question["transcript"])
            ]]
        else:
            query = {"qb_id": {"$in": [qid, str(qid)]}}

            question = qtpm.rec_questions.find_one(query)

            if question is None:
                question = qtpm.unrec_questions.find_one(query)

        if not question or not question.get("transcript"):
            abort(HTTPStatus.NOT_FOUND)

        if not question.get("tokenizations"):
            question["tokenizations"] = [[
                0, len(question["transcript"])
            ]]

        try:
            if question.get("dataset") == "qanta":
                from recording_segmentation import (
                    merge_recording_spans
                )

                original_spans = question["tokenizations"]

                merged_spans = merge_recording_spans(
                    question["transcript"],
                    original_spans
                )

                if len(submissions) == len(merged_spans):
                    question = dict(question)
                    question["tokenizations"] = merged_spans

                elif len(submissions) != len(original_spans):
                    raise ValueError(
                        "Incorrect recording segment count"
                    )

            batch_id = save_batch(submissions, question)

        except (ValueError, WaveError, EOFError):
            return {
                "error": "Invalid or incomplete recording batch."
            }, HTTPStatus.BAD_REQUEST

        except OSError as exc:
            app.logger.error(
                "Local question recording storage failed: %s",
                type(exc).__name__
            )

            return {
                "error": "Recording storage is temporarily unavailable."
            }, HTTPStatus.INSUFFICIENT_STORAGE

        return {
            "localStored": True,
            "batchId": batch_id,
            "reviewStatus": "pending",
            "expectedAnswer": (
                question.get("answer")
                if isinstance(question.get("answer"), str)
                else None
            )
        }, HTTPStatus.CREATED


    def pre_screen(recordings: List[werkzeug.datastructures.FileStorage],
                   rec_types: List[str],
                   user_id: str,
                   qb_ids: List[Union[int, str]] = None,
                   sentence_ids: List[Union[int, str]] = None,
                   diarization_metadata_list: List[str] = None,
                   expected_answers: List[str] = None,
                   transcripts: List[str] = None,
                   correct_flags: List[str] = None,
                   preferred_models: List[str] = None) -> Tuple[Union[dict, str], int]:
        """
        Submit one or more recordings for pre-screening and uploading.

        WARNING: Submitting recordings of different ``rec_types`` in the same batch can give unpredictable results.

        :param recordings: A list of audio files
        :param rec_types: A list of rec_types associated with each recording
        :param user_id: The ID of the submitter
        :param qb_ids: (optional) A list of question IDs associated with each recording
        :param sentence_ids: (optional) The associated sentence IDs. Only required for segmented questions
        :param diarization_metadata_list: (optional) The associated parameter sets for diarization
        :param expected_answers: (optional) A list of the associated expected answers (for "answer" recordings)
        :param transcripts: (optional) A list of the associated output transcripts (for "answer" recordings)
        :param correct_flags: (optional) Whether each "answer" recording contains the correct answer
        :param preferred_models: (optional) The ASR model id the client used/preferred for each recording. Stored
                                 as-is on the metadata for later use; nothing currently reads it back.
        :return: A dictionary with the key "prescreenPointers" and a status code. If an error occurred, a string with a
                 status code is returned instead.
        """
        valid_rec_types = ["normal", "buzz", "answer"]

        pointers = []
        submissions = []

        for i in range(len(recordings)):
            recording = recordings[i]
            rec_type = rec_types[i]
            qb_id = qb_ids[i] if len(qb_ids) > i else None
            sentence_id = sentence_ids[i] if len(sentence_ids) > i else None
            diarization_metadata = diarization_metadata_list[i] if len(diarization_metadata_list) > i else None
            expected_answer = expected_answers[i] if len(expected_answers) > i else None
            transcript = transcripts[i] if len(transcripts) > i else None
            correct = correct_flags[i] if len(correct_flags) > i else None
            preferred_model = preferred_models[i] if preferred_models and len(preferred_models) > i else None

            _debug_variable("qb_id", qb_id)
            _debug_variable("sentence_id", sentence_id)
            _debug_variable("diarization_metadata", diarization_metadata)
            _debug_variable("rec_type", rec_type)
            _debug_variable("expected_answer", expected_answer)
            _debug_variable("transcript", transcript)
            _debug_variable("correct", correct)

            if not recording:
                return _make_err_response(
                    "Argument 'audio' is undefined",
                    "undefined_arg",
                    HTTPStatus.BAD_REQUEST,
                    ["audio"],
                    True
                )

            if not rec_type:
                return _make_err_response(
                    "Argument 'recType' is undefined",
                    "undefined_arg",
                    HTTPStatus.BAD_REQUEST,
                    ["recType"],
                    True
                )
            elif rec_type not in valid_rec_types:
                return _make_err_response(
                    f"Invalid rec type: '{rec_type!r}'",
                    "invalid_arg",
                    HTTPStatus.BAD_REQUEST,
                    ["invalid_recType"],
                    True
                )

            qid_required = rec_type not in ["buzz", "answer"]
            if qid_required and not qb_id:
                return _make_err_response(
                    "Form argument 'qb_id' expected",
                    "undefined_arg",
                    HTTPStatus.BAD_REQUEST,
                    ["qb_id"],
                    True
                )

            # Validate Jeopardy recording contributions before
            # writing any audio into the processing queue.
            if rec_type == "normal" and qb_id:

                try:
                    parsed_qid = int(qb_id)
                except (ValueError, TypeError):
                    return _make_err_response(
                        "Invalid question ID",
                        "invalid_arg",
                        HTTPStatus.BAD_REQUEST,
                        ["qb_id"],
                        True
                    )

                from jeopardy_question_bank import (
                    is_jeopardy_question_id,
                    JEOPARDY_BASE_ID,
                    JEOPARDY_LAST_ID
                )

                if JEOPARDY_BASE_ID <= parsed_qid <= JEOPARDY_LAST_ID:

                    if not is_jeopardy_question_id(parsed_qid):
                        abort(
                            HTTPStatus.BAD_REQUEST,
                            description="Invalid Jeopardy question ID"
                        )

                    from jeopardy_recording import (
                        get_recording_question
                    )

                    question = get_recording_question(parsed_qid)

                    if question is None:
                        abort(
                            HTTPStatus.FORBIDDEN,
                            description=(
                                "Jeopardy question is not authorized "
                                "for recording contributions"
                            )
                        )

                    if len(recordings) != 1 or sentence_id is not None:
                        abort(
                            HTTPStatus.BAD_REQUEST,
                            description=(
                                "Jeopardy clues require one complete "
                                "recording without a sentence ID"
                            )
                        )

            _debug_variable("user_id", user_id)

            metadata = {
                "recType": rec_type,
                "userId": user_id
            }
            if diarization_metadata:
                metadata["diarMetadata"] = diarization_metadata
            if qb_id:
                metadata["qb_id"] = int(qb_id)
            if sentence_id:
                metadata["sentenceId"] = int(sentence_id)
            elif rec_type == "normal" and len(recordings) > 1:
                app.logger.debug("Field 'sentenceId' not specified in batch submission")
                metadata["tokenizationId"] = i
            if expected_answer:
                metadata["expectedAnswer"] = expected_answer
            if transcript:
                metadata["transcript"] = transcript
            if correct:
                metadata["correct"] = correct.lower() == "true"
            if preferred_model:
                metadata["preferredModel"] = preferred_model

            submissions.append((recording, metadata))

        if submissions and any(
            meta["recType"] == "normal"
            for _, meta in submissions
        ):
            if not all(
                meta["recType"] == "normal"
                for _, meta in submissions
            ):
                abort(HTTPStatus.BAD_REQUEST)

            return _save_local_question_submissions(submissions)

        if len(submissions) == 1:
            submission_names = [_save_recording(queue_dir, *submissions[0])]
        else:
            submission_names = _save_recording_batch(queue_dir, submissions)

        for submission_name in submission_names:
            _debug_variable("submission_name", submission_name)
            pointer = token_urlsafe(64)
            expiry = datetime.now() + timedelta(minutes=30)
            ps_doc = {"pointer": pointer, "name": submission_name, "status": "running", "expiry": expiry}
            prescreen_statuses.append(ps_doc)
            pointers.append(pointer)

        return {"prescreenPointers": pointers}, HTTPStatus.ACCEPTED

        # try:
        #     results = qp.pick_submissions(
        #         rec_processing.QuizzrWatcher.queue_submissions(
        #             app.config["REC_DIR"],
        #             size_limit=app.config["PROC_CONFIG"]["queueLimit"]
        #         )
        #     )
        # except BrokenPipeError as e:
        #     app.logger.error(f"Encountered BrokenPipeError: {e}. Aborting")
        #     return "broken_pipe_error", HTTPStatus.INTERNAL_SERVER_ERROR
        #
        # # Split by recType
        # app.logger.info("Preparing results for upload...")
        # file_paths = {}
        # for submission in results:
        #     file_path = os.path.join(app.config["REC_DIR"], submission) + ".wav"
        #     if results[submission]["case"] == "accepted":
        #         sub_rec_type = results[submission]["metadata"]["recType"]
        #         if sub_rec_type not in file_paths:
        #             file_paths[sub_rec_type] = []
        #         file_paths[sub_rec_type].append(file_path)
        #
        # _debug_variable("file_paths", file_paths)
        #
        # # Upload files
        # try:
        #     file2blob = {}
        #     for rt, paths in file_paths.items():  # Organize by recType
        #         file2blob.update(qtpm.upload_many(paths, rt))
        # except BrokenPipeError as e:
        #     app.logger.error(f"Encountered BrokenPipeError: {e}. Aborting")
        #     return "broken_pipe_error", HTTPStatus.INTERNAL_SERVER_ERROR
        #
        # _debug_variable("file2blob", file2blob)
        #
        # # sub2blob = {os.path.splitext(file)[0]: file2blob[file] for file in file2blob}
        # sub2meta = {}
        # sub2vtt = {}
        #
        # for submission in results:
        #     doc = results[submission]
        #     if doc["case"] == "accepted":
        #         sub2meta[submission] = doc["metadata"]
        #         if "vtt" in doc:
        #             sub2vtt[submission] = doc.get("vtt")
        #
        # # Upload submission metadata to MongoDB
        # qtpm.mongodb_insert_submissions(
        #     sub2blob={os.path.splitext(file)[0]: file2blob[file] for file in file2blob},
        #     sub2meta=sub2meta,
        #     sub2vtt=sub2vtt
        # )
        #
        # app.logger.info("Evaluating outcome of pre-screen...")
        #
        # for submission in results:
        #     app.logger.info(f"Removing submission with name '{submission}'")
        #     rec_processing.delete_submission(app.config["REC_DIR"], submission, app.config["SUBMISSION_FILE_TYPES"])
        #
        # for submission_name in submission_names:
        #     if results[submission_name]["case"] == "rejected":
        #         return {"prescreenSuccessful": False}, HTTPStatus.ACCEPTED
        #
        #     if results[submission_name]["case"] == "err":
        #         return results[submission_name]["err"], HTTPStatus.INTERNAL_SERVER_ERROR
        #
        # return {"prescreenSuccessful": True}, HTTPStatus.ACCEPTED

    def handle_processing_results(arguments_batch: Dict[str, List[Dict[str, Any]]]):
        """
        Attach the given arguments to multiple unprocessed audio documents and move them to the Audio collection.
        Additionally, update the recording history of the associated questions and users.

        :param arguments_batch: A list of documents each containing the fields to update along with the ID of the
                                document to update
        :return: The number of update documents received, the number of successful updates, and the errors that
                 occurred, all in one dictionary
        """
        arguments_list = arguments_batch.get("arguments")
        if arguments_list is None:
            return _make_err_response(
                "Argument 'arguments' is undefined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["arguments"],
                True
            )
        app.logger.info(f"Updating data related to {len(arguments_list)} audio documents...")
        errors = []
        success_count = 0
        for arguments in arguments_list:
            errs = qtpm.update_processed_audio(arguments)
            if not errs:
                success_count += 1
            else:
                errors += ({"type": err[0], "reason": err[1]} for err in errs)

        results = {"successes": success_count, "total": len(arguments_list)}
        if errors:
            results["errors"] = errors
        app.logger.info(f"Successfully updated data related to {success_count} of {len(arguments_list)} audio documents")
        app.logger.info(f"Logged {len(errors)} warning messages")
        return results


    def _find_gameplay_question(qid):
        """Retrieve an eligible gameplay question and its answer."""

        from external_human_readings import (
            QBASR_BASE_ID,
            eligibility_query,
            validate_audio
        )

        # JEOPARDY_CANONICAL_LOOKUP_V1
        from jeopardy_question_bank import (
            is_jeopardy_question_id,
            JEOPARDY_BASE_ID,
            JEOPARDY_LAST_ID
        )

        if is_jeopardy_question_id(qid):

            from jeopardy_gameplay import get_gameplay_question

            # Never fall back to MongoDB for a reserved
            # Jeopardy canonical question ID.
            return get_gameplay_question(qid)

        # Prevent malformed values such as floats from
        # entering the reserved range through int coercion.
        try:
            coerced_id = int(qid)
        except (TypeError, ValueError, OverflowError):
            coerced_id = None

        if (
            coerced_id is not None
            and JEOPARDY_BASE_ID <= coerced_id <= JEOPARDY_LAST_ID
        ):
            return None

        if isinstance(qid, bool):
            return None

        try:
            qid = int(qid)
        except (TypeError, ValueError):
            return None

        if QBASR_BASE_ID <= qid < QBASR_BASE_ID + 5:

            from copy import deepcopy

            # Canonical question lookup is independent
            # of administrative narration availability.
            query = eligibility_query()

            query.pop("gameplayEligible", None)
            query.pop("adminGameplayDisabled", None)

            query["questionId"] = qid

            reference = None

            for reading in qtpm.database[
                "ExternalHumanReadings"
            ].find(query):

                candidate_reading = deepcopy(reading)

                # Administrative removal does not invalidate
                # an otherwise authorized canonical reference.
                if reading.get("adminGameplayDisabled") is True:
                    candidate_reading["gameplayEligible"] = True
                    candidate_reading["adminGameplayDisabled"] = False

                if not validate_audio(candidate_reading):
                    continue

                candidate = {
                    "qb_id": qid,
                    "dataset": "qbasr",
                    "source": "QBASR",
                    "sourceDataset": "QBASR",
                    "sourceQuestionIndex":
                        reading["sourceQuestionIndex"],
                    "category": reading["category"],
                    "transcript": reading["transcript"],
                    "answer": reading["answer"],
                    "transcriptHash": reading["transcriptHash"],
                    "answerHash": reading["answerHash"],
                    "textOnly": True,
                    "modality": "text",
                    "recordingCreditEligible": False
                }

                if reference is not None:

                    if any(
                        reference[field] != candidate[field]
                        for field in [
                            "transcriptHash",
                            "answerHash",
                            "category"
                        ]
                    ):
                        # Conflicting references must not be scored.
                        return None

                else:
                    reference = candidate

            # Never fall back to ordinary questions for
            # a reserved QBASR question ID.
            return reference

        return qtpm.rec_questions.find_one({
            "qb_id": qid
        })


    @app.route("/answer", methods=["GET"])
    def check_answer():
        """Check if an answer is correct with the BERT answer matcher, or approximate string
        matching while the model is unavailable."""
        qid = request.args.get("qid")
        user_answer = request.args.get("a")
        # Optional: the speech recognizer's n-best transcripts of a spoken answer, as JSON
        # [{"text", "conf"}]. Absent for typed answers. Used only by the DAN rescue below.
        try:
            alts = json.loads(request.args.get("alts") or "null")
        except ValueError:
            alts = None

        if qid is None or qid == '':
            return _make_err_response(
                "Query parameter 'qid' is undefined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["qid"],
                True
            )
        if not user_answer:
            return _make_err_response(
                "Query parameter 'a' is undefined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["a"],
                True
            )

        question = _find_gameplay_question(qid)
        if not question:
            return _make_err_response(
                "Could not find question",
                "question_not_found",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )
        correct_answer = question.get("answer")
        if not correct_answer:
            return _make_err_response(
                "Question does not contain field 'answer'",
                "answer_not_found",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )

        # A guess made only of stopwords is a subset of almost every answer, so
        # token_set_ratio scores it 100 ("the" vs "the Battle of Hastings"). Reject it
        # outright, unless the answer itself is nothing but stopwords (e.g. "It").
        if soundex.tokenize(correct_answer) and not soundex.tokenize(user_answer):
            _debug_variable("answer_rejected", "stopwords_only")
            return {"correct": False}

        min_bert = app.config.get("MIN_ANSWER_BERT_SCORE")
        if min_bert is not None:
            verdict = bert_matcher.judge(user_answer, correct_answer, question.get("transcript") or "",
                                         app.config["MIN_ANSWER_BERT_SIMILARITY"], min_bert)
            if verdict is not None:
                app.logger.info(f"Answer judged by BERT: qid={qid} {user_answer!r} -> {verdict}")
                return _with_rescue(verdict["correct"], qid, user_answer, alts, question, correct_answer)
            app.logger.warning("Answer matcher model not ready; judging with string matching")

        # Fall back to fuzzy string matching, then Soundex so a phonetically correct answer
        # that is misspelled or mis-transcribed ("neechee" for "Nietzsche") still scores.
        verdict = bert_matcher.string_judge(user_answer, correct_answer,
                                            app.config["MIN_ANSWER_SIMILARITY"],
                                            app.config.get("MIN_ANSWER_PHONETIC_SIMILARITY"))
        for key, value in verdict.items():
            if key != "correct":
                _debug_variable(key, value)
        return _with_rescue(verdict["correct"], qid, user_answer, alts, question, correct_answer)

    def _with_rescue(correct, qid, user_answer, alts, question, correct_answer):
        """Let the DAN overrule a rejection of a spoken answer (never an acceptance, never a typed
        answer: with no ASR there is no recognition error to recover from)."""
        if correct or not alts or not app.config.get("DAN_ANSWER_RESCUE") or not dan_judge.is_ready():
            return {"correct": correct}
        try:
            hyps = asr_noise.normalize_hyps(alts, user_answer)
            verdict = dan_judge.rescue(hyps, correct_answer, question.get("transcript") or "")
        except Exception as e:
            app.logger.warning(f"DAN rescue failed for qid={qid}: {e!r}")
            return {"correct": correct}
        if verdict is None:
            return {"correct": correct}
        app.logger.info(f"DAN rescue: qid={qid} {user_answer!r} alts={[h['text'] for h in hyps]} -> {verdict}")
        return {"correct": verdict["correct"], **({"rescued": True} if verdict["correct"] else {})}

    @app.route("/answer_full/<int:qid>", methods=["GET"])
    def get_answer(qid):
        """Get the answer of a question. This is intended for use by a backend component."""

        question = _find_gameplay_question(qid)
        if not question:
            return _make_err_response(
                "Could not find question",
                "question_not_found",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )
        correct_answer = question.get("answer")
        if not correct_answer:
            return _make_err_response(
                "Question does not contain field 'answer'",
                "answer_not_found",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )

        return {"answer": correct_answer}

    @app.get("/hls/audio/<path:blob_path>")
    def get_audio_backwards_compatible(blob_path):
        """
        Backwards-compatibility function. If ``blob_path`` contains slashes, use old interface. Otherwise, use new
        interface.

        :param blob_path: The path to a Firebase Cloud Storage object (or an audio ID)
        :return: A response containing the bytes of the audio file
        """
        audio_id = blob_path.rsplit("/", 1)[-1]

        audio_doc = qtpm.audio.find_one(
            {"_id": audio_id},
            {
                "recType": 1,
                "userId": 1,
                "reviewStatus": 1,
                "source": 1
            }
        )

        if audio_doc is not None:
            is_human_question = (
                audio_doc.get("recType") == "normal"
                and audio_doc.get("userId") is not None
                and audio_doc.get("source") not in ("audita", "qanta")
            )

            if (
                is_human_question
                and audio_doc.get("reviewStatus") != "approved"
            ):
                abort(HTTPStatus.FORBIDDEN)

        if "/" in blob_path:
            return retrieve_audio_file(blob_path)
        else:
            return get_audio(blob_path)

    def retrieve_audio_file(blob_path):
        """
        OUTDATED!

        Retrieve a file from Firebase Storage. The blob path is usually in the format ``<recType>/<_id>``.

        :param blob_path: The path to a Firebase Cloud Storage object
        :return: A response containing the bytes of the audio file
        """
        try:
            file = qtpm.get_file_blob(blob_path)
        except google.api_core.exceptions.NotFound:
            return _make_err_response(
                "Audio not found",
                "not_found",
                HTTPStatus.NOT_FOUND,
                [blob_path],
                log_msg=True
            )
        return send_file(file, mimetype="audio/wav")

    def get_audio(audio_id):
        """
        Retrieve an audio file from Firebase Storage.

        :param audio_id: The ID of the audio file to retrieve
        :return: A response containing the bytes of the audio file
        """
        # Newer recordings (e.g. game answers) are stored directly in GridFS — serve those first.
        gridfs_file = qtpm.get_gridfs_audio(audio_id)
        if gridfs_file is not None:
            return send_file(gridfs_file, mimetype="audio/wav")

        audio_doc = qtpm.audio.find_one({"_id": audio_id})

        if _query_flag("batch") and "batchUUID" in audio_doc:
            files = []
            cursor = qtpm.audio.find(
                {"batchUUID": audio_doc["batchUUID"]},
                sort=[("sentenceId", pymongo.ASCENDING), ("tokenizationId", pymongo.ASCENDING)]
            )
            for doc in cursor:
                try:
                    files.append(qtpm.get_file_blob("/".join([audio_doc["recType"], doc["_id"]])))
                except google.api_core.exceptions.NotFound:
                    return _make_err_response(
                        "Audio not found",
                        "not_found",
                        HTTPStatus.NOT_FOUND,
                        [doc["_id"]],
                        log_msg=True
                    )
            file = _merge_audio(files)
        else:
            try:
                file = qtpm.get_file_blob("/".join([audio_doc["recType"], audio_id]))
            except google.api_core.exceptions.NotFound:
                return _make_err_response(
                    "Audio not found",
                    "not_found",
                    HTTPStatus.NOT_FOUND,
                    [audio_id],
                    log_msg=True
                )

        return send_file(file, mimetype="audio/wav")

    def _require_recording_reviewer():
        """Require an authenticated administrator."""
        decoded = _verify_id_token()

        if not isinstance(decoded, dict) or not decoded.get("uid"):
            abort(HTTPStatus.UNAUTHORIZED)

        user_id = decoded["uid"]

        profile = qtpm.users.find_one(
            {"_id": user_id},
            {"permLevel": 1}
        )

        if not profile or profile.get("permLevel") != "admin":
            abort(HTTPStatus.FORBIDDEN)

        return user_id


    def _qbasr_review_collection():
        return qtpm.database["ExternalHumanReadings"]


    def _qbasr_review_candidate(row, reviewer_id, reason=""):
        """
        Construct the proposed approved state.

        This function does not modify the database.
        """

        from copy import deepcopy

        candidate = deepcopy(row)
        now = datetime.utcnow()

        candidate["reviewStatus"] = "approved"
        candidate["importStatus"] = "active"
        candidate["gameplayEligible"] = True
        candidate["recordingCreditEligible"] = False

        candidate["manualReview"] = {
            "status": "approved",
            "validated_at": now.isoformat() + "Z",
            "method": "manual_listening",
            "complete_question": True,
            "clearly_audible": True,
            "correct_segment_order": True,
            "matches_reference": True,
            "no_unwanted_extra_speech": True
        }

        candidate["verification"]["manualAudioValidated"] = True

        candidate["reviewedAt"] = now
        candidate["reviewedBy"] = reviewer_id
        candidate["reviewReason"] = reason.strip()
        candidate["activatedAt"] = now

        return candidate


    def _qbasr_review_audio_valid(row):
        """
        Check stored audio integrity without granting approval.
        """

        from external_human_readings import validate_audio

        if row.get("recordingCreditEligible") is not False:
            return False

        try:
            candidate = _qbasr_review_candidate(
                row,
                "integrity_check_only"
            )

            # Private administrator playback validation only.
            # Do not persist the simulated eligibility.
            candidate["adminGameplayDisabled"] = False
            return bool(validate_audio(candidate))

        except (KeyError, TypeError, ValueError):
            return False


    @app.route("/admin/qbasr-recording-reviews", methods=["GET"])
    def get_qbasr_recording_reviews():

        _require_recording_reviewer()

        status = request.args.get("status", "pending")

        if status not in ("pending", "approved", "rejected"):
            abort(HTTPStatus.BAD_REQUEST)

        try:
            page = max(1, int(request.args.get("page", 1)))
            limit = min(50, max(1, int(request.args.get("limit", 20))))
        except (TypeError, ValueError):
            abort(HTTPStatus.BAD_REQUEST)

        collection = _qbasr_review_collection()

        query = {
            "dataset": "qbasr",
            "sourceType": "external_research_dataset",
            "reviewStatus": status,
            "recordingCreditEligible": False
        }

        total = collection.count_documents(query)

        rows = collection.find(
            query,
            {"audioBytes": 0}
        ).sort([
            ("createdAt", -1),
            ("sourceQuestionIndex", 1),
            ("sourceSpeakerIndex", 1)
        ]).skip(
            (page - 1) * limit
        ).limit(limit)

        results = []

        for row in rows:

            reading_id = str(row["_id"])
            verification = row.get("verification") or {}

            created_at = row.get("createdAt")

            # The audio endpoint independently validates the
            # complete WAV and its hash before serving it.
            audio_available = collection.count_documents({
                "_id": row["_id"],
                "audioBytes": {"$type": "binData"}
            }) == 1

            results.append({
                "batchId": "qbasr:" + reading_id,
                "questionId": str(row["questionId"]),
                "dataset": "qbasr",
                "sourceType": "external_research_dataset",
                "category": row.get("category"),
                "answer": row.get("answer"),
                "speakerIndex": row.get("sourceSpeakerIndex"),
                "referenceType": row.get("referenceType"),
                "difficulty": None,
                "submittedAt": (
                    created_at.isoformat()
                    if created_at else None
                ),
                "reviewStatus": status,
                "gameplayEligible": (
                row.get("gameplayEligible") is True
                and row.get("adminGameplayDisabled", False) is False
            ),
            "adminGameplayDisabled": (
                row.get("adminGameplayDisabled") is True
            ),
            "adminGameplayDisabledReason": (
                row.get("adminGameplayDisabledReason")
                if row.get("adminGameplayDisabled") is True
                else None
            ),
            "gameplayModerationAvailable": status == "approved",
            "gameplayReadingId": reading_id,
            "gameplaySourceType": "qbasr",
            "gameplayVerificationRegistered": status == "approved",
                "recordingCreditEligible": False,
                "sentenceCount": 1,
                "expectedSentenceCount": 1,
                "sentences": [{
                    "audioId": reading_id,
                    "audioSource": "qbasr",
                    "index": 0,
                    "reference": row.get("transcript", ""),
                    "duration": row.get("duration"),
                    "audioAvailable": audio_available,
                    "alignmentStatus": "asr_verified",
                    "alignmentAccuracy": None,
                    "fullWER": verification.get("fullWER"),
                    "maxSegmentWER": verification.get("maxSegmentWER"),
                    "segmentWERs": verification.get("segmentWERs", [])
                }]
            })

        return {
            "results": results,
            "page": page,
            "limit": limit,
            "total": total
        }


    @app.route("/admin/qbasr-recordings/<reading_id>/audio", methods=["GET"])
    def get_qbasr_review_audio(reading_id):

        from io import BytesIO
        from flask import send_file

        _require_recording_reviewer()

        if not re.fullmatch(r"[0-9a-f]{64}", reading_id):
            abort(HTTPStatus.BAD_REQUEST)

        row = _qbasr_review_collection().find_one({
            "_id": reading_id,
            "dataset": "qbasr",
            "sourceType": "external_research_dataset",
            "recordingCreditEligible": False,
            "reviewStatus": {
                "$in": ["pending", "approved", "rejected"]
            }
        })

        if not row:
            abort(HTTPStatus.NOT_FOUND)

        if not _qbasr_review_audio_valid(row):
            abort(HTTPStatus.CONFLICT)

        response = send_file(
            BytesIO(bytes(row["audioBytes"])),
            mimetype="audio/wav",
            conditional=False
        )

        response.headers["Cache-Control"] = "private, no-store"

        return response


    @app.route("/admin/qbasr-recording-reviews/<reading_id>", methods=["POST"])
    def review_qbasr_recording(reading_id):

        from external_human_readings import (
            eligibility_query,
            validate_audio
        )

        reviewer_id = _require_recording_reviewer()

        if not re.fullmatch(r"[0-9a-f]{64}", reading_id):
            abort(HTTPStatus.BAD_REQUEST)

        payload = request.get_json(silent=True)

        if not isinstance(payload, dict):
            abort(HTTPStatus.BAD_REQUEST)

        decision = payload.get("decision")
        reason = payload.get("reason", "")

        if decision not in ("approved", "rejected"):
            abort(HTTPStatus.BAD_REQUEST)

        if not isinstance(reason, str) or len(reason) > 2000:
            abort(HTTPStatus.BAD_REQUEST)

        if decision == "approved":
            if payload.get("manualListeningConfirmed") is not True:
                return {
                    "error": "Confirm that you listened to the complete recording."
                }, HTTPStatus.BAD_REQUEST

        collection = _qbasr_review_collection()

        with collection.database.client.start_session() as session:

            with session.start_transaction():

                row = collection.find_one({
                    "_id": reading_id,
                    "dataset": "qbasr",
                    "sourceType": "external_research_dataset"
                }, session=session)

                if row is None:
                    abort(HTTPStatus.NOT_FOUND)

                if (
                    row.get("reviewStatus") != "pending"
                    or row.get("importStatus") != "staged"
                    or row.get("gameplayEligible") is not False
                    or row.get("recordingCreditEligible") is not False
                ):
                    return {
                        "error": "Recording is not pending review."
                    }, HTTPStatus.CONFLICT

                now = datetime.utcnow()

                if decision == "approved":

                    candidate = _qbasr_review_candidate(
                        row,
                        reviewer_id,
                        reason
                    )

                    if not validate_audio(candidate):
                        return {
                            "error": "Audio integrity or reuse authorization validation failed."
                        }, HTTPStatus.CONFLICT

                    # All approved narrators must agree on the
                    # same canonical question and answer.

                    from copy import deepcopy

                    reference_query = eligibility_query()

                    reference_query.pop("gameplayEligible", None)
                    reference_query.pop("adminGameplayDisabled", None)

                    reference_query["questionId"] = row["questionId"]

                    references = list(collection.find(
                        reference_query,
                        session=session
                    ))

                    def valid_canonical_reference(reference):

                        proposed = deepcopy(reference)

                        if reference.get("adminGameplayDisabled") is True:
                            proposed["gameplayEligible"] = True
                            proposed["adminGameplayDisabled"] = False

                        return (
                            validate_audio(proposed)
                            and proposed.get("transcriptHash")
                                == row.get("transcriptHash")
                            and proposed.get("answerHash")
                                == row.get("answerHash")
                            and proposed.get("category")
                                == row.get("category")
                        )

                    if not references or any(
                        not valid_canonical_reference(reference)
                        for reference in references
                    ):
                        return {
                            "error": "Canonical question reference is missing or inconsistent."
                        }, HTTPStatus.CONFLICT

                    updates = {
                        "reviewStatus": "approved",
                        "importStatus": "active",
                        "gameplayEligible": True,
                        "recordingCreditEligible": False,
                        "manualReview": candidate["manualReview"],
                        "verification.manualAudioValidated": True,
                        "activatedAt": now,
                        "reviewedAt": now,
                        "reviewedBy": reviewer_id,
                        "reviewReason": reason.strip()
                    }

                else:

                    updates = {
                        "reviewStatus": "rejected",
                        "importStatus": "rejected",
                        "gameplayEligible": False,
                        "recordingCreditEligible": False,
                        "manualReview": {
                            "status": "rejected",
                            "validated_at": now.isoformat() + "Z",
                            "method": "manual_review"
                        },
                        "verification.manualAudioValidated": False,
                        "reviewedAt": now,
                        "reviewedBy": reviewer_id,
                        "reviewReason": reason.strip()
                    }

                result = collection.update_one(
                    {
                        "_id": reading_id,
                        "reviewStatus": "pending",
                        "importStatus": "staged",
                        "gameplayEligible": False,
                        "recordingCreditEligible": False,
                        "audioHash": row["audioHash"],
                        "transcriptHash": row["transcriptHash"],
                        "answerHash": row["answerHash"]
                    },
                    {"$set": updates},
                    session=session
                )

                if result.modified_count != 1:
                    abort(HTTPStatus.CONFLICT)

        return {
            "batchId": "qbasr:" + reading_id,
            "reviewStatus": decision,
            "gameplayEligible": decision == "approved",
            "updatedRecordings": 1,
            "recordingPointsAwarded": 0
        }




    def _validate_participant_restoration(reading):

        import hashlib
        from external_human_readings import text_hash

        if reading.get("schemaVersion") != 1:
            return False

        if reading.get("reviewStatus") != "approved":
            return False

        if reading.get("reuseConsentConfirmed") is not True:
            return False

        verification = reading.get("verification") or {}

        if (
            verification.get("transcriptMatched") is not True
            or verification.get("completeRecording") is not True
        ):
            return False

        contributor = reading.get("contributorId")

        if contributor is None:
            return False

        profile = qtpm.users.find_one(
            {"_id": contributor},
            {"consented": 1, "permLevel": 1}
        )

        if (
            not profile
            or profile.get("consented") is not True
            or profile.get("permLevel") == "banned"
        ):
            return False

        from jeopardy_question_bank import (
            is_jeopardy_question_id
        )

        qid = reading.get("questionId")

        if reading.get("dataset") == "jeopardy":

            from jeopardy_recording import (
                get_recording_question
            )

            if not is_jeopardy_question_id(qid):
                return False

            if str(reading.get("historicalQuestionId")) != str(qid):
                return False

            question = get_recording_question(qid)

        else:

            if is_jeopardy_question_id(qid):
                return False

            question = qtpm.rec_questions.find_one({
                "qb_id": qid,
                "dataset": reading.get("dataset")
            })

        if not question:
            return False

        if (
            text_hash(question.get("transcript"))
                != reading.get("transcriptHash")
            or text_hash(question.get("answer"))
                != reading.get("answerHash")
        ):
            return False

        audio_ids = reading.get("audioIds")
        hashes = reading.get("audioHashes")

        if (
            not isinstance(audio_ids, list)
            or not audio_ids
            or not all(isinstance(a, str) for a in audio_ids)
            or len(audio_ids) != len(set(audio_ids))
            or not isinstance(hashes, list)
            or len(hashes) != len(audio_ids)
        ):
            return False

        from human_reading_verifier import reference_segments

        try:
            expected = len(reference_segments(question))
        except (TypeError, ValueError):
            return False

        if len(audio_ids) != expected:
            return False

        for index, (aid, expected_hash) in enumerate(
            zip(audio_ids, hashes)
        ):

            if (
                not isinstance(expected_hash, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
            ):
                return False

            recording = qtpm.audio.find_one({
                "_id": aid,
                "recType": "normal",
                "userId": contributor,
                "reviewStatus": "approved",
                "source": {"$nin": ["audita", "qanta"]}
            })

            if not recording:
                return False

            if (
                type(recording.get("tokenizationId")) is not int
                or recording["tokenizationId"] != index
                or str(recording.get("qb_id"))
                    != str(reading.get("historicalQuestionId"))
                or str(recording.get("batchUUID") or recording["_id"])
                    != str(reading.get("batchId"))
            ):
                return False

            if not audio_exists(qtpm.fs, aid):
                return False

            try:

                raw_audio = read_audio(
                    qtpm.fs,
                    aid,
                    max_bytes=32 * 1024 * 1024
                )

                if not raw_audio:
                    return False

                actual_hash = hashlib.sha256(
                    raw_audio
                ).hexdigest()

            except Exception:
                return False

            if actual_hash != expected_hash:
                return False

        return True


    def _validate_external_restoration(row):

        from copy import deepcopy
        from external_human_readings import (
            eligibility_query,
            validate_audio
        )

        candidate = deepcopy(row)

        candidate["gameplayEligible"] = True
        candidate["adminGameplayDisabled"] = False

        if not validate_audio(candidate):
            return False

        if (
            not isinstance(candidate.get("category"), str)
            or not candidate["category"].strip()
        ):
            return False

        reference_query = eligibility_query()

        reference_query.pop("gameplayEligible", None)
        reference_query.pop("adminGameplayDisabled", None)

        reference_query["questionId"] = row["questionId"]
        reference_query["_id"] = {"$ne": row["_id"]}

        references = qtpm.database[
            "ExternalHumanReadings"
        ].find(reference_query)

        for reference in references:

            proposed = deepcopy(reference)

            if reference.get("adminGameplayDisabled") is True:
                proposed["gameplayEligible"] = True
                proposed["adminGameplayDisabled"] = False

            if not validate_audio(proposed):
                return False

            if any(
                reference.get(field) != row.get(field)
                for field in [
                    "transcriptHash",
                    "answerHash",
                    "category"
                ]
            ):
                return False

        # Restoration remains possible when all other
        # narrators of this question are disabled.
        return True



    def _moderate_unverified_submission(job_id, action, reason, reviewer_id):

        import hashlib
        import json

        from human_reading_verifier import (
            reference_segments,
            text_hash
        )

        queue = qtpm.database["HumanReadingVerificationQueue"]
        verified = qtpm.database["VerifiedHumanReadings"]

        def transaction_callback(session):

            job = queue.find_one(
                {"_id": job_id},
                session=session
            )

            if not job:
                abort(HTTPStatus.NOT_FOUND)

            if (
                job.get("schemaVersion") != 1
                or job.get("dataset") not in (
                    "audita", "qanta", "jeopardy"
                )
            ):
                abort(HTTPStatus.CONFLICT)

            audio_ids = job.get("audioIds")

            if (
                not isinstance(audio_ids, list)
                or not audio_ids
                or not all(isinstance(a, str) for a in audio_ids)
                or len(audio_ids) != len(set(audio_ids))
            ):
                abort(HTTPStatus.CONFLICT)

            expected_id = hashlib.sha256(
                json.dumps(
                    [str(job["questionId"]), audio_ids],
                    separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()

            if expected_id != job_id:
                abort(HTTPStatus.CONFLICT)

            registered = verified.find_one({
                "contributorId": job["contributorId"],
                "batchId": job["batchId"],
                "audioIds": audio_ids,
                "dataset": job["dataset"]
            }, session=session)

            if registered and not (
                registered.get("reviewRejected") is True
                and registered.get("gameplayEligible") is False
                and registered.get("reviewStatus") == "rejected"
            ):

                return {
                    "error": (
                        "This submission has completed verification. "
                        "Refresh the review page before moderating it."
                    )
                }, HTTPStatus.CONFLICT

            audio_query = {
                "_id": {"$in": audio_ids},
                "userId": job["contributorId"],
                "qb_id": job["questionId"],
                "reviewStatus": "approved",
                "recType": "normal",
                "source": {"$nin": ["audita", "qanta"]}
            }

            recordings = list(
                qtpm.audio.find(
                    audio_query,
                    session=session
                )
            )

            if len(recordings) != len(audio_ids):
                abort(HTTPStatus.CONFLICT)

            by_id = {
                doc["_id"]: doc
                for doc in recordings
            }

            for index, aid in enumerate(audio_ids):

                doc = by_id[aid]

                if (
                    type(doc.get("tokenizationId")) is not int
                    or doc["tokenizationId"] != index
                    or str(doc.get("batchUUID") or doc["_id"])
                        != job["batchId"]
                ):
                    abort(HTTPStatus.CONFLICT)

            flags = [
                doc.get("adminGameplayDisabled", False)
                for doc in recordings
            ]

            if not all(type(flag) is bool for flag in flags):
                abort(HTTPStatus.CONFLICT)

            if len(set(flags)) != 1:
                abort(HTTPStatus.CONFLICT)

            disabled = flags[0]

            if action == "disable" and disabled:
                abort(HTTPStatus.CONFLICT)

            if action == "restore" and not disabled:
                abort(HTTPStatus.CONFLICT)

            if action == "restore":

                profile = qtpm.users.find_one(
                    {"_id": job["contributorId"]},
                    {"consented": 1, "permLevel": 1},
                    session=session
                )

                if (
                    not profile
                    or profile.get("consented") is not True
                    or profile.get("permLevel") == "banned"
                ):
                    abort(HTTPStatus.CONFLICT)

                from jeopardy_question_bank import (
                    is_jeopardy_question_id
                )

                qid = job["questionId"]

                if job["dataset"] == "jeopardy":

                    from jeopardy_recording import (
                        get_recording_question
                    )

                    if not is_jeopardy_question_id(qid):
                        abort(HTTPStatus.CONFLICT)

                    question = get_recording_question(qid)

                else:

                    if is_jeopardy_question_id(qid):
                        abort(HTTPStatus.CONFLICT)

                    question = qtpm.rec_questions.find_one({
                        "qb_id": qid,
                        "dataset": job["dataset"]
                    }, session=session)

                if not question:
                    abort(HTTPStatus.CONFLICT)

                if (
                    text_hash(question.get("transcript"))
                        != job.get("transcriptHash")
                    or text_hash(question.get("answer"))
                        != job.get("answerHash")
                ):
                    abort(HTTPStatus.CONFLICT)

                try:
                    references = reference_segments(question)
                except (TypeError, ValueError):
                    abort(HTTPStatus.CONFLICT)

                if (
                    len(references) != len(audio_ids)
                    or len(references) != job.get("expectedSegments")
                ):
                    abort(HTTPStatus.CONFLICT)

                if not all(
                    audio_exists(qtpm.fs, aid)
                    for aid in audio_ids
                ):
                    abort(HTTPStatus.CONFLICT)

            now = datetime.utcnow()
            target_disabled = action == "disable"

            event = {
                "action": action,
                "reviewedBy": reviewer_id,
                "reviewedAt": now,
                "reason": reason
            }

            queue_updates = {
                "status": (
                    "admin_blocked"
                    if target_disabled
                    else "pending"
                ),
                "adminGameplayDisabled": target_disabled,
                "gameplayEligible": False,
                "updatedAt": now,
                "gameplayModeratedAt": now,
                "gameplayModeratedBy": reviewer_id,
                "gameplayModerationReason": reason
            }

            if not target_disabled:
                queue_updates["attempts"] = 0

            # Write the queue document first. The verification
            # worker also writes this document transactionally.
            # This invalidates any in-flight verification lease.
            result = queue.update_one(
                {"_id": job_id},
                {
                    "$set": queue_updates,
                    "$unset": {
                        "leaseToken": "",
                        "leaseExpiresAt": "",
                        "nextAttemptAt": "",
                        "completedAt": "",
                        "failureReason": ""
                    },
                    "$push": {
                        "gameplayModerationHistory": event
                    }
                },
                session=session
            )

            if result.matched_count != 1:
                abort(HTTPStatus.CONFLICT)

            audio_updates = {
                "adminGameplayDisabled": target_disabled,
                "gameplayModeratedAt": now,
                "gameplayModeratedBy": reviewer_id,
                "gameplayModerationReason": reason
            }

            if target_disabled:
                audio_updates["adminGameplayDisabledReason"] = reason

            result = qtpm.audio.update_many(
                audio_query,
                {
                    "$set": audio_updates,
                    "$push": {
                        "gameplayModerationHistory": event
                    }
                },
                session=session
            )

            if result.matched_count != len(audio_ids):
                abort(HTTPStatus.CONFLICT)

            if registered is not None:

                registry_result = verified.update_one(
                    {
                        "_id": registered["_id"],
                        "reviewRejected": True,
                        "reviewStatus": "rejected",
                        "gameplayEligible": False
                    },
                    {
                        "$set": {
                            "adminGameplayDisabled": target_disabled,
                            "gameplayEligible": False,
                            "gameplayModeratedAt": now,
                            "gameplayModeratedBy": reviewer_id,
                            "gameplayModerationReason": reason
                        },
                        "$push": {
                            "gameplayModerationHistory": event
                        }
                    },
                    session=session
                )

                if registry_result.matched_count != 1:
                    abort(HTTPStatus.CONFLICT)

            return {
                "readingId": job_id,
                "sourceType": "participant_batch",
                "reviewStatus": "approved",
                "gameplayEligible": False,
                "adminGameplayDisabled": target_disabled,
                "verificationQueued": not target_disabled,
                "action": action,
                "recordingPointsChanged": 0
            }

        with queue.database.client.start_session() as session:

            return session.with_transaction(
                transaction_callback
            )



    @app.route(
        "/admin/human-recordings/<source_type>/<reading_id>/gameplay",
        methods=["POST"]
    )
    def moderate_human_recording(source_type, reading_id):

        reviewer_id = _require_recording_reviewer()

        if source_type not in (
            "participant",
            "participant_batch",
            "qbasr",
            "jeopardy"
        ):
            abort(HTTPStatus.BAD_REQUEST)

        if not re.fullmatch(r"[0-9a-f]{64}", reading_id):
            abort(HTTPStatus.BAD_REQUEST)

        payload = request.get_json(silent=True)

        if not isinstance(payload, dict):
            abort(HTTPStatus.BAD_REQUEST)

        action = payload.get("action")
        reason = payload.get("reason", "")

        if action not in ("disable", "restore"):
            abort(HTTPStatus.BAD_REQUEST)

        if not isinstance(reason, str) or len(reason) > 2000:
            abort(HTTPStatus.BAD_REQUEST)

        reason = reason.strip()

        if action == "disable" and not reason:
            return {
                "error": "Provide a reason for removing this recording."
            }, HTTPStatus.BAD_REQUEST

        if source_type == "jeopardy":

            import jeopardy_admin_reviews as reviews

            try:

                return reviews.moderate(
                    reading_id,
                    action,
                    reason,
                    reviewer_id
                )

            except reviews.ReviewConflict as exc:

                return {"error": str(exc)}, HTTPStatus.CONFLICT

            except KeyError:

                abort(HTTPStatus.NOT_FOUND)

            except (TypeError, ValueError) as exc:

                return {"error": str(exc)}, HTTPStatus.BAD_REQUEST

            except (OSError, RuntimeError, EOFError):

                return {
                    "error": "Jeopardy moderation could not be completed."
                }, HTTPStatus.CONFLICT

        if source_type == "participant_batch":

            return _moderate_unverified_submission(
                reading_id,
                action,
                reason,
                reviewer_id
            )

        collection_name = (
            "ExternalHumanReadings"
            if source_type == "qbasr"
            else "VerifiedHumanReadings"
        )

        collection = qtpm.database[collection_name]

        query = {
            "_id": reading_id,
            "reviewStatus": "approved"
        }

        if source_type == "qbasr":
            query["dataset"] = "qbasr"
            query["recordingCreditEligible"] = False
        else:
            # Review rejection cannot be bypassed through
            # independent gameplay moderation.
            query["reviewRejected"] = {"$ne": True}

        row = collection.find_one(query)

        if row is None:
            abort(HTTPStatus.NOT_FOUND)

        disabled = row.get("adminGameplayDisabled", False)

        if type(disabled) is not bool:
            abort(HTTPStatus.CONFLICT)

        if action == "disable":

            if disabled:
                return {
                    "error": "Recording is already administratively disabled."
                }, HTTPStatus.CONFLICT

            target_disabled = True
            target_eligible = False

        else:

            if not disabled:
                return {
                    "error": "Recording is not administratively disabled."
                }, HTTPStatus.CONFLICT

            valid = (
                _validate_external_restoration(row)
                if source_type == "qbasr"
                else _validate_participant_restoration(row)
            )

            if not valid:
                return {
                    "error": (
                        "Restoration failed. Audio integrity, "
                        "reference consistency, consent, or "
                        "verification requirements are not satisfied."
                    )
                }, HTTPStatus.CONFLICT

            target_disabled = False
            target_eligible = True

        now = datetime.utcnow()

        event = {
            "action": action,
            "reviewedBy": reviewer_id,
            "reviewedAt": now,
            "reason": reason
        }

        updates = {
            "adminGameplayDisabled": target_disabled,
            "gameplayEligible": target_eligible,
            "gameplayModeratedAt": now,
            "gameplayModeratedBy": reviewer_id,
            "gameplayModerationReason": reason
        }

        if action == "disable":

            updates["adminGameplayDisabledAt"] = now
            updates["adminGameplayDisabledBy"] = reviewer_id
            updates["adminGameplayDisabledReason"] = reason

        else:

            updates["gameplayRestoredAt"] = now
            updates["gameplayRestoredBy"] = reviewer_id

        # Compare the observed state to prevent stale requests
        # from overwriting a newer moderation decision.

        guarded_query = {
            **query,
            "adminGameplayDisabled": (
                True if disabled else {"$ne": True}
            ),
            "gameplayEligible": row.get("gameplayEligible"),
            "transcriptHash": row.get("transcriptHash"),
            "answerHash": row.get("answerHash")
        }

        if "gameplayModeratedAt" in row:
            guarded_query["gameplayModeratedAt"] = row["gameplayModeratedAt"]
        else:
            guarded_query["gameplayModeratedAt"] = {"$exists": False}

        if source_type == "qbasr":

            guarded_query["audioHash"] = row["audioHash"]
            guarded_query["importStatus"] = row["importStatus"]

        else:

            guarded_query["audioIds"] = row["audioIds"]
            guarded_query["audioHashes"] = row["audioHashes"]

        result = collection.update_one(
            guarded_query,
            {
                "$set": updates,
                "$push": {
                    "gameplayModerationHistory": event
                }
            }
        )

        if result.modified_count != 1:
            abort(HTTPStatus.CONFLICT)

        return {
            "readingId": reading_id,
            "sourceType": source_type,
            "reviewStatus": "approved",
            "gameplayEligible": target_eligible,
            "adminGameplayDisabled": target_disabled,
            "action": action,
            "recordingPointsChanged": 0
        }


    # JEOPARDY_ADMIN_REVIEW_V1

    @app.route("/admin/jeopardy-recording-reviews", methods=["GET"])
    def get_jeopardy_recording_reviews():

        import jeopardy_admin_reviews as reviews

        _require_recording_reviewer()

        status = request.args.get("status", "pending")

        if status not in ("pending", "approved", "rejected"):
            abort(HTTPStatus.BAD_REQUEST)

        try:

            page = max(1, int(request.args.get("page", 1)))

            limit = min(
                50,
                max(1, int(request.args.get("limit", 20)))
            )

            return reviews.list_reviews(
                status=status,
                page=page,
                limit=limit
            )

        except reviews.ReviewConflict as exc:

            return {"error": str(exc)}, HTTPStatus.CONFLICT

        except (TypeError, ValueError):

            abort(HTTPStatus.BAD_REQUEST)


    @app.route(
        "/admin/jeopardy-recordings/<reading_id>/audio",
        methods=["GET"]
    )
    def get_jeopardy_review_audio(reading_id):

        from io import BytesIO
        from flask import send_file

        import jeopardy_admin_reviews as reviews

        _require_recording_reviewer()

        if not reviews.validate_reading_id(reading_id):
            abort(HTTPStatus.BAD_REQUEST)

        try:

            raw = reviews.get_review_audio(reading_id)

        except (OSError, ValueError, RuntimeError, EOFError):

            abort(HTTPStatus.CONFLICT)

        if raw is None:
            abort(HTTPStatus.NOT_FOUND)

        response = send_file(
            BytesIO(raw),
            mimetype="audio/wav",
            conditional=False
        )

        response.headers["Cache-Control"] = "private, no-store"

        return response


    @app.route(
        "/admin/jeopardy-recording-reviews/<reading_id>",
        methods=["POST"]
    )
    def review_jeopardy_recording(reading_id):

        import jeopardy_admin_reviews as reviews

        reviewer_id = _require_recording_reviewer()

        if not reviews.validate_reading_id(reading_id):
            abort(HTTPStatus.BAD_REQUEST)

        payload = request.get_json(silent=True)

        if not isinstance(payload, dict):
            abort(HTTPStatus.BAD_REQUEST)

        try:

            return reviews.decide(
                reading_id=reading_id,
                decision=payload.get("decision"),
                reason=payload.get("reason", ""),
                reviewer_id=reviewer_id,
                manual_listening_confirmed=payload.get(
                    "manualListeningConfirmed"
                ),
                question_suitability_confirmed=payload.get(
                    "questionSuitabilityConfirmed"
                ),
                warning_override_confirmed=payload.get(
                    "warningOverrideConfirmed"
                ),
                warning_override_reason=payload.get(
                    "warningOverrideReason", ""
                ),
                presentation_override_confirmed=payload.get(
                    "presentationOverrideConfirmed"
                ),
                additional_narration=payload.get(
                    "additionalNarration", ""
                )
            )

        except reviews.ReviewConflict as exc:

            return {"error": str(exc)}, HTTPStatus.CONFLICT

        except KeyError:

            abort(HTTPStatus.NOT_FOUND)

        except (TypeError, ValueError) as exc:

            return {"error": str(exc)}, HTTPStatus.BAD_REQUEST

        except (OSError, RuntimeError, EOFError):

            return {
                "error": "Recording review could not be safely saved."
            }, HTTPStatus.CONFLICT


    @app.route("/admin/unified-recording-reviews", methods=["GET"])
    def get_unified_recording_reviews():

        from flask import current_app

        _require_recording_reviewer()

        status = request.args.get("status", "pending")

        if status not in ("pending", "approved", "rejected"):
            abort(HTTPStatus.BAD_REQUEST)

        try:
            page = max(1, int(request.args.get("page", 1)))
            limit = min(50, max(1, int(request.args.get("limit", 20))))
        except (TypeError, ValueError):
            abort(HTTPStatus.BAD_REQUEST)

        offset = (page - 1) * limit

        headers = {}

        authorization = request.headers.get("Authorization")

        if authorization:
            headers["Authorization"] = authorization

        def get_source_page(handler, source_page):

            with current_app.test_request_context(
                query_string={
                    "status": status,
                    "page": source_page,
                    "limit": 50
                },
                headers=headers
            ):
                result = handler()

            return result

        # Keep a stable source order and paginate across both
        # sources without loading every historical submission.

        participant_first = get_source_page(
            get_recording_reviews,
            1
        )

        external_first = get_source_page(
            get_qbasr_recording_reviews,
            1
        )

        jeopardy_first = get_source_page(
            get_jeopardy_recording_reviews,
            1
        )

        if not isinstance(jeopardy_first, dict):
            return jeopardy_first

        participant_total = participant_first["total"]
        external_total = external_first["total"]
        jeopardy_total = jeopardy_first["total"]

        def get_slice(handler, first, start, count):

            if count <= 0:
                return []

            rows = []
            current_offset = start

            while len(rows) < count:

                source_page = current_offset // 50 + 1
                local_offset = current_offset % 50

                result = (
                    first if source_page == 1
                    else get_source_page(handler, source_page)
                )

                available = result["results"][local_offset:]

                if not available:
                    break

                selected = available[:count - len(rows)]

                rows.extend(selected)
                current_offset += len(selected)

                if len(result["results"]) < 50:
                    break

            return rows

        from local_question_storage import list_batches, local_review_cards

        local_rows = list_batches(status)
        local_total = len(local_rows)

        results = local_review_cards(
            status,
            local_rows[offset:offset + limit],
            qtpm.database
        )

        offset = max(0, offset - local_total)

        if len(results) < limit and offset < participant_total:

            participant_count = min(
                limit - len(results),
                participant_total - offset
            )

            results.extend(
                get_slice(
                    get_recording_reviews,
                    participant_first,
                    offset,
                    participant_count
                )
            )

        remaining = limit - len(results)

        if remaining > 0:

            external_offset = max(
                0,
                offset - participant_total
            )

            if external_offset < external_total:

                results.extend(
                    get_slice(
                        get_qbasr_recording_reviews,
                        external_first,
                        external_offset,
                        min(
                            remaining,
                            external_total - external_offset
                        )
                    )
                )

        remaining = limit - len(results)

        if remaining > 0:

            jeopardy_offset = max(
                0,
                offset - participant_total - external_total
            )

            if jeopardy_offset < jeopardy_total:

                results.extend(
                    get_slice(
                        get_jeopardy_recording_reviews,
                        jeopardy_first,
                        jeopardy_offset,
                        remaining
                    )
                )

        return {
            "results": results,
            "page": page,
            "limit": limit,
            "total": (
                local_total + participant_total
                + external_total
                + jeopardy_total
            ),
            "sourceCounts": {
                "participant": local_total + participant_total,
                "qbasr": external_total,
                "jeopardy": jeopardy_total
            }
        }



    @app.get("/admin/local-recording-reviews")
    def local_recording_reviews():
        _require_recording_reviewer()
        from local_question_storage import list_batches

        status = request.args.get("status", "pending")
        if status not in ("pending", "approved", "rejected"):
            abort(HTTPStatus.BAD_REQUEST)

        results = list_batches(status)

        return {
            "results": [
                {k: v for k, v in row.items()
                 if k not in ("userId", "reviewedBy")}
                for row in results
            ],
            "total": len(results)
        }


    @app.get("/admin/local-recording-reviews/<batch_id>/audio/<int:index>")
    def local_recording_audio(batch_id, index):
        _require_recording_reviewer()
        from flask import send_file
        from local_question_storage import ROOT, read_batch

        try:
            data = read_batch(batch_id)
        except FileNotFoundError:
            abort(HTTPStatus.NOT_FOUND)

        if not 0 <= index < data["sentenceCount"]:
            abort(HTTPStatus.NOT_FOUND)

        path = ROOT / batch_id / f"{index}.wav"

        if not path.is_file():
            abort(HTTPStatus.NOT_FOUND)

        response = send_file(path, mimetype="audio/wav")
        response.headers["Cache-Control"] = "no-store"
        return response


    @app.post("/admin/local-recording-reviews/<batch_id>")
    def local_recording_decision(batch_id):
        reviewer = _require_recording_reviewer()
        from local_question_storage import review_batch

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            abort(HTTPStatus.BAD_REQUEST)

        reason = payload.get("reason", "")
        if not isinstance(reason, str) or len(reason) > 2000:
            abort(HTTPStatus.BAD_REQUEST)

        try:
            data = review_batch(
                batch_id,
                payload.get("decision"),
                reviewer,
                payload.get("previous"),
                reason
            )
        except FileNotFoundError:
            abort(HTTPStatus.NOT_FOUND)
        except ValueError:
            abort(HTTPStatus.BAD_REQUEST)
        except RuntimeError:
            abort(HTTPStatus.CONFLICT)


        with availability_lock:
            availability_cache["dirty"] = True

        return {"reviewStatus": data["reviewStatus"]}


    @app.get("/admin/recording-reviews")
    def get_recording_reviews():
        """List question recording batches for manual inspection."""
        _require_recording_reviewer()

        status = request.args.get("status", "pending")

        if status not in ("pending", "approved", "rejected"):
            abort(HTTPStatus.BAD_REQUEST)

        try:
            page = max(1, int(request.args.get("page", 1)))
            limit = min(50, max(1, int(request.args.get("limit", 20))))
        except (TypeError, ValueError):
            abort(HTTPStatus.BAD_REQUEST)

        query = {
            "recType": "normal",
            "reviewStatus": status,
            "userId": {"$exists": True, "$ne": None},
            "source": {"$nin": ["audita", "qanta"]}
        }


        from local_question_storage import linked_legacy_audio_ids

        query["_id"] = {"$nin": linked_legacy_audio_ids()}

        pipeline = [
            {"$match": query},
            {"$group": {
                "_id": {"$ifNull": ["$batchUUID", "$_id"]},
                "submittedAt": {"$max": "$submittedAt"},
                "questionId": {"$first": "$qb_id"},
                "userId": {"$first": "$userId"},
                "sentences": {"$sum": 1}
            }},
            {"$sort": {"submittedAt": -1, "_id": 1}},
            {"$facet": {
                "results": [
                    {"$skip": (page - 1) * limit},
                    {"$limit": limit}
                ],
                "total": [{"$count": "count"}]
            }}
        ]

        result = next(qtpm.audio.aggregate(pipeline), {})
        batches = result.get("results", [])
        total = result.get("total", [])
        results = []

        for batch in batches:
            batch_id = batch["_id"]
            qid = batch["questionId"]

            from jeopardy_question_bank import (
                is_jeopardy_question_id
            )

            if is_jeopardy_question_id(qid):

                from jeopardy_recording import (
                    get_recording_question
                )

                question = get_recording_question(qid)

                # Preserve dataset identification even if
                # recording authorization has been revoked.
                if question is None:
                    question = {"dataset": "jeopardy"}

            else:

                question = qtpm.rec_questions.find_one(
                    {"qb_id": qid}
                )

                if question is None:
                    question = qtpm.unrec_questions.find_one(
                        {"qb_id": qid}
                    )

            question = question or {}
            transcript = question.get("transcript") or ""
            tokenizations = question.get("tokenizations") or []

            recordings = list(qtpm.audio.find({
                **query,
                "qb_id": qid,
                "userId": batch["userId"],
                "$or": [
                    {"batchUUID": batch_id},
                    {"_id": batch_id}
                ]
            }).sort("tokenizationId", 1))

            sentences = []

            for recording in recordings:
                index = recording.get("tokenizationId", 0)
                reference = transcript

                if isinstance(index, int) and 0 <= index < len(tokenizations):
                    start, end = tokenizations[index]
                    reference = transcript[start:end]

                sentences.append({
                    "audioId": str(recording["_id"]),
                    "index": index,
                    "reference": reference,
                    "duration": recording.get("duration"),
                    "audioAvailable": audio_exists(qtpm.fs, recording["_id"]),
                    "alignmentStatus": recording.get(
                        "alignmentStatus", "unknown"
                    ),
                    "alignmentAccuracy": recording.get(
                        "alignmentAccuracy"
                    )
                })

            submitted_at = batch.get("submittedAt")

            verified_reading = None

            if status == "approved":

                ordered_audio_ids = [
                    sentence["audioId"]
                    for sentence in sentences
                ]

                candidates = list(
                    qtpm.database["VerifiedHumanReadings"].find(
                        {
                            "contributorId": batch["userId"],
                            "batchId": str(batch_id),
                            "audioIds": ordered_audio_ids,
                            "reviewStatus": "approved",
                            "dataset": question.get("dataset")
                        },
                        {
                            "_id": 1,
                            "gameplayEligible": 1,
                            "reuseConsentConfirmed": 1,
                            "adminGameplayDisabled": 1,
                            "adminGameplayDisabledReason": 1,
                            "verification": 1
                        }
                    ).limit(2)
                )

                if len(candidates) == 1:
                    verified_reading = candidates[0]

            verification_job = None

            if (
                status == "approved"
                and verified_reading is None
                and len(candidates) == 0
                and recordings
            ):

                import hashlib
                import json

                job_id = hashlib.sha256(
                    json.dumps(
                        [str(qid), ordered_audio_ids],
                        separators=(",", ":")
                    ).encode("utf-8")
                ).hexdigest()

                verification_job = qtpm.database[
                    "HumanReadingVerificationQueue"
                ].find_one({
                    "_id": job_id,
                    "schemaVersion": 1,
                    "questionId": qid,
                    "contributorId": batch["userId"],
                    "batchId": str(batch_id),
                    "dataset": question.get("dataset"),
                    "audioIds": ordered_audio_ids
                }, {
                    "_id": 1,
                    "status": 1,
                    "adminGameplayDisabled": 1,
                    "gameplayModerationReason": 1
                })

            reading = verified_reading or {}

            blocked_audio = next(
                (
                    recording
                    for recording in recordings
                    if recording.get("adminGameplayDisabled") is True
                ),
                None
            )

            disabled = (
                reading.get("adminGameplayDisabled") is True
                or blocked_audio is not None
                or (
                    verification_job is not None
                    and verification_job.get("adminGameplayDisabled") is True
                )
            )

            moderation_reason = (
                reading.get("adminGameplayDisabledReason")
                or (blocked_audio or {}).get(
                    "adminGameplayDisabledReason"
                )
                or (verification_job or {}).get(
                    "gameplayModerationReason"
                )
            )

            moderation_id = (
                str(verified_reading["_id"])
                if verified_reading is not None
                else str(verification_job["_id"])
                if verification_job is not None
                else None
            )

            review_revisions = [
                recording.get("reviewRevision")
                for recording in recordings
            ]

            revision_consistent = (
                bool(review_revisions)
                and all(
                    revision is None or isinstance(revision, str)
                    for revision in review_revisions
                )
                and all(
                    revision == review_revisions[0]
                    for revision in review_revisions
                )
            )

            results.append({
                "reviewRevision": (
                    review_revisions[0]
                    if revision_consistent else None
                ),
                "reviewReversalAvailable": revision_consistent,
                "batchId": str(batch_id),
                "questionId": str(qid),
                "dataset": question.get("dataset"),
                "category": (
                    question.get("originalCategory")
                    if question.get("dataset") == "jeopardy"
                    else question.get("category")
                ) or question.get("category"),
                "difficulty": question.get("recDifficulty"),
                "submittedAt": (
                    submitted_at.isoformat()
                    if submitted_at else None
                ),
                "reviewStatus": status,
                "gameplayEligible": (
                    status == "approved"
                    and reading.get("gameplayEligible") is True
                    and reading.get("reuseConsentConfirmed") is True
                    and reading.get("reviewRejected") is not True
                    and not disabled
                ),
                "adminGameplayDisabled": disabled,
                "adminGameplayDisabledReason": (
                    moderation_reason if disabled else None
                ),
                "gameplayModerationAvailable": (
                    status == "approved"
                    and moderation_id is not None
                    and reading.get("reviewRejected") is not True
                ),
                "gameplayReadingId": moderation_id,
                "gameplaySourceType": (
                    "participant"
                    if verified_reading is not None
                    else "participant_batch"
                ),
                "gameplayVerificationStatus": (
                    "registered"
                    if verified_reading is not None
                    else (verification_job or {}).get(
                        "status", "not_queued"
                    )
                ),
                "gameplayVerification": {
                    key: reading.get("verification", {}).get(key)
                    for key in (
                        "fullWER",
                        "segmentWERs",
                        "model",
                        "transcriptMatched",
                        "completeRecording"
                    )
                } if verified_reading is not None else None,
                "gameplayVerificationRegistered": (
                    verified_reading is not None
                ),
                "sentenceCount": len(sentences),
                "expectedSentenceCount": len(tokenizations) or 1,
                "sentences": sentences
            })

        return {
            "results": results,
            "page": page,
            "limit": limit,
            "total": total[0]["count"] if total else 0
        }

    @app.post("/admin/recording-reviews/<batch_id>")
    def review_recording_batch(batch_id):
        """Approve or reject a complete human recording submission."""
        reviewer_id = _require_recording_reviewer()

        payload = request.get_json(silent=True)

        if not isinstance(payload, dict):
            abort(HTTPStatus.BAD_REQUEST)

        decision = payload.get("decision")
        reason = payload.get("reason", "")

        if decision not in ("approved", "rejected"):
            abort(HTTPStatus.BAD_REQUEST)

        if not isinstance(reason, str) or len(reason) > 2000:
            abort(HTTPStatus.BAD_REQUEST)

        query = {
            "recType": "normal",
            "userId": {"$exists": True, "$ne": None},
            "source": {"$nin": ["audita", "qanta"]},
            "$or": [
                {"batchUUID": batch_id},
                {"_id": batch_id}
            ]
        }

        recordings = list(qtpm.audio.find(query))

        from local_question_storage import linked_legacy_audio_ids

        linked = set(linked_legacy_audio_ids())

        if any(row["_id"] in linked for row in recordings):
            return {
                "error": "Use the migrated local recording review."
            }, HTTPStatus.CONFLICT


        if not recordings:
            abort(HTTPStatus.NOT_FOUND)

        qids = {doc.get("qb_id") for doc in recordings}
        uids = {doc.get("userId") for doc in recordings}

        if len(qids) != 1 or len(uids) != 1:
            abort(HTTPStatus.CONFLICT)

        statuses = {
            doc.get("reviewStatus")
            for doc in recordings
        }

        if len(statuses) != 1:
            return {
                "error": "Batch contains inconsistent review statuses"
            }, HTTPStatus.CONFLICT

        previous_status = next(iter(statuses))

        if previous_status not in (
            "pending", "approved", "rejected"
        ):
            return {
                "error": "Invalid existing review status"
            }, HTTPStatus.CONFLICT

        if previous_status == decision:
            return {
                "error": "Batch already has this review status"
            }, HTTPStatus.CONFLICT

        is_reversal = previous_status in (
            "approved", "rejected"
        )

        if is_reversal and not reason.strip():
            return {
                "error": "A reason is required to reverse a review decision"
            }, HTTPStatus.BAD_REQUEST

        revisions = [
            doc.get("reviewRevision")
            for doc in recordings
        ]

        if any(
            revision is not None
            and not isinstance(revision, str)
            for revision in revisions
        ):
            abort(HTTPStatus.CONFLICT)

        if len(set(revisions)) != 1:
            return {
                "error": "Batch contains inconsistent review revisions"
            }, HTTPStatus.CONFLICT

        current_revision = revisions[0]

        if is_reversal or "expectedReviewStatus" in payload or "expectedReviewRevision" in payload:

            if (
                "expectedReviewStatus" not in payload
                or "expectedReviewRevision" not in payload
            ):
                return {
                    "error": "Refresh the review page before submitting a decision"
                }, HTTPStatus.CONFLICT

            if (
                payload["expectedReviewStatus"] != previous_status
                or payload["expectedReviewRevision"] != current_revision
            ):
                return {
                    "error": "The review decision has changed. Refresh the page and try again."
                }, HTTPStatus.CONFLICT

        qid = recordings[0]["qb_id"]

        if decision == "approved":

            from jeopardy_question_bank import (
                is_jeopardy_question_id
            )

            if is_jeopardy_question_id(qid):

                from jeopardy_recording import (
                    get_recording_question
                )

                question = get_recording_question(qid)

                if question is None:
                    return {
                        "error": (
                            "Jeopardy question is not authorized "
                            "for recording contributions"
                        )
                    }, HTTPStatus.CONFLICT

            else:

                question = qtpm.rec_questions.find_one(
                    {"qb_id": qid}
                )

                if question is None:
                    question = qtpm.unrec_questions.find_one(
                        {"qb_id": qid}
                    )

            if not question:
                return {
                    "error": "Reference question not found"
                }, HTTPStatus.CONFLICT

            expected = len(question.get("tokenizations") or []) or 1

            indices = [
                doc.get("tokenizationId", 0)
                for doc in recordings
            ]

            if (
                len(indices) != expected
                or any(type(index) is not int for index in indices)
                or set(indices) != set(range(expected))
            ):
                return {
                    "error": "Recording batch is incomplete or invalid"
                }, HTTPStatus.CONFLICT

            if not all(
                audio_exists(qtpm.fs, doc["_id"])
                for doc in recordings
            ):
                return {
                    "error": "One or more audio files are missing"
                }, HTTPStatus.CONFLICT

        audio_ids = [doc["_id"] for doc in recordings]
        contributor_id = recordings[0]["userId"]

        recording_credit = 0

        credited_recordings = [
            doc for doc in recordings
            if doc.get("recordingCreditAwarded") is True
        ]

        existing_credit = sum(
            doc.get("recordingScore", 0) or 0
            for doc in recordings
        )

        if previous_status == "approved":

            if (
                len(credited_recordings) != 1
                or existing_credit <= 0
                or credited_recordings[0].get("recordingScore") != existing_credit
                or not isinstance(
                    credited_recordings[0].get("recordingCreditAwardedAt"),
                    datetime
                )
            ):
                return {
                    "error": "Existing recording credit requires reconciliation"
                }, HTTPStatus.CONFLICT

        elif credited_recordings or existing_credit != 0:

            return {
                "error": "Unexpected existing recording credit"
            }, HTTPStatus.CONFLICT

        if decision == "approved":
            recording_credit = qtpm.calculate_recording_points(
                question.get("transcript", "")
            )

            if recording_credit <= 0:
                return {
                    "error": "Invalid reference transcript"
                }, HTTPStatus.CONFLICT

        # Commit the review decision and recording credit atomically.
        import uuid

        review_time = datetime.utcnow()
        review_revision = uuid.uuid4().hex

        revision_guards = [
            {
                "_id": doc["_id"],
                "reviewRevision": (
                    doc["reviewRevision"]
                    if "reviewRevision" in doc
                    else {"$exists": False}
                )
            }
            for doc in recordings
        ]

        review_event = {
            "reviewRevision": review_revision,
            "previousStatus": previous_status,
            "newStatus": decision,
            "reviewedAt": review_time,
            "reviewedBy": reviewer_id,
            "reason": reason.strip(),
            "creditChange": (
                recording_credit if decision == "approved"
                else -existing_credit
            )
        }

        with qtpm.audio.database.client.start_session() as session:
            with session.start_transaction():
                result = qtpm.audio.update_many(
                    {
                        "_id": {"$in": audio_ids},
                        "reviewStatus": previous_status,
                        "$or": revision_guards
                    },
                    {
                        "$set": {
                            "reviewStatus": decision,
                            "reviewedAt": review_time,
                            "reviewRevision": review_revision,
                            "reviewedBy": reviewer_id,
                            "reviewReason": reason.strip()
                        },
                        "$push": {
                            "reviewHistory": review_event
                        }
                    },
                    session=session
                )

                if result.modified_count != len(audio_ids):
                    abort(HTTPStatus.CONFLICT)

                if previous_status == "approved" and decision == "rejected":

                    ordered_audio_ids = [
                        doc["_id"]
                        for doc in sorted(
                            recordings,
                            key=lambda doc: doc.get("tokenizationId", 0)
                        )
                    ]

                    submission_filter = {
                        "contributorId": contributor_id,
                        "batchId": str(batch_id),
                        "audioIds": ordered_audio_ids
                    }

                    # Cancel verification and invalidate the worker lease.
                    qtpm.database[
                        "HumanReadingVerificationQueue"
                    ].update_many(
                        submission_filter,
                        {
                            "$set": {
                                "status": "cancelled",
                                "failureReason": "review_rejected",
                                "gameplayEligible": False,
                                "updatedAt": review_time,
                                "cancelledAt": review_time
                            },
                            "$unset": {
                                "leaseToken": "",
                                "leaseExpiresAt": "",
                                "nextAttemptAt": ""
                            },
                            "$push": {
                                "reviewHistory": review_event
                            }
                        },
                        session=session
                    )

                    # Disable only readings belonging to this submission.
                    # Preserve independent administrative restrictions.
                    qtpm.database[
                        "VerifiedHumanReadings"
                    ].update_many(
                        submission_filter,
                        {
                            "$set": {
                                "reviewRejected": True,
                                "reviewStatus": "rejected",
                                "gameplayEligible": False,
                                "reviewRejectedAt": review_time
                            },
                            "$push": {
                                "reviewEligibilityHistory": review_event
                            }
                        },
                        session=session
                    )

                    credit_record = credited_recordings[0]

                    qtpm.revoke_recording_credit(
                        contributor_id,
                        existing_credit,
                        credit_record["recordingCreditAwardedAt"],
                        session=session
                    )

                    qtpm.audio.update_many(
                        {"_id": {"$in": audio_ids}},
                        {
                            "$set": {
                                "recordingScore": 0,
                                "recordingCreditAwarded": False,
                                "recordingCreditRevokedAt": review_time
                            }
                        },
                        session=session
                    )

                if decision == "approved":
                    # Award credit once per submission, not per sentence.
                    credit_record = min(
                        recordings,
                        key=lambda doc: doc.get("tokenizationId", 0)
                    )

                    score_result = qtpm.audio.update_one(
                        {"_id": credit_record["_id"]},
                        {
                            "$set": {
                                "recordingScore": recording_credit,
                                "recordingCreditAwarded": True,
                                "recordingCreditAwardedAt": datetime.utcnow()
                            }
                        },
                        session=session
                    )

                    if score_result.matched_count != 1:
                        abort(HTTPStatus.CONFLICT)

                    qtpm.change_audio_leaderboard_entry(
                        {"_id": contributor_id},
                        recording_credit,
                        session=session
                    )

                    # Queue independent gameplay verification.
                    # This does not grant gameplay eligibility.
                    import hashlib
                    import json
                    import unicodedata

                    def verification_text_hash(value):
                        if not isinstance(value, str):
                            return None

                        value = unicodedata.normalize(
                            "NFKC", value
                        )

                        value = re.sub(
                            r"<[^>]+>", " ", value
                        )

                        value = " ".join(
                            re.findall(
                                r"\w+", value.casefold()
                            )
                        )

                        return hashlib.sha256(
                            value.encode("utf-8")
                        ).hexdigest()

                    ordered_recordings = sorted(
                        recordings,
                        key=lambda doc: doc.get(
                            "tokenizationId", 0
                        )
                    )

                    ordered_audio_ids = [
                        doc["_id"]
                        for doc in ordered_recordings
                    ]

                    verification_job_id = hashlib.sha256(
                        json.dumps(
                            [
                                str(qid),
                                [
                                    str(aid)
                                    for aid in ordered_audio_ids
                                ]
                            ],
                            separators=(",", ":")
                        ).encode("utf-8")
                    ).hexdigest()

                    verification_queue = qtpm.database[
                        "HumanReadingVerificationQueue"
                    ]

                    existing_job = verification_queue.find_one(
                        {"_id": verification_job_id},
                        session=session
                    )

                    if existing_job is not None:

                        if (
                            existing_job.get("contributorId")
                                != contributor_id
                            or existing_job.get("batchId")
                                != str(batch_id)
                            or existing_job.get("audioIds")
                                != ordered_audio_ids
                            or str(existing_job.get("questionId"))
                                != str(qid)
                            or existing_job.get("dataset")
                                != question.get("dataset")
                            or existing_job.get("schemaVersion") != 1
                        ):
                            abort(HTTPStatus.CONFLICT)

                    independently_disabled = (
                        any(
                            doc.get("adminGameplayDisabled") is True
                            for doc in recordings
                        )
                        or (
                            existing_job is not None
                            and existing_job.get(
                                "adminGameplayDisabled"
                            ) is True
                        )
                        or qtpm.database[
                            "VerifiedHumanReadings"
                        ].find_one(
                            {
                                "contributorId": contributor_id,
                                "batchId": str(batch_id),
                                "audioIds": ordered_audio_ids,
                                "adminGameplayDisabled": True
                            },
                            {"_id": 1},
                            session=session
                        ) is not None
                    )

                    if independently_disabled:

                        qtpm.audio.update_many(
                            {"_id": {"$in": ordered_audio_ids}},
                            {
                                "$set": {
                                    "adminGameplayDisabled": True
                                }
                            },
                            session=session
                        )

                    if (
                        previous_status == "rejected"
                        and existing_job is not None
                    ):

                        reset_result = verification_queue.update_one(
                            {
                                "_id": verification_job_id,
                                "contributorId": contributor_id,
                                "batchId": str(batch_id),
                                "audioIds": ordered_audio_ids
                            },
                            {
                                "$set": {
                                    "status": (
                                        "admin_blocked"
                                        if independently_disabled
                                        else "pending"
                                    ),
                                    "adminGameplayDisabled":
                                        independently_disabled,
                                    "attempts": 0,
                                    "updatedAt": review_time,
                                    "requeuedAt": review_time,
                                    "reviewRevision": review_revision,
                                    "gameplayEligible": False,
                                    "reuseConsentConfirmed": False,
                                    "transcriptHash": verification_text_hash(
                                        question.get("transcript")
                                    ),
                                    "answerHash": verification_text_hash(
                                        question.get("answer")
                                    ),
                                    "expectedSegments": expected
                                },
                                "$unset": {
                                    "leaseToken": "",
                                    "leaseExpiresAt": "",
                                    "nextAttemptAt": "",
                                    "startedAt": "",
                                    "completedAt": "",
                                    "cancelledAt": "",
                                    "failureReason": "",
                                    "readingId": "",
                                    "fullWER": "",
                                    "segmentWERs": "",
                                    "transcriptMatched": "",
                                    "completeRecording": "",
                                    "audioFingerprint": "",
                                    "registrationStatus": ""
                                },
                                "$push": {
                                    "reviewHistory": review_event
                                }
                            },
                            session=session
                        )

                        if reset_result.matched_count != 1:
                            abort(HTTPStatus.CONFLICT)

                    verification_queue.update_one(
                        {"_id": verification_job_id},
                        {
                            "$setOnInsert": {
                                "schemaVersion": 1,
                                "questionId": qid,
                                "dataset": question.get("dataset"),
                                "batchId": str(batch_id),
                                "contributorId": contributor_id,
                                "audioIds": ordered_audio_ids,

                                "transcriptHash": verification_text_hash(
                                    question.get("transcript")
                                ),

                                "answerHash": verification_text_hash(
                                    question.get("answer")
                                ),

                                "expectedSegments": expected,

                                "status": (
                                    "admin_blocked"
                                    if independently_disabled
                                    else "pending"
                                ),
                                "adminGameplayDisabled":
                                    independently_disabled,
                                "attempts": 0,
                                "createdAt": datetime.utcnow(),
                                "updatedAt": datetime.utcnow(),

                                "model": "faster-whisper-large-v3",

                                "gameplayEligible": False,
                                "reuseConsentConfirmed": False
                            }
                        },
                        upsert=True,
                        session=session
                    )

        return {
            "batchId": batch_id,
            "reviewStatus": decision,
            "updatedRecordings": len(audio_ids),
            "recordingPointsAwarded": recording_credit,
            "recordingPointsRevoked": (
                existing_credit if decision == "rejected" else 0
            ),
            "previousReviewStatus": previous_status
        }

    @app.get("/audio/<audio_id>")
    def get_audio_endpoint(audio_id):
        _require_recording_reviewer()

        return get_audio(audio_id)


    # Private, two-stage gameplay answer annotation.
    from pathlib import Path as AnnotationPath
    from flask import jsonify, send_file as annotation_send_file
    import json as annotation_json
    import os as annotation_os
    import tempfile as annotation_tempfile
    import fcntl as annotation_fcntl
    import re as annotation_re
    from contextlib import contextmanager

    annotation_root = (
        AnnotationPath(__file__).resolve().parent.parent
        / "runtime_storage/private_research/answer_recordings"
    )

    @contextmanager
    def _annotation_lock():
        fd = annotation_os.open(
            annotation_root / ".storage.lock",
            annotation_os.O_CREAT |
            annotation_os.O_RDWR |
            annotation_os.O_NOFOLLOW,
            0o600
        )
        try:
            annotation_fcntl.flock(fd, annotation_fcntl.LOCK_EX)
            yield
        finally:
            annotation_os.close(fd)

    def _annotation_paths(recording_id):
        if not annotation_re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", recording_id
        ):
            abort(HTTPStatus.BAD_REQUEST)

        return (
            annotation_root / "audio" / (recording_id + ".wav"),
            annotation_root / "metadata" / (recording_id + ".json"),
            annotation_root / "annotations" / (recording_id + ".json")
        )

    def _annotation_read(path):
        return annotation_json.loads(path.read_text())

    def _annotation_write(path, data):
        fd, temporary = annotation_tempfile.mkstemp(
            dir=path.parent, prefix=".annotation_"
        )
        try:
            with annotation_os.fdopen(fd, "w") as handle:
                annotation_json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                annotation_os.fsync(handle.fileno())
            annotation_os.replace(temporary, path)
        finally:
            if annotation_os.path.exists(temporary):
                annotation_os.unlink(temporary)

    def _annotation_response(data):
        response = jsonify(data)
        response.headers["Cache-Control"] = "no-store"
        return response

    def _annotation_recording(recording_id):
        audio, metadata, annotation = _annotation_paths(recording_id)

        if not audio.is_file() or not metadata.is_file():
            abort(HTTPStatus.NOT_FOUND)

        return audio, metadata, annotation

    def _annotation_text(value):
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return " ".join(
                _annotation_text(part) for part in value
            ).strip()
        if isinstance(value, dict):
            return _annotation_text(value.get("text"))
        return ""

    def _annotation_reference(metadata):
        qid = metadata.get("qid")

        projection = {
            "transcript": 1,
            "question": 1,
            "canonicalQuestion": 1,
            "answer": 1
        }

        question = qtpm.rec_questions.find_one(
            {"qb_id": qid}, projection
        )

        if not question:
            question = qtpm.unrec_questions.find_one(
                {"qb_id": qid}, projection
            )

        question = question or {}

        return (
            _annotation_text(
                question.get("canonicalQuestion")
                or question.get("transcript")
                or question.get("question")
            ),
            _annotation_text(question.get("answer"))
        )

    def _annotation_stage_two(recording_id, annotation):
        return {
            "id": recording_id,
            "stage": 2,
            "transcript": annotation["transcript"],
            "question": annotation["question"],
            "expectedAnswer": annotation["expectedAnswer"]
        }

    @app.route("/admin/answer-annotations/next", methods=["GET"])
    def next_answer_annotation():
        reviewer = _require_recording_reviewer()
        pending = None

        with _annotation_lock():
            for audio in sorted(
                (annotation_root / "audio").glob("*.wav")
            ):
                recording_id = audio.stem
                _, metadata, annotation = _annotation_paths(
                    recording_id
                )

                if not metadata.is_file() or audio.stat().st_size <= 44:
                    continue

                if annotation.is_file():
                    saved = _annotation_read(annotation)

                    if (
                        saved.get("reviewerId") == reviewer
                        and saved.get("stage") == 2
                    ):
                        return _annotation_response({
                            "item": _annotation_stage_two(
                                recording_id, saved
                            )
                        })
                elif pending is None:
                    pending = recording_id

            return _annotation_response({
                "item": (
                    {"id": pending, "stage": 1}
                    if pending else None
                )
            })

    @app.route(
        "/admin/answer-annotations/<recording_id>/audio",
        methods=["GET"]
    )
    def listen_answer_annotation(recording_id):
        _require_recording_reviewer()
        audio, _, _ = _annotation_recording(recording_id)

        response = annotation_send_file(
            audio, mimetype="audio/wav"
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route(
        "/admin/answer-annotations/<recording_id>/transcript",
        methods=["POST"]
    )
    def submit_answer_transcript(recording_id):
        reviewer = _require_recording_reviewer()
        data = request.get_json(silent=True) or {}
        transcript = data.get("transcript")

        if (
            not isinstance(transcript, str)
            or not transcript.strip()
            or len(transcript) > 10000
        ):
            abort(HTTPStatus.BAD_REQUEST)

        with _annotation_lock():
            _, metadata, annotation = _annotation_recording(
                recording_id
            )

            if annotation.exists():
                abort(HTTPStatus.CONFLICT)

            question, expected = _annotation_reference(
                _annotation_read(metadata)
            )

            saved = {
                "recordingId": recording_id,
                "reviewerId": reviewer,
                "stage": 2,
                "transcript": transcript.strip(),
                "question": question or "[Question unavailable]",
                "expectedAnswer": expected or "[Reference unavailable]",
                "referenceAvailable": bool(question and expected)
            }

            _annotation_write(annotation, saved)

            return _annotation_response({
                "item": _annotation_stage_two(recording_id, saved)
            })

    @app.route(
        "/admin/answer-annotations/<recording_id>/judgment",
        methods=["POST"]
    )
    def submit_answer_judgment(recording_id):
        reviewer = _require_recording_reviewer()
        data = request.get_json(silent=True) or {}
        judgment = data.get("judgment")

        if judgment not in ("correct", "incorrect", "uncertain"):
            abort(HTTPStatus.BAD_REQUEST)

        with _annotation_lock():
            _, _, annotation = _annotation_recording(recording_id)

            if not annotation.exists():
                abort(HTTPStatus.CONFLICT)

            saved = _annotation_read(annotation)

            if saved.get("reviewerId") != reviewer:
                abort(HTTPStatus.FORBIDDEN)

            if saved.get("stage") != 2:
                abort(HTTPStatus.CONFLICT)

            if (
                not saved.get("referenceAvailable")
                and judgment != "uncertain"
            ):
                return _annotation_response({
                    "error": "Reference unavailable. Select Unable to determine."
                }), HTTPStatus.BAD_REQUEST

            saved["judgment"] = judgment
            saved["stage"] = 3

            _annotation_write(annotation, saved)

        return _annotation_response({"saved": True})


    @app.route("/game_answer_capture/authorize", methods=["GET"])
    def authorize_game_answer_capture():
        """Authorize research answer capture for the authenticated player."""
        decoded = _verify_id_token()
        user_id = decoded["uid"]

        _block_users(user_id)

        response = jsonify({
            "authorized": True,
            "uid": user_id,
        })
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/game_answer_audio", methods=["POST"])
    def game_answer_audio():
        """
        Store a single game answer recording (WAV) directly in GridFS and the Audio collection.

        Intended to be called by the socket server, which already holds the streamed audio buffer,
        the question ID, the transcript, and the correctness verdict. Unlike ``/audio POST`` this is
        not rate-limited (game answers occur more frequently) and skips the Firebase/AES path.

        :return: A dictionary with the created audio ID and a status code
        """
        decoded = _verify_id_token()
        user_id = decoded["uid"]

        # Respect bans / consent, same as the /audio POST path
        _block_users(user_id)

        recording = request.files.get("audio")
        if not recording:
            return _make_err_response(
                "Argument 'audio' is undefined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["audio"],
                True
            )

        metadata = {"recType": "answer", "userId": user_id}

        qb_id = request.form.get("qb_id")
        if qb_id:
            try:
                metadata["qb_id"] = int(qb_id)
            except (TypeError, ValueError):
                app.logger.warning(f"Ignoring non-integer qb_id '{qb_id}'")

        transcript = request.form.get("transcript")
        if transcript:
            metadata["transcript"] = transcript

        # Preserve recognition output separately from the submitted answer.
        raw_asr = request.form.get("rawASRTranscript")
        asr_source = request.form.get("asrSource")

        if raw_asr is not None and asr_source in (
            "web_speech", "local_whisper"
        ):
            metadata["rawASRTranscript"] = raw_asr[:10000]
            metadata["asrSource"] = asr_source

        expected_answer = request.form.get("expectedAnswer")
        if expected_answer:
            metadata["expectedAnswer"] = expected_answer

        correct = request.form.get("correct")
        if correct is not None:
            metadata["correct"] = str(correct).lower() == "true"

        # How far the ASR transcript is from the expected answer (WER/CER, closest alternate).
        # Stored with the recording so ASR error on spoken answers can be analysed later; see
        # asr_error.py for what the numbers do and don't mean.
        if metadata.get("qb_id") is not None:
            try:
                question = _find_gameplay_question(
                    metadata["qb_id"]
                )

                if question:
                    for field in (
                        "category",
                        "sourceSubcategory",
                        "sourceDataset",
                    ):
                        if question.get(field):
                            metadata[field] = question[field]

                    if question.get("dataset") == "qbasr":

                        metadata["dataset"] = "qbasr"
                        metadata["sourceDataset"] = "QBASR"
                        metadata["sourceQuestionIndex"] = (
                            question["sourceQuestionIndex"]
                        )

                    expected = question.get("answer")
                    if expected:

                        if question.get("dataset") == "qbasr":
                            metadata["expectedAnswer"] = expected
                        else:
                            metadata.setdefault("expectedAnswer", expected)

                        if transcript:
                            metadata["asrError"] = asr_error.answer_asr_error(
                                transcript, expected,
                                bert_matcher.alternates(expected))
            except Exception:
                app.logger.exception(
                    f"Could not retrieve question metadata or score ASR error "
                    f"for qb_id {metadata['qb_id']}"
                )

        wav_bytes = recording.read()
        if not wav_bytes:
            return _make_err_response(
                "Received empty audio file",
                "empty_audio",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )

        audio_id = qtpm.store_answer_audio(wav_bytes, metadata)
        return {"audioId": audio_id}, HTTPStatus.CREATED

    @app.delete("/audio/<audio_id>")
    def delete_audio(audio_id):
        """
        Delete an audio recording. If the "batch" query flag is set, delete all audio recordings that have the same
        batch UUID as it.

        :param audio_id: The audio ID to delete.
        :return:
        """

        decoded = _verify_id_token()
        user_id = decoded["uid"]
        _block_users(user_id)

        audio_doc = qtpm.audio.find_one({"_id": audio_id})
        profile = qtpm.users.find_one({"_id": user_id})

        if not profile or profile.get("permLevel") != "admin":
            abort(HTTPStatus.FORBIDDEN)

        if audio_doc is None:
            abort(HTTPStatus.NOT_FOUND)

        # Manual-review submissions must not be deleted through
        # the legacy endpoint, which is not batch-credit aware.
        review_statuses = ["pending", "approved", "rejected"]

        if audio_doc.get("reviewStatus") in review_statuses:
            return {
                "error": "This recording is managed by manual review."
            }, HTTPStatus.CONFLICT

        batch_id = audio_doc.get("batchUUID")

        if batch_id and _query_flag("batch"):
            managed_recording = qtpm.audio.find_one(
                {
                    "batchUUID": batch_id,
                    "reviewStatus": {"$in": review_statuses}
                },
                {"_id": 1}
            )

            if managed_recording:
                return {
                    "error": "This batch contains manually reviewed recordings."
                }, HTTPStatus.CONFLICT
        # Delete the other audio segments in the batch if the "batch" flag is set and the audio document contains a
        # batchUUID.
        if _query_flag("batch") and "batchUUID" in audio_doc:
            cursor = qtpm.audio.find({"batchUUID": audio_doc["batchUUID"]})
            for doc in cursor:
                try:
                    _delete_audio(doc)
                except google.api_core.exceptions.NotFound:
                    return _make_err_response(
                        "Audio not found",
                        "not_found",
                        HTTPStatus.NOT_FOUND,
                        [doc["_id"]],  # TODO: Fix inconsistency with "extra"
                        log_msg=True
                    )
        else:
            try:
                _delete_audio(audio_doc)
            except google.api_core.exceptions.NotFound:
                return _make_err_response(
                    "Audio not found",
                    "not_found",
                    HTTPStatus.NOT_FOUND,
                    [audio_doc["_id"]],
                    log_msg=True
                )

        # Only recordings with awarded contribution credit
        # should affect the recording leaderboard.
        recording_score = audio_doc.get("recordingScore", 0) or 0

        if recording_score:
            qtpm.change_audio_leaderboard_entry(
                {"_id": audio_doc["userId"]},
                -recording_score
            )

        return "", HTTPStatus.OK

    def _delete_audio(audio_doc):
        """
        Delete the audio document and pull all references to it from the corresponding user and question.

        :param audio_doc: The contents of the audio document.
        :return:
        """
        deleted = delete_audio_blob(
            qtpm.fs,
            audio_doc["_id"]
        )

        if not deleted:
            qtpm.delete_file_blob(
                "/".join([
                    audio_doc["recType"],
                    audio_doc["_id"]
                ])
            )
        qtpm.users.update_one({"_id": audio_doc["userId"]}, {"$pull": {"recordedAudios": {"id": audio_doc["_id"]}}})
        qtpm.rec_questions.update_many({"qb_id": audio_doc["qb_id"]}, {"$pull": {"recordings": {"id": audio_doc["_id"]}}})
        qtpm.audio.delete_one({"_id": audio_doc["_id"]})

    @app.post("/socket/key")
    def generate_game_key():
        """
        Alias for ``/backend/key`` with the "name" argument being "socket".

        **WARNING: A secret key can be generated only once per server session. This key cannot be recovered if lost.**
        """
        return _gen_secret_key("socket")

    # HUMAN_READING_RATINGS_V1

    @app.route("/human-reading/ratings", methods=["POST"])
    def rate_human_reading():
        """Store authenticated feedback for a specific human reading."""

        from reading_rating_tokens import verify_rating_token
        from local_reading_ratings import (
            authorize_rating, save_rating, RatingNotAllowed
        )

        decoded = _verify_id_token()

        if not isinstance(decoded, dict) or not decoded.get("uid"):
            abort(HTTPStatus.UNAUTHORIZED)

        uid = decoded["uid"]

        profile = qtpm.users.find_one(
            {"_id": uid},
            {
                "username": 1,
                "permLevel": 1,
                "consented": 1
            }
        )

        if (
            not profile
            or profile.get("permLevel") == "banned"
            or profile.get("consented") is not True
            or not profile.get("username")
        ):
            abort(HTTPStatus.FORBIDDEN)

        data = request.get_json(silent=True)

        if not isinstance(data, dict):
            return {"error": "Invalid rating request"}, 400

        vote = data.get("vote")

        if type(vote) is not int or vote not in (-1, 1):
            return {"error": "Invalid rating value"}, 400

        try:
            target = verify_rating_token(
                data.get("ratingToken"),
                profile["username"]
            )
        except (ValueError, TypeError):
            return {"error": "Invalid rating authorization"}, 403
        except RuntimeError:
            return {"error": "Rating service unavailable"}, 503

        reading_id = target["readingId"]

        try:
            authorize_rating(qtpm.database, target, uid)
            save_rating(target, uid, vote)

        except RatingNotAllowed as exc:
            return {"error": str(exc)}, 403

        except Exception as exc:
            app.logger.error(
                "Human reading rating storage failed: %s",
                type(exc).__name__
            )
            return {"error": "Could not save rating"}, 503

        return {
            "saved": True,
            "readingId": reading_id,
            "vote": vote
        }, 200


    def _stats_qb_id(raw):
        """qb_ids arrive as path strings; QuestionStats keys them as the game stored them (ints when numeric)."""
        try:
            return int(raw)
        except (TypeError, ValueError):
            return raw

    @app.put("/question/<qb_id>/rating")
    def rate_question(qb_id):
        """
        Set the caller's 1–5 star rating of a question (re-rating replaces the old one). Called by the socket
        server with the player's own ID token, since only it knows which question was just played.
        """
        uid = _verify_id_token()["uid"]
        _block_users(uid)
        qb_id = _stats_qb_id(qb_id)
        args = request.get_json(silent=True) or {}
        rating = args.get("rating")
        if not isinstance(rating, int) or isinstance(rating, bool) or not 1 <= rating <= 5:
            return _make_err_response(
                "Argument 'rating' must be an integer from 1 to 5",
                "invalid_arg",
                HTTPStatus.BAD_REQUEST,
                ["rating"],
                True
            )
        if not _find_gameplay_question(qb_id):
            return _make_err_response(
                f"Question with qb_id {qb_id} not found",
                "doc_not_found",
                HTTPStatus.NOT_FOUND,
                [str(qb_id)],
                True
            )

        previous = qtpm.question_ratings.find_one_and_update(
            {"_id": f"{qb_id}:{uid}"},
            {"$set": {"qb_id": qb_id, "userId": uid, "rating": rating, "updatedAt": datetime.utcnow()}},
            upsert=True,
        )
        if previous is None:
            inc = {"ratingSum": rating, "ratingCount": 1}
        else:
            inc = {"ratingSum": rating - previous["rating"]}
        qtpm.question_stats.update_one({"_id": qb_id}, {"$inc": inc}, upsert=True)
        return '', HTTPStatus.OK

    @app.get("/leaderboard/questions")
    def get_question_leaderboard():
        """
        Admin-only (not public yet): questions ranked by question_quality.quality_score, each with the user whose
        human recording of it is best voted ("recordedBy", null if only the imported reading exists).

        Query args: ``size`` (default DEFAULT_LEADERBOARD_SIZE), ``minPlays`` (default 1; rated-but-unplayed
        questions are included when minPlays is 0).
        """
        uid = _verify_id_token()["uid"]
        _block_users(uid)
        profile = qtpm.users.find_one({"_id": uid}, {"permLevel": 1}) or {}
        if profile.get("permLevel") != "admin":
            abort(HTTPStatus.FORBIDDEN)

        size = min(request.args.get("size", app.config["DEFAULT_LEADERBOARD_SIZE"], type=int),
                   app.config["MAX_LEADERBOARD_SIZE"])
        min_plays = request.args.get("minPlays", 1, type=int)

        scored = []
        for stats in qtpm.question_stats.find({"plays": {"$gte": min_plays}} if min_plays > 0 else {}):
            row = question_quality.quality_score(stats)
            row["qb_id"] = stats["_id"]
            scored.append(row)
        scored.sort(key=lambda r: (r["score"], r["plays"]), reverse=True)
        scored = scored[:size]
        qb_ids = [r["qb_id"] for r in scored]

        questions = {q["qb_id"]: q for q in qtpm.rec_questions.find(
            {"qb_id": {"$in": qb_ids}},
            {"qb_id": 1, "transcript": 1, "answer": 1, "category": 1, "subcategory": 1, "difficulty": 1}
        )}
        for qb_id in qb_ids:  # Jeopardy and other pools that don't live in RecordedQuestions
            if qb_id not in questions:
                try:
                    found = _find_gameplay_question(qb_id)
                except Exception:
                    found = None
                if found:
                    questions[qb_id] = found

        best_rec = {}
        for audio in qtpm.audio.find(
                {"qb_id": {"$in": qb_ids}, "recType": "normal", "userId": {"$exists": True, "$ne": None}},
                {"qb_id": 1, "userId": 1, "upvotes": 1, "downvotes": 1}):
            current = best_rec.get(audio["qb_id"])
            if current is None or question_quality.recording_vote_score(audio) > \
                    question_quality.recording_vote_score(current):
                best_rec[audio["qb_id"]] = audio
        usernames = {u["_id"]: u.get("username") for u in qtpm.users.find(
            {"_id": {"$in": list({a["userId"] for a in best_rec.values()})}}, {"username": 1}
        )}

        results = []
        for row in scored:
            question = questions.get(row["qb_id"])
            if question is None:  # Stats for a question that has since been removed from the pool
                continue
            rec = best_rec.get(row["qb_id"])
            row.update({
                "rank": len(results) + 1,
                "transcript": question.get("transcript", ""),
                "answer": question.get("answer", ""),
                "category": question.get("category"),
                "subcategory": question.get("subcategory"),
                "difficulty": question.get("difficulty"),
                "recordedBy": None if rec is None else {
                    "userId": rec["userId"],
                    "username": usernames.get(rec["userId"]),
                    "upvotes": rec.get("upvotes") or 0,
                    "downvotes": rec.get("downvotes") or 0,
                },
            })
            results.append(row)
        return {"results": results, "weights": question_quality.WEIGHTS}

    @app.route("/downvote/<audio_id>", methods=["PATCH"])
    def downvote(audio_id):
        """Downvote an audio recording."""
        args = request.get_json()
        uid = args["userId"]
        if "userId" not in args:
            return _make_err_response(
                "Argument 'userId' is undefined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )

        user = qtpm.users.find_one({"_id": uid})
        rec_votes = user.get("recVotes") or []
        has_voted = False
        for i, rec_vote in enumerate(rec_votes):
            if rec_vote["id"] == audio_id:
                has_voted = True
                if rec_vote["vote"] == -1:  # Avoid downvoting twice.
                    return '', HTTPStatus.OK
                else:
                    qtpm.users.update_one({"_id": uid}, {"$set": {f"recVotes.{i}.vote": -1}})
                    qtpm.audio.update_one({"_id": audio_id}, {"$inc": {"upvotes": -1}})
                    break

        if not has_voted:
            qtpm.users.update_one({"_id": uid}, {"$push": {"recVotes": {"id": audio_id, "vote": -1}}})

        result = qtpm.audio.update_one({"_id": audio_id}, {"$inc": {"downvotes": 1}})

        if result.matched_count == 0:
            return _make_err_response(
                f"Audio document with ID '{audio_id}' not found",
                "doc_not_found",
                HTTPStatus.NOT_FOUND,
                [audio_id],
                True
            )
        return '', HTTPStatus.OK

    @app.put("/game_results")
    def handle_game_results():
        """
        Update the database with the results of a game session.

        Precondition: ``session_results["questionStats"]["played"] != 0``
        """

        session_results = request.get_json()
        _debug_variable("session_results", session_results)
        if "category" in session_results:
            return handle_game_results_category(session_results)
        if "categories" in session_results:
            return handle_game_results_categories(session_results)
        return _make_err_response(
            "Arguments 'category' or 'categories' not provided",
            "undefined_args",
            HTTPStatus.BAD_REQUEST,
            ["category_or_categories"],
            True
        )

    @app.get("/game/<game_id>")
    def get_game(game_id):
        """Get a game session from MongoDB."""
        if not game_id:
            return _make_err_response(
                "Path parameter not defined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["path"],
                True
            )

        session = qtpm.games.find_one({"_id": game_id})
        if session is None:
            return _make_err_response(
                f"Game session with ID '{game_id}' not found",
                "resource_not_found",
                HTTPStatus.NOT_FOUND,
                [game_id],
                True
            )

        return session

    @app.post("/game")
    def post_game():
        """Upload a game session to MongoDB for users to share."""
        arguments = request.get_json()

        if arguments is None:
            return _make_err_response(
                "No arguments specified",
                "no_args",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )

        game_id = arguments.get("id")
        session = arguments.get("session")

        if not game_id:
            return _make_err_response(
                "Argument 'id' not defined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["id"],
                True
            )

        if not session:
            return _make_err_response(
                "Argument 'session' not defined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["session"],
                True
            )

        if "settings" not in session:
            return _make_err_response(
                "Session does not contain a 'settings' field",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["settings"],
                True
            )

        if "players" not in session["settings"]:
            return _make_err_response(
                "Session settings do not contain a list of players",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["players"],
                True
            )

        session["_id"] = game_id

        try:
            qtpm.games.insert_one(session)
        except pymongo.errors.DuplicateKeyError:
            return _make_err_response(
                f"ID for game session {game_id} already occupied",
                "id_taken",
                HTTPStatus.BAD_REQUEST,
                [game_id],
                True
            )

        update_game_histories(session)
        _update_question_stats(session)

        return '', HTTPStatus.CREATED

    def _update_question_stats(session):
        """Fold a finished game's buzz data into the per-question QuestionStats counters."""
        try:
            increments = question_quality.session_increments(session)
            if increments:
                qtpm.question_stats.bulk_write([
                    UpdateOne({"_id": qb_id}, {"$inc": inc, "$set": {"updatedAt": datetime.utcnow()}}, upsert=True)
                    for qb_id, inc in increments.items()
                ])
        except Exception as e:  # Stats are best-effort; never fail the game upload over them
            app.logger.error(f"Failed to update question stats for game {session.get('_id')}: {e!r}")

    def update_game_histories(session):
        """
        Update the "history" field of every player in the "settings" of the given session

        :param session: The metadata of a game session. Requires a "settings" field that contains the "players" field,
                        an array of user IDs.
        """
        update_batch = []

        for player in session["settings"]["players"]:
            update_batch.append(UpdateOne({"_id": player}, {"$push": {"history": session}}))

        if len(update_batch) == 0:
            return

        qtpm.users.bulk_write(update_batch)

    @app.post("/game/ratings")
    def increment_ratings():
        args = request.get_json()
        if args is None:
            return _make_err_response(
                "No arguments specified",
                "no_args",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )
        ratings = args.get("ratings")
        if not ratings:
            return _make_err_response(
                "No 'ratings' argument provided",
                "undefined_args",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )

        leaderboard_update = []
        for username, rating in ratings.items():
            leaderboard_update.append(({"username": username}, rating))

        if not leaderboard_update:
            return _make_err_response(
                "No users to update",
                "empty_args",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )

        qtpm.change_game_leaderboard_entries(leaderboard_update)

        return "", HTTPStatus.OK

    def handle_game_results_category(session_results):
        """
        Update the database with the results of a game session with only one category.

        :param session_results: A dictionary containing the "mode", "category", and the update arguments for each user,
                                under the key "users"
        :return: A dictionary containing the number of "successful" and "requested" updates
        """
        mode = session_results["mode"]
        category = session_results["category"]
        user_results = session_results["users"]
        update_batch = []
        app.logger.info(f"Processing updates for {len(session_results['users'])} users...")
        for username, update_args in user_results.items():
            app.logger.info(f"Finding user profile with username '{username}'...")
            user_doc = qtpm.users.find_one({"username": username})
            if "stats" not in user_doc:
                app.logger.debug("Creating stub for field 'stats'...")
                user_doc["stats"] = {}

            if mode not in user_doc["stats"]:
                app.logger.debug(f"Creating stub for mode '{mode}'...")
                user_doc["stats"][mode] = {
                    "questions": {
                        "played": {"all": 0},
                        "buzzed": {"all": 0},
                        "correct": {"all": 0},
                        "cumulativeProgressOnBuzz": {},
                        "avgProgressOnBuzz": {}
                    },
                    "game": {
                        "played": {"all": 0},
                        "won": {"all": 0}
                    }
                }

            _debug_variable(f"user.stats.{mode}", user_doc["stats"][mode])

            old_question_stats = user_doc["stats"][mode]["questions"]

            for field in ["played", "buzzed", "correct"]:
                if category not in old_question_stats[field]:
                    app.logger.debug(f"Set default value for field '{field}', category '{category}'")
                    old_question_stats[field][category] = 0

            old_game_stats = user_doc["stats"][mode]["game"]

            for field in ["played", "won"]:
                if category not in old_game_stats[field]:
                    app.logger.debug(f"Set default value for field '{field}', category '{category}'")
                    old_game_stats[field][category] = 0

            question_stats = update_args["questionStats"]

            app.logger.info("Retrieving projected results...")

            played_all = old_question_stats["played"]["all"] + question_stats["played"]
            played_categorical = old_question_stats["played"][category] + question_stats["played"]
            buzzed_all = old_question_stats["buzzed"]["all"] + question_stats["buzzed"]
            buzzed_categorical = old_question_stats["buzzed"][category] + question_stats["buzzed"]

            _debug_variable("total_questions_played", played_all)
            _debug_variable("total_buzzes", buzzed_all)
            _debug_variable("categorical_questions_played", played_categorical)
            _debug_variable("categorical_buzzes", buzzed_categorical)

            app.logger.info("Projected results retrieved")

            old_c_progress_on_buzz = old_question_stats["cumulativeProgressOnBuzz"]
            c_progress_on_buzz = question_stats["cumulativeProgressOnBuzz"]

            old_avg_progress_on_buzz = old_question_stats["avgProgressOnBuzz"]

            _debug_variable("old_avg_progress_on_buzz", old_avg_progress_on_buzz)
            app.logger.info("Calculating derived statistics...")

            avg_progress_on_buzz_update = {}
            for k in c_progress_on_buzz.keys():
                if k not in old_c_progress_on_buzz:
                    old_c_progress_on_buzz[k] = {"all": 0}

                if category not in old_c_progress_on_buzz[k]:
                    old_c_progress_on_buzz[k][category] = 0

                avg_progress_on_buzz_update[k] = {
                    "all": (old_c_progress_on_buzz[k]["all"] + c_progress_on_buzz[k]) / played_all,
                    category: (old_c_progress_on_buzz[k][category] + c_progress_on_buzz[k]) / played_categorical
                }

            avg_progress_on_buzz = deepcopy(old_avg_progress_on_buzz)
            sv_util.deep_update(avg_progress_on_buzz, avg_progress_on_buzz_update)

            _debug_variable("avg_progress_on_buzz", avg_progress_on_buzz)

            buzz_rate = {
                "all": buzzed_all / played_all,
                category: buzzed_categorical / played_categorical
            }

            _debug_variable("buzz_rate.all", buzz_rate["all"])
            _debug_variable(f"buzz_rate.{category}", buzz_rate[category])

            buzz_accuracy = {}
            if buzzed_all == 0:
                app.logger.debug("Number of total buzz-ins is 0. Skipping accuracy calculation")
                buzz_accuracy["all"] = None
            else:
                buzz_accuracy["all"] = (old_question_stats["correct"]["all"] + question_stats["correct"]) / buzzed_all
                _debug_variable("buzz_accuracy.all", buzz_accuracy["all"])
            if buzzed_categorical == 0:
                app.logger.debug("Number of categorical buzz-ins is 0. Skipping accuracy calculation")
                buzz_accuracy[category] = None
            else:
                buzz_accuracy[category] = (old_question_stats["correct"][category] + question_stats["correct"]) \
                                          / buzzed_categorical
                _debug_variable(f"buzz_accuracy.{category}", buzz_accuracy[category])

            win_rate = {
                "all": (old_game_stats["won"]["all"] + int(update_args["won"]))
                / (old_game_stats["played"]["all"] + 1),
                category: (old_game_stats["won"][category] + int(update_args["won"]))
                / (old_game_stats["played"][category] + 1)
            }

            _debug_variable(f"win_rate.all", win_rate["all"])
            _debug_variable(f"win_rate.{category}", win_rate[category])

            app.logger.info("Calculated derived statistics")

            stats_index = f"stats.{mode}"
            q_index = f"{stats_index}.questions"
            g_index = f"{stats_index}.game"

            processed_update_args = {
                "$inc": {
                    f"{q_index}.played.all": question_stats["played"],
                    f"{q_index}.buzzed.all": question_stats["buzzed"],
                    f"{q_index}.correct.all": question_stats["correct"],
                    f"{q_index}.cumulativeProgressOnBuzz.percentQuestionRead.all": c_progress_on_buzz[
                        "percentQuestionRead"],
                    f"{q_index}.cumulativeProgressOnBuzz.numSentences.all": c_progress_on_buzz["numSentences"],

                    f"{g_index}.played.all": 1,
                    f"{g_index}.finished.all": int(update_args["finished"]),
                    f"{g_index}.won.all": int(update_args["won"]),

                    f"{q_index}.played.{category}": question_stats["played"],
                    f"{q_index}.buzzed.{category}": question_stats["buzzed"],
                    f"{q_index}.correct.{category}": question_stats["correct"],
                    f"{q_index}.cumulativeProgressOnBuzz.percentQuestionRead.{category}": c_progress_on_buzz[
                        "percentQuestionRead"],
                    f"{q_index}.cumulativeProgressOnBuzz.numSentences.{category}": c_progress_on_buzz["numSentences"],

                    f"{g_index}.played.{category}": 1,
                    f"{g_index}.finished.{category}": int(update_args["finished"]),
                    f"{g_index}.won.{category}": int(update_args["won"])
                },
                "$set": {
                    f"{q_index}.buzzRate.all": buzz_rate["all"],
                    f"{q_index}.buzzRate.{category}": buzz_rate[category],

                    f"{q_index}.buzzAccuracy.all": buzz_accuracy["all"],
                    f"{q_index}.buzzAccuracy.{category}": buzz_accuracy[category],

                    f"{q_index}.avgProgressOnBuzz": avg_progress_on_buzz,

                    f"{g_index}.winRate.all": win_rate["all"],
                    f"{g_index}.winRate.{category}": win_rate[category]
                }
            }
            update_batch.append(UpdateOne({"username": username}, processed_update_args))

        if update_batch:
            app.logger.info("Sending bulk write operation...")
            results = qtpm.users.bulk_write(update_batch)
            app.logger.info(f"Matched {results.matched_count} documents and modified {results.modified_count} documents")
            app.logger.info(f"Request body contained profile updates for {len(session_results['users'])} users")
            return {"successful": results.matched_count, "requested": len(session_results["users"])}
        else:
            app.logger.info("Bulk write operation is empty. Skipping")
            return {"successful": 0, "requested": 0}

    def handle_game_results_categories(session_results):
        """
        Update the database with the results of a game session with multiple categories.

        :param session_results: A dictionary containing the "mode", "categories", and the update arguments for each
                                user, under the key "users"
        :return: A dictionary containing the number of "successful" and "requested" updates
        """
        mode = session_results["mode"]
        categories = session_results["categories"]
        user_results = session_results["users"]
        update_batch = []

        for username, update_args in user_results.items():
            app.logger.info(f"Finding user profile with username '{username}'...")
            user_doc = qtpm.users.find_one({"username": username})

            if "stats" not in user_doc:
                app.logger.debug("Creating stub for field 'stats'...")
                user_doc["stats"] = {}

            if mode not in user_doc["stats"]:
                app.logger.debug(f"Creating stub for mode '{mode}'...")
                user_doc["stats"][mode] = {
                    "questions": {
                        "played": {"all": 0},
                        "buzzed": {"all": 0},
                        "correct": {"all": 0},
                        "cumulativeProgressOnBuzz": {},
                        "avgProgressOnBuzz": {}
                    },
                    "game": {
                        "played": {"all": 0},
                        "won": {"all": 0}
                    }
                }

            _debug_variable(f"user.stats.{mode}", user_doc["stats"][mode])

            old_question_stats = user_doc["stats"][mode]["questions"]
            old_game_stats = user_doc["stats"][mode]["game"]
            _debug_variable("old_question_stats", old_question_stats)
            _debug_variable("old_game_stats", old_game_stats)

            for field in ["played", "won"]:
                for category in categories:
                    if category not in old_game_stats[field]:
                        app.logger.debug(f"Set default value for field '{field}', category '{category}' in game stats")
                        old_game_stats[field][category] = 0

            question_stats = update_args["questionStats"]

            for field in ["played", "buzzed", "correct"]:
                for category in question_stats[field]:
                    if category not in old_question_stats[field]:
                        app.logger.debug(f"Set default value for field '{field}', category '{category}', in question "
                                         "stats")
                        old_question_stats[field][category] = 0

            stats_index = f"stats.{mode}"
            q_index = f"{stats_index}.questions"
            g_index = f"{stats_index}.game"

            processed_update_args = {"$inc": {}, "$set": {}}
            # Get totals for the played, buzzed, and correct fields while also adding $inc arguments.
            totals = {}
            for field in ["played", "buzzed", "correct"]:
                app.logger.info(f"Adding incrementation arguments for field '{field}' in question stats...")
                total_value = 0
                for category, value in question_stats[field].items():
                    _debug_variable("category", category)
                    field_path = f"{q_index}.{field}.{category}"
                    processed_update_args["$inc"][field_path] = value
                    total_value += value
                processed_update_args["$inc"][f"{q_index}.{field}.all"] = total_value
                totals[field] = total_value
                app.logger.info(f"Successfully added incrementation arguments for field '{field}' in question stats")

            app.logger.info("Adding incrementation arguments for fields in game stats...")
            for category in categories:
                _debug_variable("category", category)
                processed_update_args["$inc"][f"{g_index}.played.{category}"] = 1
                processed_update_args["$inc"][f"{g_index}.finished.{category}"] = int(update_args["finished"])
                processed_update_args["$inc"][f"{g_index}.won.{category}"] = int(update_args["won"])

            processed_update_args["$inc"][f"{g_index}.played.all"] = 1
            processed_update_args["$inc"][f"{g_index}.finished.all"] = int(update_args["finished"])
            processed_update_args["$inc"][f"{g_index}.won.all"] = int(update_args["won"])
            app.logger.info("Successfully added incrementation arguments for fields in game stats")

            # Add to cumulativeProgressOnBuzz fields and calculate avgProgressOnBuzz fields
            app.logger.info("Calculating average stats on buzz timings...")
            for field, categorical_values in question_stats["cumulativeProgressOnBuzz"].items():
                _debug_variable(f"cumulativeProgressOnBuzz.{field}", categorical_values)
                total_value = 0
                if field not in old_question_stats["cumulativeProgressOnBuzz"]:
                    old_question_stats["cumulativeProgressOnBuzz"][field] = {}

                old_categorical_values = old_question_stats["cumulativeProgressOnBuzz"][field]
                _debug_variable("old_categorical_values", old_categorical_values)

                for category, value in categorical_values.items():
                    if category not in old_categorical_values:
                        old_categorical_values[category] = 0
                    field_path = f"{q_index}.cumulativeProgressOnBuzz.{field}.{category}"
                    processed_update_args["$inc"][field_path] = value
                    avg_field_path = f"{q_index}.avgProgressOnBuzz.{field}.{category}"
                    projected_value = value + old_categorical_values[category]
                    projected_n_played = old_question_stats["played"][category] + question_stats["played"][category]
                    if projected_n_played == 0:
                        projected_average = None
                    else:
                        projected_average = projected_value / projected_n_played
                    processed_update_args["$set"][avg_field_path] = projected_average
                    total_value += value

                if "all" not in old_categorical_values:
                    old_categorical_values["all"] = 0
                processed_update_args["$inc"][f"{q_index}.cumulativeProgressOnBuzz.{field}.all"] = total_value
                total_projected_value = total_value + old_categorical_values["all"]
                total_projected_n_played = old_question_stats["played"]["all"] + totals["played"]
                if total_projected_n_played == 0:
                    total_projected_average = None
                else:
                    total_projected_average = total_projected_value / total_projected_n_played
                processed_update_args["$set"][f"{q_index}.avgProgressOnBuzz.{field}.all"] = total_projected_average
            app.logger.info("Successfully calculated average stats on buzz timings")

            # Calculate derived question statistics
            app.logger.info("Calculating derived question statistics...")
            for category in question_stats["played"]:
                projected_played = old_question_stats["played"][category] + question_stats["played"][category]
                projected_buzzed = old_question_stats["buzzed"][category] + question_stats["buzzed"][category]
                projected_correct = old_question_stats["correct"][category] + question_stats["correct"][category]

                if projected_played == 0:
                    buzz_rate = None
                else:
                    buzz_rate = projected_buzzed / projected_played

                if projected_buzzed == 0:
                    buzz_accuracy = None
                else:
                    buzz_accuracy = projected_correct / projected_buzzed

                processed_update_args["$set"][f"{q_index}.buzzRate.{category}"] = buzz_rate
                processed_update_args["$set"][f"{q_index}.buzzAccuracy.{category}"] = buzz_accuracy

            projected_played = old_question_stats["played"]["all"] + totals["played"]
            projected_buzzed = old_question_stats["buzzed"]["all"] + totals["buzzed"]
            projected_correct = old_question_stats["correct"]["all"] + totals["correct"]

            if projected_played == 0:
                buzz_rate = None
            else:
                buzz_rate = projected_buzzed / projected_played

            if projected_buzzed == 0:
                buzz_accuracy = None
            else:
                buzz_accuracy = projected_correct / projected_buzzed

            processed_update_args["$set"][f"{q_index}.buzzRate.all"] = buzz_rate
            processed_update_args["$set"][f"{q_index}.buzzAccuracy.all"] = buzz_accuracy
            app.logger.info("Successfully calculated derived question statistics")

            # Calculate win rate for each category
            app.logger.info("Calculating win rates...")
            for category in categories:
                projected_won = old_game_stats["won"][category] + int(update_args["won"])
                projected_played = old_game_stats["played"][category] + 1
                win_rate = projected_won / projected_played
                processed_update_args["$set"][f"{g_index}.winRate.{category}"] = win_rate

            projected_won = old_game_stats["won"]["all"] + int(update_args["won"])
            projected_played = old_game_stats["played"]["all"] + 1
            win_rate = projected_won / projected_played
            processed_update_args["$set"][f"{g_index}.winRate.all"] = win_rate
            app.logger.info("Successfully calculated win rates")

            _debug_variable(f"processed_update_args.{username}", processed_update_args)

            update_batch.append(UpdateOne({"username": username}, processed_update_args))
        _debug_variable("update_batch", update_batch)

        if update_batch:
            app.logger.info("Sending bulk write operation...")
            results = qtpm.users.bulk_write(update_batch)
            app.logger.info(f"Matched {results.matched_count} documents and modified {results.modified_count} documents")
            app.logger.info(f"Request body contained profile updates for {len(session_results['users'])} users")
            return {"successful": results.matched_count, "requested": len(session_results["users"])}
        else:
            app.logger.info("Bulk write operation is empty. Skipping")
            return {"successful": 0, "requested": 0}

    @app.post("/backend/key")
    def generate_secret_key():
        """
        Generate a secret key to represent a given backend component.

        **WARNING: A secret key can be generated only once per server session. This key cannot be recovered if lost.**
        """

        args = request.get_json()
        if args is None:
            return _make_err_response(
                "No arguments specified",
                "no_args",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )
        if "name" not in args:
            return _make_err_response(
                "Argument 'name' not provided",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                ["name"],
                True
            )
        component_name = args["name"]
        return _gen_secret_key(component_name)

    @app.route("/hls/vtt/<audio_id>", methods=["GET"])
    def get_vtt(audio_id):
        """
        Download the VTT of an audio document.

        :param audio_id: The ID of the document in the Audio collection
        :return: A response containing the VTT as an octet stream
        """
        audio_doc = qtpm.audio.find_one({"_id": audio_id}, {"vtt": 1, "batchUUID": 1})
        if audio_doc is None or audio_doc.get("vtt") is None:
            abort(HTTPStatus.NOT_FOUND)

        if _query_flag("batch") and "batchUUID" in audio_doc:
            cursor = qtpm.audio.find(
                {"batchUUID": audio_doc["batchUUID"]}, {"vtt": 1, "duration": 1},
                sort=[("sentenceId", pymongo.ASCENDING), ("tokenizationId", pymongo.ASCENDING)]
            )
            vtts = []
            durations = []
            for doc in cursor:
                vtts.append(doc["vtt"])
                durations.append(doc["duration"])
            res = vtt_conversion.merge_vtts(vtts, durations)
        else:
            res = audio_doc["vtt"]

        response = make_response(bytes(res, "utf-8"))
        response.headers["Content-Type"] = "application/octet-stream"
        return response


    @app.route("/leaderboard/unified", methods=["GET"])
    def get_unified_leaderboard():
        """Return recording, gameplay, or combined rankings."""

        auth_result = _verify_id_token()

        if not isinstance(auth_result, dict):
            return {"error": "Authentication required"}, 401

        authenticated_uid = auth_result.get("uid")

        if not authenticated_uid:
            return {"error": "Authentication required"}, 401

        authenticated_profile = qtpm.users.find_one(
            {"_id": authenticated_uid},
            {"permLevel": 1, "consented": 1}
        )

        if authenticated_profile is None:
            return {"error": "Profile not found"}, 403

        if (
            authenticated_profile.get("permLevel") == "banned"
            or not authenticated_profile.get("consented")
        ):
            return {"error": "Access forbidden"}, 403

        from datetime import datetime as LeaderboardDate
        from collections import defaultdict
        from math import isfinite

        category = request.args.get("category", "recording")
        period = request.args.get("period", "monthly")

        if category not in {"recording", "gameplay", "overall"}:
            return {"error": "Invalid leaderboard category"}, 400

        if period not in {"monthly", "alltime"}:
            return {"error": "Invalid leaderboard period"}, 400

        try:
            size = int(request.args.get("size", 10))
        except (ValueError, TypeError):
            return {"error": "Invalid leaderboard size"}, 400

        if not 1 <= size <= app.config["MAX_LEADERBOARD_SIZE"]:
            return {"error": "Invalid leaderboard size"}, 400

        now = LeaderboardDate.now()

        months = [
            "Jan", "Feb", "Mar", "Apr",
            "May", "Jun", "Jul", "Aug",
            "Sep", "Oct", "Nov", "Dec"
        ]

        year_arg = request.args.get("year")
        month_arg = request.args.get("month")

        if period == "alltime" and (
            year_arg is not None or month_arg is not None
        ):
            return {"error": "All-time does not accept a month"}, 400

        if (year_arg is None) != (month_arg is None):
            return {"error": "Provide both year and month"}, 400

        try:
            selected_year = (
                int(year_arg) if year_arg is not None else now.year
            )
        except (ValueError, TypeError):
            return {"error": "Invalid year"}, 400

        selected_month = month_arg or months[now.month - 1]

        if selected_month not in months:
            return {"error": "Invalid month"}, 400

        selected_period = (
            selected_year,
            months.index(selected_month) + 1
        )

        current_period = (now.year, now.month)

        if selected_year < 1 or selected_period > current_period:
            return {"error": "Invalid leaderboard date"}, 400

        from pymongo.read_concern import ReadConcern

        with qtpm.mongodb_client.start_session() as read_session:
            with read_session.start_transaction(
                read_concern=ReadConcern("snapshot")
            ):
                # Include only existing participant accounts.
                users = {
                    str(doc["_id"]): doc.get("username", "")
                    for doc in qtpm.users.find(
                        {
                            "permLevel": {"$ne": "banned"},
                            "consented": True
                        },
                        {"_id": 1, "username": 1},
                        session=read_session
                    )
                }

                totals = defaultdict(
                    lambda: {"recording": 0, "gameplay": 0}
                )

                def valid_score(value):
                    if (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and isfinite(value)
                    ):
                        return value
                    return 0

                def add_score(uid, kind, value):
                    uid = str(uid)

                    if uid in users:
                        totals[uid][kind] += valid_score(value)

                # Read scores that have not yet been archived.
                # Check timestamps to avoid presenting stale scores
                # as belonging to the current month.
                score_fields = [
                    ("recording", "audioScore", "lastAudioUpdate"),
                    ("gameplay", "gameScore", "lastGameUpdate")
                ]

                for entry in qtpm.leaderboard.find(
                    {},
                    {
                        "_id": 1,
                        "audioScore": 1,
                        "gameScore": 1,
                        "lastAudioUpdate": 1,
                        "lastGameUpdate": 1
                    },
                    session=read_session
                ):
                    for kind, score_field, date_field in score_fields:
                        score = valid_score(entry.get(score_field, 0))

                        if score == 0:
                            continue

                        if period == "alltime":
                            add_score(entry["_id"], kind, score)
                            continue

                        timestamp = entry.get(date_field)

                        try:
                            date = (
                                timestamp
                                if isinstance(timestamp, LeaderboardDate)
                                else LeaderboardDate.fromisoformat(timestamp)
                            )
                        except (TypeError, ValueError):
                            continue

                        if (date.year, date.month) == selected_period:
                            add_score(entry["_id"], kind, score)

                # Include archived scores.
                archive_query = {
                    "type": {"$in": ["recording", "gameplay"]}
                }

                if period == "monthly":
                    archive_query.update({
                        "year": selected_year,
                        "month": selected_month
                    })

                for archive in qtpm.leaderboard_archive.find(
                    archive_query,
                    {"type": 1, "leaderboard": 1},
                    session=read_session
                ):
                    kind = archive["type"]

                    for entry in archive.get("leaderboard", []):
                        uid = entry.get("userId")

                        if uid is not None:
                            add_score(uid, kind, entry.get("score", 0))

                # Supplement legacy scores with local recording credits.
                from local_recording_credit import local_credit_events

                for uid, points, awarded_at in local_credit_events(
                    qtpm.database,
                    qtpm.calculate_recording_points,
                    session=read_session
                ):
                    if period == "alltime" or (
                        awarded_at is not None
                        and (
                            awarded_at.year, awarded_at.month
                        ) == selected_period
                    ):
                        add_score(uid, "recording", points)

                from local_recording_metrics import (
                    local_recording_metrics, empty_metrics
                )

                recording_metrics = local_recording_metrics(
                    qtpm.database,
                    period=period,
                    selected_period=selected_period,
                    session=read_session,
                    eligible_voters=users
                )

        rows = []

        for uid, username in users.items():
            recording = totals[uid]["recording"]
            gameplay = totals[uid]["gameplay"]
            overall = recording + gameplay

            scores = {
                "recording": recording,
                "gameplay": gameplay,
                "overall": overall
            }

            rows.append({
                "userId": uid,
                "username": username,
                "recordingScore": recording,
                "gameplayScore": gameplay,
                "overallScore": overall,
                "score": scores[category],
                "rank": None,
                **recording_metrics.get(uid, empty_metrics())
            })

        # Rank positive scores, consistent with the existing
        # leaderboard. Equal scores receive equal ranks.
        rows.sort(
            key=lambda row: (
                -row["score"],
                row["username"].casefold(),
                row["userId"]
            )
        )

        previous_score = None
        previous_rank = None

        for index, row in enumerate(rows, start=1):
            if row["score"] <= 0:
                continue

            if row["score"] != previous_score:
                previous_rank = index

            row["rank"] = previous_rank
            previous_score = row["score"]

        ranked = [
            row for row in rows
            if row["rank"] is not None
        ]

        # Return the authenticated participant's own rank,
        # even if they are not among the displayed top users.
        own_result = None

        uid = str(authenticated_uid)

        own_result = next(
            (row for row in rows if row["userId"] == uid),
            None
        )

        return {
            "category": category,
            "period": period,
            "year": selected_year if period == "monthly" else None,
            "month": selected_month if period == "monthly" else None,
            "results": ranked[:size],
            "ownResult": own_result,
            "totalRanked": len(ranked),
            "historicalCoverage": (
                "available-recorded-history"
                if period == "alltime" else None
            )
        }

    @app.route("/leaderboard", methods=["GET"])
    def get_leaderboard():
        """
        Get the basic profiles of the top ``size`` players.

        :return: A dictionary containing the "results"
        """
        _block_users()
        arg_size = request.args.get("size")
        size = arg_size or app.config["DEFAULT_LEADERBOARD_SIZE"]
        if size > app.config["MAX_LEADERBOARD_SIZE"]:
            return _make_err_response(
                f"Given size exceeds allowable limit ({app.config['MAX_LEADERBOARD_SIZE']})",
                "invalid_arg",
                HTTPStatus.BAD_REQUEST,
                ["exceeds_value", app.config["MAX_LEADERBOARD_SIZE"]],
                True
            )
        visibility_config = app.config["VISIBILITY_CONFIGS"]["leaderboard"]
        cursor = qtpm.database.get_collection(visibility_config["collection"]).find(
            {"gameScore": {"$exists": True, "$gt": 0}},
            sort=[("gameScore", pymongo.DESCENDING)],
            limit=size,
            projection=visibility_config["projection"]
        )
        results = []
        for i, doc in enumerate(cursor):
            doc["score"] = doc["gameScore"]
            del doc["gameScore"]
            doc["userId"] = doc["_id"]
            del doc["_id"]
            doc["rank"] = doc["gameRank"]
            del doc["gameRank"]
            results.append(doc)
        return {"results": results}

    @app.route("/leaderboard/audio", methods=["GET"])
    def get_audio_leaderboard():
        """
        Get the leaderboard profiles of the top ``size`` players based on the number of recordings they have.

        :return: A dictionary containing the "results"
        """
        _block_users()
        visibility_config = app.config["VISIBILITY_CONFIGS"]["leaderboardAudio"]
        arg_size = request.args.get("size")
        size = arg_size or app.config["DEFAULT_LEADERBOARD_SIZE"]
        cursor = qtpm.database.get_collection(visibility_config["collection"]).find(
            {"audioScore": {"$exists": True, "$gt": 0}},
            sort=[("audioScore", pymongo.DESCENDING)],
            limit=size,
            projection=visibility_config["projection"]
        )
        results = []
        for i, doc in enumerate(cursor):
            doc["score"] = doc["audioScore"]
            del doc["audioScore"]
            doc["userId"] = doc["_id"]
            del doc["_id"]
            doc["rank"] = doc["audioRank"]
            del doc["audioRank"]
            results.append(doc)
        return {"results": results}

    @app.route("/leaderboard/archive/summary", methods=["GET"])
    def get_leaderboard_summary():
        _block_users()
        month_order = {
            "Jan": 0,
            "Feb": 1,
            "Mar": 2,
            "Apr": 3,
            "May": 4,
            "Jun": 5,
            "Jul": 6,
            "Aug": 7,
            "Sep": 8,
            "Oct": 9,
            "Nov": 10,
            "Dec": 11
        }
        cursor = qtpm.leaderboard_archive.find(projection={"month": 1, "year": 1}, sort=[("year", pymongo.DESCENDING)])
        results = {}
        for doc in cursor:
            if doc["year"] not in results:
                results[doc["year"]] = set()
            results[doc["year"]].add(doc["month"])
        from local_recording_credit import local_credit_events

        month_names = list(month_order)

        for _, _, awarded_at in local_credit_events(
            qtpm.database,
            qtpm.calculate_recording_points
        ):
            if awarded_at is not None:
                results.setdefault(
                    awarded_at.year, set()
                ).add(month_names[awarded_at.month - 1])

        final_results = []
        for year in sorted(results, reverse=True):
            months = results[year]
            sorted_months = sorted(list(months), key=lambda e: month_order[e], reverse=True)
            final_results.append([year, sorted_months])
        return {"summary": final_results}

    @app.route("/leaderboard/archive/<int:year>/<month>", methods=["GET"])
    def get_old_leaderboard(year, month):
        _block_users()
        leaderboard = qtpm.leaderboard_archive.find_one(
            {"month": month, "year": year, "type": "gameplay"},
            projection={"leaderboard": 1}
        )
        if not leaderboard:
            return {"results": []}

        return {"results": leaderboard["leaderboard"]}

    @app.route("/leaderboard/archive/<int:year>/<month>/rank/<username>", methods=["GET"])
    def get_old_leaderboard_rank(year, month, username):
        leaderboard = qtpm.leaderboard_archive.find_one(
            {"month": month, "year": year, "type": "gameplay"},
            projection={"leaderboard": 1}
        )
        if not leaderboard:
            return _make_err_response(
                "Could not find leaderboard",
                "not_found",
                HTTPStatus.NOT_FOUND,
                [year, month],
                True
            )

        for entry in leaderboard["leaderboard"]:
            if entry["username"] == username:
                return {"rank": entry["rank"]}

        return _make_err_response(
            f"Leaderboard rank not found for user '{username}'",
            "not_found",
            HTTPStatus.NOT_FOUND,
            [username],
            True
        )

    @app.route("/leaderboard/audio/archive/<int:year>/<month>", methods=["GET"])
    def get_old_audio_leaderboard(year, month):
        leaderboard = qtpm.leaderboard_archive.find_one(
            {"month": month, "year": year, "type": "recording"},
            projection={"leaderboard": 1}
        )
        if not leaderboard:
            return {"results": []}

        return {"results": leaderboard["leaderboard"]}

    @app.route("/leaderboard/audio/archive/<int:year>/<month>/rank/<username>", methods=["GET"])
    def get_old_audio_leaderboard_rank(year, month, username):
        leaderboard = qtpm.leaderboard_archive.find_one(
            {"month": month, "year": year, "type": "recording"},
            projection={"leaderboard": 1}
        )
        if not leaderboard:
            return _make_err_response(
                "Could not find leaderboard",
                "not_found",
                HTTPStatus.NOT_FOUND,
                [year, month],
                True
            )

        for entry in leaderboard["leaderboard"]:
            if entry["username"] == username:
                return {"rank": entry["rank"]}

        return _make_err_response(
            f"Leaderboard rank not found for user '{username}'",
            "not_found",
            HTTPStatus.NOT_FOUND,
            [username],
            True
        )

    @app.route("/leaderboard/rank/<username>", methods=["GET"])
    def get_leaderboard_rank(username):
        visibility_config = app.config["VISIBILITY_CONFIGS"]["leaderboard"]
        result = qtpm.database.get_collection(visibility_config["collection"]).find_one({
            "gameRank": {"$exists": True},
            "username": username
        }, projection={"gameRank": 1})

        if result:
            return {"rank": result["gameRank"]}

        return _make_err_response(
            f"Leaderboard rank not found for user '{username}'",
            "not_found",
            HTTPStatus.NOT_FOUND,
            [username],
            True
        )

    @app.route("/leaderboard/audio/rank/<username>", methods=["GET"])
    def get_audio_leaderboard_rank(username):
        visibility_config = app.config["VISIBILITY_CONFIGS"]["leaderboard"]
        result = qtpm.database.get_collection(visibility_config["collection"]).find_one({
            "audioRank": {"$exists": True},
            "username": username
        }, projection={"audioRank": 1})

        if result:
            return {"rank": result["audioRank"]}

        return _make_err_response(
            f"Leaderboard rank not found for user '{username}'",
            "not_found",
            HTTPStatus.NOT_FOUND,
            [username],
            True
        )

    @app.route("/prescreen/<pointer>", methods=["GET"])
    def get_prescreen_status(pointer):
        """
        Get the status of a submission using a short-lived pointer.

        :param pointer: A pointer retrieved from pre_screen
        :return: A document containing the name, status, and other information of a submission
        """
        status_doc = _get_ps_doc(pointer=pointer)
        if status_doc is None:
            app.logger.error(f"No such resource for pointer '{pointer}'. Aborting")
            return _make_err_response(
                "No such resource",
                "resource_not_found",
                HTTPStatus.NOT_FOUND
            )
        if datetime.now() > status_doc["expiry"]:
            app.logger.error(f"Resource for pointer '{pointer}' has expired. Aborting")
            return _make_err_response(
                "The resource to access the status of this submission has expired.",
                "expired_resource",
                HTTPStatus.NOT_FOUND
            )
        _update_prescreen_statuses()
        result = status_doc.copy()
        del result["expiry"]
        return result

    @app.route("/profile", methods=["GET", "POST", "PATCH", "DELETE"])
    def own_profile():
        """
        A resource to automatically point to the user's own profile

        GET: Retrieve the profile

        POST: Create a new profile

        PATCH: Modify the profile

        DELETE: Remove the profile
        """
        decoded = _verify_id_token()
        user_id = decoded["uid"]

        if request.method not in ["POST", "GET"]:
            _block_users(user_id)

        if request.method == "GET":
            result = qtpm.get_profile(user_id, "private")
            if result is None:
                app.logger.error(f"User with ID '{user_id}' does not have a profile. Aborting")
                abort(HTTPStatus.NOT_FOUND)
            if not result.get("consented"):
                app.logger.error(f"User with ID '{user_id}' has not consented. Aborting")
                abort(HTTPStatus.NOT_FOUND)
            if result["permLevel"] == "banned":
                abort(HTTPStatus.FORBIDDEN)
            return result
        elif request.method == "POST":
            if qtpm.users.find_one({"_id": user_id}) is not None:
                _block_users(user_id, no_consent=False)
            args = request.get_json()
            _debug_variable("args", args)
            if len(args["username"]) == 0:
                return _make_err_response(
                    "Username is empty",
                    "invalid_args",
                    HTTPStatus.BAD_REQUEST,
                    ["username", "empty"],
                    True
                )
            if len(args["username"]) > app.config["MAX_USERNAME_LENGTH"]:
                return _make_err_response(
                    f"Username exceeds maximum length: {app.config['MAX_USERNAME_LENGTH']}",
                    "invalid_args",
                    HTTPStatus.BAD_REQUEST,
                    ["username", "exceeds_max_length"],
                    True
                )

            char_set = app.config["USERNAME_CHAR_SET"]
            for char in args["username"]:
                if char not in char_set:
                    return _make_err_response(
                        f"Username contains characters outside char set: {char_set}",
                        "invalid_args",
                        HTTPStatus.BAD_REQUEST,
                        ["username", "outside_char_set", "alphanumeric"],
                        True
                    )

            try:
                result = qtpm.create_profile(user_id, args["pfp"], args["username"], args["consented"])
            except pymongo.errors.DuplicateKeyError:
                return _make_err_response(
                    "User already registered",
                    "already_registered",
                    HTTPStatus.BAD_REQUEST,
                    log_msg=True
                )
            except UsernameTakenError as e:
                return _make_err_response(
                    f"Username already exists: {e}",
                    "username_exists",
                    HTTPStatus.BAD_REQUEST,
                    [str(e)],
                    True
                )
            _send_registration_email(user_id)
            if result:
                app.logger.info("User successfully created")
                return '', HTTPStatus.CREATED
            app.logger.error("Encountered an unknown error")
            return _make_err_response(
                "Encountered an unknown error",
                "unknown_error",
                HTTPStatus.INTERNAL_SERVER_ERROR
            )
        elif request.method == "PATCH":
            path, op = api.path_for("modify_profile")
            update_args = request.get_json()
            schema = api.build_schema(api.api["paths"][path][op]["requestBody"]["content"]["application/json"]["schema"])
            err = _validate_args(update_args, schema)
            if err:
                return err

            try:
                result = qtpm.modify_profile(user_id, update_args)
            except UsernameTakenError as e:
                return _make_err_response(
                    f"Username already exists: {e}",
                    "username_exists",
                    HTTPStatus.BAD_REQUEST,
                    [str(e)],
                    True
                )

            if result.matched_count == 1:
                app.logger.info("User profile successfully modified")
                return '', HTTPStatus.OK
            return _make_err_response(
                f"No such user: {user_id}",
                "user_not_found",
                HTTPStatus.NOT_FOUND,
                [user_id],
                True
            )
        elif request.method == "DELETE":
            result = qtpm.delete_profile(user_id)
            if result.deleted_count == 1:
                app.logger.info("User profile successfully deleted")
                return '', HTTPStatus.OK
            return _make_err_response(
                f"No such user: {user_id}",
                "user_not_found",
                HTTPStatus.NOT_FOUND,
                [user_id],
                True
            )

    @app.get("/recording/progress")
    def recording_progress():
        """Return the authenticated participant's recording requirement."""

        if not request.headers.get("Authorization"):
            abort(HTTPStatus.UNAUTHORIZED)

        identity = _verify_id_token()
        uid = identity.get("uid")

        if not isinstance(uid, str) or not uid:
            abort(HTTPStatus.UNAUTHORIZED)

        profile = qtpm.database["Users"].find_one(
            {"_id": uid},
            {"consented": 1, "permLevel": 1}
        )

        if (
            not profile
            or profile.get("consented") is not True
            or profile.get("permLevel") == "banned"
        ):
            abort(HTTPStatus.FORBIDDEN)

        from local_recording_progress import (
            get_recording_progress
        )

        try:
            result = get_recording_progress(uid)

        except (OSError, ValueError, TypeError, KeyError) as exc:
            app.logger.warning(
                "Recording progress unavailable: %s",
                type(exc).__name__
            )

            return {
                "error": "Recording progress temporarily unavailable."
            }, HTTPStatus.SERVICE_UNAVAILABLE, {
                "Cache-Control": "no-store"
            }

        return result, HTTPStatus.OK, {
            "Cache-Control": "no-store"
        }


    @app.route("/profile/recordings", methods=["GET"])
    def own_recording_history():
        """Retrieve the calling user's own recording history (self-read questions and in-game answers),
        most recent first, optionally sliced by "start"/"end" or "iRange"."""
        decoded = _verify_id_token()
        user_id = decoded["uid"]

        index_range_arg = request.args.get("iRange")
        if index_range_arg:
            index_range = [int(num) for num in re.split(r",\s*", index_range_arg)]

            if len(index_range) != 2:
                return _make_err_response(
                    "Too many or too few items were provided for query parameter 'iRange'",
                    "invalid_length",
                    HTTPStatus.BAD_REQUEST,
                    [len(index_range)],
                    True
                )

            start = index_range[0]
            end = index_range[1] + 1
        else:
            start = request.args.get("start")
            end = request.args.get("end")

            start = int(start) if start else None
            end = int(end) + 1 if end else None

        history = qtpm.get_recording_history(user_id, start, end)
        if history is None:
            app.logger.error(f"User with ID '{user_id}' does not have a profile. Aborting")
            abort(HTTPStatus.NOT_FOUND)

        return {"results": history}

    @app.route("/profile/<username>", methods=["GET", "PATCH", "DELETE"])
    def other_profile(username):
        """
        A resource for the profile of any user

        GET: Get the profile

        PATCH: Modify the profile

        DELETE: Remove the profile
        """
        decoded = _verify_id_token()
        user_id = decoded["uid"]
        user_profile = qtpm.users.find_one({"_id": user_id}, {"permLevel": 1, "consented": 1})
        if user_profile["permLevel"] == "banned" or not user_profile.get("consented"):
            abort(HTTPStatus.FORBIDDEN)

        _debug_variable("username", username)
        other_user_profile = qtpm.users.find_one({"username": username}, {"_id": 1})
        if not other_user_profile:
            abort(HTTPStatus.NOT_FOUND)

        other_user_id = other_user_profile["_id"]
        if request.method == "GET":
            visibility = "basic" if _query_flag("basic") else "public"
            return qtpm.get_profile(other_user_id, visibility)
        elif request.method == "PATCH":
            # if user_id != other_user_id and user_profile["permLevel"] != "admin":
            if user_profile["permLevel"] != "admin":
                abort(HTTPStatus.UNAUTHORIZED)

            update_args = request.get_json()
            result = qtpm.modify_profile(other_user_id, update_args)
            if result.matched_count == 1:
                app.logger.info("User profile successfully modified")
                return '', HTTPStatus.OK
            return _make_err_response(
                f"No such user: {other_user_id}",
                "user_not_found",
                HTTPStatus.NOT_FOUND,
                [other_user_id],
                True
            )
        elif request.method == "DELETE":
            # if user_id != other_user_id and user_profile["permLevel"] != "admin":
            if user_profile["permLevel"] != "admin":
                abort(HTTPStatus.UNAUTHORIZED)

            result = qtpm.delete_profile(other_user_id)
            if result.deleted_count == 1:
                app.logger.info("User profile successfully deleted")
                return '', HTTPStatus.OK
            return _make_err_response(
                f"No such user: {other_user_id}",
                "user_not_found",
                HTTPStatus.NOT_FOUND,
                [other_user_id],
                True
            )

    @app.route("/profile/<username>/history", methods=["GET"])
    def get_game_history(username):
        """Retrieve the game history of a given username, optionally only including games from "start" to "end"."""
        index_range_arg = request.args.get("iRange")

        if index_range_arg:
            index_range = [int(num) for num in re.split(r",\s*", index_range_arg)]

            if len(index_range) != 2:
                return _make_err_response(
                    "Too many or too few items were provided for query parameter 'iRange'",
                    "invalid_length",
                    HTTPStatus.BAD_REQUEST,
                    [len(index_range)],
                    True
                )

            start = index_range[0]
            end = index_range[1] + 1
        else:
            start = request.args.get("start")
            end = request.args.get("end")

            if start is not None and start != "":
                start = int(start)
            else:
                start = None

            if end is not None and end != "":
                end = int(end) + 1
            else:
                end = None

        user_profile = qtpm.users.find_one({"username": username}, {"history": 1})

        if not user_profile:
            return _make_err_response(
                f"No such user with username '{username}'",
                "user_not_found",
                HTTPStatus.NOT_FOUND,
                [username],
                True
            )

        if "history" not in user_profile:
            return _make_err_response(
                f"Game history not found for user with username '{username}'",
                "history_not_found",
                HTTPStatus.NOT_FOUND,
                [username],
                True
            )

        history = user_profile["history"]
        try:
            history.sort(reverse=True, key=lambda session: datetime.strptime(session["date"], "%Y %m %d %H %M %S"))
        except KeyError as e:
            app.logger.exception("Encountered a KeyError while acquiring game history")
            return _make_err_response(
                f"Field {e} not found",  # No quotes because KeyError message already contains them
                "field_not_found",
                HTTPStatus.INTERNAL_SERVER_ERROR,
                [str(e)]
            )

        return {"results": history[start:end]}


    # (reading _id, audioHash) -> whether validate_audio() accepted that audio. Each reading stores
    # its WAV in the document (~2.5 MB) and Atlas can serve as little as ~0.1 MB/s, so validating on
    # every call meant 30+ s per file inside /question/human_count (which the client polls): longer
    # than gunicorn's worker timeout, and with one worker every other request (Start Recording,
    # login) queued behind it. Requests now only read this cache; a reading whose audio hasn't been
    # checked yet is treated as not eligible. A background thread downloads and checks each file
    # once and saves the verdicts, so a restart doesn't repeat it. Audio is immutable per hash.
    _external_audio_cache_path = os.path.join(app.instance_path, "external_audio_checks.json")
    _external_audio_lock = threading.Lock()
    try:
        with open(_external_audio_cache_path) as f:
            _external_audio_checked = {tuple(k.split("|", 1)): v for k, v in json.load(f).items()}
    except (OSError, ValueError):
        _external_audio_checked = {}

    def _external_audio_key(reading):
        return (str(reading.get("_id")), str(reading.get("audioHash")))

    def _external_audio_valid(reading, validate_audio):
        """Cached verdict for this reading's audio, or None if it hasn't been checked yet."""
        return _external_audio_checked.get(_external_audio_key(reading))

    def _check_external_audio(reading, validate_audio):
        """Download and validate one reading's audio, then save the verdict. Background use only."""
        doc = qtpm.database["ExternalHumanReadings"].find_one(
            {"_id": reading["_id"]}, {"audioBytes": 1}
        ) or {}
        verdict = bool(validate_audio(dict(reading, audioBytes=doc.get("audioBytes"))))
        with _external_audio_lock:
            _external_audio_checked[_external_audio_key(reading)] = verdict
            tmp = _external_audio_cache_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"|".join(k): v for k, v in _external_audio_checked.items()}, f)
            os.replace(tmp, _external_audio_cache_path)
        return verdict

    _uncovered_counts_cache = {}  # sorted human ids -> (computed_at, counts)

    def _cached_uncovered_audio_counts(human_ids, ttl=600):
        """audita_narration_groups.count_uncovered_audio_questions scans two whole collections
        (15+ s on a slow Atlas link); its answer only changes when recordings are approved."""
        from audita_narration_groups import count_uncovered_audio_questions
        key = tuple(sorted(str(qid) for qid in human_ids))
        hit = _uncovered_counts_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return dict(hit[1])
        counts = count_uncovered_audio_questions(qtpm.database, human_ids)
        _uncovered_counts_cache.clear()
        _uncovered_counts_cache[key] = (time.time(), counts)
        return dict(counts)

    _RECORDING_CANDIDATE_FIELDS = {
        "_id": 0, "qb_id": 1, "transcript": 1, "tokenizations": 1, "category": 1, "recDifficulty": 1
    }
    _rec_rows_cache = {}  # (query, projection) as JSON -> (fetched_at, rows)

    def _cached_rec_question_rows(query, projection, ttl=600):
        key = bson.json_util.dumps([query, projection], sort_keys=True)
        hit = _rec_rows_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return [dict(row) for row in hit[1]]
        rows = list(qtpm.rec_questions.find(query, projection))
        if len(_rec_rows_cache) > 50:
            _rec_rows_cache.clear()
        _rec_rows_cache[key] = (time.time(), rows)
        return [dict(row) for row in rows]

    def _eligible_external_readings():
        """Return consistent, authorized external readings by question."""

        from external_human_readings import (
            eligibility_query,
            validate_audio
        )

        results = {}
        conflicts = set()

        for reading in qtpm.database[
            "ExternalHumanReadings"
        ].find(eligibility_query(), {"audioBytes": 0}):

            if not _external_audio_valid(reading, validate_audio):
                continue

            qid = reading["questionId"]

            if qid in conflicts:
                continue

            reading.pop("audioBytes", None)

            existing = results.get(qid, [])

            if existing and any(
                previous["transcriptHash"]
                != reading["transcriptHash"]
                or previous["answerHash"]
                != reading["answerHash"]
                or previous["category"]
                != reading["category"]
                for previous in existing
            ):
                conflicts.add(qid)
                results.pop(qid, None)
                continue

            results.setdefault(qid, []).append(reading)

        return results


    _verified_readings_cache = {}  # dataset -> (computed_at, results)

    def _verified_human_readings(dataset=None):
        """Return currently eligible, approved human readings. Cached for a minute: the uncached
        version makes ~200 database round trips (7 s on a slow Atlas link) and runs on every
        Start Recording, human-count refresh and human-read game start."""
        hit = _verified_readings_cache.get(dataset)
        if hit and time.time() - hit[0] < 60:
            return deepcopy(hit[1])
        results = _verified_human_readings_uncached(dataset)
        _verified_readings_cache[dataset] = (time.time(), results)
        return deepcopy(results)

    def _verified_human_readings_uncached(dataset=None):
        """Return currently eligible, approved human readings."""

        import hashlib
        import unicodedata

        def text_hash(value):
            if not isinstance(value, str):
                return None

            value = unicodedata.normalize("NFKC", value)
            value = re.sub(r"<[^>]+>", " ", value)
            value = " ".join(
                re.findall(r"\w+", value.casefold())
            )

            return hashlib.sha256(
                value.encode("utf-8")
            ).hexdigest()

        query = {
            "schemaVersion": 1,
            "gameplayEligible": True,
            "adminGameplayDisabled": {"$ne": True},
            "reuseConsentConfirmed": True,
            "reviewStatus": "approved",
            "verification.transcriptMatched": True,
            "verification.completeRecording": True,
        }

        if dataset is not None:
            query["dataset"] = dataset


        from local_question_storage import linked_legacy_audio_ids

        linked = set(linked_legacy_audio_ids())

        results = {}

        for reading in qtpm.database[
            "VerifiedHumanReadings"
        ].find(query):

            if reading.get("adminGameplayDisabled", False) is not False:
                continue

            qid = reading.get("questionId")
            contributor = reading.get("contributorId")
            audio_ids = reading.get("audioIds")

            if isinstance(audio_ids, list) and any(
                aid in linked for aid in audio_ids
            ):
                continue

            hashes = reading.get("audioHashes")

            if qid is None or contributor is None:
                continue

            if (
                not isinstance(audio_ids, list)
                or not audio_ids
                or not all(isinstance(a, str) for a in audio_ids)
                or len(audio_ids) != len(set(audio_ids))
                or not isinstance(hashes, list)
                or len(hashes) != len(audio_ids)
                or not all(
                    isinstance(h, str)
                    and re.fullmatch(r"[0-9a-f]{64}", h)
                    for h in hashes
                )
            ):
                continue

            profile = qtpm.users.find_one(
                {"_id": contributor},
                {"consented": 1, "permLevel": 1}
            )

            if (
                not profile
                or profile.get("consented") is not True
                or profile.get("permLevel") == "banned"
            ):
                continue

            from jeopardy_question_bank import (
                is_jeopardy_question_id
            )

            if reading.get("dataset") == "jeopardy":

                from jeopardy_recording import (
                    get_recording_question
                )

                if not is_jeopardy_question_id(qid):
                    continue

                question = get_recording_question(qid)

                if question is None:
                    continue

                # Jeopardy recordings contain one complete clue.
                if len(audio_ids) != 1:
                    continue

                if str(reading.get("historicalQuestionId")) != str(qid):
                    continue

            else:

                # Never use MongoDB as a fallback for reserved
                # Jeopardy question IDs.
                if is_jeopardy_question_id(qid):
                    continue

                question = qtpm.rec_questions.find_one({
                    "qb_id": qid,
                    "dataset": reading.get("dataset")
                })

            if not question:
                continue

            if (
                text_hash(question.get("transcript"))
                != reading.get("transcriptHash")
                or text_hash(question.get("answer"))
                != reading.get("answerHash")
            ):
                continue

            recordings = list(qtpm.audio.find({
                "_id": {"$in": audio_ids},
                "recType": "normal",
                "userId": contributor,
                "reviewStatus": "approved",
                "source": {"$nin": ["audita", "qanta"]},
                "adminGameplayDisabled": {"$ne": True},
            }))

            if len(recordings) != len(audio_ids):
                continue

            by_id = {d["_id"]: d for d in recordings}
            ordered = [by_id[aid] for aid in audio_ids]

            if any(
                type(d.get("tokenizationId")) is not int
                or d["tokenizationId"] != index
                or str(d.get("qb_id")) != str(
                    reading.get("historicalQuestionId")
                )
                or str(d.get("batchUUID") or d["_id"])
                    != str(reading.get("batchId"))
                for index, d in enumerate(ordered)
            ):
                continue

            if not all(
                audio_exists(qtpm.fs, aid)
                for aid in audio_ids
            ):
                continue

            results.setdefault(qid, []).append(reading)


        from local_question_storage import (
            list_batches, eligible_batch, prefetch_local_eligibility
        )

        batches = [
            batch for batch in list_batches("approved")
            if dataset is None or batch.get("dataset") == dataset
        ]

        snapshot = (
            prefetch_local_eligibility(qtpm.database, batches)
            if batches else None
        )

        for batch in batches:
            row = eligible_batch(
                qtpm.database,
                batch["batchId"],
                snapshot=snapshot
            )

            if row is None:
                continue

            results.setdefault(
                int(row["questionId"]), []
            ).append({
                "_id": "local:" + row["batchId"],
                "dataset": row["dataset"]
            })


        if dataset in (None, "audita"):
            from audita_narration_groups import expand_audita_readings
            results = expand_audita_readings(qtpm.database, results)

        return results


    def _human_recorded_qb_ids() -> list:
        """Only questions with verified, eligible narration."""

        return list(_verified_human_readings())



    # JEOPARDY_PRESENTATION_OVERRIDE_V1

    def _jeopardy_audio_presentation_compatible(question):

        from jeopardy_gameplay import (
            audio_presentation_compatible
        )

        return audio_presentation_compatible(question)


    def _eligible_jeopardy_human_questions(category="any"):
        """Return authorized canonical clues with usable human audio."""

        import jeopardy_question_bank as bank
        import jeopardy_gameplay as gameplay
        import jeopardy_human_readings as readings

        if not gameplay.gameplay_enabled():
            return []

        recording_policy = readings.load_policy()

        if recording_policy.get("enabled") is not True:
            recording_policy = {"approvedRecordings": {}}

        normalized_category = bank.normalize_category(category)

        results = {}

        for reading_id, approval in (
            recording_policy["approvedRecordings"].items()
        ):

            if approval.get("adminGameplayDisabled", False):
                continue

            if not all(
                approval.get(field) is True
                for field in readings.REQUIRED_REVIEW_FLAGS
            ):
                continue

            qid = approval["questionId"]

            question = gameplay.get_gameplay_question(
                qid,
                reader_mode="human"
            )

            if not _jeopardy_audio_presentation_compatible(question):
                continue

            if normalized_category is not None:

                if question.get("topicSelectionEligible") is not True:
                    continue

                if question.get("broadCategory") != normalized_category:
                    continue

            reading = readings.get_authorized_reading(
                qid,
                reading_id
            )

            if reading is None:
                continue

            results.setdefault(
                question["qb_id"], []
            ).append({
                "question": question,
                "readingId": reading["_id"]
            })

        # Include independently verified participant recordings.
        # Imported recordings retain their separate authorization path.
        from jeopardy_recording import get_recording_question

        participant_readings = _verified_human_readings("jeopardy")

        for qid, verified_readings in participant_readings.items():

            question = get_recording_question(qid)

            if question is None:
                continue

            if not _jeopardy_audio_presentation_compatible(question):
                continue

            if normalized_category is not None:

                if question.get("topicSelectionEligible") is not True:
                    continue

                if question.get("broadCategory") != normalized_category:
                    continue

            if not verified_readings:
                continue

            canonical_qid = question["qb_id"]

            for reading in verified_readings:

                results.setdefault(
                    canonical_qid, []
                ).append({
                    "question": question,
                    "readingId": reading["_id"]
                })

        return [
            random.choice(options)
            for options in results.values()
            if options
        ]


    def _project_jeopardy_gameplay_question(
        question,
        reading_id=None
    ):
        """Expose only client-safe gameplay fields."""

        result = {
            "qb_id": question["qb_id"],
            "dataset": "jeopardy",
            "modality": "text",
            "questionFormat": "single_clue",
            "category": question["broadCategory"],
            "broadCategory": question["broadCategory"],
            "originalCategory": question["originalCategory"],
            "categoryInstructions": question["categoryInstructions"],
            "displayOriginalCategory": True,
            "exactClueTextRequired": question["exactClueTextRequired"],
            "transcript": question["transcript"],
            "presentationOverrideApplied": (
                question.get("presentationOverrideApplied") is True
            ),
            "supplementalSyntheticNarration": (
                question.get("supplementalSyntheticNarration") is True
            ),
            "audio": []
        }

        if reading_id is not None:

            result["humanReadingId"] = reading_id

        return result


    from threading import Lock, Thread
    from time import monotonic

    availability_lock = Lock()

    availability_cache = {
        "data": None,
        "updated": 0,
        "refreshing": False,
        "dirty": False
    }

    def _count_recorded_categories(
        dataset, readings, difficulty_counts=None
    ):
        from audita_narration_groups import original_audio_query

        ids = [
            qid for qid, rows in readings.items()
            if any(r.get("dataset") == dataset for r in rows)
        ]

        counts = {"any": 0}

        if not ids:
            return counts

        query = {
            "dataset": dataset,
            "qb_id": {"$in": ids},
            "transcript": {
                "$type": "string",
                "$regex": r"\S"
            },
            "answer": {
                "$type": "string",
                "$regex": r"\S"
            }
        }

        playable_ids = None

        if dataset == "audita":
            query["audioUrl"] = {
                "$type": "string",
                "$regex": r"\S"
            }

            audio_query = original_audio_query()
            audio_query["qb_id"] = {"$in": ids}

            playable_ids = {
                row["qb_id"]
                for row in qtpm.audio.find(
                    audio_query, {"qb_id": 1}
                )
            }

        seen = set()

        for row in qtpm.rec_questions.find(
            query, {"qb_id": 1, "category": 1, "difficultyNum": 1}
        ):
            qid = row["qb_id"]

            if qid in seen:
                continue

            if (
                playable_ids is not None
                and qid not in playable_ids
            ):
                continue

            seen.add(qid)
            counts["any"] += 1

            category = row.get("category")

            if isinstance(category, str) and category != "any":
                counts[category] = counts.get(category, 0) + 1

            if difficulty_counts is not None:
                value = row.get("difficultyNum")

                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and value in (0, 1, 2)
                ):
                    tier = difficulty_counts[str(int(value))]
                    tier["any"] += 1

                    if isinstance(category, str) and category != "any":
                        tier[category] = tier.get(category, 0) + 1

        return counts


    def _calculate_human_count():
        audio = _count_recorded_categories(
            "audita", _verified_human_readings("audita")
        )

        pyramidal_difficulties = {
            str(level): {"any": 0}
            for level in (0, 1, 2)
        }

        pyramidal = _count_recorded_categories(
            "qanta",
            _verified_human_readings("qanta"),
            difficulty_counts=pyramidal_difficulties
        )

        for readings in _eligible_external_readings().values():
            if not readings:
                continue

            pyramidal["any"] += 1
            category = readings[0].get("category")

            if isinstance(category, str) and category != "any":
                pyramidal[category] = (
                    pyramidal.get(category, 0) + 1
                )

        single_clue = {"any": 0}

        for row in _eligible_jeopardy_human_questions():
            question = row["question"]

            single_clue["any"] += 1

            if question.get("topicSelectionEligible") is True:
                category = question.get("broadCategory")

                if isinstance(category, str) and category != "any":
                    single_clue[category] = (
                        single_clue.get(category, 0) + 1
                    )

        text_count = (
            pyramidal["any"] + single_clue["any"]
        )

        return {
            "count": audio["any"] + text_count,
            "audio": audio["any"],
            "text": text_count,
            "pyramidal": pyramidal["any"],
            "single_clue": single_clue["any"],
            "byDifficulty": {
                "pyramidal": pyramidal_difficulties
            },
            "byCategory": {
                "audio": audio,
                "pyramidal": pyramidal,
                "single_clue": single_clue
            }
        }


    def _refresh_human_count():
        try:
            with app.app_context():
                result = _calculate_human_count()

            with availability_lock:
                availability_cache["data"] = result
                availability_cache["updated"] = monotonic()

        except Exception as exc:
            app.logger.warning(
                "Human availability refresh failed: %s",
                type(exc).__name__
            )

        finally:
            with availability_lock:
                availability_cache["refreshing"] = False


    def _single_clue_available():
        """Whether the Jeopardy (Single-Clue) question bank is installed on this machine. Its files
        live outside the repo; without them every Single-Clue request is a 404."""
        try:
            from jeopardy_question_bank import database_path
            from jeopardy_gameplay import policy_path
            return os.path.isfile(str(database_path())) and os.path.isfile(str(policy_path()))
        except Exception:
            return False

    @app.get("/question/human_count")
    def human_recorded_question_count():
        result = _human_recorded_question_count()
        # The client hides the Single-Clue choice when this is false (triviaAvailability.js).
        return dict(result, singleClueAvailable=_single_clue_available())

    def _human_recorded_question_count():
        with availability_lock:
            current = availability_cache["data"]
            age = monotonic() - availability_cache["updated"]

            if current is not None and age < 300:

                if (
                    (age >= 60 or availability_cache["dirty"])
                    and not availability_cache["refreshing"]
                ):
                    availability_cache["refreshing"] = True
                    availability_cache["dirty"] = False

                    Thread(
                        target=_refresh_human_count,
                        daemon=True
                    ).start()

                return dict(current)

        result = _calculate_human_count()

        with availability_lock:
            availability_cache["data"] = result
            availability_cache["updated"] = monotonic()

        return result


    def _pick_modality_questions(mode, batch_size):
        """Select audio and text trivia questions independently."""

        # JEOPARDY_FORMAT_SELECTION_V1
        import jeopardy_question_bank as jeopardy_bank
        import jeopardy_gameplay as jeopardy_gameplay

        question_format = request.args.get(
            "questionFormat", "any"
        )

        if question_format not in (
            "any", "pyramidal", "single_clue"
        ):
            abort(
                HTTPStatus.BAD_REQUEST,
                description="Invalid question format"
            )

        reader_mode = request.args.get("readerMode", "tts")

        if reader_mode not in ("human", "tts"):
            abort(
                HTTPStatus.BAD_REQUEST,
                description="Invalid narration mode"
            )

        human_readings = (
            _verified_human_readings()
            if reader_mode == "human"
            else {}
        )

        external_readings = (
            _eligible_external_readings()
            if reader_mode == "human"
            and mode in ("text_trivia", "mixed_trivia")
            else {}
        )

        audio_categories = {
            "any", "geo", "name", "person",
            "element", "pop", "sound"
        }

        text_categories = {
            "any", "Literature", "History", "Science",
            "Fine Arts", "Mythology", "Social Science",
            "Philosophy", "Trash", "Geography",
            "Religion", "Current Events"
        }

        audio_category = request.args.get(
            "audioCategory", "any"
        )

        text_category = request.args.get(
            "textCategory", "any"
        )

        if audio_category not in audio_categories:
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid audio category")

        legacy_text_categories = set(text_categories)

        jeopardy_text_categories = (
            set(jeopardy_bank.BROAD_CATEGORIES)
            | {"any"}
        )

        if question_format == "single_clue":
            allowed_text_categories = (
                jeopardy_text_categories
            )

        elif question_format == "pyramidal":
            allowed_text_categories = (
                legacy_text_categories
            )

        else:
            allowed_text_categories = (
                legacy_text_categories
                | jeopardy_text_categories
            )

        if (
            mode != "audio_trivia"
            and text_category not in allowed_text_categories
        ):
            abort(
                HTTPStatus.BAD_REQUEST,
                description="Invalid text category"
            )

        if batch_size < 1 or batch_size > 1000:
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid batch size")

        difficulty_filter = {}

        difficulty_arg = request.args.get("difficultyRange")

        if difficulty_arg:
            try:
                low, high = [
                    int(value)
                    for value in difficulty_arg.split(",")
                ]
                if low > high:
                    raise ValueError()
            except ValueError:
                abort(HTTPStatus.BAD_REQUEST,
                      description="Invalid difficulty range")

            difficulty_filter["difficultyNum"] = {
                "$gte": low,
                "$lte": high
            }

        def sample_questions(dataset, category, count):

            if count <= 0:
                return []

            query = {
                "dataset": dataset,
                "qb_id": {"$ne": None},
                "transcript": {
                    "$type": "string",
                    "$regex": r"\S"
                },
                "answer": {
                    "$type": "string",
                    "$regex": r"\S"
                },
                **difficulty_filter
            }

            if reader_mode == "human":
                query["qb_id"] = {
                    "$in": [
                        qid
                        for qid, readings in human_readings.items()
                        if any(
                            r.get("dataset") == dataset
                            for r in readings
                        )
                    ]
                }

            if category != "any":
                query["category"] = category

            if dataset == "audita":
                query["audioUrl"] = {
                    "$type": "string",
                    "$regex": r"\S"
                }

            pipeline = [
                {"$match": query},
                {"$project": {
                    "_id": 0,
                    "qb_id": 1,
                    "category": 1,
                    "transcript": 1
                }},
                {"$sample": {"size": count}}
            ]

            docs = list(
                qtpm.rec_questions.aggregate(pipeline)
            )

            results = []

            for doc in docs:

                result = {
                    "qb_id": doc["qb_id"],
                    "category": doc.get("category"),
                    "transcript": doc["transcript"],
                    "dataset": dataset,
                    "modality": (
                        "audio" if dataset == "audita"
                        else "text"
                    ),
                    "audio": []
                }

                if dataset == "qanta":
                    result["questionFormat"] = "pyramidal"

                if dataset == "audita":

                    recordings = list(qtpm.audio.find({
                        "qb_id": doc["qb_id"],
                        "source": "audita",
                        "recType": "normal",
                        "audioUrl": {
                            "$type": "string",
                            "$regex": r"\S"
                        },
                        "vtt": {
                            "$type": "string",
                            "$regex": r"\S"
                        }
                    }))

                    if not recordings:
                        continue

                    result["audio"] = _pick_audio(
                        recordings
                    )

                if reader_mode == "human":
                    available_readings = [
                        r for r in human_readings.get(
                            doc["qb_id"], []
                        )
                        if r.get("dataset") == dataset
                    ]

                    if not available_readings:
                        continue

                    selected_reading = random.choice(
                        available_readings
                    )

                    result["humanReadingId"] = str(
                        selected_reading["_id"]
                    )

                results.append(result)

            return results


        def sample_pyramidal_questions(category, count):

            if count <= 0:
                return []

            if reader_mode != "human":
                return sample_questions(
                    "qanta", category, count
                )

            qanta_questions = sample_questions(
                "qanta", category, count
            )

            external_questions = []

            for qid, readings in external_readings.items():

                if not readings:
                    continue

                reading = random.choice(readings)

                if (
                    category != "any"
                    and reading["category"] != category
                ):
                    continue

                # QBASR has no verified source difficulty.
                # Include it only when no restriction is selected.
                if difficulty_filter:
                    continue

                external_questions.append({
                    "qb_id": qid,
                    "category": reading["category"],
                    "transcript": reading["transcript"],
                    "dataset": "qbasr",
                    "modality": "text",
                    "questionFormat": "pyramidal",
                    "audio": [],
                    "humanReadingId": str(reading["_id"])
                })

            combined = qanta_questions + external_questions

            unique = {}

            for question in combined:
                unique.setdefault(
                    question["qb_id"], question
                )

            combined = list(unique.values())

            random.shuffle(combined)

            return combined[:count]



        def sample_single_clue_questions(category, count):
            """Select Jeopardy clues compatible with the requested reader."""

            # JEOPARDY_HUMAN_SELECTION_V1

            if count <= 0:
                return []

            # Jeopardy has no calibrated difficulty values.

            if difficulty_filter:
                return []

            if not jeopardy_gameplay.gameplay_enabled():
                return []

            if category not in jeopardy_text_categories:
                return []

            if reader_mode == "human":

                available = _eligible_jeopardy_human_questions(
                    category
                )

                random.shuffle(available)

                return [
                    _project_jeopardy_gameplay_question(
                        item["question"],
                        item["readingId"]
                    )
                    for item in available[:count]
                ]

            selected = []
            excluded = set()

            while len(selected) < count:

                remaining = count - len(selected)

                batch = (
                    jeopardy_gameplay.sample_gameplay_questions(
                        count=min(100, remaining),
                        category=category,
                        reader_mode="tts",
                        exclude_ids=excluded,
                        allow_exact_text=False
                    )
                )

                if not batch:
                    break

                new_ids = 0

                for question in batch:

                    qid = question["qb_id"]

                    if qid in excluded:
                        continue

                    excluded.add(qid)
                    new_ids += 1

                    if not _jeopardy_audio_presentation_compatible(
                        question
                    ):
                        continue

                    selected.append(
                        _project_jeopardy_gameplay_question(
                            question
                        )
                    )

                if new_ids == 0:
                    break

            return selected[:count]


        def sample_text_questions(category, count):
            """Dispatch text selection by question format."""

            if count <= 0:
                return []

            if question_format == "pyramidal":

                return sample_pyramidal_questions(
                    category, count
                )

            if question_format == "single_clue":

                return sample_single_clue_questions(
                    category, count
                )

            # Any-format category mapping.
            #
            # Map only clearly corresponding legacy labels.
            # Avoid treating narrower Jeopardy categories
            # as exact matches for broader QANTA categories.
            legacy_to_jeopardy = {
                "Science": "Science & Technology",
                "Mythology": "Mythology & Folklore",
                "Trash": "Pop Culture & Entertainment"
            }

            jeopardy_to_legacy = {
                value: key
                for key, value in legacy_to_jeopardy.items()
            }

            pyramidal_category = (
                jeopardy_to_legacy.get(category, category)
            )

            single_clue_category = (
                legacy_to_jeopardy.get(category, category)
            )

            pyramidal = []

            if pyramidal_category in legacy_text_categories:

                pyramidal = sample_pyramidal_questions(
                    pyramidal_category, count
                )

            single_clue = sample_single_clue_questions(
                single_clue_category, count
            )

            combined = {}

            for question in pyramidal + single_clue:

                combined.setdefault(
                    question["qb_id"],
                    question
                )

            results = list(combined.values())

            random.shuffle(results)

            return results[:count]


        if mode == "audio_trivia":

            questions = sample_questions(
                "audita", audio_category, batch_size
            )

        elif mode == "text_trivia":

            questions = sample_text_questions(
                text_category, batch_size
            )

        elif mode == "mixed_trivia":

            if reader_mode == "human" and batch_size < 2:
                return _make_err_response(
                    "Mixed human trivia requires at least two questions",
                    "questions_not_found",
                    HTTPStatus.NOT_FOUND,
                    log_msg=True
                )

            audio_count = batch_size // 2
            text_count = batch_size // 2

            # Randomly assign the extra question
            # when the requested batch size is odd.
            if batch_size % 2:
                if random.choice([True, False]):
                    audio_count += 1
                else:
                    text_count += 1

            audio_questions = sample_questions(
                "audita", audio_category, audio_count
            )

            text_questions = sample_text_questions(
                text_category, text_count
            )

            if (len(audio_questions) != audio_count or
                    len(text_questions) != text_count):
                return _make_err_response(
                    "Not enough questions in the selected categories",
                    "questions_not_found",
                    HTTPStatus.NOT_FOUND,
                    log_msg=True
                )

            questions = audio_questions + text_questions
            random.shuffle(questions)

        else:
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid question mode")

        if not questions:
            return _make_err_response(
                "Could not find any questions",
                "questions_not_found",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )

        return {"results": questions}

    @app.route("/question", methods=["GET"])
    def pick_game_question():
        """Retrieve a batch of randomly-selected questions and attempt to retrieve the associated recordings with the
        best evaluations possible without getting recordings from different users in the same question."""
        categories = request.args.getlist("category")
        difficulty_range_arg = request.args.get("difficultyRange")
        try:
            batch_size = int(request.args.get("batchSize") or 1)
        except ValueError:
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid batch size")

        mode = request.args.get("questionMode")

        if mode:
            return _pick_modality_questions(
                mode, batch_size
            )

        pipeline = [
            {'$group': {'_id': '$qb_id', 'category': {'$first': '$category'}}},
            {'$match': {'$expr': {'$not': {'$eq': ['$_id', None]}}}},
            {'$sample': {'size': batch_size}},
            {'$lookup': {
                'from': 'Audio',
                'as': 'audio',
                'let': {'qb_id': '$_id'},
                'pipeline': [
                    {'$match': {'$expr': {'$eq': ['$qb_id', '$$qb_id']}, 'recType': 'normal'}}
                ]
            }}
        ]
        query = {}
        if categories:
            query['category'] = {'$in': categories}

        if difficulty_range_arg:
            difficulty_range = [int(num) for num in re.split(r",\s*", difficulty_range_arg)]
            query['difficultyNum'] = {'$gte': difficulty_range[0], '$lte': difficulty_range[1]}

        # "Read by a person" games draw only from questions someone has recorded.
        if request.args.get("humanOnly") in ("1", "true"):
            query['qb_id'] = {'$in': _human_recorded_qb_ids()}

        if query:
            pipeline.insert(0, {'$match': query})
        cursor = qtpm.rec_questions.aggregate(pipeline)
        questions = []
        for doc in cursor:
            doc["qb_id"] = doc.pop("_id")
            doc["audio"] = _pick_audio(doc["audio"])
            questions.append(doc)
        if not questions:
            return _make_err_response(
                "Could not find any questions",
                "questions_not_found",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )
        return {"results": questions}



    def _completed_recording_question_ids(user_id):
        """Find complete question submissions by this participant."""

        from jeopardy_question_bank import is_jeopardy_question_id

        rows = qtpm.audio.find({
            "userId": user_id,
            "recType": "normal",
            "reviewStatus": {
                "$in": ["pending", "approved", "rejected"]
            },
            "source": {"$nin": ["audita", "qanta"]}
        }, {
            "qb_id": 1,
            "batchUUID": 1,
            "tokenizationId": 1
        })

        batches = {}

        for row in rows:
            try:
                qid = int(row["qb_id"])
            except (KeyError, ValueError, TypeError):
                continue

            batch = str(row.get("batchUUID") or row["_id"])
            index = row.get("tokenizationId", 0)

            batches.setdefault((qid, batch), []).append(index)

        expected = {}
        qids = {qid for qid, _ in batches}

        for qid in qids:
            if is_jeopardy_question_id(qid):
                expected[qid] = 1

        remaining = qids - set(expected)

        if remaining:
            lookup_ids = list(remaining) + [
                str(qid) for qid in remaining
            ]

            for collection in (
                qtpm.rec_questions,
                qtpm.unrec_questions
            ):
                for question in collection.find(
                    {"qb_id": {"$in": lookup_ids}},
                    {"qb_id": 1, "tokenizations": 1}
                ):
                    spans = question.get("tokenizations")

                    if isinstance(spans, list) and spans:
                        expected.setdefault(
                            int(question["qb_id"]), len(spans)
                        )

        completed = set()

        for (qid, _), indices in batches.items():
            count = expected.get(qid)

            if (
                count
                and len(indices) == count
                and all(
                    isinstance(i, int) and not isinstance(i, bool)
                    for i in indices
                )
                and set(indices) == set(range(count))
            ):
                completed.add(qid)

        return completed


    def _pick_modality_recording_questions(mode, difficulty, batch_size, user_id):
        """Select recording candidates from AUDITA, QANTA and Jeopardy."""

        import jeopardy_question_bank as jeopardy_bank
        from jeopardy_recording import (
            sample_recording_questions as sample_jeopardy
        )

        audio_categories = {
            "any", "geo", "name", "person",
            "element", "pop", "sound"
        }

        text_categories = {
            "any", "Literature", "History", "Science",
            "Fine Arts", "Mythology", "Social Science",
            "Philosophy", "Trash", "Geography",
            "Religion", "Current Events"
        }

        audio_category = request.args.get("audioCategory", "any")
        text_category = request.args.get("textCategory", "any")
        pool = request.args.get("pool")

        recording_preference = request.args.get(
            "recordingPreference", "recommended"
        )

        if recording_preference not in ("recommended", "all"):
            abort(
                HTTPStatus.BAD_REQUEST,
                description="Invalid recording preference"
            )

        question_format = request.args.get(
            "questionFormat", "pyramidal"
        )

        if question_format not in (
            "any", "pyramidal", "single_clue"
        ):
            abort(
                HTTPStatus.BAD_REQUEST,
                description="Invalid question format"
            )

        if mode not in (
            "audio_trivia", "text_trivia", "mixed_trivia"
        ):
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid recording mode")

        if audio_category not in audio_categories:
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid audio category")

        jeopardy_category_aliases = {
            "Science": "Science & Technology",
            "Mythology": "Mythology & Folklore",
            "Trash": "Pop Culture & Entertainment"
        }

        qanta_category_aliases = {
            value: key
            for key, value in jeopardy_category_aliases.items()
        }

        qanta_category = qanta_category_aliases.get(
            text_category, text_category
        )

        jeopardy_category = jeopardy_category_aliases.get(
            text_category, text_category
        )

        qanta_category_valid = qanta_category in text_categories

        try:
            normalized_jeopardy_category = (
                jeopardy_bank.normalize_category(jeopardy_category)
            )
            jeopardy_category_valid = (
                jeopardy_category == "any"
                or normalized_jeopardy_category is not None
            )
        except (ValueError, TypeError):
            jeopardy_category_valid = False

        if mode != "audio_trivia":
            valid_category = (
                (question_format != "single_clue"
                 and qanta_category_valid)
                or
                (question_format != "pyramidal"
                 and jeopardy_category_valid)
            )

            if not valid_category:
                abort(
                    HTTPStatus.BAD_REQUEST,
                    description="Invalid text category"
                )

        if pool not in (None, "recorded", "unrecorded"):
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid recording pool")

        if difficulty not in (None, 0, 1, 2):
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid difficulty")

        if not 1 <= batch_size <= 20:
            abort(HTTPStatus.BAD_REQUEST,
                  description="Invalid recording batch size")

        if mode == "mixed_trivia" and batch_size < 2:
            abort(HTTPStatus.BAD_REQUEST,
                  description="Mixed recording requires at least two candidates")

        difficulty_values = {
            0: 5,
            1: 13,
            2: 20
        }

        difficulty_labels = {
            5: "easy",
            13: "medium",
            20: "hard"
        }

        from local_question_storage import completed_question_ids

        own_completed = (
            _completed_recording_question_ids(user_id)
            | completed_question_ids(user_id)
        )

        own_excluded = list(own_completed) + [
            str(qid) for qid in own_completed
        ]

        own_jeopardy = {
            qid for qid in own_completed
            if jeopardy_bank.is_jeopardy_question_id(qid)
        }

        # Original dataset clips are not human narrations.
        human_ids = set(_human_recorded_qb_ids())

        # Support historical string and integer question IDs.
        for qid in list(human_ids):
            try:
                human_ids.add(int(qid))
            except (ValueError, TypeError):
                pass

        def sample_recording_questions(dataset, category, count):
            if count <= 0:
                return []

            query = {
                "dataset": dataset,
                "qb_id": {"$ne": None, "$nin": own_excluded},
                "transcript": {
                    "$type": "string",
                    "$regex": r"\S"
                },
                "tokenizations.0": {"$exists": True}
            }

            if category != "any":
                query["category"] = category

            if difficulty is not None:
                query["recDifficulty"] = difficulty_values[difficulty]

            def sample(extra, size):
                if size <= 0:
                    return []

                sample_size = (
                    size * 3 if dataset == "qanta" else size
                )

                rows = list(qtpm.rec_questions.aggregate([
                    {"$match": {"$and": [query, extra]}},
                    {"$sample": {"size": sample_size}},
                    {"$project": {
                        "_id": 0,
                        "qb_id": 1,
                        "transcript": 1,
                        "tokenizations": 1,
                        "category": 1,
                        "recDifficulty": 1
                    }}
                ]))

                if dataset == "qanta":
                    rows = [
                        row for row in rows
                        if len(re.findall(
                            r"\b\w+\b", row["transcript"]
                        )) >= 80
                    ]

                return rows[:size]

            def sample_recommended(primary, secondary, count):
                selected = []

                tiers = [
                    {
                        "tournament": "ACF Fall",
                        "year": {"$gte": 2013},
                        "difficultyNum": {"$in": [0, 1]}
                    },
                    {"difficultyNum": {"$in": [0, 1]}},
                    {}
                ]

                for tier in tiers:
                    for pool_filter in (primary, secondary):
                        if pool_filter is None:
                            continue

                        remaining = count - len(selected)

                        if remaining <= 0:
                            return selected

                        excluded = [
                            row["qb_id"] for row in selected
                        ]

                        selected.extend(sample(
                            {"$and": [
                                pool_filter,
                                tier,
                                {"qb_id": {"$nin": excluded}}
                            ]},
                            remaining
                        ))

                return selected

            ids = list(human_ids)

            if pool == "recorded":
                primary = {"qb_id": {"$in": ids}}
                secondary = {"qb_id": {"$nin": ids}}
            elif pool == "unrecorded":
                primary = {"qb_id": {"$nin": ids}}
                secondary = {"qb_id": {"$in": ids}}
            else:
                primary = {}
                secondary = None

            if dataset == "audita":
                from audita_narration_groups import (
                    narration_key,
                    sample_unique_narrations,
                    count_uncovered_audio_questions
                )

                from local_question_storage import list_batches

                completed_texts = {
                    narration_key(row.get("transcript"))
                    for row in qtpm.rec_questions.find({
                        "dataset": "audita",
                        "qb_id": {"$in": own_excluded}
                    }, {"transcript": 1})
                }

                # Thousands of documents, and Atlas can take 15+ s to send them: fetched once and
                # reused for 10 minutes (the pool of questions changes rarely).
                # The player's own exclusions are applied here instead of in the query, so every
                # player shares one cached list.
                own_excluded_set = set(own_excluded)
                candidates = [
                    row for row in _cached_rec_question_rows(
                        dict(query, qb_id={"$ne": None}),
                        _RECORDING_CANDIDATE_FIELDS
                    )
                    if row.get("qb_id") not in own_excluded_set
                ]

                coverage_counts = _cached_uncovered_audio_counts(human_ids)

                pending_texts = {
                    narration_key(row.get("transcript"))
                    for row in list_batches("pending")
                    if row.get("dataset") == "audita"
                }

                docs = sample_unique_narrations(
                    candidates, completed_texts,
                    human_ids, count,
                    pool="coverage",
                    coverage_counts=coverage_counts,
                    pending_texts=pending_texts
                )

            elif (
                dataset == "qanta"
                and recording_preference == "recommended"
                and difficulty is None
            ):
                docs = sample_recommended(
                    primary, secondary, count
                )

            else:
                docs = sample(primary, count)

                if secondary is not None and len(docs) < count:
                    docs.extend(
                        sample(secondary, count - len(docs))
                    )

            results = []
            seen = set()

            for doc in docs:
                qid = doc["qb_id"]
                transcript = doc["transcript"]
                spans = doc["tokenizations"]

                if qid in seen:
                    continue

                if not isinstance(spans, list) or not spans:
                    continue

                if not all(
                    isinstance(span, (list, tuple))
                    and len(span) == 2
                    and all(isinstance(v, int) for v in span)
                    and 0 <= span[0] < span[1] <= len(transcript)
                    and transcript[span[0]:span[1]].strip()
                    for span in spans
                ):
                    continue

                if dataset == "qanta":
                    from recording_segmentation import (
                        merge_recording_spans
                    )

                    try:
                        spans = merge_recording_spans(
                            transcript, spans
                        )
                    except (ValueError, TypeError):
                        continue

                seen.add(qid)

                # MongoDB stores Python character offsets.
                # JavaScript substring uses UTF-16 code units.
                # Keep displayed sentences aligned with server
                # pre-screening, including supplementary Unicode.
                frontend_spans = [
                    [
                        len(transcript[:start].encode("utf-16-le")) // 2,
                        len(transcript[:end].encode("utf-16-le")) // 2
                    ]
                    for start, end in spans
                ]

                results.append({
                    "id": qid,
                    "transcript": transcript,
                    "tokenizations": frontend_spans,
                    "recorded": qid in human_ids
                                or str(qid) in human_ids,
                    "category": doc.get("category"),
                    "dataset": dataset,
                    "questionFormat": (
                        "pyramidal" if dataset == "qanta"
                        else None
                    ),
                    "modality": (
                        "audio" if dataset == "audita"
                        else "text"
                    ),
                    "difficultyTier": difficulty_labels.get(
                        doc.get("recDifficulty")
                    )
                })

            return results

        def sample_jeopardy_candidates(count):
            if count <= 0 or not jeopardy_category_valid:
                return []

            from jeopardy_recording import recording_candidates_available

            if not recording_candidates_available():
                return []

            recorded_ids = {
                int(item["question"]["qb_id"])
                for item in _eligible_jeopardy_human_questions()
            }

            for qid in human_ids:
                if jeopardy_bank.is_jeopardy_question_id(qid):
                    recorded_ids.add(int(qid))

            from jeopardy_recording import get_recording_question

            selected = []
            seen = set()

            def append_question(question):
                qid = question["qb_id"]

                if qid in seen or int(qid) in own_jeopardy:
                    return

                seen.add(qid)
                selected.append(question)

            if pool == "recorded":
                ids = list(recorded_ids - own_jeopardy)
                random.shuffle(ids)

                for qid in ids:
                    question = get_recording_question(qid)

                    if question is None:
                        continue

                    if jeopardy_category != "any" and (
                        question.get("topicSelectionEligible")
                        is not True
                        or question["broadCategory"]
                        != normalized_jeopardy_category
                    ):
                        continue

                    append_question(question)

                    if len(selected) >= count:
                        break

            if len(selected) < count:
                excluded = seen | own_jeopardy | (
                    recorded_ids if pool == "unrecorded" else set()
                )

                for question in sample_jeopardy(
                    count=count - len(selected),
                    category=jeopardy_category,
                    exclude_ids=excluded
                ):
                    append_question(question)

            if len(selected) < count:
                for question in sample_jeopardy(
                    count=count - len(selected),
                    category=jeopardy_category,
                    exclude_ids=seen | own_jeopardy
                ):
                    append_question(question)

            results = []

            for question in selected:
                transcript = question["transcript"]

                results.append({
                    "id": question["qb_id"],
                    "transcript": transcript,
                    "tokenizations": [[
                        0,
                        len(transcript.encode("utf-16-le")) // 2
                    ]],
                    "recorded": question["qb_id"] in recorded_ids,
                    "category": question["broadCategory"],
                    "originalCategory": question["originalCategory"],
                    "dataset": "jeopardy",
                    "modality": "text",
                    "questionFormat": "single_clue",
                    "difficultyTier": None
                })

            return results

        def sample_text_candidates(count):
            if count <= 0:
                return []

            def pyramidal(size):
                if size <= 0 or not qanta_category_valid:
                    return []

                return sample_recording_questions(
                    "qanta", qanta_category, size
                )

            if question_format == "pyramidal":
                return pyramidal(count)

            if question_format == "single_clue":
                return sample_jeopardy_candidates(count)

            pyramidal_count = count // 2
            single_count = count - pyramidal_count

            if count % 2 and random.choice([True, False]):
                pyramidal_count, single_count = (
                    single_count, pyramidal_count
                )

            first = pyramidal(pyramidal_count)
            second = sample_jeopardy_candidates(single_count)

            if len(first) < pyramidal_count:
                second = sample_jeopardy_candidates(
                    count - len(first)
                )

            if len(second) < single_count:
                first = pyramidal(count - len(second))

            results = first + second
            random.shuffle(results)

            return results[:count]

        if mode == "audio_trivia":
            results = sample_recording_questions(
                "audita", audio_category, batch_size
            )

        elif mode == "text_trivia":
            results = sample_text_candidates(batch_size)

        else:
            audio_count = batch_size // 2
            text_count = batch_size // 2

            if batch_size % 2:
                if random.choice([True, False]):
                    audio_count += 1
                else:
                    text_count += 1

            results = sample_recording_questions(
                "audita", audio_category, audio_count
            ) + sample_text_candidates(text_count)

            random.shuffle(results)

        if not results:
            return _make_err_response(
                "No recording questions found for the selected categories and difficulty",
                "questions_not_found",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )

        return {
            "results": results,
            "errors": []
        }

    @app.get("/question/unrec")
    def unrec_question_resource():
        """
        Resource for unrecorded questions

        GET: Find a random unrecorded question (or multiple) and return the ID and transcript.

        POST: Upload a batch of unrecorded questions.
        """
        user_id = _verify_id_token()["uid"]
        _block_users(user_id)
        difficulty = request.args.get("difficultyType")
        batch_size = request.args.get("batchSize")

        mode = request.args.get("questionMode")

        if mode:
            try:
                difficulty_number = (
                    int(difficulty) if difficulty is not None else None
                )
                batch_number = int(batch_size or 4)
            except (ValueError, TypeError):
                abort(HTTPStatus.BAD_REQUEST,
                      description="Invalid recording selection arguments")

            return _pick_modality_recording_questions(
                mode, difficulty_number, batch_number, user_id
            )

        category = request.args.get("category")
        pool = request.args.get("pool")
        if category and category not in question_categories.ALL_BUCKETS:
            return _make_err_response(
                f"Unknown category '{category}'",
                "invalid_arg",
                HTTPStatus.BAD_REQUEST,
                ["category"],
                True
            )
        if pool and pool not in ("recorded", "unrecorded"):
            return _make_err_response(
                f"Unknown pool '{pool}'",
                "invalid_arg",
                HTTPStatus.BAD_REQUEST,
                ["pool"],
                True
            )
        return pick_recording_question(int(difficulty) if difficulty else difficulty, int(batch_size or 1), category, pool)

    def pick_recording_question(difficulty: int, batch_size: int, category: str = None, pool: str = None):
        """
        Find a random unrecorded question (or multiple) and return the ID and transcript.

        :param difficulty: The difficulty type to use
        :param batch_size: The number of questions to retrieve
        :param category: (optional) A category bucket name from question_categories.ALL_BUCKETS.
        :param pool: (optional) "unrecorded" to draw only from UnrecordedQuestions, "recorded" to draw only
                     from RecordedQuestions (falling back to UnrecordedQuestions if nothing qualifies — e.g.
                     nothing has been recorded yet for that difficulty/category band). Used by the
                     record-vs-re-record split on the recording page: the client flips a coin once per
                     batch of candidates and passes the result here. When omitted, candidates are pooled
                     from both collections together (or, if a category is given, from UnrecordedQuestions
                     only) — the original behavior, preserved for any other caller.
        :return: A dictionary containing a list of "results" and "errors"
        """
        # if difficulty is not None:
        #     difficulty_query_op = QuizzrTPM.get_difficulty_query_op(app.config["DIFFICULTY_LIMITS"], difficulty)
        #     difficulty_query = {"recDifficulty": difficulty_query_op}
        # else:
        #     difficulty_query = {}
        #
        # query = {**difficulty_query, "qb_id": {"$exists": True}}
        #
        # cursor = qtpm.unrec_questions.find(query, {"qb_id": 1})

        def _get_difficulty_bounds(collection: str, difficulty: int, query: dict) -> Tuple[int, int]:
            """
            Get the boundaries from the configured difficulty distribution for the given difficulty.

            Assumes that the documents to find are sorted in ascending order by ``recDifficulty``.

            :param collection: The collection to look in
            :param difficulty: An integer representing the index of the configured difficulty distribution
            :param query: The MongoDB filter to use when scaling the distribution percentages to the number of
                          documents.
            :return: A tuple containing the number of documents to skip and the number of documents to stop at
            """
            skip_percent = 0
            limit_percent = 0
            for i in range(0, difficulty):
                skip_percent += app.config["DIFFICULTY_DIST"][i]
            for i in range(0, difficulty + 1):
                limit_percent += app.config["DIFFICULTY_DIST"][i]
            doc_count = qtpm.database.get_collection(collection).count_documents(query)
            skip = int(skip_percent * doc_count)
            limit = int(limit_percent * doc_count)
            _debug_variable("skip_percent", skip_percent)
            _debug_variable("limit_percent", limit_percent)
            return skip, limit

        query = {
            "qb_id": {"$exists": True},
            "recDifficulty": {"$exists": True}
        }
        category_query = {**query, **question_categories.category_to_mongo_filter(category)} if category else query

        if difficulty is not None:
            if difficulty > len(app.config["DIFFICULTY_DIST"]) - 1:
                return _make_err_response(
                    "Given difficulty type is too high",
                    "invalid_arg",
                    HTTPStatus.BAD_REQUEST,
                    log_msg=True
                )
            # Bounds must be computed against the same (possibly category-filtered) population
            # that skip/limit actually get applied to below — otherwise, for any specific
            # category, `skip` (a percentage of the *full* collection) overshoots that category's
            # much smaller filtered result set and every higher-difficulty tier comes back empty.
            skip_unrec, limit_unrec = _get_difficulty_bounds("UnrecordedQuestions", difficulty, category_query)
            skip_rec, limit_rec = _get_difficulty_bounds("RecordedQuestions", difficulty, category_query)
        else:
            skip_unrec, limit_unrec = 0, 0
            skip_rec, limit_rec = 0, 0

        def _unrec_ids():
            cursor = qtpm.unrec_questions.find(
                category_query, {"qb_id": 1},
                skip=skip_unrec, limit=limit_unrec, sort=[("recDifficulty", pymongo.ASCENDING)]
            )
            return {doc["qb_id"] for doc in cursor}

        def _rec_ids():
            cursor = qtpm.rec_questions.find(
                category_query, {"qb_id": 1},
                skip=skip_rec, limit=limit_rec, sort=[("recDifficulty", pymongo.ASCENDING)]
            )
            return {doc["qb_id"] for doc in cursor}

        # Since the AUDITA import (maintenance/import_audita.py), every question ships with its
        # dataset clip already attached, so the whole pool lives in RecordedQuestions and
        # UnrecordedQuestions is empty. Each branch below therefore falls back to the other
        # collection rather than returning "empty_qids" — otherwise the record flow, and in
        # particular its category picker, has nothing to offer.
        if pool == "unrecorded":
            question_ids = list(_unrec_ids()) or list(_rec_ids())
        elif pool == "recorded":
            # Fall back to an unrecorded question if nothing qualifies for re-recording (e.g. this
            # difficulty/category band has no recordings yet) so the caller always gets a candidate.
            question_ids = list(_rec_ids()) or list(_unrec_ids())
        elif category:
            question_ids = list(_unrec_ids()) or list(_rec_ids())
        else:
            # Legacy default (no `pool` given): pool both collections together.
            question_ids = list(_unrec_ids() | _rec_ids())
        if not question_ids:
            return _make_err_response(
                f"No questions found for difficulty type '{difficulty}'",
                "empty_qids",
                HTTPStatus.NOT_FOUND,
                log_msg=True
            )

        # Pick some questions from the found IDs
        next_questions, errors = qtpm.pick_random_questions(question_ids, ["transcript"], batch_size)
        if next_questions is None:
            return _make_err_response(
                "No valid questions found",
                "corrupt_questions",
                HTTPStatus.NOT_FOUND
            )

        results = []
        for doc in next_questions:
            result_doc = {
                "id": doc["qb_id"],
                "transcript": doc["transcript"],
                "recorded": bool(doc.get("recordings")),
                "category": question_categories.bucket_for(doc),
                "difficultyTier": question_categories.difficulty_tier_for(doc),
            }
            if "sentenceId" in doc:
                result_doc["sentenceId"] = doc["sentenceId"]
            if "tokenizations" in doc:
                result_doc["tokenizations"] = doc["tokenizations"]
            results.append(result_doc)
        return {"results": results, "errors": errors}

    @app.post("/question/upload")
    def upload_questions() -> Tuple[Union[str, dict], int]:
        """
        Upload a batch of unrecorded questions.

        :return: A dictionary containing a "msg" stating that the upload was successful if nothing went wrong
        """
        arguments_batch = request.get_json()
        if arguments_batch is None:
            return _make_err_response(
                "No arguments specified",
                "no_args",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )
        arguments_list = arguments_batch["arguments"]
        _debug_variable("arguments_list", arguments_list)

        app.logger.info(f"Uploading {len(arguments_list)} unrecorded question(s)...")
        results = qtpm.unrec_questions.insert_many(arguments_list)
        app.logger.info(f"Successfully uploaded {len(results.inserted_ids)} question(s)")
        return '', HTTPStatus.OK

    @app.route("/upvote/<audio_id>", methods=["PATCH"])
    def upvote(audio_id):
        """Upvote an audio recording."""
        args = request.get_json()
        if "userId" not in args:
            return _make_err_response(
                "Argument 'userId' is undefined",
                "undefined_arg",
                HTTPStatus.BAD_REQUEST,
                log_msg=True
            )
        uid = args["userId"]

        user = qtpm.users.find_one({"_id": uid})
        rec_votes = user.get("recVotes") or []
        has_voted = False
        for i, rec_vote in enumerate(rec_votes):
            if rec_vote["id"] == audio_id:
                has_voted = True
                if rec_vote["vote"] == 1:  # Avoid upvoting twice.
                    return '', HTTPStatus.OK
                else:
                    qtpm.users.update_one({"_id": uid}, {"$set": {f"recVotes.{i}.vote": 1}})
                    qtpm.audio.update_one({"_id": audio_id}, {"$inc": {"downvotes": -1}})
                    break

        if not has_voted:
            qtpm.users.update_one({"_id": uid}, {"$push": {"recVotes": {"id": audio_id, "vote": 1}}})

        result = qtpm.audio.update_one({"_id": audio_id}, {"$inc": {"upvotes": 1}})

        if result.matched_count == 0:
            return _make_err_response(
                f"Audio document with ID '{audio_id}' not found",
                "doc_not_found",
                HTTPStatus.NOT_FOUND,
                [audio_id],
                True
            )
        return '', HTTPStatus.OK

    @app.route("/validate", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"])
    def check_token():
        """Endpoint for ORY Oathkeeper to validate a Bearer token. Accepts every standard method type because
        Oathkeeper also forwards the method type."""
        backend_names = request.args.getlist("backend")
        if backend_names:
            backend_name = _verify_backend_key(backend_names)
            return {"subject": backend_name}
        decoded = _verify_id_token()
        user_id = decoded["uid"]
        try:
            subject = qtpm.get_user_role(user_id)
        except ProfileNotFoundError as e:
            subject = "anonymous"
            app.logger.info(f"Profile not found: {e}. Subject registered as 'anonymous'")
        except MalformedProfileError as e:
            msg = str(e)
            return _make_err_response(msg, "malformed_profile", HTTPStatus.UNAUTHORIZED, log_msg=True)

        return {"subject": subject, "extra": {}}, HTTPStatus.OK

    # DO NOT INCLUDE THE ROUTES BELOW IN DEPLOYMENT
    @app.route("/uploadtest/")
    def recording_listener_test():
        """A form for testing pre_screen. Other methods are advisable due to this method being very limited."""
        if app.config["Q_ENV"] not in [DEV_ENV_NAME, TEST_ENV_NAME]:
            abort(HTTPStatus.NOT_FOUND)
        return render_template("uploadtest.html")

    def _get_next_submission_name():
        """Return a filename safe date-timestamp of the current system time."""
        return str(datetime.now().strftime("%Y.%m.%d_%H.%M.%S.%f"))

    def _gen_secret_key(component_name):
        """
        Generate a secret key for the component name, add it to the secret keys dictionary, and return the resulting
        response.

        :param component_name: The name of the component to generate the key for
        :return: A JSON response containing either a key or an error response
        """
        if component_name in secret_keys:
            return _make_err_response(
                f"Secret key for component name '{component_name}' already exists",
                "secret_key_exists",
                HTTPStatus.UNAUTHORIZED,
                [component_name],
                True
            )
        app.logger.info(f"Generating secret key for component name '{component_name}'...")
        key = token_urlsafe(256)
        secret_keys[component_name] = key
        app.logger.info(f"Successfully generated secret key for component name '{component_name}'")
        return {"key": key}

    def _save_recording(directory: str, recording: werkzeug.datastructures.FileStorage, metadata: dict):
        """
        Write a WAV file and its JSON metadata to disk.

        :param directory: The directory that the file will be located in
        :param recording: The bytes of the audio file
        :param metadata: The metadata to save to disk
        :return: The name of the submission
        """
        app.logger.info("Saving recording...")
        submission_name = _get_next_submission_name()
        _debug_variable("submission_name", submission_name)
        submission_path = os.path.join(directory, submission_name)
        wav_temp = submission_path + ".wav.tmp"
        json_temp = submission_path + ".json.tmp"

        try:
            recording.save(wav_temp)

            with open(json_temp, "w") as meta_f:
                meta_f.write(bson.json_util.dumps(metadata))

            # The watcher requires both final filenames.
            os.replace(wav_temp, submission_path + ".wav")
            os.replace(json_temp, submission_path + ".json")

        except Exception:
            for file_path in (
                wav_temp,
                json_temp,
                submission_path + ".wav",
                submission_path + ".json"
            ):
                if os.path.exists(file_path):
                    os.remove(file_path)
            raise

        app.logger.info("Recording and metadata published successfully")
        return submission_name

    def _save_recording_batch(directory: str, submissions: List[Tuple[werkzeug.datastructures.FileStorage, dict]]):
        """
        Write a batch of WAV files and their associated JSON metadata to disk.

        :param directory: The directory that the file will be located in
        :param submissions: A tuple each containing the bytes of an audio file and the associated metadata to save
        :return: The list of submission names generated in the same order as the "submissions" argument, which will each
                 have a batch number appended
        """
        app.logger.info("Saving recordings...")
        base_submission_name = _get_next_submission_name()
        _debug_variable("base_submission_name", base_submission_name)
        submission_names = []

        for i, submission in enumerate(submissions):
            recording, metadata = submission
            app.logger.info("Saving audio...")
            submission_name = f"{base_submission_name}_b{i}"
            _debug_variable("submission_name", submission_name)
            submission_path = os.path.join(directory, submission_name)
            recording.save(submission_path + ".wav")
            app.logger.info("Saved audio successfully")

            app.logger.info("Writing metadata...")
            _debug_variable("metadata", metadata)
            with open(submission_path + ".json", "w") as meta_f:
                meta_f.write(bson.json_util.dumps(metadata))
            app.logger.info("Successfully wrote metadata")
            submission_names.append(submission_name)

        # Publish readiness only after the entire batch is written.
        import json

        marker = os.path.join(
            directory,
            base_submission_name + "_batch.ready"
        )

        temporary_marker = marker + ".tmp"

        with open(temporary_marker, "w") as marker_file:
            json.dump(submission_names, marker_file)

        os.replace(temporary_marker, marker)

        return submission_names

    def _verify_id_token():
        """
        Try to decode the token if provided. If in a production environment, forbid access when the decode fails.
        This function is only callable in the context of a view function.

        :return: The result of calling firebase_admin.auth.verify_id_token() or a dictionary with a schema similar to
                 that function's output
        """
        app.logger.info("Retrieving ID token from header 'Authorization'...")
        id_token = request.headers.get("Authorization")

        _debug_variable("id_token", id_token, private=True)

        if app.config["TESTING"] and not app.config["USE_ID_TOKENS"] and id_token:
            return {"uid": id_token}

        if not id_token:
            if app.config["Q_ENV"] == PROD_ENV_NAME:
                app.logger.error("ID token not found. Aborting")
                abort(HTTPStatus.UNAUTHORIZED)
            else:
                app.logger.warning(f"ID token not found. Authenticated user with default ID '{app.config['DEV_UID']}'")
                return {"uid": app.config["DEV_UID"]}

        # Cut off prefix if it is present
        prefix = "Bearer "
        if id_token.startswith(prefix):
            id_token = id_token[len(prefix):]

        try:
            app.logger.info("Decoding token...")
            decoded = auth.verify_id_token(id_token)
        except (auth.InvalidIdTokenError, auth.ExpiredIdTokenError) as e:
            app.logger.error(f"ID token error encountered: {e!r}. Aborting")
            decoded = None
            abort(HTTPStatus.UNAUTHORIZED)
        except auth.CertificateFetchError:
            app.logger.error("Could not fetch certificate. Aborting")
            app.logger.error("Could not fetch certificate. Aborting")
            decoded = None
            abort(HTTPStatus.INTERNAL_SERVER_ERROR)

        return decoded

    def _verify_backend_key(allowed_components: List[str]):
        """
        Run the logic flow for verifying a backend key, complete with logging messages. Only runnable in the context of
        a view function.

        :param allowed_components: A list of allowed backend components
        """
        _debug_variable("allowed_components", allowed_components)

        app.logger.info("Retrieving secret key from header 'Authorization'...")
        secret_key = request.headers.get("Authorization")
        component_name = request.headers.get("Backend-Name")

        _debug_variable("secret_key", secret_key, private=True)
        _debug_variable("component_name", component_name)

        prefix = "Bearer "
        if secret_key.startswith(prefix):
            secret_key = secret_key[len(prefix):]

        if component_name not in allowed_components:
            app.logger.info(f"Component '{component_name}' is not permitted to access this resource")
            abort(HTTPStatus.UNAUTHORIZED)
        if component_name not in secret_keys:
            app.logger.info(f"Secret key for component '{component_name}' not generated. Access to resource denied")
            abort(HTTPStatus.UNAUTHORIZED)
        if secret_key != secret_keys[component_name]:
            app.logger.info(f"Secret key for component '{component_name}' does not match. Access to resource denied")
            abort(HTTPStatus.UNAUTHORIZED)
        app.logger.info("Access to resource granted")
        return component_name

    def _get_private_data_string(original):
        """
        Utility function for redacting private data if ``app.config["LOG_PRIVATE_DATA"]`` is not ``True``

        :param original: The original value
        :return: The original value, or "[REDACTED]"
        """
        if app.config["LOG_PRIVATE_DATA"]:
            return original
        return "[REDACTED]"

    def _query_flag(flag: str) -> bool:
        """
        Detect if a query 'flag' is present (e.g., "example.com/foo?bar" vs "example.com/foo"). Only callable in the
        context of a Flask view function.

        :param flag: The name of the flag
        :return: Whether the flag is present
        """
        return request.args.get(flag) is not None

    def _validate_args(args: dict, schema: dict) -> Optional[Tuple[str, int]]:
        """
        Shortcut for logic flow of schema validation when handling requests.

        :param args: The value to validate
        :param schema: The schema to use
        :return: An error response if the schema is invalid
        """
        try:
            validate(args, schema)
            err = None
        except jsonschema.exceptions.ValidationError as e:
            app.logger.error(f"Request arguments do not match schema: {e}")
            err = _make_err_response(
                f"Request arguments do not match schema: {e}",
                "validation_error",
                HTTPStatus.BAD_REQUEST
            )
        return err

    def _debug_variable(name: str, v, include_type=False, private=False):
        """
        Send a variable's name and value to the given logger.

        :param name: The name of the variable to display in the logger
        :param v: The value of the variable
        :param include_type: Whether to include the type() of the variable
        :param private: Whether to redact the value when configured
        """
        if private:
            val = _get_private_data_string(v)
        else:
            val = v
        if include_type:
            prefix = f"{type(v)} "
        else:
            prefix = ""
        val_pp = pprinter.pformat(val)
        app.logger.debug(f"{prefix}{name} = {val_pp}")

    def _update_prescreen_statuses():
        """Update the status of all submissions in the status resource with the results from the queue and remove
        expired resources."""
        # Update statuses from queue.
        # TODO: Maybe do this in batches
        while True:
            try:
                result = prescreen_results_queue.get(block=False)
                _debug_variable("queue.get()", result)
            except queue.Empty:
                break
            else:
                if type(result) is tuple and isinstance(result[1], Exception):
                    for submission in result[0]:
                        ps_doc = _get_ps_doc(name=submission)
                        if ps_doc is None:
                            app.logger.debug(f"No pointer found for submission '{submission}'. Ignoring")
                            continue
                        _debug_variable("ps_doc", ps_doc)
                        ps_doc["status"] = "err"
                        ps_doc["err"] = "internal_error"
                        # ps_doc["extra"] = repr(result[1])
                else:
                    ps_doc = _get_ps_doc(name=result["name"])
                    if ps_doc is None:
                        app.logger.debug(f"No pointer found for submission '{result['name']}'. Ignoring")
                        continue
                    _debug_variable("ps_doc", ps_doc)
                    if result["case"] == "err":
                        ps_doc["status"] = "err"
                        ps_doc["err"] = result["err"]
                    else:
                        ps_doc["status"] = "finished"
                        ps_doc["accepted"] = result["case"] == "accepted"
        # Remove expired pointers.
        now = datetime.now()
        # A for loop won't delete documents properly.
        i = 0
        while i < len(prescreen_statuses):
            doc = prescreen_statuses[i]
            if now > doc["expiry"]:
                prescreen_statuses.remove(doc)
            else:
                i += 1

    def _get_ps_doc(*, name=None, pointer=None):
        """
        Get a pre-screen status document by either name or pointer. Only accepts keyword arguments.

        :param name: The submission name to look up the pre-screen status document by
        :param pointer: The pointer to look up the pre-screen status document by
        :return: The result of the lookup, or None if no result was found
        """
        k_name = None
        k_val = None
        if name:
            k_name = "name"
            k_val = name
        elif pointer:
            k_name = "pointer"
            k_val = pointer

        if k_name is None:
            raise ValueError("No arguments specified")

        for doc in prescreen_statuses:
            if doc[k_name] == k_val:
                return doc

        return None

    def _make_err_response(msg: str, id_: str, status_code: int, extra: list = None, log_msg=False):
        """
        Construct a JSON error response with the given parameters.

        :param msg: The human-readable error message to include
        :param id_: The type of error it is
        :param status_code: The HTTP status code to return
        :param extra: Extra information to include regarding the error
        :param log_msg: Whether to send the message to the log
        :return: A tuple containing the JSON response and the status code
        """
        if log_msg:
            app.logger.error(f"{msg}. Aborting")
        response = {
            "err": msg,
            "err_id": id_
        }
        if extra:
            response["extra"] = extra
        return response, status_code

    def _pick_audio(recs: list):
        weights = []
        rec_choices = []  # Segmented recordings are treated as one item
        for rec in recs:
            if "sentenceId" not in rec or rec["sentenceId"] == 0 or "tokenizationId" not in rec or rec["tokenizationId"] == 0:
                rec_choices.append(rec)

        for rec in rec_choices:
            upvotes = rec.get("upvotes") or 0
            downvotes = rec.get("downvotes") or 0

            # Laplace-smoothed upvote ratio: unvoted recordings default to 0.5,
            # and more upvotes with zero downvotes still outweighs fewer upvotes.
            weight = (upvotes + 1) / (upvotes + downvotes + 2)

            weights.append(weight)

        selected = random.choices(rec_choices, weights=weights, k=1)
        if "batchUUID" in selected[0]:  # Retrieve the other segments if it is segmented
            batch_uuid = selected[0]["batchUUID"]
            for rec in recs:
                if rec.get("batchUUID") == batch_uuid and rec != selected[0]:
                    selected.append(rec)

        selected_final = []
        for rec in selected:
            rec_final = {
                "id": rec["_id"],
                "vtt": rec["vtt"],
            }

            if "oldVtt" in rec:
                rec_final["oldVtt"] = rec["oldVtt"]
            if "sentenceId" in rec:
                rec_final["sentenceId"] = rec["sentenceId"]
            if "tokenizationId" in rec:
                rec_final["tokenizationId"] = rec["tokenizationId"]

            selected_final.append(rec_final)
        return selected_final

    def _merge_audio(files: List[io.BytesIO]):
        """
        PRECONDITION: All file cursors are at the beginning.

        :param files:
        :return:
        """
        in_segments = [AudioSegment(file.read()) for file in files]
        out_segment = in_segments.pop(0)
        for in_segment in in_segments:
            out_segment += in_segment
        return out_segment.export(io.BytesIO(), format='wav')

    def _block_users(user_id=None, banned=True, no_consent=True):
        """
        Abort if the user is banned, if they have not consented, or if they are not authenticated. Only callable in the
        context of a Flask view function.

        :param banned: If True, block if the user is banned
        :param no_consent: If True, block if the user has not consented.
        :param user_id: (Optional) The user ID if it has already been retrieved.
        :return:
        """
        if user_id is None:
            decoded = _verify_id_token()
            user_id = decoded["uid"]
        profile = qtpm.users.find_one({"_id": user_id}, {"permLevel": 1, "consented": 1})
        if (banned and profile["permLevel"] == "banned") or (no_consent and not profile.get("consented")):
            abort(HTTPStatus.FORBIDDEN)

    def _send_registration_email(user_id):
        if mailer is None:
            return
        app.logger.info("Sending registration email...")
        try:
            user = auth.get_user(user_id)
        except UserNotFoundError:
            app.logger.error(f"Failed to send email: No such user: {user_id}")
            return
        mailer.sendMail(to=user.email, subject=app.config["REGISTRATION_EMAIL"]["subject"],
                        textbody=app.config["REGISTRATION_EMAIL"]["textBody"],
                        htmlbody=app.config["REGISTRATION_EMAIL"]["htmlBody"])

    # Check any external readings whose audio hasn't been validated yet (see _external_audio_valid).
    def _warm_external_readings():
        try:
            from external_human_readings import eligibility_query, validate_audio
            pending = [
                r for r in qtpm.database["ExternalHumanReadings"].find(eligibility_query(), {"audioBytes": 0})
                if _external_audio_valid(r, validate_audio) is None
            ]
            if pending:
                app.logger.info(f"Checking audio of {len(pending)} external human reading(s) in the background")
            for reading in pending:
                _check_external_audio(reading, validate_audio)
            app.logger.info(f"External human readings checked: {len(_external_audio_checked)} known")
        except Exception as e:
            app.logger.warning(f"Could not pre-check external human readings: {e!r}")
        # Fill the caches behind Start Recording and the human-question count, so the first player
        # after a restart doesn't wait half a minute for them.
        try:
            with app.app_context():
                human_ids = list(_verified_human_readings())
                _cached_uncovered_audio_counts(human_ids)
                _cached_rec_question_rows({
                    "dataset": "audita",
                    "qb_id": {"$ne": None},
                    "transcript": {"$type": "string", "$regex": r"\S"},
                    "tokenizations.0": {"$exists": True}
                }, _RECORDING_CANDIDATE_FIELDS)
            app.logger.info("Recording caches warmed")
        except Exception as e:
            app.logger.warning(f"Could not warm recording caches: {e!r}")

    threading.Thread(target=_warm_external_readings, daemon=True, name="warm-external-readings").start()

    return app


def main():
    parser = argparse.ArgumentParser(description="Run the data flow server", add_help=True)
    parser.add_argument("--host", dest="host", help="The host name to use for the server", default="0.0.0.0")
    parser.add_argument("--port", "-p", dest="port", type=int, help="The port to bind to", default=5110)
    args = parser.parse_args()
    app = create_app()
    app.run(host=args.host, port=args.port)


if __name__ == '__main__':
    main()
