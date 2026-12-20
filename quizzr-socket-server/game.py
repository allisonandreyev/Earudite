# from inference.audio import AudioClassifier
import time
import requests
import random
import json
import recordings_database as rd
import os
import copy
import threading
import asr_retry_research
# from inference.classify import classify_and_upload

# os.environ.get("HLS_HANDSHAKE") = "Lt`cw%Y9sg*bJ_~KZ#;|rbfI)nx[r5"
# export HLS_os.environ.get("HLS_HANDSHAKE")="Lt\`cw%Y9sg*bJ_~KZ#;|rbfI)nx[r5"


# returns the final time of a VTT string passed in
def get_final_time(vtt):
    return float(vtt.split("\n")[-2].split(":")[-1])


def get_minutes_seconds(seconds):
    minutes = seconds // 60
    seconds %= 60

    return "%02dm%02ds" % (minutes, seconds)


# How long an answer being checked against the backend may hold off the buzz timeout.
# Generous versus a normal /answer round-trip, but bounded: a slow or hung backend must not be
# able to freeze a question forever.
# ANSWER_EVALUATION_TIMEOUT_V2
ANSWER_GRACE_SECONDS = 35

# Every backend call below used to have no timeout. They run on the eventlet hub, and the ones in
# gamestate() run inside emit_game_state — ONE loop that serves every game — so a single slow
# /answer_full or HLS unlock stopped the clock and all broadcasts for every game at once. That is
# the "game froze" report. Bounded now; a failed call degrades that one step instead.
HTTP_TIMEOUT = 5
# Answer checks must finish inside the grace window so the timeout below can still fire.
ANSWER_HTTP_TIMEOUT = ANSWER_GRACE_SECONDS - 5
# Game setup fetches a VTT per question, so it gets more room than a single in-game call.
SETUP_HTTP_TIMEOUT = 15
# The HLS server prepares only question 1 before the game starts; every later stream (clip
# download, transcode, spoken reading) is prepared in the background while earlier questions and
# the cooldown gaps play. During each gap the next stream is polled at most this often...
STREAM_POLL_SECONDS = 1.0
# ...and if it is still not ready when the gap ends, the gap is held this long at most before the
# question starts anyway (it then simply plays once its files appear).
MAX_STREAM_WAIT_SECONDS = 60



def _actual_question_duration(previous_duration, stream_info, post_buzz_time):
    """Use the actual playback duration when HLS provides it."""

    duration = stream_info.get("duration")

    if duration is not None:
        duration = float(duration)

        if duration > 0:
            return duration + post_buzz_time

    # Compatibility with older HLS responses.
    return previous_duration + float(
        stream_info.get("lead") or 0
    )


