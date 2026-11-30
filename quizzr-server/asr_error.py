"""ASR error in spoken answers: measure it, and simulate it.

Spoken answers reach the answer checker as Whisper transcripts, so a player who says the right
thing can still be judged on a misheard string ("Nietzsche" -> "neechee", "Dvorak" -> "the
vorak"). This module gives that error a number and a way to reproduce it.

**Measuring** (``answer_asr_error``): word error rate (WER) and character error rate (CER) of a
transcript against the expected answer. The answer lists alternates ("Pastoral Symphony or
Symphony No. 6"), so the score is taken against whichever alternate the transcript is closest
to. This is distance to the *right* answer, not pure recognition error: we never see what the
player actually said. A player who said the wrong thing gets a high WER too. So the numbers
mean the most for answers judged correct (ASR error the checker survived) and for
analysis that re-transcribes the stored answer audio as a reference.

**Simulating** (``simulate``): corrupt a clean answer with the kinds of errors Whisper makes on
short quiz answers, so the answer checker can be tested and tuned against them. It follows the
idea of Peskov et al. 2019, "Mitigating Noisy Inputs for Question Answering" (Interspeech):
models are judged on ASR-noisy input, not clean text. That paper made the noise with a
TTS -> ASR round trip, which ``maintenance/asr_noise_eval.py --roundtrip`` also offers. This
text-level simulator is the cheap, controllable version: no audio, an error rate you set, and
a seed so runs repeat exactly.

Error types, roughly in order of how often they show up on quiz answers:

* ``respell``   a rare name spelled the way it sounds ("Nietzsche" -> "neechee")
* ``homophone`` a word swapped for one that sounds the same ("knight" -> "night")
* ``split``     a long name broken into pieces ("Beethoven" -> "beet hoven")
* ``merge``     two words run together ("de gaulle" -> "degaulle")
* ``number``    digits and number words swapped ("6" <-> "six")
* ``drop``      a word lost
* ``insert``    a short word added ("the", "it's")
* ``truncate``  the end cut off (the buzz timer ran out mid-answer)
"""
import random
import re
import unicodedata
from typing import Dict, List, Optional, Sequence, Tuple

import soundex

_TOKEN_RE = re.compile(r"[a-z0-9']+")
_NUMBER_WORDS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                 "fourteen fifteen sixteen seventeen eighteen nineteen twenty").split()
_DIGIT_TO_WORD = {str(i): w for i, w in enumerate(_NUMBER_WORDS)}
_WORD_TO_DIGIT = {w: d for d, w in _DIGIT_TO_WORD.items()}
# "Symphony No. 6" is read aloud as "symphony number six".
_NORMALIZE_ALIASES = {"number": "no", "num": "no", "nr": "no"}


# --------------------------------------------------------------------------------------------
# Measuring
# --------------------------------------------------------------------------------------------

