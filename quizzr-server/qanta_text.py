"""
Sentence splitting and VTT generation for text-only (QANTA) questions.

Shared by maintenance/import_qanta.py, which stores the sentence spans as `tokenizations`, and by
server.get_vtt, which builds a QANTA question's VTT from its transcript on request. The VTT is not
stored: across 119k questions it would duplicate ~140 MB of transcript text in the Audio collection.
"""

import re

# Measured: the Piper voice (en_US-lessac-medium) speaks a QANTA tossup at ~3.0 words/second. This
# only sizes the VTT, which is the question clock's fallback; once the HLS server has made the real
# reading it rescales the cues to the reading's length and reports the difference to the game.
TTS_WORDS_PER_SECOND = 3.0
CUE_START = 0.5

# A period after one of these (or after a single letter, i.e. an initial) does not end a sentence:
# "Mrs. Hussey", "J. S. Bach", "Miranda v. Arizona", "Mt. Fuji", "Op. 125".
_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "st", "mt", "jr", "sr", "vs", "no", "nos", "op", "ca", "cf", "etc",
    "e.g", "i.e", "gen", "gov", "sen", "rep", "rev", "prof", "lt", "col", "capt", "sgt", "ft",
    "u.s", "u.k", "inc", "co", "corp", "bros", "vol", "fig", "al", "approx", "dept", "est",
}
_BOUNDARY_RE = re.compile(r"[.!?]+[\"'”’)\]]*\s+")


def sentence_spans(text: str) -> list:
    """[start, end) character spans of each sentence — the record flow's tokenization format."""
    spans, start = [], 0
    for m in _BOUNDARY_RE.finditer(text):
        nxt = text[m.end():m.end() + 1]
        if nxt and nxt.islower():
            continue  # "... e.g. the", "... ca. three"
        if text[m.start()] == ".":
            word = re.search(r"(\S+)$", text[start:m.start()])
            token = word.group(1).lower().lstrip("(\"'“") if word else ""
            if token in _ABBREVIATIONS or (len(token) == 1 and token.isalpha()):
                continue
        end = m.end()
        while end > start and text[end - 1].isspace():
            end -= 1
        if end > start:
            spans.append([start, end])
        start = m.end()
    if start < len(text) and text[start:].strip():
        spans.append([start, len(text.rstrip())])
    return spans or [[0, len(text)]]


def _ts(seconds: float) -> str:
    return f"{int(seconds // 60):02d}:{seconds % 60:06.3f}"


def estimated_duration(text: str) -> float:
    return round(CUE_START + max(1, len(text.split())) / TTS_WORDS_PER_SECOND, 3)


def build_vtt(text: str, spans: list = None) -> str:
    """
    One cue per sentence, timed at the estimated reading rate, so text mode reveals the question as
    the voice reaches it.

    Every cue body is a single line: game.get_final_time() reads the VTT's second-to-last line as the
    final timing line, so a multi-line last cue would break the question clock.
    """
    spans = spans or sentence_spans(text)
    cues, t = [], CUE_START
    for start, end in spans:
        sentence = " ".join(text[start:end].split())
        if not sentence:
            continue
        end_t = t + len(sentence.split()) / TTS_WORDS_PER_SECOND
        cues.append(f"{_ts(t)} --> {_ts(end_t)}\n<v Speaker 0>{sentence}")
        t = end_t
    # merge_vtts() slices off the first two lines as the header, so the blank line is required.
    return "WEBVTT\n\n" + "\n\n".join(cues) + "\n"
