"""Generate weakly-supervised training data for the DAN answer judge (dan_judge.py).

Same recipe as Peskov et al. 2019 ("Mitigating Noisy Inputs for Question Answering", Interspeech),
which trained on TTS audio decoded by an ASR system: here each answer a player might say is spoken
by Piper (5 voices, random speed, random background noise) and transcribed by faster-whisper three
ways, which gives what the browser gives us at game time: several alternative transcripts, each
with a confidence, and per-word confidences.

Output: one JSON line per spoken answer,
    {"qb_id", "dataset", "spoken", "variant", "voice", "snr", "hyps": [{"text", "conf", "words": [[w, p], ...]}]}
Pairs (positive = a question's own answers, negative = another question's) are built at training
time by dan_train.py, so every clip is reused as a negative for other questions.

    CONNECTION_STRING=... python maintenance/dan_make_data.py --out data/dan_spoken.jsonl --qanta 6000
It resumes: lines already in --out are skipped.
"""

import argparse
import io
import json
import math
import os
import random
import re
import sys
import wave
from multiprocessing import Pool
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / "hls"))

VOICES = ["en_US-lessac-medium", "en_US-amy-medium", "en_US-ryan-medium", "en_GB-alan-medium", "en_US-joe-medium"]
SAMPLE_RATE = 16000
_PERSON_RE = re.compile(r"[A-Z][\w.'-]*(?: [A-Z][\w.'-]*){1,2}")


def spoken_variants(answer: str, rng: random.Random, dataset: str = "qanta"):
    """What a player would say for this answer: the main form, sometimes a surname or an alternate."""
    import bert_matcher
    import html
    alts = [re.sub(r"[\[\]()\"]", "", html.unescape(a)).strip() for a in (bert_matcher.alternates(answer)[1:] or [answer])]
    alts = [re.sub(r"^(?:or|accept)\s+", "", a, flags=re.I).strip(" ;,") for a in alts]
    alts = [a for a in alts if a and len(a) <= 60]
    if not alts:
        return []
    out = [(alts[0], "main")]
    # Surnames only for QANTA: AUDITA answers are song/artist titles, all capitalized ("Prove Yourself").
    if dataset == "qanta" and _PERSON_RE.fullmatch(alts[0]) and rng.random() < 0.6:
        out.append((alts[0].split()[-1], "surname"))
    if len(alts) > 1 and rng.random() < 0.4:
        out.append((rng.choice(alts[1:]), "alt"))
    return out


# ---- worker -------------------------------------------------------------------------------------

_W = {}


def _init_worker():
    import piper_voice
    from faster_whisper import WhisperModel
    from piper import PiperVoice
    vdir = HERE.parent.parent / "hls" / "voices"
    espeak = piper_voice._espeak_data_dir()
    _W["voices"] = {v: PiperVoice.load(str(vdir / f"{v}.onnx"), espeak_data_dir=espeak) for v in VOICES}
    _W["tiny"] = WhisperModel("tiny.en", device="cpu", compute_type="int8", cpu_threads=2)
    _W["base"] = WhisperModel("base.en", device="cpu", compute_type="int8", cpu_threads=2)


def _synthesize(text, voice_name, rng):
    from piper import SynthesisConfig
    voice = _W["voices"][voice_name]
    cfg = SynthesisConfig(length_scale=rng.uniform(0.85, 1.25), noise_scale=rng.uniform(0.5, 0.9),
                          noise_w_scale=rng.uniform(0.6, 1.0))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        voice.synthesize_wav(text, wf, syn_config=cfg)
    buf.seek(0)
    with wave.open(buf, "rb") as wf:
        rate = wf.getframerate()
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    # linear resample to 16 kHz (fine for ASR)
    n = int(len(pcm) * SAMPLE_RATE / rate)
    pcm = np.interp(np.linspace(0, len(pcm) - 1, n), np.arange(len(pcm)), pcm).astype(np.float32)
    # pad with a little silence, as a mic capture would have
    pad = np.zeros(int(SAMPLE_RATE * rng.uniform(0.1, 0.5)), dtype=np.float32)
    return np.concatenate([pad, pcm, pad])


