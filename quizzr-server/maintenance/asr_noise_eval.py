"""
Test Earudite's answer checker against ASR errors in spoken answers.

Follows Peskov et al. 2019, "Mitigating Noisy Inputs for Question Answering" (Interspeech):
judge the system on ASR-noisy input, not clean text. For a sample of AUDITA questions, the
correct answer is corrupted with simulated ASR errors (``asr_error.simulate``) at several error
rates, and each noisy answer goes through the same judges the server uses:

* ``string``: fuzzy match + Soundex fallback (``bert_matcher.string_judge``), what the server
  uses while the BERT model is loading
* ``bert``: the full ``bert_matcher.judge`` (only with ``--bert``; downloads ~440 MB once)

Two numbers per noise level:

* **right accepted**: how often a correct-but-misheard answer still earns the points. This
  should stay high as noise grows.
* **wrong accepted**: the same noise applied to a *wrong* answer (another question's answer),
  to make sure loosening the checker for ASR doesn't start accepting wrong answers.

``--roundtrip`` adds real ASR noise, the way Peskov et al. made it: each answer is spoken by the
Piper TTS voice (hls/piper_voice.py) and transcribed by faster-whisper. That needs piper-tts and
faster-whisper installed, and is slow (a few hundred answers per minute on CPU).

Usage
-----
    # Quick look, string judge only, 300 questions
    python asr_noise_eval.py --sample 300

    # Full: BERT judge, real TTS->Whisper noise, per-answer CSV for error analysis
    python asr_noise_eval.py --sample 1000 --bert --roundtrip --out asr_noise_results.csv

    # Use a local copy of the dataset instead of downloading it
    python asr_noise_eval.py --json all_combined_9690_unsplit_full_audio_data.json
"""

import argparse
import csv
import logging
import os
import random
import statistics
import sys
import tempfile
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # quizzr-server/, for asr_error, bert_matcher, soundex
sys.path.insert(0, HERE)

import asr_error  # noqa: E402
import bert_matcher  # noqa: E402
from import_audita import build_documents, load_entries  # noqa: E402


def spoken_form(answer: str) -> str:
    """What a player would actually say: the first listed alternate, not "A or B [or C]"."""
    return (bert_matcher.alternates(answer)[1:] or [answer])[0]


def load_bert(timeout: float = 900) -> bool:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    bert_matcher.start_loading(logging.getLogger("bert_matcher"))
    deadline = time.time() + timeout
    while time.time() < deadline:
        if bert_matcher.is_ready():
            return True
        if bert_matcher._state == "failed":
            return False
        time.sleep(1)
    return False


class RoundTrip:
    """Speak text with Piper, transcribe it with faster-whisper: real ASR noise."""

    def __init__(self, whisper_model: str):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "hls"))
        import piper_voice
        from faster_whisper import WhisperModel
        self.voice = piper_voice.load_voice()
        self.whisper = WhisperModel(whisper_model, device="cpu", compute_type="int8")
        self.tmp = tempfile.mkdtemp(prefix="asr_roundtrip_")
        self.cache = {}

    def __call__(self, text: str) -> str:
        if text not in self.cache:
            path = os.path.join(self.tmp, "say.wav")
            with wave.open(path, "wb") as wf:
                self.voice.synthesize_wav(text, wf)
            segments, _ = self.whisper.transcribe(path, language="en")
            self.cache[text] = " ".join(seg.text for seg in segments).strip()
        return self.cache[text]