def normalize(text: str) -> List[str]:
    """Lowercase, strip accents and punctuation, and spell small numbers as words.

    Whisper writes "6" where a player said "six" (and the answer may say either), so numbers are
    put in one form before comparing. Otherwise that would count as an error."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    tokens = _TOKEN_RE.findall(text)
    return [_NORMALIZE_ALIASES.get(t, _DIGIT_TO_WORD.get(t, t)) for t in tokens]


def align(ref: Sequence[str], hyp: Sequence[str]) -> List[Tuple[str, Optional[str], Optional[str]]]:
    """Minimum edit alignment of two sequences.

    Returns ``(op, ref_item, hyp_item)`` triples, op one of "ok", "sub", "del" (in ref, missing
    from hyp) and "ins" (in hyp only)."""
    n, m = len(ref), len(hyp)
    dist = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        dist[i][0] = i
    for j in range(m + 1):
        dist[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            dist[i][j] = min(dist[i - 1][j - 1] + cost, dist[i - 1][j] + 1, dist[i][j - 1] + 1)
    ops = []
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and dist[i][j] == dist[i - 1][j - 1] + (ref[i - 1] != hyp[j - 1]):
            ops.append(("ok" if ref[i - 1] == hyp[j - 1] else "sub", ref[i - 1], hyp[j - 1]))
            i, j = i - 1, j - 1
        elif i > 0 and dist[i][j] == dist[i - 1][j] + 1:
            ops.append(("del", ref[i - 1], None))
            i -= 1
        else:
            ops.append(("ins", None, hyp[j - 1]))
            j -= 1
    ops.reverse()
    return ops


def _edit_distance(a: Sequence, b: Sequence) -> int:
    return sum(op != "ok" for op, _, _ in align(a, b))


def word_error(reference: str, hypothesis: str) -> Dict:
    """WER and CER of ``hypothesis`` against ``reference``, with the error counts behind them.

    WER = (substitutions + deletions + insertions) / reference words. It can exceed 1 when the
    hypothesis adds many words. CER is the same on the characters of the normalized text."""
    ref, hyp = normalize(reference), normalize(hypothesis)
    ops = align(ref, hyp)
    counts = {k: sum(op == k for op, _, _ in ops) for k in ("sub", "del", "ins")}
    ref_chars, hyp_chars = " ".join(ref), " ".join(hyp)
    return {
        "refWords": len(ref),
        "hypWords": len(hyp),
        "substitutions": counts["sub"],
        "deletions": counts["del"],
        "insertions": counts["ins"],
        "wer": round(sum(counts.values()) / max(len(ref), 1), 4),
        "cer": round(_edit_distance(ref_chars, hyp_chars) / max(len(ref_chars), 1), 4),
        # The word pairs the ASR confused, e.g. [["nietzsche", "neechee"]]. Kept short: it is
        # for eyeballing what kind of errors happen, not a full alignment dump.
        "confusions": [[r, h] for op, r, h in ops if op == "sub"][:10],
    }


def answer_asr_error(transcript: str, answer: str, alternates: Sequence[str] = None) -> Dict:
    """ASR error of a spoken answer's transcript against the expected answer.

    Scored against each alternate the answer lists (pass ``alternates`` to supply them, e.g.
    from ``bert_matcher.alternates``). The closest one (lowest WER, then CER) is reported as
    ``reference``. ``phoneticMatch`` is True when transcript and reference have the same Soundex
    codes: the words were misheard but sound right."""
    candidates = [a for a in (alternates or [answer]) if a and normalize(a)] or [answer or ""]
    best = None
    for ref in candidates:
        scores = word_error(ref, transcript)
        if best is None or (scores["wer"], scores["cer"]) < (best["wer"], best["cer"]):
            best = dict(scores, reference=ref)
    hyp_code = soundex.encode_phrase(transcript or "")
    ref_code = soundex.encode_phrase(best["reference"])
    best["phoneticMatch"] = bool(hyp_code) and hyp_code == ref_code
    return best


# --------------------------------------------------------------------------------------------
# Simulating
# --------------------------------------------------------------------------------------------

# Spellings a listener can't tell apart, applied the way Whisper writes an unfamiliar name: by
# sound. Each is (pattern, replacement). Applying one or two keeps the word recognisable.
_RESPELLINGS = [
    (r"ph", "f"), (r"tzsch", "ch"), (r"tsch", "ch"), (r"sch", "sh"), (r"tch", "ch"), (r"ck", "k"),
    (r"^kn", "n"), (r"^wr", "r"), (r"^ps", "s"), (r"gh", ""), (r"qu", "kw"), (r"x", "ks"),
    (r"c(?=[eiy])", "s"), (r"c(?=[aou])", "k"), (r"z", "s"), (r"ie", "ee"), (r"ei", "i"),
    (r"ea", "ee"), (r"ou", "oo"), (r"y$", "ie"), (r"([bcdfgklmnprst])\1", r"\1"),
    (r"(?<=[^aeiou])e$", ""), (r"th", "t"), (r"dt$", "t"), (r"ough$", "o"), (r"eau", "o"),
]

# Common English homophones; both directions are used.
_HOMOPHONE_PAIRS = [
    ("to", "two"), ("too", "two"), ("for", "four"), ("one", "won"), ("eight", "ate"),
    ("there", "their"), ("knight", "night"), ("knights", "nights"), ("sun", "son"), ("sea", "see"),
    ("right", "write"), ("red", "read"), ("bear", "bare"), ("whole", "hole"), ("pair", "pear"),
    ("peace", "piece"), ("prince", "prints"), ("rain", "reign"), ("road", "rode"), ("new", "knew"),
    ("no", "know"), ("by", "buy"), ("hear", "here"), ("blue", "blew"), ("flower", "flour"),
    ("mail", "male"), ("meet", "meat"), ("sole", "soul"), ("wait", "weight"), ("way", "weigh"),
    ("war", "wore"), ("which", "witch"), ("wood", "would"), ("week", "weak"), ("tail", "tale"),
    ("great", "grate"), ("kernel", "colonel"), ("principal", "principle"), ("idle", "idol"),
    ("hymn", "him"), ("rose", "rows"), ("seen", "scene"), ("steel", "steal"), ("berry", "bury"),
]
_HOMOPHONES = {}
for _a, _b in _HOMOPHONE_PAIRS:
    _HOMOPHONES.setdefault(_a, []).append(_b)
    _HOMOPHONES.setdefault(_b, []).append(_a)

# Whisper usually leaves out "uh"/"um", so inserted words are the short ones it does hallucinate
# or hear in a player's lead-in ("it's ...", "is it ...").
_FILLERS = ["the", "a", "is", "it's", "and", "of"]
_STOP = {"the", "a", "an", "of", "and", "in", "on", "to", "by", "for", "or"}

ERROR_TYPES = ("respell", "homophone", "split", "merge", "number", "drop", "insert", "truncate")
# Relative weights when a word is picked for corruption. Respelling dominates because rare
# proper nouns are where ASR fails most on quiz answers (Peskov et al. 2019 note the same).
DEFAULT_WEIGHTS = {"respell": 5, "homophone": 2, "split": 2, "merge": 1, "number": 2,
                   "drop": 1.5, "insert": 1, "truncate": 0.5}


def respell(word: str, rng: random.Random, max_rules: int = 2) -> str:
    """Spell ``word`` the way it sounds, by applying one or two sound-preserving rewrites."""
    lower = word.lower()
    applicable = [(p, r) for p, r in _RESPELLINGS if re.search(p, lower)]
    rng.shuffle(applicable)
    out = lower
    for pattern, repl in applicable[:rng.randint(1, max_rules)]:
        new = re.sub(pattern, repl, out, count=1)
        if len(new) >= 2:
            out = new
    return out


def _split(word: str, rng: random.Random) -> Optional[str]:
    """Break a long word before a consonant-vowel syllable: "beethoven" -> "beetho ven"."""
    w = word.lower()
    if len(w) < 6:
        return None
    vowels = "aeiouy"
    cuts = [i for i in range(3, len(w) - 2)
            if w[i - 1] in vowels and w[i] not in vowels and w[i + 1] in vowels]
    if not cuts:
        return None
    i = rng.choice(cuts)
    return f"{w[:i]} {w[i:]}"


def _applicable(kind: str, words: List[str], i: int) -> bool:
    w = words[i].lower()
    if kind == "respell":
        return len(w) >= 3 and w not in _STOP and any(re.search(p, w) for p, _ in _RESPELLINGS)
    if kind == "homophone":
        return w in _HOMOPHONES
    if kind == "split":
        return _split(w, random.Random(0)) is not None
    if kind == "merge":
        return i + 1 < len(words)
    if kind == "number":
        return w in _DIGIT_TO_WORD or w in _WORD_TO_DIGIT
    if kind in ("drop", "truncate"):
        return len(words) > 1
    return kind == "insert"


def simulate(text: str, rate: float = 0.15, seed: Optional[int] = None,
             rng: Optional[random.Random] = None, weights: Dict[str, float] = None,
             return_edits: bool = False):
    """Return ``text`` with simulated ASR errors.

    Each word is corrupted with probability ``rate``, by an error type drawn from ``weights``
    among the types that can apply to it. When ``rate > 0`` at least one word is picked, and
    the pass is retried (up to 5 times) if nothing changed, so a short answer at a low rate
    doesn't come back untouched. Output is lowercase
    with no punctuation, like a Whisper transcript after the client strips it.

    With ``return_edits=True`` returns ``(noisy_text, edits)`` where edits lists
    ``(error_type, original, replacement)``."""
    rng = rng or random.Random(seed)
    weights = weights or DEFAULT_WEIGHTS
    words = _TOKEN_RE.findall(unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore")
                              .decode().lower())
    edits = []
    if not words or rate <= 0:
        return (" ".join(words), edits) if return_edits else " ".join(words)

    for _ in range(5):  # retry if every picked word happened to come back unchanged
        noisy, edits = _corrupt(words, rate, rng, weights)
        if edits:
            break
    return (noisy, edits) if return_edits else noisy


def _corrupt(words: List[str], rate: float, rng: random.Random, weights: Dict[str, float]):
    edits = []
    targets = [i for i in range(len(words)) if rng.random() < rate] or [rng.randrange(len(words))]
    out: List[Optional[str]] = list(words)
    for i in sorted(targets, reverse=True):  # right to left so indexes stay valid
        if i >= len(out) or out[i] is None:
            continue
        remaining = sum(1 for x in out if x)
        kinds = [k for k in weights if weights[k] > 0 and _applicable(k, words, min(i, len(words) - 1))]
        if not kinds:
            continue
        kind = rng.choices(kinds, [weights[k] for k in kinds])[0]
        w = out[i]
        if kind == "respell":
            new = respell(w, rng)
        elif kind == "homophone":
            new = rng.choice(_HOMOPHONES[w])
        elif kind == "split":
            new = _split(w, rng)
            if new is None:
                continue
        elif kind == "merge":
            # Only merge two words as originally heard, not into a word an earlier edit changed.
            if i + 1 >= len(out) or out[i + 1] != words[i + 1] or w != words[i]:
                continue
            new = w + out[i + 1]
            edits.append((kind, f"{w} {out[i + 1]}", new))
            out[i + 1] = None
            out[i] = new
            continue
        elif kind == "number":
            new = _DIGIT_TO_WORD.get(w) or _WORD_TO_DIGIT[w]
        elif kind == "drop":
            if remaining <= 1:  # never lose the whole answer
                continue
            new = None
        elif kind == "insert":
            new = f"{rng.choice(_FILLERS)} {w}"
        else:  # truncate: lose this word and everything after it, but never the whole answer
            if i == 0:
                continue
            edits.append((kind, " ".join(x for x in out[i:] if x), ""))
            out = out[:i]
            continue
        if new == w:
            continue
        edits.append((kind, w, new or ""))
        out[i] = new
    return " ".join(x for x in out if x), list(reversed(edits))
