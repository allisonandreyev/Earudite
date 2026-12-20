"""
Replacement HLS server for macOS (replaces the Linux-only Go-HLS-Streamer binary).

Audio source: the AUDITA clip registered on each question document, resolved by ID (never by
text). See quizzr-server/maintenance/import_audita.py.
"""

import os
import re
import subprocess
import tempfile
import time
import shutil
import threading
import uuid
import wave
import sys
from pathlib import Path

_STORAGE_MODULE_DIR = (
    Path(__file__).resolve().parent.parent / "quizzr-server"
)

sys.path.insert(0, str(_STORAGE_MODULE_DIR))

from audio_storage import read_audio

import pymongo
import requests
from flask import Flask, abort, jsonify, make_response, request, send_file
from flask_cors import CORS

app = Flask(__name__)
CORS(app, expose_headers=["x-gostreamer-token"])

HANDSHAKE = os.environ.get("HLS_HANDSHAKE", "I-AM-A-SECRET-KEY")
VTT_BASE_URL = os.environ.get("HLS_VTT_URL", "http://localhost:5110/hls/vtt")
AUDIO_BASE_URL = os.environ.get("HLS_AUDIO_URL", "http://localhost:5110/hls/audio")
PORT = int(os.environ.get("HLS_PORT", 4440))

STREAM_DIR = tempfile.mkdtemp(prefix="earudite_hls_")
print(f"[HLS] Stream cache: {STREAM_DIR}")

streams: dict = {}

STREAM_CACHE_TTL = 6 * 60 * 60
STREAM_CLEANUP_INTERVAL = 10 * 60
_streams_lock = threading.RLock()

# --- MongoDB: the authoritative question -> clip link ---
#
# Audio used to be found by fuzzy-matching the question's *text* against combined.json. That was
# unsound: the AUDITA dataset has 9,686 questions but only 3,768 distinct question strings, and one
# string ("You are listening to a theme from a TV Show...") covers 1,320 different clips. Any text
# match therefore had a ~1-in-1320 chance of picking the intended audio for that group.
#
# The importer (quizzr-server/maintenance/import_audita.py) now stores each clip's URL directly on
# its own question and Audio document, so the clip is resolved by ID. Exact, or nothing.
MONGO_URI = os.environ.get("CONNECTION_STRING", "")
_audio_col = None
_rec_questions_col = None
_audio_blobs = None
try:
    _mongo = pymongo.MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    _db = _mongo["QuizzrDatabase"]
    _audio_col = _db["Audio"]
    _rec_questions_col = _db["RecordedQuestions"]
    # Human recordings uploaded from the Record page live here, keyed by their Audio doc's _id
    # (quizzr-server/tpm.py stores them under the same collection name).
    import gridfs
    _audio_blobs = gridfs.GridFS(_db, collection="AudioBlobs")
    _audio_col.find_one({})
    print("[HLS] MongoDB connected")
except Exception as e:
    print(f"[HLS] WARNING: MongoDB unavailable: {e}")


def get_dataset_audio_url(qid: str, qb_id: int | None) -> str | None:
    """
    Resolve the dataset clip for this stream by ID.

    `qid` is the Audio document's _id, which is the tighter key: it identifies one specific clip
    attached to one specific question. `qb_id` is the fallback for the same row reached from the
    question side.
    """
    if _audio_col is None:
        return None
    try:
        doc = _audio_col.find_one({"_id": qid}, {"audioUrl": 1})
        if doc and doc.get("audioUrl"):
            return doc["audioUrl"]
    except Exception as e:
        print(f"[HLS] Audio lookup failed for {qid}: {e}")

    if qb_id is None or _rec_questions_col is None:
        return None
    try:
        doc = _rec_questions_col.find_one({"qb_id": qb_id}, {"audioUrl": 1})
        if doc and doc.get("audioUrl"):
            return doc["audioUrl"]
    except Exception as e:
        print(f"[HLS] Question lookup failed for qb_id={qb_id}: {e}")
    return None


# --- VTT helpers ---

def fix_vtt(vtt_text: str) -> str:
    """Normalize VTT so hls.js can parse it."""
    vtt_text = re.sub(r"^WEBVTT[^\n]*", "WEBVTT", vtt_text)

    def pad_ts(m):
        parts = m.group(0).split(":")
        return ":".join(
            p.zfill(2) if "." not in p else p.split(".")[0].zfill(2) + "." + p.split(".")[1]
            for p in parts
        )

    return re.sub(r"\d+(?::\d+)+(?:\.\d+)?", pad_ts, vtt_text)


def _parse_vtt_timestamp(ts: str) -> float:
    parts = ts.split(":")
    try:
        if len(parts) == 2:
            return float(parts[0]) * 60 + float(parts[1])
        return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
    except Exception:
        return 0.0


def vtt_duration(vtt_text: str) -> float:
    # Use END timestamps (after -->) so we get the true content duration.
    end_stamps = re.findall(r"-->\s*(\d+:\d+[\d.]*)", vtt_text)
    if not end_stamps:
        return 60.0
    return max(_parse_vtt_timestamp(ts) for ts in end_stamps)


def get_audio_duration(audio_path: str) -> float:
    """Return duration of an audio file in seconds via ffprobe."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", audio_path],
            capture_output=True, text=True, check=True,
        )
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def rescale_vtt(vtt_text: str, orig_duration: float, new_duration: float) -> str:
    """Proportionally rescale every timestamp in a VTT to fit new_duration."""
    if orig_duration <= 0:
        return vtt_text
    scale = new_duration / orig_duration

    def _rescale(m):
        secs = _parse_vtt_timestamp(m.group(0)) * scale
        mins = int(secs // 60)
        return f"{mins:02d}:{secs % 60:06.3f}"

    return re.sub(r"\d+:\d+[\d.]*", _rescale, vtt_text)


# --- HLS build helpers ---

def build_master_m3u8(has_subtitles: bool) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    if has_subtitles:
        lines += [
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",'
            'NAME="English",DEFAULT=YES,FORCED=NO,URI="subtitle.m3u8",LANGUAGE="en"',
            '#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2",SUBTITLES="subs"',
        ]
    else:
        lines.append('#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"')
    lines.append("audio.m3u8")
    return "\n".join(lines) + "\n"


def build_subtitle_m3u8(duration: float) -> str:
    dur = max(int(duration) + 1, 9999)
    return (
        f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:{dur}\n"
        f"#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:{duration:.3f},\nsubtitle.vtt\n#EXT-X-ENDLIST\n"
    )


def transcode_to_hls(audio_input: str, output_dir: str, lead_input: str | None = None) -> None:
    if lead_input:
        # Reading first, a short pause, then the clip, as one continuous stream. Both inputs are
        # resampled to one format first; concat refuses inputs whose rate or layout differ.
        fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
        cmd = [
            "ffmpeg", "-y", "-i", lead_input, "-i", audio_input,
            "-filter_complex",
            f"[0:a]{fmt},apad=pad_dur={READING_GAP_SECONDS}[r];[1:a]{fmt}[c];[r][c]concat=n=2:v=0:a=1[out]",
            "-map", "[out]",
        ]
    else:
        cmd = ["ffmpeg", "-y", "-i", audio_input]
    subprocess.run(
        cmd + [
            "-codec:a", "aac", "-b:a", "128k",
            "-hls_time", "10", "-hls_list_size", "0",
            "-hls_segment_filename", os.path.join(output_dir, "audio%03d.ts"),
            "-f", "hls", os.path.join(output_dir, "audio.m3u8"),
        ],
        check=True, capture_output=True,
    )


def make_silent_hls(duration: float, output_dir: str) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
            "-t", str(duration),
            "-codec:a", "aac", "-b:a", "32k",
            "-hls_time", "10", "-hls_list_size", "0",
            "-hls_segment_filename", os.path.join(output_dir, "audio%03d.ts"),
            "-f", "hls", os.path.join(output_dir, "audio.m3u8"),
        ],
        check=True, capture_output=True,
    )



# Silence between the end of a reading and the start of the clip.
READING_GAP_SECONDS = 0.6
# A reading longer than this is cut off: some sound-captioning prompts carry a whole answer-format
# example that nobody wants read to them before every clip.
MAX_READING_CHARS = 300


def reading_text(question_text: str) -> str:
    """The part of a prompt worth saying aloud: no markup or bracketed examples, bounded length."""
    text = re.sub(r"<[^>]*>", " ", question_text)
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_READING_CHARS:
        cut = text[:MAX_READING_CHARS]
        end = max(cut.rfind(". "), cut.rfind("? "))
        text = cut[: end + 1] if end > 80 else cut
    return text


# Computer voice: Piper (https://github.com/rhasspy/piper), a free neural TTS engine that runs
# locally on Linux, Windows and macOS, so readings sound the same wherever this server is hosted.
# piper_voice.py loads it (downloading the voice model on first use) and works around eSpeak's
# path-length limit; setup_tts.sh installs and tests it, and start_all.sh runs that script.
import piper_voice

_piper_voice = None
_piper_status = {"ok": False, "detail": "not loaded yet"}
# Flask serves threaded; one loaded voice is shared, so synthesis is serialised.
_piper_lock = threading.Lock()
_piper_load_lock = threading.Lock()


def _get_piper_voice():
    """Load the Piper voice once. None (and _piper_status says why) if it can't be loaded."""
    global _piper_voice
    with _piper_load_lock:
        if _piper_voice is None and _piper_status["detail"] == "not loaded yet":
            try:
                _piper_voice = piper_voice.load_voice()
                _piper_status.update(ok=True, detail=f"Piper voice {piper_voice.model_path().name}")
                print(f"[HLS] Piper voice loaded: {piper_voice.model_path()}", flush=True)
            except Exception as e:
                _piper_status.update(ok=False, detail=f"Piper unavailable: {e}")
                print(f"[HLS] WARNING: Piper unavailable ({e}); falling back to macOS `say` if present",
                      flush=True)
    return _piper_voice


