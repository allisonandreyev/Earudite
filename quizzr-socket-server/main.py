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
STREAM_SAMPLE_RATE = 16000
MIN_STREAM_SAMPLES = int(0.5 * STREAM_SAMPLE_RATE)   # minimum buffered audio to upload

# SHARED BETWEEN THREADS
current_lobby = {}  # UID : room name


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
            lobbies[old_lobby].leave(username)
        except Exception:
            pass

    clients[request.sid] = username
    reverse_clients[username] = request.sid

    lobbycode = lobbycode_generator(6)
    while lobbycode in lobbies:
        lobbycode = lobbycode_generator(6)
    lobbies[lobbycode] = lobby.Lobby(username, lobbycode, json['gamemode'], json['auth'])
    # Quick Play creates its lobby with its settings already applied, so the client can start the
    # game straight away instead of walking through the settings screen.
    if isinstance(json.get('settings'), dict):
        lobbies[lobbycode].update_settings(json['settings'])
    join_room(lobbycode)
    current_lobby[username] = lobbycode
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
        current_lobby[username] = lobbycode
        join_room(lobbycode)
        emit('lobbystate', lobbies[lobbycode].state(), to=lobbycode)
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

    leave_room(lobby)

    if lobby not in lobbies:
        return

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


# Socket endpoint for buzzing in game
@socketio.on('buzz')
def buzz(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return
    username = user['username']

    buzzed = games[lobby].buzz(username)
    if buzzed == 2:
        emit('buzzed', username, to=lobby)
    elif buzzed == 1:
        emit('buzzrejected', {})
        emit('alert', ['error', "You can't buzz twice"])
    elif buzzed == 0:
        emit('buzzrejected', {})
        emit('alert', ['error', "You can't buzz right now"])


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
    answer_audio = np.concatenate(chunks) if chunks else None
    auth_token = json['auth']

    answered = games[lobby].answer(username, json['answer'], json.get('alternatives'))
    if answered is None:
        return  # a duplicate of an answer already being checked; the first one decides
    if not answered:
        emit('alert', ['error', "You can't answer right now"])
        return

    # Upload the answer recording to the shared DB (GridFS) via the backend
    meta = games[lobby].last_answer_meta
    if answer_audio is not None and meta is not None and len(answer_audio) >= MIN_STREAM_SAMPLES:
        wav_bytes = _pcm_to_wav_bytes(answer_audio)
        eventlet.spawn(_upload_answer_audio, wav_bytes, auth_token, meta)


def _rated_question(username):
    """
    The game and the [audio_id, qb_id, length] of the question a player is giving feedback on: the one
    that just ended (the popup shows after the game moves on), or None.
    """
    lobby = resolve_lobby(username)
    if lobby is None or lobby not in games:
        return None
    game = games[lobby]
    idx = getattr(game, "last_question_idx", None)
    if idx is None or not 0 <= idx < len(game.questions):
        return None
    return game.questions[idx]


def _forward_feedback(method, path, auth, body=None):
    try:
        r = requests.request(method, os.environ.get("BACKEND_URL") + path,
                             headers={"Authorization": auth}, json=body, timeout=10)
        if r.status_code >= 400:
            print(f"Feedback {method} {path} failed: {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"Feedback {method} {path} failed: {e}")


# Socket endpoint for giving vote feedback on the recording of the question that just ended
@socketio.on('feedback')
def feedback(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    username = user['username']
    question = _rated_question(username)
    if question is None:
        emit('alert', ['error', 'You are not in a game'])
        return
    game = games[resolve_lobby(username)]
    if game._reader(game.last_question_idx) != "human":
        return  # only a person's recording can be rated (the popup doesn't offer it otherwise)
    vote = json.get('vote')
    print(username + " rated a recording " + str(vote))
    if vote in ("good", "bad"):
        path = ('/upvote/' if vote == "good" else '/downvote/') + question[0]
        eventlet.spawn(_forward_feedback, "PATCH", path, json['auth'])


# Socket endpoint for a 1-5 star rating of the question (not the recording) that just ended
@socketio.on('ratequestion')
def ratequestion(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    question = _rated_question(user['username'])
    rating = json.get('rating')
    if question is None or not isinstance(rating, int) or not 1 <= rating <= 5:
        return
    print(f"{user['username']} rated question {question[1]}: {rating}/5")
    eventlet.spawn(_forward_feedback, "PUT", f"/question/{question[1]}/rating", json['auth'], {"rating": rating})


# Socket endpoint for Whisper audio answer results
@socketio.on('audioanswer')
def audioanswer(json, methods=['GET', 'POST']):
    user = get_user(json['auth'])
    username = user['username']
    lobby = resolve_lobby(user['username'])
    if lobby is None:
        emit('alert', ['error', 'You are not in a lobby'])
        return

    transcription = json.get('transcription', '')
    answered = games[lobby].classifier_answer(username, transcription)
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
    resolve_lobby(user['username'])


@socketio.on('disconnect')
def user_disconnected():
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
    audio_buffers[sid].append(np.frombuffer(data, dtype=np.float32))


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
