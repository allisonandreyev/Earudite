#!/usr/bin/env bash
# Starts all five Earudite services in the background with nohup, matching README.md.
# Usage: ./start_all.sh
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export Q_INST_PATH="$ROOT_DIR/quizzr-server/instance"
export Q_STG_ROOT="$Q_INST_PATH/storage"
export PYTHONPATH="$ROOT_DIR/python-deps${PYTHONPATH:+:$PYTHONPATH}"


# Locate the 'earudite' conda env. It has lived under both miniconda and anaconda3, so probe the
# known locations (and $CONDA_PREFIX) instead of hardcoding one — a moved install used to make
# this script fail at line 1 with a misleading "conda env not found".
PY_BIN="${EARUDITE_PY_BIN:-}"
if [ -z "$PY_BIN" ]; then
  for candidate in \
    "/opt/anaconda3/envs/earudite/bin" \
    "/opt/homebrew/Caskroom/miniconda/base/envs/earudite/bin" \
    "$HOME/miniconda3/envs/earudite/bin" \
    "$HOME/anaconda3/envs/earudite/bin"; do
    if [ -x "$candidate/python3.11" ]; then PY_BIN="$candidate"; break; fi
  done
fi

if [ -z "$PY_BIN" ] || [ ! -x "$PY_BIN/python3.11" ]; then
  echo "ERROR: conda env 'earudite' not found. Looked in /opt/anaconda3, /opt/homebrew miniconda," >&2
  echo "       ~/miniconda3 and ~/anaconda3. Set EARUDITE_PY_BIN=/path/to/env/bin to override." >&2
  exit 1
fi
echo "Using python from: $PY_BIN"

# ffmpeg (the HLS server transcodes every clip with it) and node/npm live in Homebrew's bin. A
# shell that hasn't loaded the user's profile lacks it, and the HLS server then silently serves
# generated silence for every question instead of failing.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

if [ ! -f "$ROOT_DIR/.env.local" ]; then
  echo "ERROR: $ROOT_DIR/.env.local not found. Create it with CONNECTION_STRING and FIREBASE_KEY_PATH." >&2
  exit 1
fi

# shellcheck disable=SC1091
source "$ROOT_DIR/.env.local"
export CONNECTION_STRING
export FIREBASE_KEY_PATH

if [ -z "${CONNECTION_STRING:-}" ] || [[ "$CONNECTION_STRING" == *PASTE_MONGODB* ]]; then
  echo "ERROR: CONNECTION_STRING is not set in .env.local" >&2
  exit 1
fi
if [ -z "${FIREBASE_KEY_PATH:-}" ] || [ ! -f "$FIREBASE_KEY_PATH" ]; then
  echo "ERROR: FIREBASE_KEY_PATH is not set or file does not exist: ${FIREBASE_KEY_PATH:-<unset>}" >&2
  exit 1
fi

check_port_free() {
  local port="$1" name="$2"
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "SKIP: $name — port $port is already in use. Run ./stop_all.sh first if you want a clean restart." >&2
    return 1
  fi
  return 0
}

wait_for_port() {
  local port="$1" name="$2" tries=40
  while [ $tries -gt 0 ]; do
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
      echo "OK: $name is listening on port $port"
      return 0
    fi
    sleep 1
    tries=$((tries - 1))
  done
  echo "WARN: $name did not start listening on port $port — check its log" >&2
  return 1
}

echo "=== 1/5 quizzr-server (data flow, :5110) ==="
if check_port_free 5110 "quizzr-server"; then
  # OBJC_DISABLE_INITIALIZE_FORK_SAFETY: gunicorn forks its workers, and on macOS a forked child
  # that touches an Objective-C class the parent was mid-initializing is killed outright. Once the
  # original workers die for any reason, every replacement crashes at boot and the master
  # respawns them forever — :5110 stays bound but never answers, so login hangs on "Loading".
  # gthread + --timeout 180: Atlas can be very slow, and with one sync worker a single slow query
  # blocked every other request and then got the worker killed at 30 s (nothing loaded at all).
  ( cd "$ROOT_DIR/quizzr-server" && \
    OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES \
    CONNECTION_STRING="$CONNECTION_STRING" nohup "$PY_BIN/gunicorn" \
      -w 1 --worker-class gthread --threads 8 --timeout 180 \
      -b 0.0.0.0:5110 "server:create_app()" >> /tmp/quizzr_server.log 2>&1 & disown )
  wait_for_port 5110 "quizzr-server"
fi

echo "=== 2/5 hls (audio streaming, :4440) ==="
if check_port_free 4440 "hls"; then
  # Computer voice for the "Read by Computer" mode: install Piper + its voice if missing and test
  # it. A failure is reported but does not stop the stack — those questions then show their text.
  "$ROOT_DIR/hls/setup_tts.sh" "$PY_BIN/python3.11" \
    || echo "WARN: computer voice unavailable — see the TTS SETUP FAILED message above" >&2
  ( cd "$ROOT_DIR/hls" && \
    CONNECTION_STRING="$CONNECTION_STRING" nohup "$PY_BIN/python3.11" \
      hls_server.py >> /tmp/hls_server.log 2>&1 & disown )
  wait_for_port 4440 "hls"
fi

# SOCKET_PORT moves the socket server off :4000 when something else holds it; the :6800 proxy
# (server/server.js) reads the same variable.
export SOCKET_PORT="${SOCKET_PORT:-4000}"
echo "=== 3/5 quizzr-socket-server (real-time game, :$SOCKET_PORT) ==="
if check_port_free "$SOCKET_PORT" "quizzr-socket-server"; then
  ( cd "$ROOT_DIR/quizzr-socket-server" && \
    nohup "$PY_BIN/python3.11" main.py \
      --socketport "$SOCKET_PORT" \
      --secretpath "$FIREBASE_KEY_PATH" \
      --hlsurl "http://localhost:4440" \
      --backendurl "http://localhost:5110" \
      --whispermodel base >> /tmp/socket_server.log 2>&1 & disown )
  wait_for_port "$SOCKET_PORT" "quizzr-socket-server"
fi

echo "=== 4/5 server (proxy + frontend host, :6800) ==="
if check_port_free 6800 "server"; then
  ( cd "$ROOT_DIR/server" && nohup node server.js >> /tmp/node_server.log 2>&1 & disown )
  wait_for_port 6800 "server"
fi

echo "=== 5/5 browser-asr (production build served by Node :6800) ==="
echo "React development server skipped."

echo
echo "Done. Open http://localhost:6800"
echo "Logs: /tmp/quizzr_server.log /tmp/hls_server.log /tmp/socket_server.log /tmp/node_server.log"