def make_tts_reading(
    text: str,
    output_dir: str,
    require_piper: bool = False
) -> str | None:
    """Speak `text` with Piper, or with macOS `say` if Piper can't load. None if neither works,
    in which case the question plays without a reading and its text is shown instead."""
    if not text:
        return None
    voice = _get_piper_voice()
    if voice is not None:
        path = os.path.join(output_dir, "reading_tts.wav")
        try:
            with _piper_lock, wave.open(path, "wb") as wf:
                voice.synthesize_wav(text, wf)
            if os.path.getsize(path) > 44:  # more than a bare WAV header
                return path
        except Exception as e:
            print(f"[HLS] Piper reading failed: {e}")
    if require_piper:
        raise RuntimeError(
            "Piper narration could not be generated"
        )

    path = os.path.join(output_dir, "reading_tts.aiff")
    try:
        subprocess.run(["say", "-o", path, text], check=True, capture_output=True, timeout=30)
        return path if os.path.getsize(path) > 0 else None
    except Exception as e:
        print(f"[HLS] TTS reading failed: {e}")
        return None




def find_external_human_reading(
    qb_id,
    output_dir,
    reading_id=None,
    expected_transcript=None
):
    """Prepare a consistently verified external human narration."""

    import sys
    from pathlib import Path

    server_dir = (
        Path(__file__).resolve().parent.parent
        / "quizzr-server"
    )

    if str(server_dir) not in sys.path:
        sys.path.insert(0, str(server_dir))

    from external_human_readings import (
        get_selected_external_reading
    )

    if _db is None:
        return None

    reading = get_selected_external_reading(
        _db["ExternalHumanReadings"],
        qb_id,
        reading_id,
        expected_transcript=expected_transcript
    )

    if reading is None:
        return None

    temporary_path = None

    try:

        os.makedirs(output_dir, exist_ok=True)

        with tempfile.NamedTemporaryFile(
            dir=output_dir,
            suffix=".wav",
            delete=False
        ) as temporary:

            temporary_path = temporary.name

            temporary.write(
                bytes(reading["audioBytes"])
            )

        os.chmod(temporary_path, 0o600)

        duration = get_audio_duration(
            temporary_path
        )

        if not duration or duration <= 0:
            return None

        destination = os.path.join(
            output_dir,
            "reading_human.wav"
        )

        os.replace(
            temporary_path,
            destination
        )

        temporary_path = None

        print(
            "[HLS] Verified external human narration prepared",
            flush=True
        )

        return destination

    except Exception as exc:

        print(
            "[HLS] External narration preparation failed:",
            type(exc).__name__,
            flush=True
        )

        return None

    finally:

        if (
            temporary_path
            and os.path.exists(temporary_path)
        ):
            os.unlink(temporary_path)


