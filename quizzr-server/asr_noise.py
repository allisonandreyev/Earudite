"""ASR uncertainty for spoken answers: alternative transcripts, word confidences, forced decoding.

Adapted from Peskov et al. 2019, "Mitigating Noisy Inputs for Question Answering" (Interspeech;
arXiv:1908.02914), for the speech Earudite actually recognizes: the player's spoken answer.

* Hypotheses. Any ASR gives us one or more transcripts with confidences: Web Speech (webkit) its
  ``maxAlternatives`` n-best list with a confidence per transcript, faster-whisper a probability
  per word. ``normalize_hyps`` turns either into the same shape.
* Word confidence. When the ASR gives no per-word confidence (Web Speech), a word's confidence is
  its n-best posterior: the share of the hypotheses' confidence mass that contains that word.
* Forced decoding (the paper's "unk" fix). Kaldi wrote ``<unk>`` for words it could not decode;
  the paper removed ``<unk>`` from the decoder so it had to commit to the closest real word. Here a
  word counts as unknown when the ASR marks it so (``<unk>``, ``[unk]``, ``???``, empty) or its
  confidence is below ``UNK_CONFIDENCE``, and it is forced to the closest-sounding word the
  question context makes possible (words of the question and its answer line). A word with no
  close-enough candidate is kept as decoded, so forcing never invents a match from nothing.
* ``unk_corrupt`` is the paper's "corrupted" baseline input: unknown words replaced by ``<unk>``.
"""

import re
from typing import Dict, Iterable, List, Optional

from rapidfuzz import fuzz

import soundex

UNK = "<unk>"
UNK_CONFIDENCE = 0.5
_UNK_MARKERS = {"<unk>", "[unk]", "unk", "<UNK>", "???", "[inaudible]", "[blank_audio]"}
MAX_HYPS = 6
_WORD_RE = re.compile(r"[A-Za-z0-9À-ɏ'&-]+|<unk>|\[unk\]")


def words_of(text: str) -> List[str]:
    return _WORD_RE.findall(text or "")


def _bare(word: str) -> str:
    return re.sub(r"[^a-z0-9à-ɏ]", "", word.lower())


def _same_word(a: str, b: str) -> bool:
    a, b = _bare(a), _bare(b)
    if not a or not b:
        return False
    if a == b:
        return True
    return fuzz.ratio(a, b) >= 80 or (len(a) > 3 and soundex.soundex(a) == soundex.soundex(b) and fuzz.ratio(a, b) >= 60)


def normalize_hyps(hyps: Optional[Iterable], fallback_text: str = "") -> List[Dict]:
    """Any ASR's output -> ``[{"text", "conf", "post", "words": [[word, confidence], ...]}]``.

    ``hyps`` items may be strings or dicts with ``text`` (or ``transcript``), optional ``conf`` (or
    ``confidence``) and optional ``words`` (``[[w, p], ...]`` or ``[{"word", "probability"}]``).
    ``post`` is the hypothesis' share of the total confidence (sums to 1). The typed or top answer
    ``fallback_text`` is added when missing, so a typed answer is one hypothesis with confidence 1.
    """
    out, seen = [], set()
    for h in list(hyps or []):
        if isinstance(h, str):
            h = {"text": h}
        if not isinstance(h, dict):
            continue
        text = str(h.get("text", h.get("transcript", "")) or "").strip()
        key = " ".join(_bare(w) for w in words_of(text))
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            conf = float(h.get("conf", h.get("confidence", 0)) or 0)
        except (TypeError, ValueError):
            conf = 0.0
        words = []
        for w in h.get("words") or []:
            if isinstance(w, dict):
                w = [w.get("word", ""), w.get("probability", w.get("conf"))]
            if isinstance(w, (list, tuple)) and len(w) == 2 and w[0] is not None:
                for piece in words_of(str(w[0])):
                    try:
                        words.append([piece, max(0.0, min(1.0, float(w[1])))])
                    except (TypeError, ValueError):
                        words.append([piece, None])
        out.append({"text": text, "conf": max(0.0, min(1.0, conf)), "words": words})
        if len(out) >= MAX_HYPS:
            break
    fb_key = " ".join(_bare(w) for w in words_of(fallback_text))
    if fb_key and fb_key not in seen:
        out.insert(0, {"text": fallback_text.strip(), "conf": 1.0 if not out else max(h["conf"] for h in out),
                       "words": []})
    if not out:
        return []
    # Confidences of 0 mean "not reported" (Chrome on interim results, Safari always): fall back
    # to rank, 1, 1/2, 1/3, ...
    if all(h["conf"] <= 0 for h in out):
        for i, h in enumerate(out):
            h["conf"] = 1.0 / (i + 1)
    total = sum(max(h["conf"], 1e-3) for h in out)
    for h in out:
        h["post"] = max(h["conf"], 1e-3) / total
    _fill_word_confidences(out)
    return out


