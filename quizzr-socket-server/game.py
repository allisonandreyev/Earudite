# from inference.audio import AudioClassifier
import re
import time
import requests
import random
import json
import recordings_database as rd
import os
import copy
import threading
# from inference.classify import classify_and_upload

# os.environ.get("HLS_HANDSHAKE") = "Lt`cw%Y9sg*bJ_~KZ#;|rbfI)nx[r5"
# export HLS_os.environ.get("HLS_HANDSHAKE")="Lt\`cw%Y9sg*bJ_~KZ#;|rbfI)nx[r5"


# returns the final time of a VTT string passed in, in seconds
def get_final_time(vtt):
    # The latest cue end anywhere in the VTT. This used to read only the seconds field of the
    # second-to-last line, so any question longer than a minute (most QANTA readings come close,
    # and some run to 2.5 minutes) lost its minutes: a 01:12 question got a 12-second clock.
    ends = re.findall(r"-->\s*((?:\d+:)?\d+:\d+(?:\.\d+)?)", vtt)
    if not ends:
        return float(vtt.split("\n")[-2].split(":")[-1])
    total = 0.0
    for stamp in ends:
        seconds = 0.0
        for part in stamp.split(":"):
            seconds = seconds * 60 + float(part)
        total = max(total, seconds)
    return total


def get_minutes_seconds(seconds):
    minutes = seconds // 60
    seconds %= 60

    return "%02dm%02ds" % (minutes, seconds)


# How long an answer being checked against the backend may hold off the buzz timeout.
# Generous versus a normal /answer round-trip, but bounded: a slow or hung backend must not be
# able to freeze a question forever.
ANSWER_GRACE_SECONDS = 10

# Every backend call below used to have no timeout. They run on the eventlet hub, and the ones in
# gamestate() run inside emit_game_state — ONE loop that serves every game — so a single slow
# /answer_full or HLS unlock stopped the clock and all broadcasts for every game at once. That is
# the "game froze" report. Bounded now; a failed call degrades that one step instead.
HTTP_TIMEOUT = 5
# Answer checks must finish inside the grace window so the timeout below can still fire.
ANSWER_HTTP_TIMEOUT = ANSWER_GRACE_SECONDS - 2
# Game setup fetches a VTT per question, so it gets more room than a single in-game call.
SETUP_HTTP_TIMEOUT = 15
# The HLS server prepares only question 1 before the game starts; every later stream (clip
# download, transcode, spoken reading) is prepared in the background while earlier questions and
# the cooldown gaps play. During each gap the next stream is polled at most this often...
STREAM_POLL_SECONDS = 1.0
# ...and if it is still not ready when the gap ends, the gap is held this long at most before the
# question starts anyway (it then simply plays once its files appear).
MAX_STREAM_WAIT_SECONDS = 60


