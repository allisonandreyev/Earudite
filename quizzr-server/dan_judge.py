"""Confidence-weighted Deep Averaging Network (DAN) that judges a spoken answer.

From Peskov et al. 2019 ("Mitigating Noisy Inputs for Question Answering", arXiv:1908.02914). Their
DAN (Iyyer et al. 2015) averages word embeddings, r = sum_i E[w_i] / N, and their confidence model
weights each word by a *learned* function of the ASR's confidence in it:

    f(c) = W_c c + b_c                      (eq. 2)
    r**  = sum_i E[w_i] * f(c_i) / N         (eq. 3)

then feeds r** through a hidden layer (1000 units there; batch norm, dropout) to a softmax over
answers. Earudite already knows the correct answer, so the output here is not a choice among answers
but P(the player meant the correct answer). The inputs are what the player's ASR heard:

* each alternative transcript (n-best) as a confidence-weighted average (eq. 3) of its words, where
  the per-word confidence vector is [ASR word confidence, transcript posterior, was-forced-decoded];
* the correct answer (all its alternates) and the question's giveaway sentence as plain averages;
* a few string/sound similarity scores between that transcript and the answer.

Each transcript gets a score; the transcripts are pooled with attention driven by their ASR
posterior, so a likely transcript counts more than an unlikely one.

Word embeddings are hashed character n-grams + word + Soundex code (fastText style), so "copeland",
"copland" and "cope land" land near each other: an ASR misspelling is not an unknown word.

Used by server.py's /answer only to *rescue* an answer the regular judge rejected, at a threshold
calibrated on held-out data for a low false-accept rate (see maintenance/dan_train.py).
"""

import json
import logging
import math
import threading
import zlib
from pathlib import Path
from typing import Dict, List, Optional

from rapidfuzz import fuzz

import asr_noise
import soundex

MODEL_DIR = Path(__file__).resolve().parent / "models"
MODEL_PATH = MODEL_DIR / "dan_judge.pt"

BUCKETS = 1 << 18
EMB_DIM = 64
N_SCALAR = 12
WORD_CONF_DIM = 3


# ---- featurization (no torch) -------------------------------------------------------------------

def _h(s: str) -> int:
    return zlib.crc32(s.encode("utf-8")) % (BUCKETS - 1) + 1  # 0 is padding


def word_pieces(word: str) -> List[int]:
    """Hashed ids for a word: the word, its Soundex code, and char 3-5 grams with boundaries."""
    w = asr_noise._bare(word)
    if not w:
        return []
    ids = [_h("w:" + w)]
    sx = soundex.soundex(w)
    if sx:
        ids.append(_h("s:" + sx))
    padded = f"<{w}>"
    for n in (3, 4, 5):
        for i in range(len(padded) - n + 1):
            ids.append(_h(f"g{n}:" + padded[i:i + n]))
    return ids


def _text_words(text: str) -> List[str]:
    return [w for w in asr_noise.words_of(text) if asr_noise._bare(w) and asr_noise._bare(w) not in soundex._STOPWORDS] \
        or [w for w in asr_noise.words_of(text) if asr_noise._bare(w)]


def _scalars(hyp: Dict, alts: List[str]) -> List[float]:
    text = hyp["text"]
    g_tok = soundex.tokenize(text)
    best = [0.0] * 8
    for alt in alts:
        a_tok = soundex.tokenize(alt)
        sx_g, sx_a = soundex.encode_phrase(text), soundex.encode_phrase(alt)
        last = a_tok[-1] if a_tok else ""
        feats = [
            fuzz.token_set_ratio(text, alt) / 100,
            fuzz.partial_ratio(text.lower(), alt.lower()) / 100,
            fuzz.ratio(text.lower(), alt.lower()) / 100,
            fuzz.token_set_ratio(sx_g, sx_a) / 100 if sx_g and sx_a else 0.0,
            1.0 if g_tok and g_tok == a_tok else 0.0,
            1.0 if last and g_tok and asr_noise._same_word(g_tok[-1], last) else 0.0,
            len(set(g_tok) & set(a_tok)) / max(1, len(set(a_tok))),
            min(len(g_tok), 8) / 8,
        ]
        if feats[0] + feats[3] > best[0] + best[3]:
            best = feats
    words = hyp.get("words") or []
    confs = [c for _, c in words if c is not None] or [hyp.get("conf", 0.5)]
    return best + [hyp.get("post", 1.0), min(hyp.get("forced", 0), 3) / 3, sum(confs) / len(confs), min(confs)]