def _fill_word_confidences(hyps: List[Dict]) -> None:
    """Word confidence = ASR's own per-word probability when given, else the n-best posterior."""
    for h in hyps:
        given = {i: c for i, (_, c) in enumerate(h["words"]) if c is not None}
        toks = words_of(h["text"])
        if h["words"] and len(h["words"]) == len(toks) and len(given) == len(toks):
            continue
        filled = []
        for w in toks:
            if w.lower() in _UNK_MARKERS:
                filled.append([w, 0.0])
                continue
            post = sum(o["post"] for o in hyps if any(_same_word(w, x) for x in words_of(o["text"])))
            # a lone hypothesis has posterior 1; temper by its own confidence so it isn't trusted blindly
            filled.append([w, round(min(1.0, post) * (0.5 + 0.5 * h["conf"]) if len(hyps) == 1 else min(1.0, post), 4)])
        h["words"] = filled


def context_vocab(answer: str, question: str = "") -> List[str]:
    """Words the speaker could plausibly mean: the answer line first, then the question's words."""
    vocab, seen = [], set()
    for text in (answer or "", question or ""):
        for w in words_of(text):
            b = _bare(w)
            if len(b) >= 3 and b not in seen and b not in soundex._STOPWORDS:
                seen.add(b)
                vocab.append(w.strip("'-"))
    return vocab


def _closeness(heard: str, candidate: str) -> float:
    """0-100: how likely ``heard`` is an ASR rendering of ``candidate`` (spelling + sound)."""
    h, c = _bare(heard), _bare(candidate)
    if not h or not c:
        return 0.0
    spelling = fuzz.ratio(h, c)
    sh, sc = soundex.soundex(h), soundex.soundex(c)
    sound = 100.0 if sh and sh == sc else fuzz.ratio(sh or "", sc or "") * 0.8
    return max(spelling, 0.55 * spelling + 0.45 * sound)


FORCE_MIN_CLOSENESS = 72


def is_unknown(word: str, conf: Optional[float]) -> bool:
    return word.lower() in _UNK_MARKERS or (conf is not None and conf < UNK_CONFIDENCE)


def force_decode(hyp: Dict, vocab: List[str]) -> Dict:
    """Forced decoding: every unknown word becomes the closest real word in ``vocab``.

    Also tries an unknown word joined with its neighbour ("bronky you" -> "Brancusi"), since ASR
    often splits an unfamiliar name in two. Returns a new hypothesis with ``forced`` = number of
    words replaced; its words carry the closeness of the replacement as their confidence.
    """
    words = hyp["words"] or [[w, None] for w in words_of(hyp["text"])]
    out, forced, i = [], 0, 0
    while i < len(words):
        w, c = words[i]
        if not is_unknown(w, c) or not vocab:
            out.append([w, c])
            i += 1
            continue
        best, best_score, span = None, 0.0, 1
        for cand in vocab:
            s = _closeness(w, cand) if w.lower() not in _UNK_MARKERS else 0.0
            if s > best_score:
                best, best_score, span = cand, s, 1
            if i + 1 < len(words) and w.lower() not in _UNK_MARKERS:
                s2 = _closeness(w + words[i + 1][0], cand)
                if s2 > best_score and s2 >= FORCE_MIN_CLOSENESS + 5:
                    best, best_score, span = cand, s2, 2
        if best is not None and best_score >= FORCE_MIN_CLOSENESS:
            out.append([best, round(best_score / 100.0, 4)])
            forced += 1
            i += span
        else:
            # Nothing close: keep what was decoded (an <unk> marker is dropped; it carries no word).
            if w.lower() not in _UNK_MARKERS:
                out.append([w, c])
            i += 1
    return {"text": " ".join(w for w, _ in out), "conf": hyp["conf"], "post": hyp.get("post", 1.0),
            "words": out, "forced": forced}


def unk_corrupt(hyp: Dict) -> Dict:
    """The paper's corrupted input: unknown (low-confidence) words replaced by <unk>."""
    words = [[UNK if is_unknown(w, c) else w, c] for w, c in (hyp["words"] or [[w, None] for w in words_of(hyp["text"])])]
    return {**hyp, "text": " ".join(w for w, _ in words), "words": words}


def expand(hyps: List[Dict], answer: str, question: str = "") -> List[Dict]:
    """Hypotheses plus a forced-decoded version of each one that changed (deduplicated)."""
    vocab = context_vocab(answer, question)
    out, seen = [], set()
    for h in hyps:
        key = _bare(h["text"].replace(" ", ""))
        if key not in seen:
            seen.add(key)
            out.append({**h, "forced": 0})
    for h in hyps:
        f = force_decode(h, vocab)
        key = _bare(f["text"].replace(" ", ""))
        if f["forced"] and key and key not in seen:
            seen.add(key)
            out.append(f)
    return out
