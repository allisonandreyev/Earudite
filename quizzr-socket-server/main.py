import eventlet
import eventlet.tpool

eventlet.monkey_patch()
from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit, join_room, leave_room, close_room
from collections import deque
import game
import lobby
import random
from nonsocketfunctions import lobbycode_generator, cache_user, get_user
from firebase_admin import auth, initialize_app
import os
import io
import wave
import threading
import requests
import time
import json
import string
from flask_cors import CORS
import operator
import numpy as np
from faster_whisper import WhisperModel
from answer_capture_registry import AnswerCaptureRegistry

app = Flask(__name__)
CORS(app)
firebase_app = initialize_app()
app.config['SECRET_KEY'] = os.environ.get("FLASK_SECRET_KEY")
socketio = SocketIO(app, cors_allowed_origins="*", logger=True)

# ASR model registry. Keyed by model id (what the client sends); each entry names an "engine"
# so this isn't Whisper-specific — adding a non-Whisper model later (e.g. a HuggingFace one) is
# a new entry here plus a new branch in _load_model(), not a rework of the routing below.
MODEL_REGISTRY = {
    "tiny":  {"engine": "faster_whisper", "size": "tiny"},
    "base":  {"engine": "faster_whisper", "size": "base"},
    "small": {"engine": "faster_whisper", "size": "small"},
}
DEFAULT_MODEL_ID = "base"

_loaded_models = {}  # model id -> loaded model instance, filled in lazily
_model_load_lock = threading.Lock()


def _load_model(model_id):
    """Load (or return the cached) model instance for a registry entry. Blocking — call off the
    eventlet event loop (e.g. via eventlet.tpool.execute, or from inside a function that already
    runs there)."""
    entry = MODEL_REGISTRY[model_id]
    if entry["engine"] == "faster_whisper":
        return WhisperModel(entry["size"], device="cpu", compute_type="int8")
    raise ValueError(f"Unsupported ASR engine '{entry['engine']}' for model '{model_id}'")


def get_whisper_model(model_id):
    """Return a cached model instance for model_id, loading it on first use. Falls back to the
    default model id for anything not in the registry (unknown/missing client input)."""
    if model_id not in MODEL_REGISTRY:
        model_id = DEFAULT_MODEL_ID
    if model_id in _loaded_models:
        return _loaded_models[model_id]
    with _model_load_lock:
        if model_id not in _loaded_models:  # re-check: another greenthread may have loaded it while we waited
            # flush explicitly — stdout is block-buffered under nohup, and a cold load (especially
            # an uncached size, which downloads from Hugging Face Hub) can take a while
            print(f"Loading ASR model '{model_id}'...", flush=True)
            _loaded_models[model_id] = _load_model(model_id)
            print(f"ASR model '{model_id}' loaded.", flush=True)
        return _loaded_models[model_id]


# Per-socket streaming buffers, kept purely for storage: the client now transcribes locally
# (in-browser, tiny model) and only streams PCM here so the raw answer recording can still be
# uploaded to the backend as labeled training data on submit (see the 'answer' handler below).
# sid -> list of float32 16 kHz chunks. Kept as a list and joined only when an answer is uploaded:
# concatenating on every chunk re-copied the whole question's audio ~12 times a second per player.
audio_buffers = {}

# Authorized answer attempt capture.
answer_capture_registry = AnswerCaptureRegistry()
answer_capture_contexts = {}

# Keep expanded research capture disabled until integration
# and consent requirements have been verified.
ANSWER_CAPTURE_ENABLED = (
    os.environ.get("EARUDITE_ANSWER_CAPTURE_ENABLED", "0") == "1"
)
STREAM_SAMPLE_RATE = 16000
MIN_STREAM_SAMPLES = int(0.5 * STREAM_SAMPLE_RATE)   # minimum buffered audio to upload

# SHARED BETWEEN THREADS
current_lobby = {}  # UID : room name


def _authorize_answer_capture(auth_token, user_id):
    """Verify consent and authenticated identity before answer capture."""

    if not ANSWER_CAPTURE_ENABLED:
        return False

    if not isinstance(auth_token, str) or not auth_token:
        return False

    try:
        backend_url = os.environ.get("BACKEND_URL")

        if not backend_url:
            return False

        response = requests.get(
            backend_url.rstrip("/")
            + "/game_answer_capture/authorize",
            headers={"Authorization": auth_token},
            timeout=3,
            allow_redirects=False,
        )

        if response.status_code != 200:
            return False

        payload = response.json()

        return (
            isinstance(payload, dict)
            and payload.get("authorized") is True
            and payload.get("uid") == user_id
        )

    except Exception as exc:
        print(
            "Answer capture authorization unavailable:",
            type(exc).__name__,
            flush=True,
        )
        return False


# Recording permissions associated with authenticated sockets.
answer_capture_permissions = {}


def _register_capture_permission(sid, user, auth_token):
    """Check recording permission before gameplay."""

    answer_capture_permissions.pop(sid, None)

    if not ANSWER_CAPTURE_ENABLED:
        return

    if not _authorize_answer_capture(auth_token, user["uid"]):
        return

    if clients.get(sid) != user["username"]:
        return

    if reverse_clients.get(user["username"]) != sid:
        return

    answer_capture_permissions[sid] = {
        "uid": user["uid"],
        "username": user["username"],
        "authorizedAt": time.time(),
    }