def find_human_reading(
    qid,
    qb_id,
    output_dir,
    reading_id=None
):
    """Retrieve and assemble a complete verified human narration."""

    # QBASR uses an independent external-recording validation path.
    # Never fall back to participant audio for a reserved QBASR ID.
    if (
        not isinstance(qb_id, bool)
        and str(qb_id).isdigit()
        and 83000000000000 <= int(qb_id) < 83000000000005
    ):
        return find_external_human_reading(
            qb_id,
            output_dir,
            reading_id=reading_id
        )


    if isinstance(reading_id, str) and reading_id.startswith("local:"):
        from local_question_storage import assemble_local_reading

        try:
            return assemble_local_reading(
                _db, reading_id[6:], qb_id, output_dir
            )
        except Exception as exc:
            print(
                "[HLS] Local narration failed:",
                type(exc).__name__,
                flush=True
            )
            return None

    import hashlib
    import unicodedata

    if _audio_col is None or _audio_blobs is None:
        return None

    if qb_id is None:
        return None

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

    variants = [qb_id, str(qb_id)]

    if str(qb_id).isdigit():
        variants.append(int(qb_id))

    query = {
        "questionId": {"$in": variants},
        "schemaVersion": 1,
        "gameplayEligible": True,
        "adminGameplayDisabled": {"$ne": True},
        "reuseConsentConfirmed": True,
        "reviewStatus": "approved",
        "verification.transcriptMatched": True,
        "verification.completeRecording": True
    }

    if reading_id is not None:
        query["_id"] = reading_id


    from local_question_storage import linked_legacy_audio_ids

    linked = set(linked_legacy_audio_ids())

    for reading in _db["VerifiedHumanReadings"].find(query):

        if reading.get("adminGameplayDisabled", False) is not False:
            continue

        contributor = reading.get("contributorId")
        audio_ids = reading.get("audioIds")

        if isinstance(audio_ids, list) and any(
            aid in linked for aid in audio_ids
        ):
            continue

        hashes = reading.get("audioHashes")

        if contributor is None:
            continue

        if (
            not isinstance(audio_ids, list)
            or not audio_ids
            or not all(isinstance(a, str) for a in audio_ids)
            or len(audio_ids) != len(set(audio_ids))
            or not isinstance(hashes, list)
            or len(audio_ids) != len(hashes)
        ):
            continue

        profile = _db["Users"].find_one(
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

            if not is_jeopardy_question_id(qb_id):
                continue

            if str(reading["questionId"]) != str(qb_id):
                continue

            if str(reading.get("historicalQuestionId")) != str(qb_id):
                continue

            if len(audio_ids) != 1:
                continue

            # Require an explicitly selected verified recording.
            if reading_id is None:
                continue

            question = get_recording_question(
                reading["questionId"]
            )

        else:

            if is_jeopardy_question_id(qb_id):
                continue

            question = _rec_questions_col.find_one({
                "qb_id": reading["questionId"],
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

        try:
            with tempfile.TemporaryDirectory(
                prefix="verified_reading_",
                dir=output_dir
            ) as temp_dir:

                normalized_paths = []

                for index, (aid, expected_hash) in enumerate(
                    zip(audio_ids, hashes)
                ):

                    doc = _audio_col.find_one({
                        "_id": aid,
                        "recType": "normal",
                        "userId": contributor,
                        "reviewStatus": "approved",
                        "source": {"$nin": ["audita", "qanta"]},
                        "adminGameplayDisabled": {"$ne": True},
                    })

                    if not doc:
                        raise RuntimeError(
                            "Verified recording unavailable"
                        )

                    if (
                        type(doc.get("tokenizationId")) is not int
                        or doc["tokenizationId"] != index
                        or str(doc.get("qb_id"))
                            != str(reading.get("historicalQuestionId"))
                        or str(doc.get("batchUUID") or doc["_id"])
                            != str(reading.get("batchId"))
                    ):
                        raise RuntimeError(
                            "Recording metadata changed"
                        )

                    raw = read_audio(
                        _audio_blobs,
                        aid,
                        max_bytes=32 * 1024 * 1024
                    )

                    if not raw:
                        raise RuntimeError(
                            "Verified audio blob missing or empty"
                        )

                    actual_hash = hashlib.sha256(
                        raw
                    ).hexdigest()

                    if actual_hash != expected_hash:
                        raise RuntimeError(
                            "Verified audio fingerprint mismatch"
                        )

                    source = os.path.join(
                        temp_dir,
                        f"source_{index:04d}"
                    )

                    normalized = os.path.join(
                        temp_dir,
                        f"segment_{index:04d}.wav"
                    )

                    with open(source, "wb") as f:
                        f.write(raw)

                    subprocess.run(
                        [
                            "ffmpeg",
                            "-nostdin",
                            "-y",
                            "-i", source,
                            "-vn",
                            "-ac", "1",
                            "-ar", "44100",
                            "-c:a", "pcm_s16le",
                            normalized
                        ],
                        check=True,
                        capture_output=True,
                        timeout=60
                    )

                    if get_audio_duration(normalized) <= 0:
                        raise RuntimeError(
                            "Invalid recording duration"
                        )

                    normalized_paths.append(normalized)

                # Join all verified sentences in their original order.
                output_path = os.path.join(
                    output_dir,
                    "reading_human.wav"
                )

                temporary_output = os.path.join(
                    temp_dir,
                    "combined.wav"
                )

                with wave.open(temporary_output, "wb") as writer:
                    writer.setnchannels(1)
                    writer.setsampwidth(2)
                    writer.setframerate(44100)

                    for index, segment in enumerate(
                        normalized_paths
                    ):
                        if index:
                            # Short natural pause between sentences.
                            writer.writeframes(
                                b"\x00" * (int(44100 * 0.15) * 2)
                            )

                        with wave.open(segment, "rb") as reader:
                            writer.writeframes(
                                reader.readframes(
                                    reader.getnframes()
                                )
                            )

                if get_audio_duration(temporary_output) <= 0:
                    raise RuntimeError(
                        "Combined narration is empty"
                    )

                os.replace(
                    temporary_output,
                    output_path
                )

                print(
                    "[HLS] Verified human narration prepared: "
                    f"{len(normalized_paths)} segment(s)",
                    flush=True
                )

                return output_path

        except Exception as exc:
            print(
                "[HLS] Verified human narration failed: "
                + type(exc).__name__,
                flush=True
            )

    return None


def prepare_reading(
    mode,
    qid,
    qb_id,
    question_text,
    output_dir,
    reading_id=None
):
    """Prepare the requested narrator without switching voices."""

    if mode == "human":
        path = find_human_reading(
            qid,
            qb_id,
            output_dir,
            reading_id=reading_id
        )

        if not path:
            raise RuntimeError(
                "Verified human narration unavailable"
            )

        return path, "human"

    if mode == "tts":
        path = make_tts_reading(
            reading_text(question_text),
            output_dir,
            require_piper=True
        )

        if not path:
            raise RuntimeError(
                "Computer narration unavailable"
            )

        return path, "tts"

    return None, None


def get_hls_duration(output_dir: str) -> float:
    """Read actual segment durations from the HLS playlist."""
    playlist = os.path.join(output_dir, "audio.m3u8")

    with open(playlist, encoding="utf-8") as f:
        text = f.read()

    durations = re.findall(r"#EXTINF:([\d.]+)", text)

    if not durations:
        raise RuntimeError("HLS playlist contains no audio segments")

    return sum(float(value) for value in durations)


def full_trivia_text(question_text: str) -> str:
    """Normalize whitespace without truncating quizbowl questions."""
    text = re.sub(r"<[^>]*>", " ", question_text)
    text = re.sub(r"\s+", " ", text).strip()
    return text




# JEOPARDY_NARRATION_SEPARATOR_V1

def make_jeopardy_separated_narration(
    category_announcement,
    question_part,
    output_dir,
    timing_metadata=None
):
    """Generate category and question speech with 500 ms of silence."""

    from pathlib import Path

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    sample_rate = 44100
    pause_frames = sample_rate // 2

    with tempfile.TemporaryDirectory(
        prefix="jeopardy_separator_",
        dir=output
    ) as directory:

        directory = Path(directory)
        normalized_files = []

        for index, text in enumerate(
            (category_announcement, question_part)
        ):

            segment_directory = directory / str(index)
            segment_directory.mkdir()

            source = make_tts_reading(
                text,
                str(segment_directory),
                require_piper=True
            )

            if not source:
                raise RuntimeError(
                    "Jeopardy narration segment failed"
                )

            normalized = directory / f"segment_{index}.wav"

            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-i", str(source),
                    "-vn",
                    "-ac", "1",
                    "-ar", str(sample_rate),
                    "-c:a", "pcm_s16le",
                    str(normalized)
                ],
                check=True,
                capture_output=True,
                timeout=60
            )

            normalized_files.append(normalized)

        combined = directory / "combined.wav"

        with wave.open(str(combined), "wb") as writer:

            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(sample_rate)

            for index, source in enumerate(normalized_files):

                if index == 1:

                    # Exactly 500 milliseconds of PCM silence.
                    writer.writeframes(
                        b"\x00" * (pause_frames * 2)
                    )

                with wave.open(str(source), "rb") as reader:

                    assert reader.getnchannels() == 1
                    assert reader.getsampwidth() == 2
                    assert reader.getframerate() == sample_rate

                    writer.writeframes(
                        reader.readframes(reader.getnframes())
                    )

        # RQ1: Measure the boundaries from actual PCM samples.
        if timing_metadata is not None:
            with wave.open(str(normalized_files[0]), "rb") as reader:
                category_frames = reader.getnframes()

            with wave.open(str(normalized_files[1]), "rb") as reader:
                question_frames = reader.getnframes()

            timing_metadata.update({
                "timing_source": "pcm_sample_counts",
                "sample_rate": sample_rate,
                "category_audio_seconds": (
                    category_frames / sample_rate
                ),
                "intro_pause_seconds": (
                    pause_frames / sample_rate
                ),
                "question_segment_start_seconds": (
                    (category_frames + pause_frames) / sample_rate
                ),
                "question_segment_duration_seconds": (
                    question_frames / sample_rate
                ),
                "source_audio_duration_seconds": (
                    (
                        category_frames
                        + pause_frames
                        + question_frames
                    ) / sample_rate
                ),
                "question_segment_includes_spoken_prompt": True,
            })

        destination = output / "reading_tts.wav"

        combined.chmod(0o600)

        os.replace(combined, destination)

    return str(destination)



def jeopardy_human_question_prompt(reading):

    additional = reading.get("additionalNarration", "")

    if not isinstance(additional, str):
        raise ValueError("Invalid supplemental narration")

    additional = additional.strip()

    if len(additional) > 2000:
        raise ValueError("Supplemental narration is too long")

    if not additional:
        return "Question."

    if reading.get("presentationOverrideApplied") is not True:
        raise ValueError(
            "Supplemental narration lacks administrator authorization"
        )

    return additional.rstrip(".!?") + ". Question."


def prepare_jeopardy_human_narration(
    qb_id,
    reading_id,
    category_announcement,
    output_dir,
    timing_metadata=None
):
    """
    Announce the original category using Piper and then
    play the independently authorized human-recorded clue.

    The clue itself is never synthesized.
    """

    from pathlib import Path
    import sys

    server_dir = (
        Path(__file__).resolve().parent.parent
        / "quizzr-server"
    )

    if str(server_dir) not in sys.path:
        sys.path.insert(0, str(server_dir))

    from jeopardy_human_readings import (
        get_authorized_reading
    )

    reading = None if (
        isinstance(reading_id, str)
        and reading_id.startswith("local:")
    ) else get_authorized_reading(qb_id, reading_id)

    participant_recording = reading is None

    if participant_recording:

        from jeopardy_recording import get_recording_question

        question = get_recording_question(qb_id)

        if question is None:
            raise ValueError(
                "Jeopardy participant recording is not authorized"
            )

        reading = {
            "additionalNarration": "",
            "presentationOverrideApplied": False
        }

    output = Path(output_dir)

    output.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="jeopardy_human_",
        dir=output
    ) as directory:

        directory = Path(directory)

        category_directory = directory / "category"
        category_directory.mkdir()

        category_audio = make_jeopardy_separated_narration(
            category_announcement,
            jeopardy_human_question_prompt(reading),
            str(category_directory)
        )

        if not category_audio:
            raise RuntimeError(
                "Category announcement generation failed"
            )

        human_source = directory / "human_source.wav"

        if participant_recording:

            participant_directory = directory / "participant"
            participant_directory.mkdir()

            participant_path = find_human_reading(
                qid=None,
                qb_id=qb_id,
                output_dir=str(participant_directory),
                reading_id=reading_id
            )

            if not participant_path:
                raise ValueError(
                    "Verified Jeopardy participant recording unavailable"
                )

            human_source.write_bytes(
                Path(participant_path).read_bytes()
            )

        else:

            human_source.write_bytes(
                reading["audioBytes"]
            )

        human_source.chmod(0o600)

        normalized_category = (
            directory / "category_normalized.wav"
        )

        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-i", str(category_audio),
                "-vn",
                "-ac", "1",
                "-ar", "44100",
                "-c:a", "pcm_s16le",
                str(normalized_category)
            ],
            check=True,
            capture_output=True,
            timeout=60
        )

        combined = directory / "combined.wav"

        # Preserve the original human PCM samples.
        # Only normalize the synthesized category audio.

        with wave.open(str(combined), "wb") as writer:

            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(44100)

            for index, source in enumerate(
                (normalized_category, human_source)
            ):

                if index:

                    # Short pause between category and clue.
                    writer.writeframes(
                        b"\x00" * (int(44100 * 0.25) * 2)
                    )

                with wave.open(
                    str(source), "rb"
                ) as reader:

                    if (
                        reader.getnchannels() != 1
                        or reader.getsampwidth() != 2
                        or reader.getframerate() != 44100
                    ):
                        raise RuntimeError(
                            "Invalid narration audio format"
                        )

                    writer.writeframes(
                        reader.readframes(
                            reader.getnframes()
                        )
                    )

        if get_audio_duration(str(combined)) <= 0:

            raise RuntimeError(
                "Combined Jeopardy narration is empty"
            )

        # Recheck authorization immediately before publishing.

        if participant_recording:

            recheck_directory = directory / "recheck"
            recheck_directory.mkdir()

            current_path = find_human_reading(
                qid=None,
                qb_id=qb_id,
                output_dir=str(recheck_directory),
                reading_id=reading_id
            )

            if (
                not current_path
                or Path(current_path).read_bytes()
                    != human_source.read_bytes()
            ):
                raise ValueError(
                    "Participant recording or authorization changed"
                )

        else:

            current = get_authorized_reading(
                qb_id,
                reading_id
            )

            if (
                current is None
                or current["audioHash"] != reading["audioHash"]
                or current.get("presentationOverrideApplied")
                    != reading.get("presentationOverrideApplied")
                or current.get("additionalNarration", "")
                    != reading.get("additionalNarration", "")
            ):
                raise ValueError(
                    "Human recording or presentation authorization changed"
                )

        # RQ1: Measure the complete synthesized introduction
        # and original human recording independently.
        if timing_metadata is not None:
            with wave.open(str(normalized_category), "rb") as reader:
                intro_frames = reader.getnframes()

            with wave.open(str(human_source), "rb") as reader:
                clue_frames = reader.getnframes()

            pause_frames = int(44100 * 0.25)

            timing_metadata.update({
                "timing_source": "pcm_sample_counts",
                "sample_rate": 44100,
                "intro_audio_seconds": intro_frames / 44100,
                "intro_pause_seconds": pause_frames / 44100,
                "question_segment_start_seconds": (
                    (intro_frames + pause_frames) / 44100
                ),
                "question_segment_duration_seconds": (
                    clue_frames / 44100
                ),
                "source_audio_duration_seconds": (
                    (
                        intro_frames
                        + pause_frames
                        + clue_frames
                    ) / 44100
                ),
                "question_segment_includes_spoken_prompt": False,
                "narration_boundary_version": 2,
            })

        destination = output / "reading_human.wav"

        combined.chmod(0o600)

        os.replace(
            str(combined),
            str(destination)
        )

    return str(destination)