def featurize(hyps: List[Dict], answer: str, question: str) -> Dict:
    """hyps: output of asr_noise.expand(). Returns plain lists for the model / training cache."""
    import bert_matcher
    alts = bert_matcher.alternates(answer)[1:] or [answer]
    ask = bert_matcher.ask_clause(question or "")
    H = []
    for h in hyps:
        words = h.get("words") or [[w, None] for w in asr_noise.words_of(h["text"])]
        toks, confs = [], []
        for w, c in words:
            p = word_pieces(w)
            if not p:
                continue
            toks.append(p)
            confs.append([0.5 if c is None else float(c), float(h.get("post", 1.0)), 1.0 if h.get("forced") else 0.0])
        H.append({"toks": toks, "confs": confs, "scal": _scalars(h, alts)})
    return {
        "hyps": H,
        "ans": [word_pieces(w) for alt in alts for w in _text_words(alt)][:40],
        "q": [word_pieces(w) for w in _text_words(ask)][:40],
    }


# ---- model ---------------------------------------------------------------------------------------

def build_model(hidden: int = 256, dropout: float = 0.3):
    import torch
    import torch.nn as nn

    class DANJudge(nn.Module):
        def __init__(self):
            super().__init__()
            self.emb = nn.EmbeddingBag(BUCKETS, EMB_DIM, mode="mean", padding_idx=0)
            self.f_c = nn.Linear(WORD_CONF_DIM, 1)          # eq. 2: f(c) = W_c c + b_c
            nn.init.zeros_(self.f_c.weight)
            nn.init.ones_(self.f_c.bias)                     # start as a plain DAN average
            d = EMB_DIM
            self.mlp = nn.Sequential(
                nn.Linear(5 * d + N_SCALAR, hidden), nn.BatchNorm1d(hidden), nn.ReLU(), nn.Dropout(dropout),
                nn.Linear(hidden, hidden // 2), nn.BatchNorm1d(hidden // 2), nn.ReLU(), nn.Dropout(dropout),
                nn.Linear(hidden // 2, 1))
            self.attn = nn.Linear(hidden // 2 + 1, 1)
            self.trunk_out = None

        def word_vecs(self, ids, offsets):
            return self.emb(ids, offsets)

        def forward(self, batch):
            """batch from collate(): flattened words with per-word piece offsets."""
            E = self.word_vecs(batch["ids"], batch["offsets"])               # [W, d]
            # hypotheses: r** = sum_i E[w_i] f(c_i) / N
            wE = E[batch["hyp_word_idx"]] * self.f_c(batch["hyp_conf"])      # [Wh, d]
            n_h = batch["n_hyp"]
            g = torch.zeros(n_h, EMB_DIM, device=E.device).index_add_(0, batch["hyp_of_word"], wE)
            g = g / batch["hyp_len"].clamp(min=1).unsqueeze(1)
            # answers / questions: plain average, one row per example
            n_ex = batch["n_ex"]
            a = torch.zeros(n_ex, EMB_DIM, device=E.device).index_add_(0, batch["ans_ex"], E[batch["ans_word_idx"]])
            a = a / batch["ans_len"].clamp(min=1).unsqueeze(1)
            q = torch.zeros(n_ex, EMB_DIM, device=E.device).index_add_(0, batch["q_ex"], E[batch["q_word_idx"]])
            q = q / batch["q_len"].clamp(min=1).unsqueeze(1)
            ah, qh = a[batch["ex_of_hyp"]], q[batch["ex_of_hyp"]]
            x = torch.cat([g, ah, g * ah, (g - ah).abs(), g * qh, batch["scal"]], dim=1)
            hidden = self.mlp[:-1](x)
            logit_h = self.mlp[-1](hidden).squeeze(1)                        # per-hypothesis score
            # pool hypotheses per example, attention from ASR posterior + content
            att = self.attn(torch.cat([hidden, batch["log_post"].unsqueeze(1)], dim=1)).squeeze(1)
            att = att - torch.zeros(n_ex, device=E.device).index_reduce_(0, batch["ex_of_hyp"], att, "amax", include_self=False)[batch["ex_of_hyp"]]
            w = att.exp()
            denom = torch.zeros(n_ex, device=E.device).index_add_(0, batch["ex_of_hyp"], w)
            return torch.zeros(n_ex, device=E.device).index_add_(0, batch["ex_of_hyp"], w * logit_h) / denom

    return DANJudge()


def collate(examples: List[Dict]):
    """Featurized examples -> one flat batch of tensors."""
    import torch
    ids, offsets = [], []

    def add_word(pieces):
        offsets.append(len(ids))
        ids.extend(pieces or [0])
        return len(offsets) - 1

    hyp_word_idx, hyp_conf, hyp_of_word, hyp_len, scal, log_post, ex_of_hyp = [], [], [], [], [], [], []
    ans_word_idx, ans_ex, ans_len, q_word_idx, q_ex, q_len = [], [], [], [], [], []
    h_i = 0
    for e_i, ex in enumerate(examples):
        hyps = ex["hyps"] or [{"toks": [], "confs": [], "scal": [0.0] * N_SCALAR}]
        for h in hyps:
            for p, c in zip(h["toks"], h["confs"]):
                hyp_word_idx.append(add_word(p))
                hyp_conf.append(c)
                hyp_of_word.append(h_i)
            hyp_len.append(len(h["toks"]))
            scal.append(h["scal"])
            log_post.append(math.log(max(h["confs"][0][1] if h["confs"] else h["scal"][8], 1e-3)))
            ex_of_hyp.append(e_i)
            h_i += 1
        for p in ex["ans"]:
            ans_word_idx.append(add_word(p)); ans_ex.append(e_i)
        ans_len.append(len(ex["ans"]))
        for p in ex["q"]:
            q_word_idx.append(add_word(p)); q_ex.append(e_i)
        q_len.append(len(ex["q"]))
    L = lambda v, dt=torch.long: torch.tensor(v, dtype=dt)
    F = lambda v: torch.tensor(v, dtype=torch.float32)
    return {
        "ids": L(ids), "offsets": L(offsets),
        "hyp_word_idx": L(hyp_word_idx), "hyp_conf": F(hyp_conf).reshape(-1, WORD_CONF_DIM),
        "hyp_of_word": L(hyp_of_word), "hyp_len": F(hyp_len), "n_hyp": h_i,
        "scal": F(scal).reshape(-1, N_SCALAR), "log_post": F(log_post), "ex_of_hyp": L(ex_of_hyp),
        "ans_word_idx": L(ans_word_idx), "ans_ex": L(ans_ex), "ans_len": F(ans_len),
        "q_word_idx": L(q_word_idx), "q_ex": L(q_ex), "q_len": F(q_len), "n_ex": len(examples),
    }


# ---- runtime -------------------------------------------------------------------------------------

_state = {"model": None, "threshold": None, "meta": None, "error": None}
_lock = threading.Lock()
_logger = logging.getLogger(__name__)


def load(logger: logging.Logger = None) -> bool:
    """Load the trained model (models/dan_judge.pt). False (and logged) if it isn't there."""
    global _logger
    if logger:
        _logger = logger
    with _lock:
        if _state["model"] is not None:
            return True
        try:
            import torch
            ckpt = torch.load(MODEL_PATH, map_location="cpu", weights_only=False)
            model = build_model(**ckpt.get("hparams", {}))
            model.load_state_dict(ckpt["state_dict"])
            model.eval()
            _state.update(model=model, threshold=float(ckpt["threshold"]), meta=ckpt.get("meta"), error=None)
            _logger.info(f"DAN answer judge loaded (rescue threshold {_state['threshold']:.3f})")
            return True
        except FileNotFoundError:
            _state["error"] = f"{MODEL_PATH} not found (train with maintenance/dan_train.py)"
        except Exception as e:
            _state["error"] = repr(e)
        _logger.warning(f"DAN answer judge unavailable: {_state['error']}")
        return False


def is_ready() -> bool:
    return _state["model"] is not None


def probability(hyps: List[Dict], answer: str, question: str) -> Optional[float]:
    """P(player meant the answer) from normalized hypotheses; None if the model isn't loaded."""
    if not is_ready() or not hyps:
        return None
    import torch
    feats = featurize(asr_noise.expand(hyps, answer, question), answer, question)
    with torch.no_grad():
        return float(torch.sigmoid(_state["model"](collate([feats])))[0])


def rescue(hyps: List[Dict], answer: str, question: str) -> Optional[Dict]:
    """Whether the DAN overrules a rejection. None if unavailable."""
    p = probability(hyps, answer, question)
    if p is None:
        return None
    return {"correct": p >= _state["threshold"], "p": round(p, 4), "threshold": round(_state["threshold"], 4)}