def _start_game_answer_capture(
    sid, user, game, attempt_number=1, buzz_id=None
):
    if not ANSWER_CAPTURE_ENABLED:
        return None

    permission = answer_capture_permissions.get(sid)

    if not permission:
        return None

    if permission["uid"] != user["uid"]:
        return None

    username = user["username"]

    if permission["username"] != username:
        return None

    if clients.get(sid) != username:
        return None

    if reverse_clients.get(username) != sid:
        return None

    if not game.active_game or not game.active_buzz[0]:
        return None

    if game.buzzer != username:
        return None

    return answer_capture_registry.start(
        sid=sid,
        session_id=game.rating_session_id,
        username=username,
        qid=game.answering_ids[game.round - 1][game.question - 1],
        round_num=game.round,
        question_num=game.question,
        attempt_number=attempt_number,
        buzz_id=buzz_id,
    )



from answer_capture_storage import save_recording
from eventlet.semaphore import Semaphore

_capture_write_slots = Semaphore(8)
_capture_write_serial = Semaphore(1)


def _persist_answer_capture(pcm, metadata):
    try:
        with _capture_write_serial:
            eventlet.tpool.execute(
                save_recording, pcm, metadata
            )
    except Exception as exc:
        print(
            "Answer recording storage failed:",
            type(exc).__name__,
            flush=True,
        )
    finally:
        _capture_write_slots.release()


def _queue_answer_capture_save(result):
    if result is None:
        return False

    if not _capture_write_slots.acquire(blocking=False):
        print("Answer recording queue full", flush=True)
        return False

    try:
        eventlet.spawn_n(_persist_answer_capture, *result)
    except Exception:
        _capture_write_slots.release()
        return False

    return True



def _finish_game_answer_capture(
    sid, attempt_id, outcome, **metadata
):
    try:
        result = answer_capture_registry.finish(
            sid,
            outcome,
            attempt_id=attempt_id,
            **metadata,
        )

        if result is None:
            return False

        return _queue_answer_capture_save(result)

    except Exception as exc:
        print(
            "Answer capture finalization failed:",
            type(exc).__name__,
            flush=True,
        )
        return False



def _finish_current_buzz_capture(game, outcome, **metadata):
    for sid, ctx in list(answer_capture_contexts.items()):
        if ctx["game"] is not game:
            continue

        if ctx["buzz"] is not game.active_buzz:
            continue

        if answer_capture_contexts.get(sid) is not ctx:
            continue

        answer_capture_contexts.pop(sid, None)

        final_metadata = {}

        if outcome in ("submitted", "evaluation_failed"):
            final_metadata.update(
                ctx.get("submission", {})
            )

        final_metadata.update(metadata)

        _finish_game_answer_capture(
            sid,
            ctx["attemptId"],
            outcome,
            **final_metadata,
        )


def resolve_lobby(username):
    """
    Lobby code for a user, re-deriving it when a reconnect dropped the mapping.

    Socket.IO reconnects on any brief interruption — a backgrounded tab, a network blip — and the
    disconnect handler used to pop the player out of `current_lobby` unconditionally. Nothing
    re-registered them on the way back in, so every later `current_lobby[username]` raised
    KeyError and the handler died: buzzing and answering silently stopped working for the rest of
    the game, by mouse and by voice alike.

    Returns None if the user genuinely is not in a lobby.
    """
    lobbycode = current_lobby.get(username)
    if lobbycode is not None:
        # The mapping survived a reconnect (see user_disconnected), but room membership is per
        # sid, so the new socket was never in the game room. It still reached the server — a buzz
        # was accepted — but every broadcast (gamestate, buzzed, answer verdicts) went only to the
        # old, dead sid. For that player the game simply froze.
        if clients.get(request.sid) != username:
            clients[request.sid] = username
            reverse_clients[username] = request.sid
            join_room(lobbycode)
        return lobbycode

    for code, lob in lobbies.items():
        try:
            players = lob.get_players_list() or []
        except Exception:
            continue
        if username in players:
            # Re-establish the mapping and the room membership for the new sid.
            current_lobby[username] = code
            clients[request.sid] = username
            reverse_clients[username] = request.sid
            join_room(code)
            print(f"Recovered lobby {code} for reconnected user {username}")
            return code
    return None
usernames = {}  # UID : username
uids = {}  # username : UID
lobbies = {}  # room name : lobby object
games = {}  # room name : game object
previous_gamestate = {}  # room name : game object (used for catching when to send next question
clients = {}  # sid : username
reverse_clients = {} # username : sid
score_events = deque([])
leaderboard = []
queues = {
    "casualsolo": deque([]),
    "casualduo": deque([]),
    "rankedsolo": deque([]),
    "rankedduo": deque([]),
}

# SHARED BETWEEN THREADS

def only_connection(username): # checks if an incoming username is already actively in another lobby/game
    # return true if this is the user's only connection to lobbies/games
    try:
        # Check if user is already in something
        if not (username in reverse_clients):
            print(reverse_clients)
            # user has not connected before
            return True
        
        # Check if in something
        if (username in current_lobby):
            # user has connected to something
            lobbycode = current_lobby[username]
            
            # check lobbies
            lobby = lobbies[lobbycode]
            if not lobby.game_started:
                lobbylist = lobby.get_players_list()
                if username in lobbylist:
                    return False
                else:
                    return True

            # Check games
            current_game = games[lobbycode]
            if not current_game.active_game:
                # inactive game
                return True
            else:
                # active game
                return False
        else:
            return True
    except Exception:
        return True