def judge_all(guess: str, q: dict, args, use_bert: bool) -> dict:
    out = {"string": bert_matcher.string_judge(guess, q["answer"], args.min_similarity,
                                               args.min_phonetic)["correct"]}
    if use_bert:
        verdict = bert_matcher.judge(guess, q["answer"], q.get("transcript") or "",
                                     args.min_bert_similarity, args.min_bert_score)
        out["bert"] = bool(verdict and verdict["correct"])
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", help="Local dataset JSON (default: download the HF release)")
    parser.add_argument("--source", choices=("hf", "pinafore"), default="hf")
    parser.add_argument("--sample", type=int, default=500, help="Questions to test (0 = all)")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--rates", default="0.1,0.2,0.3,0.5",
                        help="Comma-separated simulated word error rates")
    parser.add_argument("--bert", action="store_true", help="Also run the BERT judge")
    parser.add_argument("--roundtrip", action="store_true", help="Also test real Piper TTS -> Whisper noise")
    parser.add_argument("--whisper-model", default="base", help="faster-whisper size for --roundtrip")
    parser.add_argument("--out", help="Write one row per (question, condition) to this CSV")
    # Defaults mirror the server config (server.py DEFAULT_CONFIG).
    parser.add_argument("--min-similarity", type=float, default=85)
    parser.add_argument("--min-phonetic", type=float, default=90)
    parser.add_argument("--min-bert-similarity", type=float, default=90)
    parser.add_argument("--min-bert-score", type=float, default=0.5)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    questions = build_documents(load_entries(args.json, args.source))[0]
    if args.sample and args.sample < len(questions):
        questions = rng.sample(questions, args.sample)
    print(f"Testing {len(questions)} questions")

    use_bert = args.bert and load_bert()
    if args.bert and not use_bert:
        print("WARNING: BERT model failed to load; reporting the string judge only")
    judges = ["string"] + (["bert"] if use_bert else [])

    # A wrong answer for each question: another question's answer, from the same category when
    # possible so it is a plausible mistake rather than an obviously unrelated one.
    by_cat = {}
    for q in questions:
        by_cat.setdefault(q["category"], []).append(q)
    for q in questions:
        pool = [o for o in by_cat[q["category"]] if spoken_form(o["answer"]).lower()
                != spoken_form(q["answer"]).lower()] or [o for o in questions if o is not q]
        q["_wrong"] = spoken_form(rng.choice(pool)["answer"])

    conditions = [("clean", 0.0)] + [("simulated", float(r)) for r in args.rates.split(",") if r.strip()]
    roundtrip = None
    if args.roundtrip:
        print("Loading Piper voice and faster-whisper ...")
        roundtrip = RoundTrip(args.whisper_model)
        conditions.append(("roundtrip", None))

    rows, summary = [], []
    for name, rate in conditions:
        wers, right, wrong = [], {j: 0 for j in judges}, {j: 0 for j in judges}
        for i, q in enumerate(questions):
            clean = spoken_form(q["answer"])
            if name == "clean":
                noisy, noisy_wrong, edits = clean, q["_wrong"], []
            elif name == "simulated":
                noisy, edits = asr_error.simulate(clean, rate, rng=rng, return_edits=True)
                noisy_wrong = asr_error.simulate(q["_wrong"], rate, rng=rng)
            else:
                noisy, noisy_wrong, edits = roundtrip(clean), roundtrip(q["_wrong"]), []
            err = asr_error.word_error(clean, noisy)
            wers.append(err["wer"])
            ok_right = judge_all(noisy, q, args, use_bert)
            ok_wrong = judge_all(noisy_wrong, q, args, use_bert)
            for j in judges:
                right[j] += ok_right[j]
                wrong[j] += ok_wrong[j]
            rows.append({
                "qb_id": q["qb_id"], "category": q["category"], "condition": name,
                "rate": "" if rate is None else rate, "answer": q["answer"], "spoken": clean,
                "heard": noisy, "edits": "; ".join(f"{k}:{a}->{b}" for k, a, b in edits),
                "wer": err["wer"], "cer": err["cer"],
                **{f"{j}_right_accepted": ok_right[j] for j in judges},
                "wrong_answer": q["_wrong"], "wrong_heard": noisy_wrong,
                **{f"{j}_wrong_accepted": ok_wrong[j] for j in judges},
            })
            if name == "roundtrip" and (i + 1) % 50 == 0:
                print(f"  roundtrip {i + 1}/{len(questions)}", flush=True)
        n = len(questions)
        summary.append((name, rate, statistics.mean(wers),
                        {j: right[j] / n for j in judges}, {j: wrong[j] / n for j in judges}))

    print()
    header = f"{'condition':<12}{'rate':>6}{'WER':>7}"
    for j in judges:
        header += f"{j + ' right acc.':>20}{j + ' wrong acc.':>20}"
    print(header)
    print("-" * len(header))
    for name, rate, wer, right, wrong in summary:
        line = f"{name:<12}{'' if rate is None else f'{rate:.2f}':>6}{wer:>7.2f}"
        for j in judges:
            line += f"{right[j]:>20.1%}{wrong[j]:>20.1%}"
        print(line)
    print("\nright acc. = correct answer, after noise, still judged correct (higher is better)")
    print("wrong acc. = wrong answer, after the same noise, judged correct (lower is better)")

    if args.out:
        with open(args.out, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f"\nWrote {len(rows)} rows to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