class Game:
    def __init__(self, lobby, socketio):
        # TODO Set settings according to game type
        self.good_game = True

        # game settings
        self.gamecode = lobby.settings["code"]
        import uuid
        self.rating_session_id = uuid.uuid4().hex
        self.gamemode = lobby.gamemode  # game type
        self.rounds_num = lobby.settings["rounds"]  # total number of rounds
        self.questions_num = lobby.settings["questions_num"]  # questions per round
        self.tiebreaker = "random"  # method to break ties
        self.buzz_time = 15  # time a player is given to answer after buzzing
        self.post_buzz_time = lobby.settings[
            "post_buzz_time"
        ]  # time after a question that a player can still buzz
        self.gap_time = lobby.settings["gap_time"]  # time between questions
        self.teams = lobby.settings["teams"]
        self.players = lobby.settings["players"]

        self._progress_lobby = lobby
        self._progress_participants = dict(
            getattr(lobby, "participant_uids", {})
        )
        self.auth_token = lobby.auth_token
        # "text" | "human" | "tts" — see lobby.QUESTION_MODES. In the two read-aloud modes the HLS
        # server puts a spoken reading of the prompt in front of each clip.
        self.question_mode = lobby.settings.get("question_mode", "text")
        self.question_category = lobby.settings.get("question_category", "any")

        self.audio_category = lobby.settings.get(
            "audio_category", "any"
        )

        self.text_category = lobby.settings.get(
            "text_category", "any"
        )

        # JEOPARDY_QUESTION_FORMAT_V1

        self.question_format = lobby.settings.get(
            "question_format", "any"
        )

        if self.question_format not in (
            "any", "pyramidal", "single_clue"
        ):
            self.question_format = "any"

        self.is_trivia_mode = self.question_mode in (
            "audio_trivia",
            "text_trivia",
            "mixed_trivia",
        )
        self.reader_mode = lobby.settings.get(
            "reader_mode", "tts"
        )

        if self.is_trivia_mode and self.reader_mode not in (
            "human", "tts"
        ):
            self.good_game = False

            socketio.emit(
                "startgamefailed",
                to=self.gamecode
            )

            socketio.emit(
                "alert",
                ["error", "Invalid narration mode"],
                to=self.gamecode
            )

            return

        self.human_reading_ids = []

        self.spoken_feedback = lobby.settings.get("spoken_feedback", False)
        self.readers = []  # per question: who read it aloud ("human" / "tts"), or None
        self.stream_ready = []  # per question: HLS stream prepared and its lead applied
        self._last_stream_poll = 0.0
        self.stream_failed = set()
        self.skipped_questions = {}

        # HLS Tokens
        self.socketio = socketio
        self.hls_rids = []
        self.hls_tokens = []
        try:
            params = {"batchSize": self.questions_num * self.rounds_num}
            if self.is_trivia_mode:
                params["questionMode"] = self.question_mode
                params["readerMode"] = self.reader_mode
                params["audioCategory"] = self.audio_category
                params["textCategory"] = self.text_category
                params["questionFormat"] = self.question_format

                difficulty_range = lobby.settings.get(
                    "difficulty_range", "any"
                )

                if (
                    self.question_mode == "text_trivia"
                    and self.question_format == "pyramidal"
                    and difficulty_range in (
                        "0,0", "0,1", "1,1", "1,2", "2,2"
                    )
                ):
                    params["difficultyRange"] = difficulty_range
            else:
                if self.question_category != "any":
                    params["category"] = self.question_category
                if self.question_mode == "human":
                    params["humanOnly"] = "1"
            q_response = requests.get(
                os.environ.get("BACKEND_URL") + "/question",
                params=params,
                headers={"Authorization": self.auth_token},
                timeout=SETUP_HTTP_TIMEOUT,
            )
            if q_response.status_code == 404:
                self.good_game = False
                socketio.emit("startgamefailed", to=self.gamecode)

                if (
                    self.question_mode == "human"
                    or (
                        self.is_trivia_mode
                        and self.reader_mode == "human"
                    )
                ):
                    message = (
                        "Not enough verified human-recorded questions "
                        "are available for these settings. "
                        "Choose another category or select Read by Computer."
                    )
                else:
                    message = (
                        "No questions are available for the selected category. "
                        "Please choose another category."
                    )

                socketio.emit("alert", ["error", message], to=self.gamecode)
                return
            q_response.raise_for_status()

            raw_questions = q_response.json()["results"]

            if self.is_trivia_mode and self.reader_mode == "human":

                import re

                self.human_reading_ids = [
                    question.get("humanReadingId")
                    for question in raw_questions
                ]

                if any(
                    not isinstance(rid, str)
                    or not re.fullmatch(r"(?:local:)?[0-9a-f]{64}", rid)
                    for rid in self.human_reading_ids
                ):
                    raise RuntimeError(
                        "Missing verified human narration"
                    )
            # A category or human-recorded pool may contain fewer questions
            # than requested. Play the available questions in a single round.
            if len(raw_questions) < self.questions_num * self.rounds_num:
                self.rounds_num = 1
                self.questions_num = len(raw_questions)
                socketio.emit("alert", ["show", f"Only {len(raw_questions)} question(s) are available "
                                        "with these settings, so this game is shorter."], to=self.gamecode)
            self.questions = []  # id, qb_id, time length
            # JEOPARDY_CATEGORY_SYNC_V2

            self.question_datasets = [
                question.get("dataset")
                for question in raw_questions
            ]

            self.question_categories = [
                (
                    question["originalCategory"].strip()
                    if question.get("dataset") == "jeopardy"
                    else question.get("category")
                )
                for question in raw_questions
            ]
            self.question_modalities = [
                question.get("modality", "audio")
                for question in raw_questions
            ]

            self.question_transcripts = [
                question.get("transcript", "")
                for question in raw_questions
            ]

            for question in raw_questions:

                if question.get("modality") == "text":

                    transcript = question.get("transcript", "")

                    if not transcript.strip():
                        raise ValueError(
                            "Text trivia question has no transcript"
                        )

                    # Text-only questions do not require an Audio
                    # document. HLS will generate their narration.
                    stream_id = "text-trivia-" + str(question["qb_id"])

                    self.questions.append([
                        stream_id,
                        question["qb_id"],
                        float(self.post_buzz_time),
                    ])

                    continue

                final_vtt = requests.get(
                    os.environ.get("BACKEND_URL") + "/hls/vtt/" + question["audio"][0]["id"] + "?batch",
                    headers={"Authorization": self.auth_token},
                    timeout=SETUP_HTTP_TIMEOUT,
                )

                self.questions.append(
                    [
                        question["audio"][0]["id"],
                        question["qb_id"],
                        get_final_time(final_vtt.text)
                        + self.post_buzz_time,
                    ]
                )

            for i in range(len(self.questions)):
                self.hls_tokens.append("")
                self.hls_rids.append("")

            expiry_time = get_minutes_seconds(
                round(
                    sum([i[2] for i in self.questions])
                    + (self.gap_time + 10) * len(self.questions)
                    + (
                        sum(
                            max(15, len(text.split()) * 0.6)
                            for text in self.question_transcripts
                        )
                        if self.is_trivia_mode else 0
                    )
                )
            )

            print("Getting HLS data for game " + str(self.gamecode))
            print("Expiry time: " + str(expiry_time))

            try:
                hls_response = requests.post(
                    os.environ.get("HLS_URL") + "/api/batch",
                    data={
                        "handshake": os.environ.get("HLS_HANDSHAKE"),
                        "qids": [i[0] for i in self.questions],
                        "qb_ids": [str(i[1]) for i in self.questions],
                        "expiry": str(expiry_time),
                        "mode": (
                            self.reader_mode
                            if self.is_trivia_mode
                            else self.question_mode
                        ),
                        "trivia": "1" if self.is_trivia_mode else "0",

                        "humanReadingIds": (
                            self.human_reading_ids
                            if (
                                self.is_trivia_mode
                                and self.reader_mode == "human"
                            )
                            else []
                        ),
                        "modalities": (
                            self.question_modalities
                            if self.is_trivia_mode else []
                        ),
                        "transcripts": (
                            self.question_transcripts
                            if self.is_trivia_mode else []
                        ),
                    },
                    # A reading has to be synthesised and mixed per question, on top of the
                    # transcode, so read-aloud games get more time to prepare.
                    timeout=SETUP_HTTP_TIMEOUT * (1 if self.question_mode == "text" else 3),
                )
                hls_response.raise_for_status()

                stream_results = hls_response.json()["streams"]

                if len(stream_results) != len(self.questions):
                    raise RuntimeError("HLS stream count mismatch")

                if any(
                    pair["qid"] != question[0]
                    for pair, question in zip(
                        stream_results, self.questions
                    )
                ):
                    raise RuntimeError("HLS question order mismatch")
                self.readers = [None] * len(self.questions)
                self.stream_ready = [False] * len(self.questions)

                # RQ1: Authoritative metadata from prepared streams.
                self.stream_playback_metadata = [
                    None for _ in self.questions
                ]
                for idx, pair in enumerate(stream_results):
                    self.hls_rids[idx] = pair["rid"]
                    # Only question 1 is prepared by now; the rest report ready=False and are
                    # picked up by _poll_stream() during the gap before each of them.
                    if pair.get("ready", True):
                        # The reading plays before the clip inside the same stream, so the question
                        # clock has to run that much longer or the reading eats the clip's time.
                        if pair.get("failed"):
                            raise RuntimeError(
                                "Question playback preparation failed"
                            )

                        if (
                            self.is_trivia_mode
                            and pair.get("reader") != self.reader_mode
                        ):
                            raise RuntimeError(
                                "Unexpected trivia narrator"
                            )

                        self.questions[idx][2] = _actual_question_duration(
                            self.questions[idx][2],
                            pair,
                            self.post_buzz_time
                        )
                        self.readers[idx] = pair.get("reader")

                        self.stream_playback_metadata[idx] = {
                            "duration": pair.get("duration"),
                            "lead": pair.get("lead"),
                            "reader": pair.get("reader"),
                            "playback_timing": pair.get(
                                "playback_timing"
                            ),
                        }

                        self.stream_ready[idx] = True
            except Exception as e:
                print(e)
                self.good_game = False
                # Scoped to this lobby: unscoped, it kicked every player on the server out of
                # whatever lobby they were in.
                socketio.emit("startgamefailed", to=self.gamecode)
                socketio.emit(
                    "alert", ["error", "Starting game failed"], to=self.gamecode
                )
                return

            # for game state
            self.active_game = True  # active
            self.final_feedback = False
            self.active_question = [False, 0]  # active, time started
            self.active_buzz = [
                False,
                0,
                0,
                "",
            ]  # active, time started, question time remaining at buzz, username
            self.active_gap_duration = (
                max(self.gap_time, 10.0)
                if self.spoken_feedback
                else self.gap_time
            )
            self.active_gap = [True, time.time()]  # active, time started
            self.round = 1  # current round
            self.question = 1  # current question
            self.buzzer = ""  # username of person who buzzed
            self.prev_answers = []
            # Canonical answer for the question that just ended, held for the whole gap so the
            # client can always reveal it. Empty while a question is still in progress.
            self.current_answer_text = ""
            # Flat index of the question that most recently finished (not skipped). The 1-5 star
            # question rating shows after the game has moved on, so it must target this one.
            self.last_question_idx = None
            self.last_answer_meta = None  # {qid, correct, answer, username} of the most recent answer() call
            # Deadline while an answer is being checked against the backend; None otherwise.
            # See _check_answer() for why the buzz timeout has to respect it.
            self.answer_in_flight_until = None
            self.points = {}
            if self.teams == 0:
                for player in self.players:
                    self.points[player] = 0
            else:
                self.points = [{}, {}]
                for player in self.players[0]:
                    self.points[0][player] = 0
                for player in self.players[1]:
                    self.points[1][player] = 0

            # for storage
            self.date = time.strftime(
                "%Y %m %d %H %M %S", time.gmtime()
            )  # Year month day hour minute second (UTC)
            self.rounds = []  # rounds[i][j] = time length of question j in round i
            self.buzz_recording = [
                [[] for i in range(self.questions_num)] for j in range(self.rounds_num)
            ]  # buzz_recording[i][j][k] = buzz time of round i, question j, buzz k
            self.answering_ids = (
                []
            )  # answering_ids[i][j] = answer of round i, question j
            self.recording_json = {}

            # RQ1: Separate structured metadata preserves compatibility
            # with the original positional buzz_recording events.
            self.buzz_playback_recording = [
                [[] for _ in range(self.questions_num)]
                for _ in range(self.rounds_num)
            ]

            questions_ptr = 0
            for i in range(self.rounds_num):
                round1 = []
                answering_ids1 = []
                for j in range(self.questions_num):
                    round1.append(self.questions[questions_ptr][2])
                    answering_ids1.append(self.questions[questions_ptr][1])
                    questions_ptr += 1
                self.rounds.append(round1)
                self.answering_ids.append(answering_ids1)

            unlock_response = requests.post(
                os.environ.get("HLS_URL") + "/api/unlock",
                data={"handshake": os.environ.get("HLS_HANDSHAKE"), "rid": self.hls_rids[0]},
                timeout=SETUP_HTTP_TIMEOUT,
            ).json()
            self.hls_tokens[0] = unlock_response["token"]
        except Exception as e:
            print(e)
            self.good_game = False
            socketio.emit("startgamefailed", to=self.gamecode)
            socketio.emit("alert", ["error", "Starting game failed"], to=self.gamecode)

    def _stream_is_ready(self, question_idx):
        return question_idx < len(self.stream_ready) and self.stream_ready[question_idx]

    def _poll_stream(self, question_idx, force=False):
        """Unlock question `question_idx`'s stream and, once the HLS server reports it prepared,
        add its reading to that question's clock. Rate-limited: it runs inside the loop that
        drives every game, and the HLS call returns immediately rather than waiting."""
        if question_idx >= len(self.hls_rids):
            return

        if question_idx in self.stream_failed:
            return
        now = time.time()
        if not force and now - self._last_stream_poll < STREAM_POLL_SECONDS:
            return
        self._last_stream_poll = now
        try:
            resp = requests.post(
                os.environ.get("HLS_URL") + "/api/unlock",
                data={"handshake": os.environ.get("HLS_HANDSHAKE"), "rid": self.hls_rids[question_idx]},
                timeout=HTTP_TIMEOUT,
            ).json()
        except Exception as e:
            print(f"Failed to unlock question {question_idx + 1}: {e}")
            return
        self.hls_tokens[question_idx] = resp["token"]
        if resp.get("ready", True) and not self._stream_is_ready(question_idx):
            r, q = divmod(question_idx, self.questions_num)
            if resp.get("failed"):
                print(
                    f"Question {question_idx + 1} preparation failed",
                    flush=True
                )

                # Do not apply an invalid playback duration.
                self.stream_failed.add(question_idx)
                return

            if (
                self.is_trivia_mode
                and resp.get("reader") != self.reader_mode
            ):
                print(
                    f"Question {question_idx + 1}: "
                    "unexpected narration mode",
                    flush=True
                )

                self.stream_failed.add(question_idx)
                return

            self.rounds[r][q] = _actual_question_duration(
                self.rounds[r][q],
                resp,
                self.post_buzz_time
            )
            self.readers[question_idx] = resp.get("reader")

            self.stream_playback_metadata[question_idx] = {
                "duration": resp.get("duration"),
                "lead": resp.get("lead"),
                "reader": resp.get("reader"),
                "playback_timing": resp.get("playback_timing"),
            }

            self.stream_ready[question_idx] = True


    def _skip_unavailable_question(self, question_idx, reason):
        """Skip an unavailable question without changing scores."""

        self.stream_failed.add(question_idx)
        self.skipped_questions[question_idx] = reason

        print(
            f"Skipping question {question_idx + 1}: {reason}",
            flush=True
        )

        self._finish_research_answer_capture(
            "interrupted",
            correct=None,
        )

        self.active_question = [False, 0]
        self.active_buzz = [False, 0, 0, ""]
        self.answer_in_flight_until = None
        self.buzzer = ""
        self.prev_answers = []
        self.current_answer_text = ""

        self.socketio.emit(
            "alert",
            [
                "show",
                "Question unavailable. Skipping without penalty."
            ],
            to=self.gamecode
        )

        self.question += 1

        if self.question > self.questions_num:
            self.question = 1
            self.round += 1

        if self.round > self.rounds_num:

            self.round = self.rounds_num
            self.question = self.questions_num
            self.final_feedback = True

            self.active_gap_duration = (
                self.feedback_gap_duration()
            )

            self.active_gap = [True, time.time()]
            return

        # Short transition before the next question.
        self.active_gap_duration = max(
            float(self.gap_time),
            10.0 if self.spoken_feedback else 0.0
        )

        self.active_gap = [True, time.time()]


    def _record_completed_question(self, question_idx):

        if question_idx in self.skipped_questions:
            return

        try:
            import sys
            from pathlib import Path

            server_dir = str(
                Path(__file__).resolve().parent.parent
                / "quizzr-server"
            )

            if server_dir not in sys.path:
                sys.path.append(server_dir)

            from local_gameplay_progress import complete_question

            active_names = set(
                self._progress_lobby.get_players_list()
            )

            current_ids = self._progress_lobby.participant_uids

            participant_ids = [
                uid
                for username, uid in self._progress_participants.items()
                if username in active_names
                and current_ids.get(username) == uid
            ]

            complete_question(
                self.rating_session_id,
                question_idx,
                participant_ids
            )

        except Exception as exc:
            print(
                "Gameplay progress storage failed:",
                type(exc).__name__,
                flush=True
            )


    def _reading_rating_token(self, question_idx):
        """Authorize feedback for the selected human narration."""

        from reading_rating_tokens import issue_rating_token

        if self._reader(question_idx) != "human":
            return None

        if question_idx in self.skipped_questions:
            return None

        if not self._stream_is_ready(question_idx):
            return None

        reading_ids = getattr(self, "human_reading_ids", [])

        if not 0 <= question_idx < len(reading_ids):
            return None

        reading_id = reading_ids[question_idx]

        if not reading_id:
            return None

        if self.teams == 0:
            listeners = list(self.points.keys())
        else:
            listeners = [
                player
                for team in self.points
                for player in team
            ]

        try:
            return issue_rating_token(
                reading_id=reading_id,
                question_id=self.questions[question_idx][1],
                dataset=self.question_datasets[question_idx],
                stream_id=self.hls_rids[question_idx],
                game_id=self.rating_session_id,
                listeners=listeners
            )
        except Exception as exc:
            print(
                "Reading rating authorization unavailable:",
                type(exc).__name__,
                flush=True
            )
            return None


    def _reader(self, question_idx):
        """Who read question `question_idx` aloud ("human" / "tts"), or None if nobody did."""
        return self.readers[question_idx] if question_idx < len(self.readers) else None

    # returns the current game state
    # round #, question #, question time remaining, buzz time remaining, gap time remaining
    def gamestate(self):
        if not self.active_game:  # game is over
            return [self.active_game, 0, 0, 0, 0, 0, 0, self.points, [], "", None]
        if self.final_feedback:
            remaining = max(0.0, self.get_gap_time())

            if remaining <= 0:
                self.final_feedback = False
                self.active_gap = [False, 0]
                self.active_game = False
                self.round = 0
                self.question = 0

                threading.Thread(
                    target=self._save_game_safely,
                    daemon=True
                ).start()

                return [
                    False, 0, 0, 0, 0, 0, 0,
                    self.points,
                    self.prev_answers,
                    self.current_answer_text,
                    None
                ]

            transition = {
                "id": "final-feedback",
                "final_question": True,
                "first_question": False,
                "next_round": None,
                "next_question": None,
                "next_category": None,
                "previous_category": None,
                "category_changed": False,
                "remaining": remaining,
                "duration": self.active_gap_duration,
                "speech_completion": self.uses_speech_completion(),
                "waiting_for_audio": False,
            }

            return [
                True,
                self.rounds_num,
                self.questions_num,
                0,
                0,
                remaining,
                "",
                self.points,
                self.prev_answers,
                self.current_answer_text,
                transition,
            ]

        if self.active_gap[0]:  # between questions
            next_idx = ((self.round - 1) * self.questions_num) + self.question - 1
            # The next question's stream is being prepared in the background during this gap.
            if not self._stream_is_ready(next_idx):
                self._poll_stream(next_idx)
            # if gap time is over, move to question — unless its stream is still being prepared,
            # in which case hold the gap (bounded) rather than start a question with no audio.
            held_too_long = (
                self.get_gap_time() < -MAX_STREAM_WAIT_SECONDS
            )

            unavailable = (
                next_idx in self.stream_failed
                or (
                    held_too_long
                    and not self._stream_is_ready(next_idx)
                )
            )

            if self.get_gap_time() < 0 and unavailable:

                reason = (
                    "stream_preparation_failed"
                    if next_idx in self.stream_failed
                    else "stream_preparation_timeout"
                )

                self._skip_unavailable_question(
                    next_idx,
                    reason
                )

                return self.gamestate()

            if self.get_gap_time() < 0 and self._stream_is_ready(next_idx):
                question_idx = next_idx
                self.prev_answers = [] # clear previous answers
                self.current_answer_text = ""  # reveal belongs to the question that just ended

                self.socketio.emit(
                    "hlsupdate",
                    {
                        "rid": self.hls_rids[question_idx],
                        "token": self.hls_tokens[question_idx],
                        "classifiable": False,
                        # Read-aloud modes hide the prompt text, but only when a reading was actually
                        # made: if the voice failed (e.g. no `say` on a non-Mac server) the text is
                        # the only way left to get the question.
                        "show_text": (
                            self.is_trivia_mode
                            or self.question_mode == "text"
                            or not self._reader(question_idx)
                        ),
                        "reader": self._reader(question_idx),
                        "ratingToken": (
                            self._reading_rating_token(question_idx)
                        ),
                        "category": self.question_categories[question_idx],
                        "dataset": self.question_datasets[question_idx],
                        "modality": (
                            self.question_modalities[question_idx]
                            if self.is_trivia_mode else None
                        ),
                        "transcript": (
                            self.question_transcripts[question_idx]
                            if self.is_trivia_mode else None
                        ),
                        #     AudioClassifier.is_predictable(
                        #     self.answering_ids[self.round - 1][self.question - 1]
                        # ),
                    },
                    to=self.gamecode,
                )
                self.active_gap = [False, 0]
                self.active_question = [True, time.time()]

        if self.active_buzz[0]:  # in a buzz
            # An answer already being checked wins the race against its own deadline. The player
            # sent it while the buzz was live; a backend round-trip they can neither see nor
            # control must not turn that into a timeout. _check_answer() bounds how long this
            # can hold off the timeout.
            answering = (
                self.answer_in_flight_until is not None
            )

            if (
                answering
                and time.time() >= self.answer_in_flight_until
            ):
                expired_username = self.active_buzz[3]
                expired_buzz_start = self.active_buzz[1]

                self.answer_in_flight_until = None

                self._handle_answer_evaluation_failure(
                    expired_username,
                    expired_buzz_start
                )

                return
            # if buzz time is over, keep going through question
            if self.get_buzz_time() < 0 and not answering:
                if self.teams == 0:
                    self.points[self.active_buzz[3]] -= 5
                else:
                    for team in self.points:
                        if self.active_buzz[3] in team:
                            team[self.active_buzz[3]] -= 5
                self.active_question[1] = (
                    self.active_question[1]
                    + self.buzz_time
                    + getattr(self, "asr_retry_extension", 0.0)
                )
                timed_out_user = self.active_buzz[3] if len(self.active_buzz) > 3 else ""

                # RQ1: Explicitly preserve unanswered buzz attempts.
                self.buzz_recording[
                    self.round - 1
                ][self.question - 1].append([
                    "answer_timeout",
                    None,
                    self.get_buzz_time(),
                    timed_out_user
                ])

                self._record_asr_event(
                    "answer_timeout",
                    timed_out_user,
                    score_delta=-5,
                    retry_used=bool(
                        getattr(self, "asr_retry_used", False)
                    ),
                    remaining_after=self.get_buzz_time()
                )

                self._finish_research_answer_capture(
                    "timeout",
                    correct=None,
                )

                self.active_buzz = [False, 0, 0]
                self.buzzer = ""
                # Flag the timeout so the client can say why the answer box locked, instead of
                # just marking the player wrong for an answer they never got to send.
                self.socketio.emit(
                    "answeredincorrectly",
                    {"username": timed_out_user, "timedOut": True},
                    to=self.gamecode,
                )

        if self.active_question[0]:  # in a question
            # if question time is over, check round & question number- go to gap OR to next round OR end game
            unlock_next = True
            if self.get_question_time() <= 0:
                # Fetch the canonical answer unconditionally. It used to be fetched only when
                # nobody had answered correctly, which meant a correct answer was never revealed
                # — the client fell back to echoing the player's own text. That is wrong whenever
                # the player's wording only fuzzy-matched (answers are judged at 85% token_set
                # ratio, so "Mozart" scores as correct for "Wolfgang Amadeus Mozart"), and it
                # showed nothing at all to players who never buzzed.
                try:
                    correct_answer = requests.get(
                        os.environ.get("BACKEND_URL") + "/answer_full/" + str(self.answering_ids[self.round - 1][self.question - 1]),
                        timeout=HTTP_TIMEOUT,
                    ).json()
                    self.current_answer_text = correct_answer.get('answer', '') or ''
                except Exception as e:
                    print(f"Failed to fetch correct answer: {e}")
                    self.current_answer_text = ""
                # Still add it to the answers list when nobody got it, so the list is not empty.
                if self.current_answer_text and (
                    len(self.prev_answers) == 0
                    or not self.prev_answers[-1][1]
                    or self.prev_answers[-1][0] == 'Answered via classifier'
                ):
                    self.prev_answers.append([self.current_answer_text, True])

                completed_idx = (
                    (self.round - 1) * self.questions_num
                    + self.question - 1
                )

                self._record_completed_question(completed_idx)
                if completed_idx not in self.skipped_questions:
                    self.last_question_idx = completed_idx

                self.question += 1
                self.active_gap_duration = self.feedback_gap_duration()
                self.active_gap = [True, time.time()]
                self.active_question = [False, 0]

                if self.question > self.questions_num:
                    self.question = 1
                    self.round += 1
                    if self.round > self.rounds_num:
                        unlock_next = False
                        self.round = self.rounds_num
                        self.question = self.questions_num
                        self.final_feedback = True

                        # Preserve the final answer until the
                        # feedback period has finished.
                        self.active_gap = [True, time.time()]

                        return self.gamestate()

                if unlock_next:
                    question_idx = (
                            ((self.round - 1) * self.questions_num) + self.question - 1
                    )
                    self._poll_stream(question_idx, force=True)
                    

        transition = None

        if self.active_game and self.active_gap[0]:
            next_idx = (
                (self.round - 1) * self.questions_num
                + self.question - 1
            )

            next_category = (
                self.question_categories[next_idx]
                if 0 <= next_idx < len(self.question_categories)
                else None
            )

            previous_category = (
                self.question_categories[next_idx - 1]
                if 0 < next_idx < len(self.question_categories)
                else None
            )

            transition = {
                "id": f"{self.round}:{self.question}",
                "next_round": self.round,
                "next_question": self.question,
                "next_category": next_category,
                "next_dataset": (
                    self.question_datasets[next_idx]
                    if 0 <= next_idx < len(self.question_datasets)
                    else None
                ),
                "next_modality": (
                    self.question_modalities[next_idx]
                    if self.is_trivia_mode else None
                ),
                "previous_category": previous_category,
                "category_changed": (
                    previous_category is not None
                    and next_category is not None
                    and previous_category != next_category
                ),
                "remaining": max(0.0, self.get_gap_time()),
                "duration": self.active_gap_duration,
                "speech_completion": self.uses_speech_completion(),
                "waiting_for_audio": (
                    self.get_gap_time() <= 0
                    and not self._stream_is_ready(next_idx)
                ),
                "first_question": next_idx == 0,
            }

        return [
            self.active_game,
            self.round,
            self.question,
            self.get_question_time(),
            self.get_buzz_time(),
            max(0.0, self.get_gap_time()),  # stays at 0 while a held gap waits for its stream
            self.buzzer,
            self.points,
            self.prev_answers,
            self.current_answer_text,
            transition,
        ]

    # gets new question + tells HLS to get new question
    def get_new_question(self):
        return 1
        # question_idx = ((self.round-1) * self.questions_num) + self.question
        # hls_response = requests.post('http://127.0.0.1:3500/token',
        #                                 data={
        #                                     'handshake': os.environ.get("HLS_HANDSHAKE"),
        #                                     'qid': self.questions[question_idx][0]
        #                                 }
        #                              )
        # print(hls_response.text)
        # return {'token': hls_response['token'], 'rid': hls_response['rid']}

    def _record_buzz_playback(self, username, playback):
        """Store client-observed playback metadata for an accepted buzz."""
        import math

        def finite_number(value):
            if isinstance(value, bool):
                return None
            if not isinstance(value, (int, float)):
                return None
            try:
                return float(value) if math.isfinite(value) else None
            except (OverflowError, ValueError, TypeError):
                return None

        r = self.round - 1
        q = self.question - 1
        idx = r * self.questions_num + q

        data = playback if isinstance(playback, dict) else {}

        position = finite_number(data.get("currentTime"))
        browser_duration = finite_number(data.get("duration"))
        playback_rate = finite_number(data.get("playbackRate"))

        expected_stream = self.hls_rids[idx]
        reported_stream = data.get("streamId")

        stream_matches = (
            reported_stream is not None
            and str(reported_stream) == str(expected_stream)
        )

        loaded_stream = data.get("loadedStreamId")

        loaded_stream_matches = (
            expected_stream is not None
            and isinstance(loaded_stream, str)
            and loaded_stream == str(expected_stream)
        )

        question_matches = (
            data.get("round") == self.round
            and data.get("question") == self.question
        )

        ready_state = finite_number(data.get("readyState"))

        invalid_reasons = []

        if data.get("schemaVersion") != 1:
            invalid_reasons.append("missing_or_unsupported_schema")

        if not stream_matches:
            invalid_reasons.append("stream_mismatch")

        if not loaded_stream_matches:
            invalid_reasons.append("loaded_stream_mismatch")

        if not question_matches:
            invalid_reasons.append("question_mismatch")

        if position is None or position < 0:
            invalid_reasons.append("invalid_position")

        if ready_state is None or ready_state < 2:
            invalid_reasons.append("media_not_ready")

        if data.get("seeking") is not False:
            invalid_reasons.append("seeking_or_unknown")

        if browser_duration is not None and browser_duration <= 0:
            invalid_reasons.append("invalid_browser_duration")

        if (
            position is not None
            and browser_duration is not None
            and position > browser_duration + 0.1
        ):
            invalid_reasons.append("position_exceeds_duration")

        if playback_rate is None or playback_rate <= 0:
            invalid_reasons.append("invalid_playback_rate")

        reading_ids = getattr(self, "human_reading_ids", [])
        reading_id = (
            reading_ids[idx]
            if idx < len(reading_ids)
            else None
        )

        stream_metadata = getattr(
            self, "stream_playback_metadata", []
        )

        stream_info = (
            stream_metadata[idx]
            if idx < len(stream_metadata)
            else None
        ) or {}

        def sanitize_ranges(value):
            if not isinstance(value, list):
                return []

            result = []

            for item in value[:100]:
                if not isinstance(item, dict):
                    continue

                start = finite_number(item.get("start"))
                end = finite_number(item.get("end"))

                if (
                    start is not None
                    and end is not None
                    and 0 <= start <= end
                ):
                    result.append({
                        "start": start,
                        "end": end
                    })

            return result

        seekable_ranges = sanitize_ranges(
            data.get("seekableRanges")
        )

        buffered_ranges = sanitize_ranges(
            data.get("bufferedRanges")
        )

        played_ranges = sanitize_ranges(
            data.get("playedRanges")
        )

        volume = finite_number(data.get("volume"))

        if volume is not None and not 0 <= volume <= 1:
            volume = None

        attempts = self.buzz_playback_recording[r][q]

        event = {
            "schema_version": 1,
            "username": username,
            "round": self.round,
            "question": self.question,
            "attempt_number": len(attempts) + 1,
            "question_id": self.questions[idx][0],
            "qb_id": self.questions[idx][1],
            "dataset": self.question_datasets[idx],
            "modality": self.question_modalities[idx],
            "reader_mode": getattr(self, "reader_mode", None),
            "actual_reader": self._reader(idx),
            "human_reading_id": reading_id,
            "stream_id": expected_stream,
            "reported_stream_id": (
                reported_stream
                if isinstance(reported_stream, (str, int))
                else None
            ),
            "client_buzz_timestamp_ms": finite_number(
                data.get("capturedAtMs")
            ),
            "server_buzz_timestamp": self.active_buzz[1],
            "server_question_time_remaining": self.active_buzz[2],
            "raw_media_position_seconds": position,
            "browser_duration_seconds": browser_duration,
            "stream_duration_seconds": finite_number(
                stream_info.get("duration")
            ),
            "stream_lead_seconds": finite_number(
                stream_info.get("lead")
            ),
            "playback_timing": stream_info.get(
                "playback_timing"
            ),
            "playback_rate": playback_rate,
            "ready_state": ready_state,
            "network_state": finite_number(data.get("networkState")),
            "seekable_ranges": seekable_ranges,
            "buffered_ranges": buffered_ranges,
            "played_ranges": played_ranges,
            "volume": volume,
            "seekable_start_seconds": (
                seekable_ranges[0]["start"]
                if seekable_ranges else None
            ),
            "seekable_end_seconds": (
                seekable_ranges[-1]["end"]
                if seekable_ranges else None
            ),
            "total_played_seconds": sum(
                item["end"] - item["start"]
                for item in played_ranges
            ) if played_ranges else None,
            "loaded_stream_id": (
                loaded_stream
                if isinstance(loaded_stream, str)
                and len(loaded_stream) <= 128
                else None
            ),
            "loaded_stream_identity_matches": (
                loaded_stream_matches
            ),
            "stream_identity_matches": stream_matches,
            "question_identity_matches": question_matches,
            "capture_checks_passed": not invalid_reasons,
            "invalid_reasons": invalid_reasons,

            # Timeline mapping will be validated separately.
            "measurement_valid": False,
            "audio_position_seconds": None,
            "clue_position_seconds": None,
            "normalized_audio_position": None,
        }

        for field in ("paused", "ended", "seeking", "muted"):
            value = data.get(field)
            event[field] = value if isinstance(value, bool) else None

        # RQ1: Derive playback positions while retaining raw values.
        stream_duration = event["stream_duration_seconds"]

        timeline_reasons = []

        if stream_duration is None or stream_duration <= 0:
            timeline_reasons.append("missing_stream_duration")

        if not seekable_ranges:
            timeline_reasons.append("missing_seekable_range")

        if len(seekable_ranges) > 1:
            timeline_reasons.append("discontinuous_timeline")

        origin = (
            seekable_ranges[0]["start"]
            if seekable_ranges else None
        )

        timeline_duration = (
            seekable_ranges[-1]["end"] - origin
            if origin is not None else None
        )

        if (
            timeline_duration is not None
            and stream_duration is not None
            and abs(timeline_duration - stream_duration) > 0.25
        ):
            timeline_reasons.append("timeline_duration_mismatch")

        if (
            position is not None
            and origin is not None
            and position < origin - 0.05
        ):
            timeline_reasons.append("position_before_stream")

        if (
            position is not None
            and origin is not None
            and stream_duration is not None
            and position - origin > stream_duration + 0.1
        ):
            timeline_reasons.append("position_after_stream")

        event["timeline_origin_seconds"] = origin
        event["timeline_duration_seconds"] = timeline_duration
        event["timeline_validation_reasons"] = timeline_reasons
        event["timeline_checks_passed"] = not timeline_reasons

        event["provisional_audio_position_seconds"] = None
        event["provisional_normalized_audio_position"] = None
        event["question_segment_position_seconds"] = None
        event["normalized_question_segment_position"] = None
        event["before_question_segment"] = None
        event["after_question_segment"] = None

        if (
            event["capture_checks_passed"]
            and not timeline_reasons
        ):
            audio_position = min(
                stream_duration,
                max(0.0, position - origin)
            )

            event["provisional_audio_position_seconds"] = (
                audio_position
            )

            event["provisional_normalized_audio_position"] = (
                audio_position / stream_duration
            )

            timing = event["playback_timing"]

            if isinstance(timing, dict):
                segment_start = finite_number(
                    timing.get(
                        "question_segment_start_seconds"
                    )
                )

                segment_duration = finite_number(
                    timing.get(
                        "question_segment_duration_seconds"
                    )
                )

                if (
                    segment_start is not None
                    and segment_duration is not None
                    and segment_start >= 0
                    and segment_duration > 0
                    and segment_start + segment_duration
                        <= stream_duration + 0.25
                ):
                    segment_position = (
                        audio_position - segment_start
                    )

                    event["before_question_segment"] = (
                        segment_position < 0
                    )

                    event["after_question_segment"] = (
                        segment_position >= segment_duration
                    )

                    segment_position = min(
                        segment_duration,
                        max(0.0, segment_position)
                    )

                    event["question_segment_position_seconds"] = (
                        segment_position
                    )

                    event["normalized_question_segment_position"] = (
                        segment_position / segment_duration
                    )

        # RQ1: AUDITA original audio clip measurements.
        event.update({
            "original_clip_position_seconds": None,
            "normalized_original_clip_position": None,
            "before_original_clip": None,
            "after_original_clip": None,
            "audio_playback_phase": None,
            "original_clip_boundary_valid": False,
        })

        audio_position = event.get(
            "provisional_audio_position_seconds"
        )

        timing = event.get("playback_timing")

        if (
            audio_position is not None
            and isinstance(timing, dict)
            and timing.get("segment_type")
                == "prompt_and_original_clip"
        ):
            clip_start = finite_number(
                timing.get("original_clip_start_seconds")
            )

            clip_duration = finite_number(
                timing.get("original_clip_duration_seconds")
            )

            prompt_duration = finite_number(
                timing.get("prompt_duration_seconds")
            )

            gap_duration = finite_number(
                timing.get("prompt_clip_gap_seconds")
            )

            source_duration = finite_number(
                timing.get("source_audio_duration_seconds")
            )

            if (
                clip_start is not None
                and clip_duration is not None
                and prompt_duration is not None
                and gap_duration is not None
                and source_duration is not None
                and stream_duration is not None
                and clip_start >= 0
                and clip_duration > 0
                and prompt_duration >= 0
                and gap_duration >= 0
                and abs(
                    clip_start
                    - prompt_duration
                    - gap_duration
                ) <= 0.01
                and abs(
                    source_duration
                    - clip_start
                    - clip_duration
                ) <= 0.01
                and abs(
                    source_duration - stream_duration
                ) <= 0.25
            ):
                clip_end = clip_start + clip_duration

                relative_position = (
                    audio_position - clip_start
                )

                clip_position = min(
                    clip_duration,
                    max(0.0, relative_position)
                )

                event["original_clip_position_seconds"] = (
                    clip_position
                )

                event["normalized_original_clip_position"] = (
                    clip_position / clip_duration
                )

                event["before_original_clip"] = (
                    audio_position < clip_start
                )

                event["after_original_clip"] = (
                    audio_position >= clip_end
                )

                event["original_clip_boundary_valid"] = True

                if audio_position < prompt_duration:
                    phase = "spoken_prompt"

                elif audio_position < clip_start:
                    phase = "prompt_clip_gap"

                elif audio_position < clip_end:
                    phase = "original_audio_clip"

                else:
                    phase = "after_original_clip"

                event["audio_playback_phase"] = phase

        attempts.append(event)

    # makes adjustments to timers when buzzing
    def _record_asr_event(self, event, username, **fields):
        """Record private research telemetry without changing gameplay."""
        try:
            r = self.round
            q = self.question

            if not (
                1 <= r <= self.rounds_num
                and 1 <= q <= self.questions_num
            ):
                return False

            qid = self.answering_ids[r - 1][q - 1]

            return asr_retry_research.record_event(
                event,
                self.rating_session_id,
                username,
                r,
                q,
                qid,
                attempt_number=1,
                **fields
            )

        except Exception as exc:
            print(
                "ASR event logging failed:",
                type(exc).__name__,
                flush=True
            )
            return False


    def _finish_research_answer_capture(
        self, outcome, **metadata
    ):
        callback = getattr(
            self, "answer_capture_callback", None
        )

        if callback is None:
            return

        try:
            callback(self, outcome, **metadata)
        except Exception as exc:
            print(
                "Research capture callback failed:",
                type(exc).__name__,
                flush=True,
            )

    def buzz(self, username, playback=None):
        if self.active_buzz[0] or not self.active_question[0]:
            return 0
        elif any(username in sublist for sublist in self.buzz_recording[self.round - 1][self.question - 1]):
            return 1
        else:
            self.asr_retry_used = False
            self.asr_retry_extension = 0.0
            self.buzzer = username
            self.active_buzz = [True, time.time(), self.get_question_time(), username]
            self.buzz_recording[self.round - 1][self.question - 1].append(
                ["buzz", self.active_buzz[2], username]
            )
            # Research logging must not change gameplay behavior.
            try:
                self._record_buzz_playback(username, playback)
            except Exception as exc:
                print(
                    f"RQ1 playback logging failed: {type(exc).__name__}",
                    flush=True
                )

            self.asr_retry_request_logged = False
            self.asr_retry_resumed_logged = False

            self._record_asr_event(
                "buzz_accepted",
                username,
                retry_used=False
            )

            print("Buzzed at: " + str(self.active_buzz[2]))
            return 2

    def request_asr_retry(
        self, username, round_num, question_num,
        trigger="unknown"
    ):
        """Grant one speech-capture retry during an active buzz."""

        if not self.active_game or not self.active_buzz[0]:
            print("ASR_RETRY_DIAG: inactive_game_or_buzz", flush=True)
            return False

        if not self.active_question[0] or self.active_gap[0]:
            print("ASR_RETRY_DIAG: inactive_question_or_gap", flush=True)
            return False

        if not username or self.buzzer != username:
            print("ASR_RETRY_DIAG: wrong_player", flush=True)
            return False

        if self.active_buzz[3] != username:
            print("ASR_RETRY_DIAG: buzz_owner_mismatch", flush=True)
            return False

        if round_num != self.round or question_num != self.question:
            print("ASR_RETRY_DIAG: identity_mismatch",
                  "requested:", round_num, question_num,
                  "actual:", self.round, self.question,
                  flush=True)
            return False

        # Bound request telemetry to one request per accepted buzz.
        if not getattr(self, "asr_retry_request_logged", False):
            self.asr_retry_request_logged = True

            self._record_asr_event(
                "retry_requested",
                username,
                trigger=trigger,
                remaining_before=self.get_buzz_time()
            )
            log_decision = True
        else:
            log_decision = False

        if getattr(self, "asr_retry_used", False):
            if log_decision:
                self._record_asr_event(
                    "retry_rejected",
                    username,
                    trigger=trigger,
                    reason="already_used"
                )
            return False

        if self.answer_in_flight_until is not None:
            if log_decision:
                self._record_asr_event(
                    "retry_rejected",
                    username,
                    trigger=trigger,
                    reason="evaluation_in_progress"
                )
            return False

        remaining = self.get_buzz_time()

        if remaining <= 0:
            if log_decision:
                self._record_asr_event(
                    "retry_rejected",
                    username,
                    trigger=trigger,
                    reason="timer_expired",
                    remaining_before=remaining
                )
            return False

        self.asr_retry_used = True

        self.asr_retry_extension = (
            15.0 + max(10.0 - remaining, 0.0)
        )

        self._record_asr_event(
            "retry_granted",
            username,
            trigger=trigger,
            reason="granted",
            remaining_before=remaining,
            extension_seconds=self.asr_retry_extension,
            remaining_after=remaining + self.asr_retry_extension,
            retry_used=True
        )

        return True

    def record_asr_retry_resumed(
        self, username, round_num, question_num
    ):
        """Record a client-reported recovery notification."""

        if not self.active_game or not self.active_buzz[0]:
            return False

        if not self.active_question[0] or self.active_gap[0]:
            return False

        if not username or self.buzzer != username:
            return False

        if self.active_buzz[3] != username:
            return False

        if round_num != self.round or question_num != self.question:
            return False

        if not getattr(self, "asr_retry_used", False):
            return False

        if getattr(self, "asr_retry_resumed_logged", False):
            return False

        if self.answer_in_flight_until is not None:
            return False

        remaining = self.get_buzz_time()

        if remaining <= 0:
            return False

        recorded = self._record_asr_event(
            "microphone_resumed",
            username,
            retry_used=True,
            remaining_after=remaining
        )

        if recorded:
            self.asr_retry_resumed_logged = True

        return bool(recorded)

    @staticmethod
    def _clean_alternatives(alternatives):
        """The client's n-best transcripts as compact JSON for /answer (the DAN answer judge), or
        None. Bounded so a client can't make the request huge: at most 6 transcripts of 200 chars."""
        if not isinstance(alternatives, list):
            return None
        out = []
        for a in alternatives[:6]:
            if not isinstance(a, dict) or not isinstance(a.get("text"), str) or not a["text"].strip():
                continue
            try:
                conf = max(0.0, min(1.0, float(a.get("conf") or 0)))
            except (TypeError, ValueError):
                conf = 0.0
            out.append({"text": a["text"].strip()[:200], "conf": round(conf, 4)})
        return json.dumps(out) if out else None

    def _check_answer(self, answer, qid, alternatives=None):
        """
        Ask the backend whether `answer` is correct.

        The claim around the request is the whole point of this helper. requests.get() is
        monkey-patched by eventlet, so it YIELDS, and emit_game_state() runs every 0.1s on the
        same hub. A buzz that crossed its deadline during the request was therefore timed out by
        that loop: the player was docked 5 points and told "buzz timed out", and the answer they
        had actually sent in time was then thrown away by the `active_buzz` recheck that follows
        each call site. That is the "I said Submit and it says the buzz timed out" report — the
        answer was sent, it just lost a race it should never have been in.
        """
        # An empty submit (the player gave up) is simply wrong. Sent to the backend it came back
        # as a 400 with no "correct" key, the KeyError killed the handler, and the buzz then hung
        # until it timed out.
        if not answer or not answer.strip():
            return False
        evaluation_started = time.monotonic()

        evaluation_deadline = (
            time.time() + ANSWER_GRACE_SECONDS
        )

        self.answer_in_flight_until = evaluation_deadline

        try:
            response = requests.get(
                os.environ.get("BACKEND_URL") + "/answer",
                params={"a": answer, "qid": qid, **({"alts": alternatives} if alternatives else {})},
                headers={"Authorization": self.auth_token},
                timeout=ANSWER_HTTP_TIMEOUT,
            )

            response.raise_for_status()

            payload = response.json()

            if not isinstance(payload, dict):
                raise ValueError("Invalid answer response")

            verdict = payload.get("correct")

            if type(verdict) is not bool:
                raise ValueError("Missing valid answer verdict")

            elapsed = time.monotonic() - evaluation_started

            if self.answer_in_flight_until != evaluation_deadline:

                print(
                    f"Answer evaluation expired for qid {qid}: "
                    f"{elapsed:.3f}s",
                    flush=True
                )

                return None

            print(
                f"Answer evaluation completed for qid {qid}: "
                f"correct={verdict}, elapsed={elapsed:.3f}s",
                flush=True
            )

            return verdict
        except Exception as e:
            # Infrastructure failure is not an incorrect answer.
            print(
                f"Answer evaluation unavailable for qid {qid}: "
                f"{type(e).__name__}, "
                f"elapsed={time.monotonic() - evaluation_started:.3f}s",
                flush=True
            )
            return None
        finally:
            if self.answer_in_flight_until == evaluation_deadline:
                self.answer_in_flight_until = None

    # check answer while buzzed

    def _handle_answer_evaluation_failure(
        self,
        username,
        buzz_start
    ):
        """Release the buzz without awarding or deducting points."""

        # Restore question time spent waiting for evaluation.
        self.active_question[1] += (
            time.time() - buzz_start
        )

        self._finish_research_answer_capture(
            "evaluation_failed",
            correct=None,
        )

        # Do not attach stale answer metadata to a new upload.
        self.last_answer_meta = None

        # Preserve an explicit non-verdict in the game recording.
        self.buzz_recording[
            self.round - 1
        ][self.question - 1].append([
            "answer_evaluation_failed",
            None,
            self.get_buzz_time(),
            username
        ])

        self._record_asr_event(
            "answer_evaluation_failed",
            username,
            score_delta=0,
            retry_used=bool(
                getattr(self, "asr_retry_used", False)
            ),
            remaining_after=self.get_buzz_time()
        )

        self.active_buzz = [False, 0]
        self.buzzer = ""

        self.socketio.emit(
            "answeredincorrectly",
            {
                "username": username,
                "evaluationFailed": True,
                "timedOut": False
            },
            to=self.gamecode
        )

        self.socketio.emit(
            "alert",
            [
                "show",
                "Answer evaluation is temporarily unavailable. "
                "No points were deducted."
            ],
            to=self.gamecode
        )

        return True


    def answer(self, username, answer, alternatives=None):
        # if game is over, return 0
        if not self.active_buzz[0]:
            return False
        elif self.answer_in_flight_until is not None:
            # A second submit (double click, Enter + spoken "submit") while the first is still
            # being checked. None tells the handler to drop it quietly; the first one decides.
            return None
        else:
            buzz_start = self.active_buzz[1]
            original_buzz = self.active_buzz
            original_round = self.round
            original_question = self.question

            correct = self._check_answer(
                answer, self.answering_ids[self.round - 1][self.question - 1],
                self._clean_alternatives(alternatives),
            )

            if (
                not self.active_buzz[0]
                or self.active_buzz is not original_buzz
                or self.active_buzz[1] != buzz_start
                or self.round != original_round
                or self.question != original_question
                or self.buzzer != username
            ):
                return None

            if correct is None:
                return self._handle_answer_evaluation_failure(
                    username,
                    buzz_start
                )

            self._finish_research_answer_capture(
                "submitted",
                answer=answer,
                correct=bool(correct),
            )

            # Record metadata for the socket server to attach to the uploaded answer audio
            self.last_answer_meta = {
                "qid": self.answering_ids[self.round - 1][self.question - 1],
                "correct": correct,
                "answer": answer,
                "username": username,
            }
            print(
                "qb_id for current question: "
                + str(self.answering_ids[self.round - 1][self.question - 1])
            )
            print(
                answer
                + " for Q:"
                + str(self.question)
                + "/R:"
                + str(self.round)
                + " was "
                + ("correct" if correct else "incorrect")
            )
            self.prev_answers.append([answer, correct])
            self.active_question[1] = (
                    time.time() - buzz_start + self.active_question[1]
            )  # readjust active question timer
            self.buzz_recording[self.round - 1][self.question - 1].append(
                ["answer", correct, self.get_buzz_time(), username]
            )

            self._record_asr_event(
                "answer_correct" if correct else "answer_incorrect",
                username,
                score_delta=10 if correct else -5,
                retry_used=bool(
                    getattr(self, "asr_retry_used", False)
                ),
                remaining_after=self.get_buzz_time()
            )

            if correct:
                self.active_question[1] = (
                        time.time()
                        - self.active_question[1]
                        - self.rounds[self.round - 1][self.question - 1]
                )  # readjust active question timer
                if self.teams == 0:
                    self.points[username] += 10
                else:
                    for team in self.points:
                        if username in team:
                            team[username] += 10
                self.socketio.emit(
                    "answeredcorrectly", {"username": username}, to=self.gamecode
                )
            else:
                if self.teams == 0:
                    self.points[username] -= 5
                else:
                    for team in self.points:
                        if username in team:
                            team[username] -= 5
                self.socketio.emit(
                    "answeredincorrectly", {"username": username}, to=self.gamecode
                )
            print(self.points)
            self.active_buzz = [False, 0]
            self.buzzer = ""
            return True

        # check answer while buzzed

    def classifier_answer(self, username, transcription):
        print("classifier_answer reached with transcription: " + transcription)
        if not self.active_buzz[0]:
            print("classifier_answer no active buzz")
            return False
        elif self.answer_in_flight_until is not None:
            return None
        else:
            qid = self.answering_ids[self.round - 1][self.question - 1]
            buzz_start = self.active_buzz[1]
            original_buzz = self.active_buzz
            original_round = self.round
            original_question = self.question

            correct = self._check_answer(transcription, qid)

            if (
                not self.active_buzz[0]
                or self.active_buzz is not original_buzz
                or self.active_buzz[1] != buzz_start
                or self.round != original_round
                or self.question != original_question
                or self.buzzer != username
            ):
                return None

            if correct is None:
                return self._handle_answer_evaluation_failure(
                    username,
                    buzz_start
                )
            print(
                "qb_id for current question: "
                + str(self.answering_ids[self.round - 1][self.question - 1])
            )
            print(
                "Whisper transcript '"
                + transcription
                + "' for Q:"
                + str(self.question)
                + "/R:"
                + str(self.round)
                + " was "
                + ("correct" if correct else "incorrect")
            )
            self._finish_research_answer_capture(
                "submitted",
                answer=transcription,
                correct=bool(correct),
            )

            self.prev_answers.append([transcription or "Answered via Whisper", correct])
            self.active_question[1] = (
                    time.time() - buzz_start + self.active_question[1]
            )  # readjust active question timer
            self.buzz_recording[self.round - 1][self.question - 1].append(
                ["answer", correct, self.get_buzz_time(), username]
            )

            self._record_asr_event(
                "answer_correct" if correct else "answer_incorrect",
                username,
                score_delta=10 if correct else -5,
                retry_used=bool(
                    getattr(self, "asr_retry_used", False)
                ),
                remaining_after=self.get_buzz_time()
            )

            if correct:
                self.active_question[1] = (
                        time.time()
                        - self.active_question[1]
                        - self.rounds[self.round - 1][self.question - 1]
                )  # readjust active question timer
                if self.teams == 0:
                    self.points[username] += 10
                else:
                    for team in self.points:
                        if username in team:
                            team[username] += 10
                self.socketio.emit(
                    "answeredcorrectly", {"username": username}, to=self.gamecode
                )
            else:
                if self.teams == 0:
                    self.points[username] -= 5
                else:
                    for team in self.points:
                        if username in team:
                            team[username] -= 5
                self.socketio.emit(
                    "answeredincorrectly", {"username": username}, to=self.gamecode
                )
            print(self.points)
            self.active_buzz = [False, 0]
            self.buzzer = ""
            return True

    # get remaining question time
    def request_next_question(
        self, username, round_num, question_num, in_transition
    ):
        if (
            not self.active_game
            or self.teams != 0
            or set(self.points) != {username}
            or self.active_buzz[0]
            or self.answer_in_flight_until is not None
            or self.final_feedback
            or round_num != self.round
            or question_num != self.question
            or in_transition != bool(self.active_gap[0])
        ):
            return False

        r = self.round - 1
        q = self.question - 1

        if self.active_gap[0]:
            q -= 1
            if q < 0:
                r -= 1
                q = self.questions_num - 1
            if r < 0:
                return False
        elif not self.active_question[0]:
            return False

        # Require a completed, evaluated answer.
        attempts = self.buzz_recording[r][q]

        if not any(
            len(event) >= 4
            and event[0] == "answer"
            and isinstance(event[1], bool)
            and event[3] == username
            for event in attempts
        ):
            return False

        if self.active_gap[0]:
            self.active_gap[1] -= (
                max(0, self.get_gap_time()) + 0.1
            )
        else:
            self.active_question[1] -= (
                max(0, self.get_question_time()) + 0.1
            )

        return True

    def get_question_time(self):
        # if in the middle of a buzz, set the question time to the buzz time
        # if game is over, return 0
        if not self.active_game:
            return 0

        if self.active_question[0]:
            if self.active_buzz[0]:
                return self.active_buzz[2]
            else:
                return (
                        self.active_question[1]
                        + self.rounds[self.round - 1][self.question - 1]
                        - time.time()
                )
        else:
            return self.rounds[self.round - 1][self.question - 1]

    # get remaining buzz time
    def get_buzz_time(self):
        if not self.active_game:
            return 0

        if self.active_buzz[0]:
            return (
                self.active_buzz[1]
                + self.buzz_time
                + getattr(self, "asr_retry_extension", 0.0)
                - time.time()
            )
        else:
            return self.buzz_time

    def uses_speech_completion(self):
        return (
            self.spoken_feedback
            and self.teams == 0
            and len(self.points) == 1
        )

    def complete_spoken_feedback(self, username, transition_id):
        if not self.active_game or not self.active_gap[0]:
            return False

        if not self.uses_speech_completion():
            return False

        if username not in self.points:
            return False

        expected_id = (
            "final-feedback"
            if self.final_feedback
            else f"{self.round}:{self.question}"
        )

        if transition_id != expected_id:
            return False

        elapsed = time.time() - self.active_gap[1]

        # Preserve the configured minimum gap and allow
        # one second of silence after speech finishes.
        self.active_gap_duration = min(
            self.active_gap_duration,
            max(float(self.gap_time), 10.0, elapsed + 1.0)
        )

        return True

    def feedback_gap_duration(self):
        """Allow time for spoken answer feedback between questions."""

        # Preserve time for visual answer feedback and
        # optional human-recording ratings.
        minimum_gap = max(float(self.gap_time), 10.0)

        if not self.spoken_feedback:
            return minimum_gap

        canonical = str(self.current_answer_text or "")

        submissions = [
            str(answer[0])
            for answer in self.prev_answers
            if answer and answer[0]
        ]

        longest_submission = max(
            (len(value.split()) for value in submissions),
            default=0
        )

        # Include feedback wording, answer text, category,
        # question number, and a short silence before playback.
        word_count = (
            len(canonical.split())
            + longest_submission
            + 20
        )

        estimated_seconds = word_count / 2.3 + 2.0

        return max(
            minimum_gap,
            (
                min(60.0, max(20.0, estimated_seconds + 10.0))
                if self.uses_speech_completion()
                else min(30.0, estimated_seconds)
            )
        )

    # get remaining gap time
    def get_gap_time(self):
        if not self.active_game:
            return 0

        if not self.active_gap[0]:
            return self.gap_time
        return self.active_gap[1] + self.active_gap_duration - time.time()

    def _save_game_safely(self):
        try:
            self.save_game()
        except Exception as e:
            print(f"Saving game {self.gamecode} failed: {e}")

    # save game's buzz times into text
    def save_game(self):

        self.recording_json["buzz_recording"] = self.buzz_recording

        self.recording_json["buzz_playback_recording"] = (
            self.buzz_playback_recording
        )
        self.recording_json["buzz_playback_schema_version"] = 1

        self.recording_json["stream_playback_metadata"] = getattr(
            self, "stream_playback_metadata", []
        )
        self.recording_json["settings"] = {}
        self.recording_json["settings"]["gamemode"] = self.gamemode
        self.recording_json["settings"]["question_mode"] = self.question_mode

        if self.is_trivia_mode:
            self.recording_json["settings"]["reader_mode"] = (
                self.reader_mode
            )
        self.recording_json["settings"]["question_category"] = self.question_category
        self.recording_json["settings"]["audio_category"] = self.audio_category
        self.recording_json["settings"]["text_category"] = self.text_category
        self.recording_json["settings"]["question_format"] = self.question_format
        self.recording_json["settings"]["rounds_num"] = self.rounds_num
        self.recording_json["settings"]["questions_num"] = self.questions_num
        self.recording_json["settings"]["tiebreaker"] = self.tiebreaker
        self.recording_json["settings"]["buzz_time"] = self.buzz_time
        self.recording_json["settings"]["post_buzz_time"] = self.post_buzz_time
        self.recording_json["settings"]["gap_time"] = self.gap_time
        self.recording_json["settings"]["teams"] = self.teams
        self.recording_json["settings"]["players"] = self.players
        self.recording_json["date"] = self.date
        self.recording_json["questions"] = [
            {
                "id": question[0],
                "qb_id": question[1],
                # seconds on the question clock, so the backend can turn buzz times into "how far
                # into the question" for the question-quality stats (question_quality.py)
                "length": question[2],
                "category": self.question_categories[idx],
                "modality": self.question_modalities[idx],
                "skipped": idx in self.skipped_questions,
                "skip_reason": self.skipped_questions.get(idx),
            }
            for idx, question in enumerate(self.questions)
        ]

        # POST SCORES TO LEADERBOARDS
        pointsObj = {}
        if self.teams == 0:
            pointsObj["ratings"] = self.points
        else:
            pointsObj["ratings"] = copy.deepcopy(self.points[0])
            pointsObj["ratings"].update(self.points[1])
        requests.post(
            os.environ.get("BACKEND_URL") + "/game/ratings",
            json=pointsObj,
            timeout=SETUP_HTTP_TIMEOUT,
        )
        

        # POST RECORDING
        recording_code = rd.database.add_recording(self.recording_json)
        requests.post(
            os.environ.get("BACKEND_URL") + "/game",
            json={"id": recording_code, "session": self.recording_json},
            timeout=SETUP_HTTP_TIMEOUT,
        )
        print(
            "Recording of game "
            + str(self.gamecode)
            + " saved at "
            + str(recording_code)
        )