class Game:
    def __init__(self, lobby, socketio):
        # TODO Set settings according to game type
        self.good_game = True

        # game settings
        self.gamecode = lobby.settings["code"]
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
        self.auth_token = lobby.auth_token
        # "text" | "human" | "tts" — see lobby.QUESTION_MODES. In the two read-aloud modes the HLS
        # server puts a spoken reading of the prompt in front of each clip.
        self.question_mode = lobby.settings.get("question_mode", "text")
        self.readers = []  # per question: who read it aloud ("human" / "tts"), or None
        self.stream_ready = []  # per question: HLS stream prepared and its lead applied
        self._last_stream_poll = 0.0

        # HLS Tokens
        self.socketio = socketio
        self.hls_rids = []
        self.hls_tokens = []
        try:
            params = {"batchSize": self.questions_num * self.rounds_num,
                      # "audita" (audio clips) or "qanta" (quiz bowl read by TTS) — lobby.QUESTION_SETS
                      "dataset": lobby.settings.get("question_set", "audita")}
            if self.question_mode == "human":
                params["humanOnly"] = "1"
            q_response = requests.get(
                os.environ.get("BACKEND_URL") + "/question",
                params=params,
                headers={"Authorization": self.auth_token},
                timeout=SETUP_HTTP_TIMEOUT,
            )
            if self.question_mode == "human" and q_response.status_code == 404:
                self.good_game = False
                socketio.emit("startgamefailed", to=self.gamecode)
                socketio.emit("alert", ["error", "No questions have been read aloud by a person yet. "
                                        "Record some on the Record page, or pick another question mode."],
                              to=self.gamecode)
                return
            raw_questions = q_response.json()["results"]
            # Fewer questions than asked for (only possible in human mode, where the pool is the
            # recorded questions): play what there is as a single round rather than failing.
            if len(raw_questions) < self.questions_num * self.rounds_num:
                self.rounds_num = 1
                self.questions_num = len(raw_questions)
                socketio.emit("alert", ["show", f"Only {len(raw_questions)} question(s) have a human "
                                        "reading, so this game is shorter."], to=self.gamecode)
            self.questions = []  # id, qb_id, time length
            for question in raw_questions:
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
                        "mode": self.question_mode,
                    },
                    # A reading has to be synthesised and mixed per question, on top of the
                    # transcode, so read-aloud games get more time to prepare.
                    timeout=SETUP_HTTP_TIMEOUT * (1 if self.question_mode == "text" else 3),
                )
                print(hls_response.json())
                self.readers = [None] * len(self.questions)
                self.stream_ready = [False] * len(self.questions)
                for pair in hls_response.json()["streams"]:
                    idx = [x[0] for x in self.questions].index(pair["qid"])
                    self.hls_rids[idx] = pair["rid"]
                    # Only question 1 is prepared by now; the rest report ready=False and are
                    # picked up by _poll_stream() during the gap before each of them.
                    if pair.get("ready", True):
                        # The reading plays before the clip inside the same stream, so the question
                        # clock has to run that much longer or the reading eats the clip's time.
                        self.questions[idx][2] += float(pair.get("lead") or 0)
                        self.readers[idx] = pair.get("reader")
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

            # for game state
            self.active_game = True  # active
            self.active_question = [False, 0]  # active, time started
            self.active_buzz = [
                False,
                0,
                0,
                "",
            ]  # active, time started, question time remaining at buzz, username
            self.active_gap = [True, time.time()]  # active, time started
            self.round = 1  # current round
            self.question = 1  # current question
            self.buzzer = ""  # username of person who buzzed
            self.prev_answers = []
            # Canonical answer for the question that just ended, held for the whole gap so the
            # client can always reveal it. Empty while a question is still in progress.
            self.current_answer_text = ""
            self.last_question_idx = None  # flat index of the question that most recently ended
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
            self.rounds[r][q] += float(resp.get("lead") or 0)
            self.readers[question_idx] = resp.get("reader")
            self.stream_ready[question_idx] = True

    def _reader(self, question_idx):
        """Who read question `question_idx` aloud ("human" / "tts"), or None if nobody did."""
        return self.readers[question_idx] if question_idx < len(self.readers) else None

    # returns the current game state
    # round #, question #, question time remaining, buzz time remaining, gap time remaining
    def gamestate(self):
        if not self.active_game:  # game is over
            return [self.active_game, 0, 0, 0, 0, 0, 0, self.points, [], ""]
        if self.active_gap[0]:  # between questions
            next_idx = ((self.round - 1) * self.questions_num) + self.question - 1
            # The next question's stream is being prepared in the background during this gap.
            if not self._stream_is_ready(next_idx):
                self._poll_stream(next_idx)
            # if gap time is over, move to question — unless its stream is still being prepared,
            # in which case hold the gap (bounded) rather than start a question with no audio.
            held_too_long = self.get_gap_time() < -MAX_STREAM_WAIT_SECONDS
            if self.get_gap_time() < 0 and (self._stream_is_ready(next_idx) or held_too_long):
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
                        "show_text": self.question_mode == "text" or not self._reader(question_idx),
                        "reader": self._reader(question_idx),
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
                and time.time() < self.answer_in_flight_until
            )
            # if buzz time is over, keep going through question
            if self.get_buzz_time() < 0 and not answering:
                if self.teams == 0:
                    self.points[self.active_buzz[3]] -= 5
                else:
                    for team in self.points:
                        if self.active_buzz[3] in team:
                            team[self.active_buzz[3]] -= 5
                self.active_question[1] = self.active_question[1] + self.buzz_time
                timed_out_user = self.active_buzz[3] if len(self.active_buzz) > 3 else ""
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
                # Remember which question just ended: the rating popup appears after the game has
                # moved on, so in-game feedback must target this one, not the now-current question.
                self.last_question_idx = ((self.round - 1) * self.questions_num) + self.question - 1
                # Who read it: the popup only offers "rate the recording" when a person did. Sent now,
                # before the gamestate that moves the question on, so it is there when the popup opens.
                self.socketio.emit("questionended", {"reader": self._reader(self.last_question_idx)},
                                   to=self.gamecode)
                self.question += 1
                self.active_gap = [True, time.time()]
                self.active_question = [False, 0]

                if self.question > self.questions_num:
                    self.question = 1
                    self.round += 1
                    if self.round > self.rounds_num:
                        unlock_next = False
                        self.round = 0
                        self.question = 0
                        self.active_gap = [False, 0]
                        self.active_game = False
                        # Off the game loop: save_game makes several blocking backend/DB
                        # calls, and emit_game_state serves every game on the server.
                        threading.Thread(target=self._save_game_safely, daemon=True).start()

                if unlock_next:
                    question_idx = (
                            ((self.round - 1) * self.questions_num) + self.question - 1
                    )
                    self._poll_stream(question_idx, force=True)
                    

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

    # makes adjustments to timers when buzzing
    def buzz(self, username):
        if self.active_buzz[0] or not self.active_question[0]:
            return 0
        elif any(username in sublist for sublist in self.buzz_recording[self.round - 1][self.question - 1]):
            return 1
        else:
            self.buzzer = username
            self.active_buzz = [True, time.time(), self.get_question_time(), username]
            self.buzz_recording[self.round - 1][self.question - 1].append(
                ["buzz", self.active_buzz[2], username]
            )
            print("Buzzed at: " + str(self.active_buzz[2]))
            return 2

    @staticmethod
    def _clean_alternatives(alternatives):
        """The client's n-best transcripts as compact JSON for /answer, or None. Bounded so a client
        can't make the request huge: at most 6 transcripts of 200 characters."""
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
        self.answer_in_flight_until = time.time() + ANSWER_GRACE_SECONDS
        try:
            return json.loads(
                requests.get(
                    os.environ.get("BACKEND_URL") + "/answer",
                    params={"a": answer, "qid": qid, **({"alts": alternatives} if alternatives else {})},
                    headers={"Authorization": self.auth_token},
                    timeout=ANSWER_HTTP_TIMEOUT,
                ).text
            )["correct"]
        except Exception as e:
            # Judge it wrong rather than let the exception escape: escaping left the buzz open
            # with no verdict, so the client sat waiting until the buzz timer ran out.
            print(f"Answer check failed for qid {qid}: {e}")
            return False
        finally:
            self.answer_in_flight_until = None

    # check answer while buzzed
    def answer(self, username, answer, alternatives=None):
        # if game is over, return 0
        if not self.active_buzz[0]:
            return False
        elif self.answer_in_flight_until is not None:
            # A second submit (double click, Enter + spoken "submit") while the first is still
            # being checked. None tells the handler to drop it quietly; the first one decides.
            return None
        else:
            buzz_start = self.active_buzz[1]  # save before yielding to eventlet
            correct = self._check_answer(
                answer, self.answering_ids[self.round - 1][self.question - 1],
                self._clean_alternatives(alternatives),
            )
            # buzz may have timed out during the HTTP request (gamestate clears active_buzz)
            if not self.active_buzz[0]:
                return False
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
        else:
            qid = self.answering_ids[self.round - 1][self.question - 1]
            buzz_start = self.active_buzz[1]  # save before yielding to eventlet
            correct = self._check_answer(transcription, qid)
            # buzz may have timed out during the HTTP request (gamestate clears active_buzz)
            if not self.active_buzz[0]:
                print("classifier_answer buzz expired during HTTP request")
                return False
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
            self.prev_answers.append([transcription or "Answered via Whisper", correct])
            self.active_question[1] = (
                    time.time() - buzz_start + self.active_question[1]
            )  # readjust active question timer
            self.buzz_recording[self.round - 1][self.question - 1].append(
                ["answer", correct, self.get_buzz_time(), username]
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
            return self.active_buzz[1] + self.buzz_time - time.time()
        else:
            return self.buzz_time

    # get remaining gap time
    def get_gap_time(self):
        if not self.active_game:
            return 0

        if not self.active_gap[0]:
            return self.gap_time
        return self.active_gap[1] + self.gap_time - time.time()

    def _save_game_safely(self):
        try:
            self.save_game()
        except Exception as e:
            print(f"Saving game {self.gamecode} failed: {e}")

    # save game's buzz times into text
    def save_game(self):

        self.recording_json["buzz_recording"] = self.buzz_recording
        self.recording_json["settings"] = {}
        self.recording_json["settings"]["gamemode"] = self.gamemode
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
            # length = seconds on the question clock, so the backend can turn buzz times into
            # "how far into the question" for the question-quality stats
            {"id": q[0], "qb_id": q[1], "length": length}
            for q, length in zip(self.questions, [t for rnd in self.rounds for t in rnd])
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