def emit_game_state(sleep_time=0.1):  # emits the game state (time left on clock, who is buzzing, time remaining in
    # the buzz, points, etc.)
    while True:
        for gamecode in list(games.keys()):
            try:
                gamestate = games[gamecode].gamestate()
                if gamecode in previous_gamestate:
                    if previous_gamestate[gamecode][2] != gamestate[2]:
                        games[gamecode].get_new_question()
                else:
                    games[gamecode].get_new_question()
                socketio.emit('gamestate', gamestate, to=gamecode)
                previous_gamestate[gamecode] = gamestate
            except Exception as e:
                print(f"Error in emit_game_state for {gamecode}: {e}")
        eventlet.sleep(sleep_time)


def emit_lobby_state(
        sleep_time=0.1):  # emits the lobby state (synchronizes lobby settings between all players in the lobby)
    while True:
        # list(): emit() can yield, and a lobby created or reaped meanwhile raised "dictionary
        # changed size during iteration" — which killed this loop for good and silently stopped
        # every lobby's settings from syncing.
        for lobbycode in list(lobbies):
            lob = lobbies.get(lobbycode)
            # Nobody needs lobby state once the game has started, and broadcasting it anyway is
            # what trapped players in "Game Settings": the Play page treats any lobbystate as
            # "you are now in this lobby", so the in-flight packets arriving just after Quit or
            # "Back to home" dropped the player back into a lobby they had already left, where
            # START could only fail.
            if lob is None or lob.game_started:
                continue
            try:
                socketio.emit('lobbystate', lob.state(), to=lobbycode)
            except Exception as e:
                print(f"Error in emit_lobby_state for {lobbycode}: {e}")
        eventlet.sleep(sleep_time)


def leaderboard_find(player, x):
    for i in range(len(x)):
        if x[i][0] == player:
            return i
    return -1


# adds score to leaderboard
def add_score(player, score):
    current_time = time.time()
    score_events.append([current_time, player, score])
    idx = leaderboard_find(player, leaderboard)
    if idx > -1:
        leaderboard[idx][1] += score
    else:
        leaderboard.append([player, score])


def clean_leaderboards():
    current_time = time.time()
    while score_events:
        left_ele = score_events.popleft()
        if current_time - left_ele[0] < 86400:
            score_events.appendleft(left_ele)
            break
        idx = leaderboard_find(left_ele[1], leaderboard)
        leaderboard[idx][1] -= left_ele[2]
        if leaderboard[idx][1] == 0:
            del leaderboard[idx]


# TODO fix with UID support
def clean_lobbies_and_games(sleep_time=30):  # cleans dead lobbies and games (0 players, game ended, etc.)
    while True:
        current_time = time.time()
        for lobbycode in list(lobbies):
            if current_time - lobbies[lobbycode].start_time > 600 and not lobbies[lobbycode].game_started:
                socketio.emit('closelobby', {}, to=lobbycode)
                socketio.emit('alert', ['error', 'Lobby closed due to inactivity'], to=lobbycode)
                players_list = lobbies[lobbycode].get_players_list()
                for player in players_list:
                    current_lobby.pop(player, None)
                lobbies.pop(lobbycode, None)
                socketio.close_room(lobbycode)
                print('Closed lobby ' + str(lobbycode) + ' due to inactivity')
        for gamecode in list(games):
            game = games[gamecode]
            if not game.active_game:
                final_pts = game.points
                if game.teams == 0:
                    for player in final_pts:
                        add_score(player, final_pts[player])
                elif game.teams == 2:
                    for team in final_pts:
                        for player in team:
                            add_score(player, team[player])

                # Release every seat this game held. Players who leave cleanly are removed by
                # leave_lobby, but a player who drops mid-game now keeps their current_lobby entry
                # on purpose (so a reconnect can resume) — without this, that entry would outlive
                # the game and only_connection() would refuse to let them into a new lobby.
                lob = lobbies.get(gamecode)
                if lob is not None:
                    try:
                        for player in lob.get_players_list() or []:
                            if current_lobby.get(player) == gamecode:
                                current_lobby.pop(player, None)
                    except Exception as e:
                        print(f'Could not release seats for {gamecode}: {e}')

                lobbies.pop(gamecode, None)
                games.pop(gamecode, None)
                print('Closed game ' + str(gamecode))
        eventlet.sleep(sleep_time)


@app.route('/')
def sessions():
    return render_template('session.html')