def prepare_jeopardy_tts_narration(
    category_announcement,
    clue_text,
    output_dir,
    timing_metadata=None
):
    """Use the same introduction structure as human narration."""

    from pathlib import Path

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    sample_rate = 44100
    pause_frames = int(sample_rate * 0.25)

    with tempfile.TemporaryDirectory(
        prefix="jeopardy_tts_aligned_",
        dir=output
    ) as directory:

        directory = Path(directory)

        intro = make_jeopardy_separated_narration(
            category_announcement,
            "Question.",
            str(directory / "intro")
        )

        clue_directory = directory / "clue"
        clue_directory.mkdir()

        clue = make_tts_reading(
            clue_text,
            str(clue_directory),
            require_piper=True
        )

        if not intro or not clue:
            raise RuntimeError(
                "Jeopardy TTS narration failed"
            )

        normalized_clue = directory / "clue_normalized.wav"

        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-i", str(clue),
                "-vn",
                "-ac", "1",
                "-ar", str(sample_rate),
                "-c:a", "pcm_s16le",
                str(normalized_clue)
            ],
            check=True,
            capture_output=True,
            timeout=60
        )

        combined = directory / "combined.wav"
        frame_counts = []

        with wave.open(str(combined), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(sample_rate)

            for index, part in enumerate(
                (intro, normalized_clue)
            ):
                if index:
                    writer.writeframes(
                        b"\x00" * (pause_frames * 2)
                    )

                with wave.open(str(part), "rb") as reader:
                    assert reader.getnchannels() == 1
                    assert reader.getsampwidth() == 2
                    assert reader.getframerate() == sample_rate

                    frames = reader.getnframes()
                    frame_counts.append(frames)

                    writer.writeframes(
                        reader.readframes(frames)
                    )

        intro_frames, clue_frames = frame_counts

        if timing_metadata is not None:
            timing_metadata.update({
                "timing_source": "pcm_sample_counts",
                "sample_rate": sample_rate,
                "intro_audio_seconds": (
                    intro_frames / sample_rate
                ),
                "intro_pause_seconds": (
                    pause_frames / sample_rate
                ),
                "question_segment_start_seconds": (
                    (intro_frames + pause_frames)
                    / sample_rate
                ),
                "question_segment_duration_seconds": (
                    clue_frames / sample_rate
                ),
                "source_audio_duration_seconds": (
                    (
                        intro_frames
                        + pause_frames
                        + clue_frames
                    ) / sample_rate
                ),
                "question_segment_includes_spoken_prompt": False,
                "narration_boundary_version": 2,
            })

        destination = output / "reading_tts.wav"
        combined.chmod(0o600)
        os.replace(combined, destination)

    return str(destination)


def measure_pcm_duration(audio_path, sample_rate=44100):
    """Measure decoded audio duration using PCM sample counts."""

    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v", "error",
            "-i", str(audio_path),
            "-map", "0:a:0",
            "-vn",
            "-ac", "1",
            "-ar", str(sample_rate),
            "-c:a", "pcm_s16le",
            "-f", "s16le",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
        timeout=120
    )

    byte_count = len(result.stdout)

    if byte_count <= 0 or byte_count % 2:
        raise RuntimeError("Invalid decoded PCM audio")

    return (byte_count // 2) / sample_rate


def prepare_text_trivia(
    question_text: str,
    output_dir: str,
    mode="tts",
    qid=None,
    qb_id=None,
    reading_id=None
) -> dict:
    """Build a complete text trivia stream with the selected narrator."""

    # JEOPARDY_HLS_NARRATION_V1

    import sys
    from pathlib import Path

    server_dir = (
        Path(__file__).resolve().parent.parent
        / "quizzr-server"
    )

    if str(server_dir) not in sys.path:
        sys.path.insert(0, str(server_dir))

    from jeopardy_question_bank import (
        is_jeopardy_question_id,
        JEOPARDY_BASE_ID,
        JEOPARDY_LAST_ID
    )

    is_jeopardy = is_jeopardy_question_id(qb_id)

    # Reject malformed IDs that would otherwise enter
    # the reserved range through integer coercion.

    try:
        coerced_id = int(qb_id)
    except (TypeError, ValueError, OverflowError):
        coerced_id = None

    if (
        not is_jeopardy
        and coerced_id is not None
        and JEOPARDY_BASE_ID <= coerced_id <= JEOPARDY_LAST_ID
    ):
        raise ValueError("Invalid Jeopardy question ID")

    if is_jeopardy:

        # JEOPARDY_PRESENTATION_OVERRIDE_HLS_V1

        from jeopardy_gameplay import (
            get_gameplay_question,
            audio_presentation_compatible
        )

        # JEOPARDY_HUMAN_HLS_V1

        if mode not in ("tts", "human"):
            raise ValueError(
                "Invalid Jeopardy reader mode"
            )

        if mode == "tts" and reading_id is not None:
            raise ValueError(
                "Unexpected human reading ID"
            )

        if mode == "human" and not isinstance(reading_id, str):
            raise ValueError(
                "Missing verified Jeopardy reading ID"
            )

        participant_recording = False
        authorized_reading = None

        if mode == "human":

            from jeopardy_human_readings import (
                get_authorized_reading
            )

            authorized_reading = get_authorized_reading(
                qb_id,
                reading_id
            )

            if authorized_reading is not None:

                question = get_gameplay_question(
                    qb_id,
                    reader_mode="human"
                )

            else:

                from jeopardy_recording import (
                    get_recording_question
                )

                participant_recording = True

                question = get_recording_question(qb_id)

        else:

            question = get_gameplay_question(
                qb_id,
                reader_mode=mode
            )

        if question is None:
            raise ValueError(
                "Jeopardy question is not authorized"
            )

        if not audio_presentation_compatible(question):
            raise ValueError(
                "Jeopardy clue presentation is not authorized"
            )

        if (
            not isinstance(question_text, str)
            or question_text != question["transcript"]
        ):
            raise ValueError(
                "Jeopardy transcript does not match canonical reference"
            )

        category = question.get("originalCategory")
        instructions = question.get("categoryInstructions")

        if not isinstance(category, str) or not category.strip():
            raise ValueError(
                "Jeopardy original category is missing"
            )

        if not isinstance(instructions, str):
            raise ValueError(
                "Invalid Jeopardy category instructions"
            )

        # Instruction-dependent clues need additional
        # presentation review before this initial release.

        if instructions.strip():
            raise ValueError(
                "Jeopardy category instructions require review"
            )

        # Construct narration from trusted canonical content.
        # Never narrate arbitrary client-supplied replacements.

        category_text = category.strip().rstrip(".!?")

        jeopardy_category_announcement = (
            "Category: " + category_text + "."
        )

        jeopardy_clue_text = question["transcript"]

        additional_narration = ""

        supplemental_synthetic_narration = False

        if mode == "human" and not participant_recording:

            if authorized_reading is None:
                raise ValueError(
                    "Authorized Jeopardy recording unavailable"
                )

            additional_narration = (
                authorized_reading.get(
                    "additionalNarration", ""
                ).strip()
            )

            supplemental_synthetic_narration = bool(
                additional_narration
            )

            # Subtitles should describe the actual spoken clue,
            # rather than include unspoken visual stage directions.

            jeopardy_clue_text = (
                authorized_reading["spokenReferenceTranscript"]
            )

            del authorized_reading

        question_text = (
            jeopardy_category_announcement
            + (
                " " + additional_narration.rstrip(".!?") + "."
                if additional_narration else ""
            )
            + " Question: "
            + jeopardy_clue_text
        )

    # External questions require a matching authorized
    # reference before any narration is prepared.
    if qb_id is not None and str(qb_id).isdigit():

        external_qid = int(qb_id)

        if 83000000000000 <= external_qid < 83000000000005:

            if mode != "human":
                raise ValueError(
                    "External question requires human narration"
                )

            import sys
            from pathlib import Path

            server_dir = (
                Path(__file__).resolve().parent.parent
                / "quizzr-server"
            )

            if str(server_dir) not in sys.path:
                sys.path.insert(0, str(server_dir))

            from external_human_readings import (
                get_selected_external_reading
            )

            if _db is None:
                raise ValueError(
                    "External narration database unavailable"
                )

            if not isinstance(question_text, str):
                raise ValueError(
                    "External question transcript missing"
                )

            reading = get_selected_external_reading(
                _db["ExternalHumanReadings"],
                external_qid,
                reading_id,
                expected_transcript=question_text
            )

            if reading is None:
                raise ValueError(
                    "External narration reference validation failed"
                )

            # Use the stored canonical transcript for subtitles.
            question_text = reading["transcript"]


    from html import escape

    question_text = full_trivia_text(question_text)

    if not question_text:
        raise ValueError("Text trivia question is empty")

    # Unlike AUDITA's reading_text(), this does not impose
    # MAX_READING_CHARS or remove bracketed pronunciation clues.
    timing_metadata = {}

    if mode == "human" and is_jeopardy:

        reading_path = prepare_jeopardy_human_narration(
            qb_id=qb_id,
            reading_id=reading_id,
            category_announcement=jeopardy_category_announcement,
            output_dir=output_dir,
            timing_metadata=timing_metadata
        )

        reader = "human"

    elif mode == "human":
        if not reading_id:
            raise RuntimeError("Missing verified human reading ID")

        reading_path, reader = prepare_reading(
            mode,
            qid,
            qb_id,
            question_text,
            output_dir,
            reading_id=reading_id
        )

    elif mode == "tts":

        if is_jeopardy:

            reading_path = prepare_jeopardy_tts_narration(
                jeopardy_category_announcement,
                full_trivia_text(jeopardy_clue_text),
                output_dir,
                timing_metadata=timing_metadata
            )

        else:

            reading_path = make_tts_reading(
                question_text,
                output_dir,
                require_piper=True
            )

        reader = "tts"

    else:
        raise ValueError("Invalid trivia narration mode")

    if not reading_path:
        raise RuntimeError("Text trivia narration failed")

    if not is_jeopardy:
        try:
            narration_duration = measure_pcm_duration(
                reading_path
            )

            timing_metadata.update({
                "timing_source": "decoded_pcm_sample_counts",
                "sample_rate": 44100,
                "segment_type": "full_question_narration",
                "question_segment_start_seconds": 0.0,
                "question_segment_duration_seconds": (
                    narration_duration
                ),
                "source_audio_duration_seconds": (
                    narration_duration
                ),
                "narration_boundary_version": 2,
            })

        except Exception as e:
            print(
                "[RQ1] Text narration timing unavailable: "
                + type(e).__name__,
                flush=True
            )

    transcode_to_hls(
        reading_path,
        output_dir
    )

    duration = get_hls_duration(output_dir)

    if duration <= 0:
        raise RuntimeError("Invalid narration duration")

    total_ms = round(duration * 1000)
    hours, remainder = divmod(total_ms, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    seconds, milliseconds = divmod(remainder, 1000)

    end_ts = (
        f"{hours:02d}:{minutes:02d}:"
        f"{seconds:02d}.{milliseconds:03d}"
    )

    vtt = (
        "WEBVTT\n\n"
        f"00:00:00.000 --> {end_ts}\n"
        f"<v Speaker 0>{escape(question_text)}\n"
    )

    with open(
        os.path.join(output_dir, "subtitle.vtt"),
        "w",
        encoding="utf-8"
    ) as f:
        f.write(vtt)

    with open(
        os.path.join(output_dir, "subtitle.m3u8"),
        "w",
        encoding="utf-8"
    ) as f:
        f.write(build_subtitle_m3u8(duration))

    with open(
        os.path.join(output_dir, "index.m3u8"),
        "w",
        encoding="utf-8"
    ) as f:
        f.write(build_master_m3u8(True))

    print(
        f"[HLS] Text trivia prepared: "
        f"{len(question_text.split())} words, "
        f"{duration:.2f}s",
        flush=True
    )

    return {
        "lead": round(duration, 3),
        "duration": round(duration, 3),
        "reader": reader,
        "modality": "text",
        "playback_timing": timing_metadata or None,
        "presentationOverrideApplied": (
            is_jeopardy
            and question.get("presentationOverrideApplied") is True
        ),
        "supplementalSyntheticNarration": (
            is_jeopardy
            and mode == "human"
            and supplemental_synthetic_narration
        )
    }


def download_and_transcode(qid: str, output_dir: str, qb_id: int | None = None,
                           mode: str = "text",
                           transcript: str | None = None,
                           reading_id: str | None = None) -> dict:
    """Builds the stream. Returns {"lead": seconds of reading before the clip, "reader": ...}."""
    # 1. VTT (question text cues)
    duration = 60.0
    has_subtitles = False
    try:
        vr = requests.get(f"{VTT_BASE_URL}/{qid}?batch", timeout=10)
        if vr.ok and vr.content:
            fixed = fix_vtt(vr.text)
            duration = vtt_duration(fixed) + 2
            with open(os.path.join(output_dir, "subtitle.vtt"), "w") as f:
                f.write(fixed)
            with open(os.path.join(output_dir, "subtitle.m3u8"), "w") as f:
                f.write(build_subtitle_m3u8(duration))
            has_subtitles = True
            print(f"[HLS] VTT ok for {qid} (~{duration:.1f}s)")
    except Exception as e:
        print(f"[HLS] VTT failed for {qid}: {e}")

    # Extract the prompt from the VTT — used only for the caption track below, never for
    # deciding which clip to play. Clip selection is by ID (see get_dataset_audio_url).
    question_text = ""
    if has_subtitles:
        # Cue text runs from the line after a timing line until the next blank line, and may be
        # several lines long: 687 of the sound-captioning prompts are an instruction, an answer
        # format and a worked example. The old pattern stopped at the first newline, so everything
        # after the opening question was silently dropped from the rewritten caption.
        blocks = re.findall(r"-->[^\n]*\n((?:.+\n?)+)", fixed)
        cue_lines = []
        for block in blocks:
            for line in block.splitlines():
                line = re.sub(r"<[^>]*>", "", line).strip()
                if line:
                    cue_lines.append(line)
        question_text = "\n".join(cue_lines)

    if transcript is not None:

        question_text = full_trivia_text(transcript)

        if not question_text:
            raise ValueError("Audio trivia question is empty")

        if mode == "human":

            if not reading_id:
                raise RuntimeError("Missing verified human reading ID")

            reading_path, reader = prepare_reading(
                mode,
                qid,
                qb_id,
                question_text,
                output_dir,
                reading_id=reading_id
            )

        elif mode == "tts":

            reading_path = make_tts_reading(
                question_text,
                output_dir,
                require_piper=True
            )

            reader = "tts"

        else:
            raise ValueError("Invalid trivia narration mode")

        if not reading_path:
            raise RuntimeError("Audio trivia narration failed")

        has_subtitles = True

    else:

        reading_path, reader = prepare_reading(
            mode,
            qid,
            qb_id,
            question_text,
            output_dir
        )
    lead = 0.0
    if reading_path:
        try:
            lead = get_audio_duration(reading_path) + READING_GAP_SECONDS
            print(f"[HLS] {reader} reading for {qid}: {lead:.1f}s")
        except Exception as e:
            print(f"[HLS] Reading unusable for {qid}: {type(e).__name__}")

            if transcript is not None or mode in ("human", "tts"):
                raise RuntimeError(
                    "Requested narration is unusable"
                ) from e

            reading_path, reader = None, None

    # 2. Audio.
    #
    # For an AUDITA question the dataset clip *is* the question, so it is the authoritative source
    # and is tried first. The backend endpoint (a human reading a question aloud, the old protobowl
    # flow) is the fallback for any row that still has a user recording.
    audio_path = os.path.join(output_dir, "audio_src")
    got_audio = False
    used_dataset = False

    dataset_url = get_dataset_audio_url(qid, qb_id)
    if dataset_url:
        try:
            print(f"[HLS] Dataset clip for {qid} (qb_id={qb_id}): {dataset_url}")
            r = requests.get(dataset_url, timeout=60, stream=True)
            r.raise_for_status()
            ext = dataset_url.rsplit(".", 1)[-1].lower()
            if ext not in ("mp3", "wav", "flac", "m4a", "ogg"):
                ext = "mp3"
            audio_path = os.path.join(output_dir, f"audio_src.{ext}")
            with open(audio_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    f.write(chunk)
            transcode_to_hls(audio_path, output_dir, reading_path)
            got_audio = True
            used_dataset = True
            print(f"[HLS] Audio transcoded for {qid} (dataset clip)")
        except Exception as e:
            print(f"[HLS] Dataset clip failed for {qid}: {e}")
    else:
        print(f"[HLS] No dataset clip registered for {qid} (qb_id={qb_id})")

    # Trivia must preserve the original AUDITA dataset clip.
    if transcript is not None and not used_dataset:
        raise RuntimeError(
            "Original AUDITA clip unavailable"
        )

    # Legacy non-trivia fallback.
    if not got_audio:
        try:
            backend_audio_url = f"{AUDIO_BASE_URL}/{qid}?batch"
            print(f"[HLS] Falling back to backend audio: {backend_audio_url}")
            r = requests.get(backend_audio_url, timeout=60, stream=True)
            r.raise_for_status()
            audio_path = os.path.join(output_dir, "audio_src.wav")
            with open(audio_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    f.write(chunk)
            transcode_to_hls(audio_path, output_dir, reading_path)
            got_audio = True
            print(f"[HLS] Audio transcoded for {qid} (backend source)")
        except Exception as e:
            print(f"[HLS] Backend audio failed for {qid}: {e}")

    # The stored VTT carries a placeholder duration (the importer cannot know clip lengths without
    # downloading all 9,686 files), so stretch the single cue over the clip's real duration.
    # The game's question clock comes from that same placeholder VTT (30 s), so a longer clip used
    # to be cut off by the clock (a 39 s clip got 30 s). clip_extra is the shortfall, reported to the
    # game on top of the reading's lead. Never negative: a short clip keeps the time players are
    # used to for thinking after it ends.
    clip_extra = 0.0
    if used_dataset:
        try:
            placeholder = vtt_duration(fixed) if has_subtitles else 0.0
            clip_extra = max(0.0, get_audio_duration(audio_path) - placeholder) if placeholder > 0 else 0.0
            if clip_extra:
                print(f"[HLS] Clip for {qid} runs {clip_extra:.1f}s past its placeholder VTT; extending the clock")
        except Exception as e:
            print(f"[HLS] Clip length check failed for {qid}: {e}")

    if used_dataset and has_subtitles:
        try:
            audio_dur = get_audio_duration(audio_path) + lead
            if audio_dur > 0:
                end_ts = f"{int(audio_dur // 60):02d}:{audio_dur % 60:06.3f}"
                # Keep the prompt's line structure. A cue may span lines, but a BLANK line would
                # terminate it, so only non-empty lines are emitted.
                cue_body = "\n".join(ln for ln in question_text.split("\n") if ln.strip())
                new_vtt = f"WEBVTT\n\n00:00.500 --> {end_ts}\n<v Speaker 0>{cue_body}\n"
                with open(os.path.join(output_dir, "subtitle.vtt"), "w") as f:
                    f.write(new_vtt)
                with open(os.path.join(output_dir, "subtitle.m3u8"), "w") as f:
                    f.write(build_subtitle_m3u8(audio_dur))
                print(f"[HLS] VTT rewritten to span full clip ({audio_dur:.1f}s)")
        except Exception as e:
            print(f"[HLS] VTT rewrite failed for {qid}: {e}")

    if not got_audio and (
        transcript is not None or mode in ("human", "tts")
    ):
        raise RuntimeError("Requested question audio unavailable")

    if not got_audio:
        print(f"[HLS] Using silent audio for {qid}")
        try:
            make_silent_hls(duration, output_dir)
        except Exception as e:
            print(f"[HLS] Silent audio failed for {qid}: {e}")
            # Last resort: try with full ffmpeg path
            try:
                import subprocess as _sp
                seg = os.path.join(output_dir, "audio%03d.ts")
                m3u8 = os.path.join(output_dir, "audio.m3u8")
                r = _sp.run(
                    ["/opt/homebrew/bin/ffmpeg", "-y",
                     "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                     "-t", str(int(duration)),
                     "-codec:a", "aac", "-b:a", "32k",
                     "-hls_time", "10", "-hls_list_size", "0",
                     "-hls_segment_filename", seg,
                     "-f", "hls", m3u8],
                    capture_output=True,
                )
                if r.returncode != 0:
                    print(f"[HLS] fallback ffmpeg stderr: {r.stderr[-300:].decode()}")
                else:
                    print(f"[HLS] fallback silent audio ok for {qid}")
            except Exception as e2:
                print(f"[HLS] fallback silent audio also failed for {qid}: {e2}")

    # 3. Master playlist — always write so browser doesn't get 404
    with open(os.path.join(output_dir, "index.m3u8"), "w") as f:
        f.write(build_master_m3u8(has_subtitles))

    # A reading only counts if it made it into the stream.
    if not got_audio:
        lead, reader = 0.0, None
    actual_duration = get_hls_duration(output_dir)

    timing_metadata = None

    if got_audio and used_dataset:
        try:
            prompt_duration = (
                measure_pcm_duration(reading_path)
                if reading_path else 0.0
            )

            clip_duration = measure_pcm_duration(
                audio_path
            )

            gap_duration = (
                READING_GAP_SECONDS
                if reading_path else 0.0
            )

            clip_start = prompt_duration + gap_duration

            timing_metadata = {
                "timing_source": "decoded_pcm_sample_counts",
                "sample_rate": 44100,
                "segment_type": "prompt_and_original_clip",
                "narration_boundary_version": 2,

                "question_segment_start_seconds": 0.0,
                "question_segment_duration_seconds": (
                    prompt_duration
                ),

                "prompt_duration_seconds": prompt_duration,
                "prompt_clip_gap_seconds": gap_duration,

                "original_clip_start_seconds": clip_start,
                "original_clip_duration_seconds": clip_duration,
                "original_clip_end_seconds": (
                    clip_start + clip_duration
                ),

                "source_audio_duration_seconds": (
                    clip_start + clip_duration
                ),
            }

        except Exception as e:
            print(
                "[RQ1] AUDITA audio timing unavailable: "
                + type(e).__name__,
                flush=True
            )

    return {
        "lead": round(lead, 3),
        "playback_timing": timing_metadata,
        "reader": reader,
        "duration": round(actual_duration, 3),
        "modality": "audio",
        "original_audio": used_dataset
    }


# --- API endpoints ---

def _prepare_stream(rid: str) -> None:
    """Prepare a stream and explicitly report failures."""

    st = streams[rid]

    info = {
        "lead": 0.0,
        "reader": None
    }

    try:
        if st.get("modality") == "text":

            info = prepare_text_trivia(
                st.get("transcript", ""),
                st["path"],
                mode=st["mode"],
                qid=st["qid"],
                qb_id=st["qb_id"],
                reading_id=st.get("human_reading_id")
            )

        else:

            info = download_and_transcode(
                st["qid"],
                st["path"],
                qb_id=st["qb_id"],
                mode=st["mode"],
                transcript=(
                    st.get("transcript")
                    if st.get("trivia")
                    else None
                ),
                reading_id=st.get("human_reading_id")
            ) or info

        if st.get("trivia"):

            if info.get("reader") != st["mode"]:
                raise RuntimeError(
                    "Requested trivia narration unavailable"
                )

            if (
                st.get("modality") == "audio"
                and not info.get("original_audio")
            ):
                raise RuntimeError("Original AUDITA clip unavailable")

    except Exception as e:

        print(
            f"[HLS] Fatal error for {st['qid']}: {e}",
            flush=True
        )

        info = {
            "lead": 0.0,
            "reader": None,
            "failed": True,
            "error": "Question playback preparation failed"
        }

    finally:

        with _streams_lock:
            st["info"] = info
            st["last_access"] = time.time()
            st["ready"].set()


def _prepare_in_background(rids: list) -> None:
    # In play order, one at a time: question 2 is ready long before question 1 ends, and only one
    # clip download + transcode runs per game at once.
    for rid in rids:
        _prepare_stream(rid)


def _stream_status(rid: str) -> dict:
    st = streams[rid]
    ready = st["ready"].is_set()
    return {"ready": ready, **(st["info"] if ready else {"lead": 0.0, "reader": None})}


@app.route("/api/batch", methods=["POST"])
def batch():
    """Register a game's streams. Only the FIRST question is prepared before this returns; the
    rest are prepared in the background while earlier questions and the gaps between them play,
    so a game starts in the time one clip takes instead of all of them. The game server polls
    /api/unlock during each gap and waits for a stream that is not ready yet."""
    if request.form.get("handshake") != HANDSHAKE:
        abort(403)

    qids = request.form.getlist("qids")
    raw_qb_ids = request.form.getlist("qb_ids")
    mode = request.form.get("mode", "text")

    trivia = request.form.get("trivia") == "1"

    modalities = request.form.getlist("modalities") if trivia else []
    transcripts = request.form.getlist("transcripts") if trivia else []

    human_reading_ids = (
        request.form.getlist("humanReadingIds")
        if trivia else []
    )

    if trivia:

        if mode not in ("human", "tts"):
            abort(400, description="Invalid trivia narration mode")

        if mode == "human":

            if len(human_reading_ids) != len(qids):
                abort(
                    400,
                    description="Missing verified human reading IDs"
                )

            if any(
                not re.fullmatch(r"(?:local:)?[0-9a-f]{64}", rid)
                for rid in human_reading_ids
            ):
                abort(
                    400,
                    description="Invalid verified human reading ID"
                )

        elif human_reading_ids:
            abort(
                400,
                description="Unexpected human reading IDs"
            )

        if len(raw_qb_ids) != len(qids):
            abort(400, description="Invalid question ID list")

        if len(modalities) != len(qids):
            abort(400, description="Missing question modalities")

        if len(transcripts) != len(qids):
            abort(400, description="Missing question transcripts")

        if any(not text.strip() for text in transcripts):
            abort(400, description="Empty question transcript")

    if modalities and len(modalities) != len(qids):
        abort(400, description="Invalid modality list")

    if transcripts and len(transcripts) != len(qids):
        abort(400, description="Invalid transcript list")

    if any(m not in ("audio", "text") for m in modalities):
        abort(400, description="Unknown question modality")

    rids = []
    for i, qid in enumerate(qids):
        qb_id = int(raw_qb_ids[i]) if i < len(raw_qb_ids) and raw_qb_ids[i].isdigit() else None
        rid = str(uuid.uuid4())
        stream_dir = os.path.join(STREAM_DIR, rid)
        os.makedirs(stream_dir, exist_ok=True)
        streams[rid] = {
            "qid": qid,
            "qb_id": qb_id,
            "mode": mode,
            "path": stream_dir,
            "token": None,
            "created_at": time.time(),
            "last_access": time.time(),
            "modality": (
                modalities[i] if modalities else "audio"
            ),
            "transcript": (
                transcripts[i] if transcripts else ""
            ),
            "trivia": trivia,
            "human_reading_id": (
                human_reading_ids[i]
                if human_reading_ids else None
            ),
            "ready": threading.Event(),
            "info": {
                "lead": 0.0,
                "reader": None
            }
        }
        rids.append(rid)

    if rids:
        _prepare_stream(rids[0])
        if len(rids) > 1:
            threading.Thread(target=_prepare_in_background, args=(rids[1:],), daemon=True).start()

    return jsonify({"streams": [{"qid": streams[r]["qid"], "rid": r, **_stream_status(r)} for r in rids]})


@app.route("/api/unlock", methods=["POST"])
def unlock():
    """Issue the playback token for a stream and report whether it is prepared yet. Never waits:
    the game server calls this from the loop that drives every game, and polls again if not ready."""
    if request.form.get("handshake") != HANDSHAKE:
        abort(403)
    rid = request.form.get("rid")
    with _streams_lock:
        if rid not in streams:
            abort(404)

        streams[rid]["last_access"] = time.time()

        if not streams[rid]["token"]:
            streams[rid]["token"] = str(uuid.uuid4())

        return jsonify({
            "token": streams[rid]["token"],
            **_stream_status(rid)
        })


def _serve(rid: str, filename: str):
    with _streams_lock:
        if rid not in streams:
            abort(404)

        streams[rid]["last_access"] = time.time()

        stream_root = os.path.realpath(streams[rid]["path"])

        path = os.path.realpath(
            os.path.join(stream_root, filename)
        )

        if os.path.commonpath(
            [stream_root, path]
        ) != stream_root:
            abort(404)
    if not os.path.exists(path):
        abort(404)
    mime = (
        "application/vnd.apple.mpegurl" if filename.endswith(".m3u8") else
        "video/MP2T" if filename.endswith(".ts") else
        "text/vtt" if filename.endswith(".vtt") else
        "application/octet-stream"
    )
    resp = make_response(send_file(path, mimetype=mime))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/hls/<rid>/index.m3u8")
def serve_manifest(rid):
    return _serve(rid, "index.m3u8")


@app.route("/hls/<rid>/<path:filename>")
def serve_file(rid, filename):
    return _serve(rid, filename)



def cleanup_expired_streams():
    """Remove inactive, fully prepared HLS streams."""

    now = time.time()
    removed = 0
    cache_root = os.path.realpath(STREAM_DIR)

    with _streams_lock:

        for rid, st in list(streams.items()):

            if not st["ready"].is_set():
                continue

            last_access = st.get(
                "last_access",
                st.get("created_at", now)
            )

            if now - last_access < STREAM_CACHE_TTL:
                continue

            stream_path = os.path.realpath(st["path"])

            # Never remove anything outside the HLS cache.
            if os.path.dirname(stream_path) != cache_root:
                continue

            try:
                if os.path.exists(stream_path):
                    shutil.rmtree(stream_path)

                streams.pop(rid, None)
                removed += 1

            except Exception as e:
                print(
                    f"[HLS] Cleanup failed for {rid}: {e}",
                    flush=True
                )

    if removed:
        print(
            f"[HLS] Removed {removed} expired streams",
            flush=True
        )

    return removed


def _stream_cleanup_loop():

    while True:

        time.sleep(STREAM_CLEANUP_INTERVAL)

        try:
            cleanup_expired_streams()
        except Exception as e:
            print(
                f"[HLS] Cache cleanup error: {e}",
                flush=True
            )


@app.route("/api/health")
def health():
    """Quick check after a deploy: is the computer voice working on this server?"""
    return jsonify({"tts": _piper_status})


# Load the voice now, in the background, so a missing model is downloaded (and any problem logged)
# at startup rather than in the middle of the first read-aloud game.
threading.Thread(
    target=_get_piper_voice,
    daemon=True
).start()

threading.Thread(
    target=_stream_cleanup_loop,
    daemon=True
).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)