def _add_noise(pcm, rng):
    """Background noise at a random SNR: white or brown-ish (room rumble). Returns (audio, snr_db)."""
    snr = rng.uniform(3, 35)
    nrng = np.random.default_rng(rng.randrange(1 << 30))
    noise = nrng.standard_normal(len(pcm)).astype(np.float32)
    if rng.random() < 0.5:
        noise = np.cumsum(noise)
        noise -= np.convolve(noise, np.ones(400) / 400, mode="same")
    sig_p = float(np.mean(pcm ** 2)) or 1e-8
    noise *= math.sqrt(sig_p / (10 ** (snr / 10)) / (float(np.mean(noise ** 2)) or 1e-8))
    out = pcm + noise
    peak = float(np.max(np.abs(out))) or 1.0
    return (out / max(peak, 1.0)).astype(np.float32), snr


def _transcribe(model, pcm, words=True, **kw):
    segments, _ = model.transcribe(pcm, language="en", word_timestamps=words, vad_filter=False,
                                   condition_on_previous_text=False, **kw)
    segments = list(segments)
    text = " ".join(s.text.strip() for s in segments).strip()
    if not segments:
        return {"text": "", "conf": 0.0, "words": []}
    conf = math.exp(sum(s.avg_logprob for s in segments) / len(segments))
    words = [[w.word.strip(), round(float(w.probability), 4)] for s in segments for w in (s.words or [])]
    return {"text": text, "conf": round(min(conf, 1.0), 4), "words": words}


def _norm(t):
    return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()


def work(item):
    key, qb_id, dataset, spoken, variant, seed = item
    rng = random.Random(seed)
    voice = rng.choice(VOICES)
    try:
        audio, snr = _add_noise(_synthesize(spoken, voice, rng), rng)
        hyps = [
            _transcribe(_W["tiny"], audio, beam_size=5),
            _transcribe(_W["base"], audio, beam_size=2),
            _transcribe(_W["tiny"], audio, words=False, beam_size=1, temperature=0.8),
        ]
    except Exception as e:  # one bad string must not kill the run
        return {"key": key, "error": str(e)}
    merged = {}
    for h in hyps:
        n = _norm(h["text"])
        if n and (n not in merged or h["conf"] > merged[n]["conf"]):
            merged[n] = h
    hyps = sorted(merged.values(), key=lambda h: -h["conf"])
    return {"key": key, "qb_id": qb_id, "dataset": dataset, "spoken": spoken, "variant": variant,
            "voice": voice, "snr": round(snr, 1), "hyps": hyps}


# ---- main ---------------------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(HERE.parent / "data" / "dan_spoken.jsonl"))
    ap.add_argument("--qanta", type=int, default=6000, help="QANTA questions to sample")
    ap.add_argument("--audita", type=int, default=3000, help="AUDITA questions to sample (max)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--seed", type=int, default=13)
    args = ap.parse_args()

    import pymongo
    cs = os.environ.get("CONNECTION_STRING")
    if not cs:
        sys.exit("CONNECTION_STRING is not set")
    col = pymongo.MongoClient(cs, serverSelectionTimeoutMS=20000).get_database("QuizzrDatabase")["RecordedQuestions"]
    proj = {"qb_id": 1, "answer": 1, "dataset": 1}
    qs = list(col.aggregate([{"$match": {"dataset": "qanta"}}, {"$sample": {"size": args.qanta}}, {"$project": proj}]))
    qs += list(col.aggregate([{"$match": {"dataset": {"$ne": "qanta"}, "answer": {"$exists": True}}},
                              {"$sample": {"size": args.audita}}, {"$project": proj}]))
    print(f"{len(qs)} questions sampled", flush=True)

    rng = random.Random(args.seed)
    items = []
    for q in qs:
        if not q.get("answer"):
            continue
        for spoken, variant in spoken_variants(q["answer"], rng, q.get("dataset") or "audita"):
            key = f"{q['qb_id']}|{variant}"
            items.append((key, q["qb_id"], q.get("dataset") or "audita", spoken, variant, rng.randrange(1 << 30)))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out.exists():
        for line in out.open():
            try:
                done.add(json.loads(line)["key"])
            except Exception:
                pass
    # Sampling is random per run; on resume keep only new keys.
    items = [i for i in items if i[0] not in done]
    print(f"{len(items)} utterances to make ({len(done)} already done)", flush=True)

    n = 0
    with out.open("a") as f, Pool(args.workers, initializer=_init_worker) as pool:
        for rec in pool.imap_unordered(work, items, chunksize=8):
            if "error" in rec:
                print("error:", rec, flush=True)
                continue
            f.write(json.dumps(rec) + "\n")
            n += 1
            if n % 100 == 0:
                f.flush()
                print(f"{n}/{len(items)}", flush=True)
    print(f"done: {n} written", flush=True)


if __name__ == "__main__":
    main()