# Socket endpoint for sending all users in a lobby to the lobby loading screen while the streams are created
@socketio.on('lobbyloading')  # makes user in lobby go to loading screen
def lobby_loading(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    lobby = resolve_lobby(user['username'])
    if lobby is None or lobby not in lobbies or lobbies[lobby].game_started:
        return  # start_game reports this one; alerting twice only adds noise
    emit('lobbyloading', {}, to=lobby)


# Socket endpoint for starting a lobby
@socketio.on('startlobby')  # starts a lobby and makes user join
def start_lobby(json, methods=['GET', 'POST']):
    cache_user(json['auth'])
    user = get_user(json['auth'])
    username = user['username']

    # Clean up any stale session state so a user can always start a fresh lobby
    old_lobby = current_lobby.pop(username, None)
    if old_lobby and old_lobby in lobbies:
        try:
            lobbies[old_lobby].participant_uids.pop(username, None)
            lobbies[old_lobby].leave(username)
        except Exception:
            pass

    clients[request.sid] = username
    reverse_clients[username] = request.sid

    lobbycode = lobbycode_generator(6)
    while lobbycode in lobbies:
        lobbycode = lobbycode_generator(6)
    lobbies[lobbycode] = lobby.Lobby(username, lobbycode, json['gamemode'], json['auth'])

    if user.get("uid"):
        lobbies[lobbycode].participant_uids[username] = user["uid"]
    # Quick Play creates its lobby with its settings already applied, so the client can start the
    # game straight away instead of walking through the settings screen.
    if isinstance(json.get('settings'), dict):
        lobbies[lobbycode].update_settings(json['settings'])
    join_room(lobbycode)
    current_lobby[username] = lobbycode
    eventlet.spawn(
        _register_capture_permission,
        request.sid, user, json['auth']
    )
    print("Lobby started. Code: " + lobbycode)
    emit('lobbystate', lobbies[lobbycode].state(), to=lobbycode)
    emit('alert', ['success', 'Started lobby ' + lobbycode])


# Socket endpoint for joining a lobby
@socketio.on('joinlobby')  # if lobby with given code exists, join it. otherwise, alert failed
def join_lobby(json, methods=['GET', 'POST']):
    cache_user(json['auth'])
    user = get_user(json['auth'])
    username = user['username']
    lobbycode = json['lobby']
    
    if not only_connection(username):
        emit('alert', ['error', 'Already in a running lobby/game'])
        return

    clients[request.sid] = username
    reverse_clients[username] = request.sid

    if not (lobbycode in lobbies):
        emit('alert', ['error', 'Lobby ' + str(lobbycode) + ' does not exist'])
        return
    if lobbies[lobbycode].join(username):

        if user.get("uid"):
            lobbies[lobbycode].participant_uids[username] = user["uid"]

        current_lobby[username] = lobbycode
        join_room(lobbycode)
        emit('lobbystate', lobbies[lobbycode].state(), to=lobbycode)
        eventlet.spawn(
            _register_capture_permission,
            request.sid, user, json['auth']
        )
        emit('alert', ['success', 'Joined lobby ' + str(lobbycode)])
        emit('alert', ['success', str(username) + ' joined the lobby'], include_self=False, to=lobbycode)
    else:
        emit('alert', ['error', 'Lobby ' + str(lobbycode) + ' is full'])


# Socket endpoint for switching teams
@socketio.on('switchteam')
def switch_team(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return

    result = lobbies[lobby].switch_team(json['user'])
    if result:
        emit('lobbystate', lobbies[lobby].state(), to=lobby)
        emit('alert', ['success', str(json['user']) + ' switched teams'], to=lobby)
    else:
        emit('alert', ['error', 'Switching teams failed'], to=lobby)


# Socket endpoint for updating settings in-game
@socketio.on('updatesettings')
def update_settings(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return

    lobbies[lobby].update_settings(json['settings'])
    emit('lobbystate', lobbies[lobby].state(), to=lobby)


# Socket endpoint for leaving a lobby
@socketio.on('leavelobby')
def leave_lobby(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    username = user['username']

    lobby = current_lobby.pop(username, None)
    if lobby is None:
        return

    sid = request.sid
    permission = answer_capture_permissions.get(sid)

    if (
        permission
        and permission["uid"] == user["uid"]
        and clients.get(sid) == username
        and reverse_clients.get(username) == sid
    ):
        answer_capture_contexts.pop(sid, None)
        capture = answer_capture_registry.get(sid)

        if capture is not None:
            _finish_game_answer_capture(
                sid,
                capture.attempt_id,
                "interrupted",
                correct=None,
            )

        answer_capture_permissions.pop(sid, None)

    leave_room(lobby)

    if lobby not in lobbies:
        return

    lobbies[lobby].participant_uids.pop(username, None)
    lobbies[lobby].leave(username)
    emit('lobbystate', lobbies[lobby].state(), to=lobby)
    emit('alert', ['show', str(username) + ' left the lobby'], to=lobby)


# Socket endpoint for starting a game from a lobby
@socketio.on('startgame')
def start_game(json, methods=['GET', 'POST']):
    # Start game with correct lobby parameters according to key
    user = get_user(json['auth'])
    lobby = resolve_lobby(user['username'])
    if lobby is None or lobby not in lobbies or lobbies[lobby].game_started:
        # The client is showing a lobby that no longer exists for it (left, reaped, or its game
        # already ran). Alerting and returning left it on that screen with a START button that
        # could never work; closelobby sends it back to the Play page to create a fresh one.
        emit('closelobby', {})
        emit('alert', ['error', 'That lobby has closed. Create or join a new one.'])
        return

    single_game = game.Game(lobbies[lobby], socketio)
    if single_game.good_game:
        games[lobby] = single_game
        print("Game started in lobby " + lobby)
        lobbies[lobby].game_started = True
        emit('gamestarted', {}, to=lobby)


# Solo-game spoken feedback completion.
@socketio.on("next_question")
def next_question(data):
    if not isinstance(data, dict) or not data.get("auth"):
        return False

    try:
        user = get_user(data["auth"])
        username = user["username"]
        sid = request.sid

        if (
            clients.get(sid) != username
            or reverse_clients.get(username) != sid
        ):
            return False

        lobby = resolve_lobby(username)

        if lobby is None or lobby not in games:
            return False

        return games[lobby].request_next_question(
            username,
            int(data["round"]),
            int(data["question"]),
            data.get("inTransition") is True
        )

    except Exception as exc:
        print("Next question request failed:",
              type(exc).__name__, flush=True)
        return False


@socketio.on('spokenfeedbackcomplete')
def spoken_feedback_complete(data):
    if not isinstance(data, dict):
        return

    if not data.get('auth'):
        return

    try:
        user = get_user(data['auth'])
        username = user['username']
        gamecode = resolve_lobby(username)

        if gamecode is None or gamecode not in games:
            return

        if data.get('gamecode') != gamecode:
            return

        games[gamecode].complete_spoken_feedback(
            username,
            data.get('transition_id')
        )

    except Exception as e:
        print(f"Spoken feedback completion failed: {e}")


# Socket endpoint for buzzing in game
@socketio.on('buzz')
def buzz(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return
    username = user['username']

    game = games[lobby]

    buzzed = game.buzz(
        username,
        playback=json.get("playback")
    )
    if buzzed == 2:
        try:
            sid = request.sid
            capture = _start_game_answer_capture(
                sid, user, game
            )

            if capture is not None:
                game.answer_capture_callback = (
                    _finish_current_buzz_capture
                )
                answer_capture_contexts[sid] = {
                    "game": game,
                    "buzz": game.active_buzz,
                    "attemptId": capture.attempt_id,
                }

        except Exception as exc:
            print(
                "Answer capture start failed:",
                type(exc).__name__,
                flush=True,
            )

        emit('buzzed', username, to=lobby)
    elif buzzed == 1:
        emit('buzzrejected', {})
        emit('alert', ['error', "You can't buzz twice"])
    elif buzzed == 0:
        emit('buzzrejected', {})
        emit('alert', ['error', "You can't buzz right now"])


# Request one additional opportunity after speech capture fails.
@socketio.on('asr_retry')
def asr_retry(data):

    if not isinstance(data, dict):
        print("ASR_RETRY_DIAG: invalid_payload", flush=True)
        return {"granted": False}

    try:
        user = get_user(data['auth'])
        username = user['username']
        lobby = resolve_lobby(username)

        if lobby is None or lobby not in games:
            print("ASR_RETRY_DIAG: lobby_or_game_missing", flush=True)
            return {"granted": False}

        round_num = int(data['round'])
        question_num = int(data['question'])

    except Exception as exc:
        print("ASR_RETRY_DIAG: request_validation_failed",
              type(exc).__name__, flush=True)
        return {"granted": False}

    print("ASR_RETRY_DIAG: request_validated",
          "round:", round_num,
          "question:", question_num,
          flush=True)

    game = games[lobby]

    granted = game.request_asr_retry(
        username,
        round_num,
        question_num,
        trigger=data.get("trigger", "unknown")
    )


    if granted and ANSWER_CAPTURE_ENABLED:
        try:
            sid = request.sid
            ctx = answer_capture_contexts.get(sid)
            capture = answer_capture_registry.get(sid)
            permission = answer_capture_permissions.get(sid)

            if (
                ctx and capture and permission
                and permission["uid"] == user["uid"]
                and clients.get(sid) == username
                and reverse_clients.get(username) == sid
                and ctx["game"] is game
                and ctx["buzz"] is game.active_buzz
                and ctx["attemptId"] == capture.attempt_id
                and game.active_buzz[0]
                and game.buzzer == username
                and game.round == round_num
                and game.question == question_num
            ):
                buzz_id = capture.buzz_id
                attempt_number = capture.metadata["attemptNumber"] + 1

                answer_capture_contexts.pop(sid, None)

                _finish_game_answer_capture(
                    sid, capture.attempt_id,
                    "retry_requested",
                    correct=None,
                    retryTrigger=str(data.get("trigger", "unknown"))[:200],
                )

                retry = _start_game_answer_capture(
                    sid, user, game,
                    attempt_number=attempt_number,
                    buzz_id=buzz_id,
                )

                if retry is not None:
                    answer_capture_contexts[sid] = {
                        "game": game,
                        "buzz": game.active_buzz,
                        "attemptId": retry.attempt_id,
                    }

        except Exception as exc:
            print(
                "Retry capture failed:",
                type(exc).__name__,
                flush=True,
            )

    print("ASR_RETRY_DIAG: authorization_result",
          bool(granted), flush=True)

    return {
        "granted": bool(granted),
        "remaining": (
            max(0.0, game.get_buzz_time())
            if granted else 0.0
        )
    }


@socketio.on('asr_retry_resumed')
def asr_retry_resumed(data):

    if not isinstance(data, dict):
        return {"recorded": False}

    try:
        user = get_user(data['auth'])
        username = user['username']
        lobby = resolve_lobby(username)

        if lobby is None or lobby not in games:
            return {"recorded": False}

        round_num = int(data['round'])
        question_num = int(data['question'])

        recorded = games[lobby].record_asr_retry_resumed(
            username,
            round_num,
            question_num
        )

        return {"recorded": bool(recorded)}

    except Exception:
        return {"recorded": False}


# Socket endpoint for answering by text
@socketio.on('answer')
def answer(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    username = user['username']
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return

    # Snapshot the streamed answer audio before game.answer() yields to eventlet
    sid = request.sid
    chunks = audio_buffers.get(sid)
    answer_audio = (
        np.concatenate(chunks)
        if chunks and not ANSWER_CAPTURE_ENABLED
        else None
    )
    auth_token = json['auth']


    ctx = answer_capture_contexts.get(sid)
    permission = answer_capture_permissions.get(sid)
    game = games[lobby]

    if (
        ANSWER_CAPTURE_ENABLED
        and ctx
        and permission
        and permission["uid"] == user["uid"]
        and clients.get(sid) == username
        and reverse_clients.get(username) == sid
        and ctx["game"] is game
        and ctx["buzz"] is game.active_buzz
        and game.active_buzz[0]
        and game.buzzer == username
        and game.answer_in_flight_until is None
    ):
        ctx["submission"] = {
            "answer": json["answer"],
        }

        raw = json.get("rawASRTranscript")
        source = json.get("asrSource")

        if isinstance(raw, str) and source in (
            "web_speech", "local_whisper"
        ):
            ctx["submission"]["rawASRTranscript"] = raw[:10000]
            ctx["submission"]["asrSource"] = source

    answered = games[lobby].answer(username, json['answer'], json.get('alternatives'))
    if answered is None:
        return  # a duplicate of an answer already being checked; the first one decides
    if not answered:
        emit('alert', ['error', "You can't answer right now"])
        return

    # Upload the answer recording to the shared DB (GridFS) via the backend
    meta = games[lobby].last_answer_meta
    if meta is not None:
        meta = dict(meta)
        raw_asr = json.get("rawASRTranscript")
        asr_source = json.get("asrSource")

        if isinstance(raw_asr, str) and asr_source in (
            "web_speech", "local_whisper"
        ):
            meta["rawASRTranscript"] = raw_asr[:10000]
            meta["asrSource"] = asr_source

    if answer_audio is not None and meta is not None and len(answer_audio) >= MIN_STREAM_SAMPLES:
        wav_bytes = _pcm_to_wav_bytes(answer_audio)
        eventlet.spawn(_upload_answer_audio, wav_bytes, auth_token, meta)


# HUMAN_READING_RATINGS_V1

@socketio.on("feedback")
def recording_feedback(data):
    """Save feedback for an authorized human narration."""

    if not isinstance(data, dict):
        return {
            "saved": False,
            "error": "Invalid feedback request"
        }

    auth_token = data.get("auth")
    rating_token = data.get("ratingToken")
    vote = data.get("vote")

    if (
        not isinstance(auth_token, str)
        or not auth_token
        or not isinstance(rating_token, str)
        or not rating_token
        or len(rating_token) > 32768
        or vote not in ("good", "bad")
    ):
        return {
            "saved": False,
            "error": "Invalid rating information"
        }

    try:
        user = get_user(auth_token)

        if not user.get("uid") or not user.get("username"):
            raise ValueError("Invalid authenticated listener")

    except Exception:
        return {
            "saved": False,
            "error": "Authentication required"
        }

    # The signed authorization remains valid after lobby cleanup.
    # Do not use the current question or current lobby as the target.

    try:
        from reading_rating_tokens import verify_rating_token

        target = verify_rating_token(
            rating_token,
            user["username"]
        )

    except (ValueError, TypeError):
        return {
            "saved": False,
            "error": "Invalid or expired rating authorization"
        }

    except Exception:
        return {
            "saved": False,
            "error": "Rating service unavailable"
        }

    try:
        response = requests.post(
            os.environ["BACKEND_URL"].rstrip("/")
            + "/human-reading/ratings",
            headers={
                "Authorization": auth_token
            },
            json={
                "ratingToken": rating_token,
                "vote": 1 if vote == "good" else -1
            },
            timeout=10
        )

        if response.status_code != 200:
            print(
                "Reading rating rejected:",
                response.status_code,
                flush=True
            )

            return {
                "saved": False,
                "error": "Could not save recording rating"
            }

        result = response.json()

        if (
            not isinstance(result, dict)
            or result.get("saved") is not True
            or result.get("readingId") != target["readingId"]
            or result.get("vote") != (
                1 if vote == "good" else -1
            )
        ):
            return {
                "saved": False,
                "error": "Rating storage not confirmed"
            }

        print("Human reading rating saved", flush=True)

        return {
            "saved": True,
            "readingId": target["readingId"],
            "streamId": target["streamId"],
            "vote": vote
        }

    except Exception as exc:
        print(
            "Reading rating request failed:",
            type(exc).__name__,
            flush=True
        )

        return {
            "saved": False,
            "error": "Rating service temporarily unavailable"
        }


# Socket endpoint for Whisper audio answer results
# Socket endpoint for a 1-5 star rating of the question (not the recording) that just ended.
# Question-quality leaderboard; the client only shows the stars to admins for now (featureFlags.js).
@socketio.on('ratequestion')
def ratequestion(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    lobby = resolve_lobby(user['username'])
    if lobby is None or lobby not in games:
        return
    game = games[lobby]
    idx = getattr(game, "last_question_idx", None)
    rating = json.get('rating')
    if idx is None or not 0 <= idx < len(game.questions):
        return
    if not isinstance(rating, int) or isinstance(rating, bool) or not 1 <= rating <= 5:
        return
    qb_id = game.questions[idx][1]
    print(f"{user['username']} rated question {qb_id}: {rating}/5")

    def _send():
        try:
            r = requests.put(os.environ.get("BACKEND_URL") + f"/question/{qb_id}/rating",
                             headers={"Authorization": json['auth']}, json={"rating": rating}, timeout=10)
            if r.status_code >= 400:
                print(f"Question rating failed: {r.status_code} {r.text[:200]}")
        except Exception as e:
            print(f"Question rating failed: {e}")

    eventlet.spawn(_send)


@socketio.on('audioanswer')
def audioanswer(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    username = user['username']
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return

    transcription = json.get('transcription', '')

    sid = request.sid
    ctx = answer_capture_contexts.get(sid)
    permission = answer_capture_permissions.get(sid)
    game = games[lobby]

    if (
        ANSWER_CAPTURE_ENABLED
        and ctx and permission
        and permission["uid"] == user["uid"]
        and clients.get(sid) == username
        and reverse_clients.get(username) == sid
        and ctx["game"] is game
        and ctx["buzz"] is game.active_buzz
        and game.active_buzz[0]
        and game.buzzer == username
        and game.answer_in_flight_until is None
        and isinstance(transcription, str)
    ):
        ctx["submission"] = {
            "answer": transcription,
            "rawASRTranscript": transcription[:10000],
        }

    answered = games[lobby].classifier_answer(username, transcription)
    if answered is None:
        return
    if not answered:
        emit('alert', ['error', "You can't answer right now"])


# Socket endpoint for getting the leaderboard
@socketio.on('leaderboards')
def leaderboards(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    username = user['username']

    clean_leaderboards()
    leaderboard1 = sorted(leaderboard, key=operator.itemgetter(1), reverse=True)
    try:
        idx = leaderboard_find(username, leaderboard1)
        if idx == -1:
            emit('leaderboards', {'leaderboard': leaderboard1[0:10], 'rank': [-1, len(leaderboard)]})
            return
        rank = leaderboard_find(username, leaderboard1) + 1
        emit('leaderboards', {'leaderboard': leaderboard1[0:10], 'rank': [rank, len(leaderboard)]})
    except:
        emit('leaderboards', {'leaderboard': leaderboard1[0:10], 'rank': [-1, -1]})


# Sent by the client on every (re)connect. resolve_lobby does the actual work of putting the new
# sid back into its game room; without this the player would only be re-joined on their next
# buzz or answer, and would see a frozen game until then.
@socketio.on('rejoin')
def rejoin(json, methods=['GET', 'POST']):
    try:
        user = get_user(json['auth'])
    except Exception:
        return
    if resolve_lobby(user['username']) is not None:
        eventlet.spawn(
            _register_capture_permission,
            request.sid, user, json['auth']
        )


@socketio.on('disconnect')
def user_disconnected():
    sid = request.sid
    answer_capture_contexts.pop(sid, None)
    capture = answer_capture_registry.get(sid)

    if capture is not None:
        _finish_game_answer_capture(
            sid,
            capture.attempt_id,
            "disconnected",
            correct=None,
        )

    answer_capture_permissions.pop(request.sid, None)
    audio_buffers.pop(request.sid, None)
    username = clients.get(request.sid)
    if username is None:
        return

    lobby = current_lobby.get(username)
    if lobby is None:
        return

    # A disconnect during a live game is almost always a reconnect in progress, not someone
    # quitting. Dropping them here removed the current_lobby entry that buzz/answer depend on and
    # left the rest of the game unplayable for them. Leave the mapping alone; the reconnect keeps
    # the same username, and resolve_lobby re-joins the room on their next action. Genuinely
    # abandoned games are still reaped by clean_lobbies_and_games.
    game_in_progress = lobby in games and games[lobby].active_game
    if game_in_progress:
        clients.pop(request.sid, None)
        print(f"{username} disconnected mid-game in {lobby}; keeping their seat for reconnect")
        return

    current_lobby.pop(username, None)
    leave_room(lobby)

    if lobby not in lobbies:
        return

    lobbies[lobby].leave(username)
    emit('lobbystate', lobbies[lobby].state(), to=lobby)
    emit('alert', ['show', str(username) + ' left the lobby'], to=lobby)

def _run_whisper(audio_path, model_id=DEFAULT_MODEL_ID):
    model = get_whisper_model(model_id)  # lazy-load happens here, off the event loop (see call sites)
    segments, _ = model.transcribe(audio_path, language="en")
    return " ".join(seg.text for seg in segments).strip()


def _pcm_to_wav_bytes(pcm, rate=STREAM_SAMPLE_RATE):
    """Encode a float32 [-1, 1] PCM numpy array into 16-bit mono WAV bytes."""
    clipped = np.clip(pcm, -1.0, 1.0)
    int16 = (clipped * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(int16.tobytes())
    return buf.getvalue()


def _upload_answer_audio(wav_bytes, auth_token, meta):
    """POST a game answer recording to the backend for storage in the shared DB (GridFS)."""
    try:
        files = {"audio": ("answer.wav", wav_bytes, "audio/wav")}
        data = {
            "qb_id": str(meta.get("qid", "")),
            "transcript": meta.get("answer", ""),
            "correct": "true" if meta.get("correct") else "false",
        }
        if "rawASRTranscript" in meta:
            data["rawASRTranscript"] = meta["rawASRTranscript"]
            data["asrSource"] = meta["asrSource"]

        resp = requests.post(
            os.environ.get("BACKEND_URL") + "/game_answer_audio",
            files=files,
            data=data,
            headers={"Authorization": auth_token},
            timeout=30,
        )
        print(f"Answer audio upload -> {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print("Answer audio upload failed:", e)


# Socket.IO live streaming handlers. Transcription itself now runs client-side (in-browser,
# tiny model) — these only buffer the raw PCM so the answer recording can still be uploaded to
# the backend as labeled training data on submit (see the 'answer' handler above).
@socketio.on('start_audio_stream')
def start_audio_stream(data):
    sid = request.sid
    audio_buffers[sid] = []


@socketio.on('audio_chunk')
def handle_audio_chunk(data):
    sid = request.sid
    if sid not in audio_buffers:
        return
    pcm = np.frombuffer(data, dtype=np.float32)
    audio_buffers[sid].append(pcm)

    try:
        ctx = answer_capture_contexts.get(sid)
        permission = answer_capture_permissions.get(sid)

        if not ANSWER_CAPTURE_ENABLED or not ctx or not permission:
            return

        game = ctx["game"]
        username = permission["username"]

        if clients.get(sid) != username:
            return

        if reverse_clients.get(username) != sid:
            return

        if not game.active_game or not game.active_buzz[0]:
            return

        if game.active_buzz is not ctx["buzz"]:
            return

        if game.buzzer != username:
            return

        if game.answer_in_flight_until is not None:
            return

        if game.get_buzz_time() <= 0:
            return

        answer_capture_registry.append(
            sid, pcm,
            game.rating_session_id,
            username,
            game.round,
            game.question,
        )

    except Exception as exc:
        print(
            "Answer capture append failed:",
            type(exc).__name__,
            flush=True,
        )


@socketio.on('reset_audio_stream')
def reset_audio_stream(data):
    """Clear the buffer (used on buzz-in and question change)."""
    sid = request.sid
    audio_buffers[sid] = []


@socketio.on('stop_audio_stream')
def stop_audio_stream(data):
    sid = request.sid
    audio_buffers.pop(sid, None)


@app.route('/audioanswerupload', methods=['POST'])
def audioanswerupload():
    user = get_user(request.form.get("auth"))
    username = user['username']
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return

    # get qid using the question/round captured by the client at buzz time
    current_game = games[lobby]
    client_round = int(request.form.get("round", current_game.round))
    client_question = int(request.form.get("question", current_game.question))
    qid = current_game.answering_ids[client_round - 1][client_question - 1]

    # upload file and get filename
    file = request.files['audio']
    filename = ''.join(random.choice(string.ascii_uppercase + string.digits) for _ in range(20)) + '.wav'
    while os.path.exists('./answer-audios/' + filename):
        filename = ''.join(random.choice(string.ascii_uppercase + string.digits) for _ in range(20)) + '.wav'

    audio_path = os.path.join('./answer-audios', filename)
    file.save(audio_path)
    file.close()

    # transcribe with Whisper (run in thread pool so eventlet green threads aren't blocked)
    transcription = ""
    try:
        transcription = eventlet.tpool.execute(_run_whisper, audio_path)
    except Exception as e:
        print("Whisper transcription error:", e)

    print(f"Whisper transcribed '{filename}' as: {transcription!r}")
    response = jsonify({'filename': filename, 'transcription': transcription})
    return response


# Runs the flask socketio server
def run_socketio():
    pass


# Runs the flask server
def run_flask():
    app.run(port=int(os.environ.get("SOCKET_FLASK_PORT")), host="0.0.0.0")


# # Runs the asyncio tasks permanently (game state, lobby state, cleaning dead lobbies and games)
# def run_asyncio():
#     loop = asyncio.new_event_loop()
#     asyncio.set_event_loop(loop)
#     loop.create_task(
#         emit_game_state())  # emits the game state (time left on clock, who is buzzing, time remaining in the buzz, points, etc.)
#     loop.create_task(
#         emit_lobby_state())  # emits the lobby state (synchronizes lobby settings between all players in the lobby)
#     loop.create_task(clean_lobbies_and_games())  # cleans dead lobbies and games (0 players, game ended, etc.)
#     loop.run_forever()


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description="Run the socket server", add_help=True)
    parser.add_argument(
        "--socketport",
        dest="socketport",
        type=int,
        default=6571,
    )
    parser.add_argument(
        "--secretpath",
        dest="secretpath",
        type=str,
        default="/fs/clip-quiz/saptab1/ASRQA/Interface/quizzr-socket-server/quizzr.json",
    )
    parser.add_argument(
        "--handshake",
        dest="handshake",
        type=str,
        default="I-AM-A-SECRET-KEY",
    )
    parser.add_argument(
        "--hlsurl",
        dest="hlsurl",
        type=str,
        default="http://localhost:4541",
    )
    parser.add_argument(
        "--backendurl",
        dest="backendurl",
        type=str,
        default="http://localhost:5110",
    )
    parser.add_argument(
        "--whispermodel",
        dest="whispermodel",
        type=str,
        default="base",
        help="Default ASR model id to eager-load at startup (see MODEL_REGISTRY): tiny, base, small",
    )
    args = parser.parse_args()
    os.environ["HLS_HANDSHAKE"] = args.handshake
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = args.secretpath
    os.environ["HLS_URL"] = args.hlsurl
    os.environ["BACKEND_URL"] = args.backendurl
    os.environ["SOCKET_PORT"] = str(args.socketport)

    if args.whispermodel in MODEL_REGISTRY:
        DEFAULT_MODEL_ID = args.whispermodel
    else:
        print(f"'{args.whispermodel}' is not in MODEL_REGISTRY {list(MODEL_REGISTRY)}; falling back to '{DEFAULT_MODEL_ID}'")
    get_whisper_model(DEFAULT_MODEL_ID)  # eager-load the default so the first request isn't slow; tiny/base/small
                                          # not chosen as default stay lazy until a client actually picks one
    eventlet.spawn(emit_game_state)
    eventlet.spawn(emit_lobby_state)
    eventlet.spawn(clean_lobbies_and_games)
    socketio.run(app, port=int(os.environ.get("SOCKET_PORT")), host='0.0.0.0', log_output=True)
