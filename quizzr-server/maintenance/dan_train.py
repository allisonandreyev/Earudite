"""Train and evaluate the DAN answer judge (dan_judge.py) on dan_make_data.py output.

Pairs: every spoken answer is a positive for its own question and a negative for 3 others (2 whose
answers are spelled most like it, 1 random), so the model has to tell "copland" from "copeland"
from "gershwin". Split by question (80/10/10): test answers are never seen in training.

Half of the training transcripts have their per-word confidences removed, the way Web Speech
reports them (one confidence per transcript), so the model works for either ASR.

Reports, on the test split, the accept rate on correct answers and the false-accept rate on wrong
ones for the regular judge given: the top transcript; the <unk>-corrupted top transcript (the
paper's "corrupted" input); any n-best transcript; any forced-decoded transcript; the DAN alone;
and the shipped combination, regular judge OR DAN rescue. The rescue threshold is picked on the
validation split so the DAN adds at most --max-added-far false accepts.

    CONNECTION_STRING=... python maintenance/dan_train.py
"""

import argparse
import json
import os
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import asr_noise  # noqa: E402
import dan_judge  # noqa: E402


def load_questions(qb_ids):
    import pymongo
    col = pymongo.MongoClient(os.environ["CONNECTION_STRING"], serverSelectionTimeoutMS=20000) \
        .get_database("QuizzrDatabase")["RecordedQuestions"]
    out = {}
    ids = list(qb_ids)
    for i in range(0, len(ids), 2000):
        for q in col.find({"qb_id": {"$in": ids[i:i + 2000]}}, {"qb_id": 1, "answer": 1, "transcript": 1, "dataset": 1}):
            out[q["qb_id"]] = q
    return out


def strip_word_confs(hyps):
    return [{"text": h["text"], "conf": h["conf"]} for h in hyps]


def make_pairs(recs, questions, qids, rng, n_hard=2, n_rand=1):
    """(rec, question, label) triples restricted to questions in qids."""
    from rapidfuzz import process, fuzz
    qids = [q for q in qids if q in questions]
    answers = [questions[q]["answer"] for q in qids]
    pairs = []
    for r in recs:
        if r["qb_id"] not in questions:
            continue
        pairs.append((r, questions[r["qb_id"]], 1))
        hard = process.extract(r["spoken"], answers, scorer=fuzz.WRatio, limit=n_hard + 3)
        added = 0
        for _, _, idx in hard:
            if qids[idx] != r["qb_id"] and added < n_hard and questions[qids[idx]]["answer"] != questions[r["qb_id"]]["answer"]:
                pairs.append((r, questions[qids[idx]], 0))
                added += 1
        for _ in range(n_rand):
            q = questions[rng.choice(qids)]
            if q["qb_id"] != r["qb_id"]:
                pairs.append((r, q, 0))
    return pairs


def norm_hyps(r, rng=None, webspeech_frac=0.0):
    hyps = r["hyps"] or [{"text": "", "conf": 0.0}]
    if rng is not None and rng.random() < webspeech_frac:
        hyps = strip_word_confs(hyps)
    return asr_noise.normalize_hyps(hyps)


def featurize_pairs(pairs, rng=None, webspeech_frac=0.0):
    X, y = [], []
    for r, q, label in pairs:
        hyps = norm_hyps(r, rng, webspeech_frac)
        if not hyps:
            hyps = [{"text": "", "conf": 0.0, "post": 1.0, "words": []}]
        X.append(dan_judge.featurize(asr_noise.expand(hyps, q["answer"], q.get("transcript") or ""),
                                     q["answer"], q.get("transcript") or ""))
        y.append(label)
    return X, y


def predict(model, X, bs=512):
    import torch
    model.eval()
    out = []
    with torch.no_grad():
        for i in range(0, len(X), bs):
            out += torch.sigmoid(model(dan_judge.collate(X[i:i + bs]))).tolist()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(HERE.parent / "data" / "dan_spoken.jsonl"))
    ap.add_argument("--epochs", type=int, default=25)
    ap.add_argument("--max-added-far", type=float, default=0.005)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--skip-baselines", action="store_true")
    args = ap.parse_args()

    import torch
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)

    recs = [json.loads(l) for l in open(args.data)]
    questions = load_questions({r["qb_id"] for r in recs})
    print(f"{len(recs)} spoken answers, {len(questions)} questions", flush=True)

    qids = sorted(questions)
    rng.shuffle(qids)
    n = len(qids)
    split = {"train": set(qids[:int(.8 * n)]), "val": set(qids[int(.8 * n):int(.9 * n)]), "test": set(qids[int(.9 * n):])}
    by = defaultdict(list)
    for r in recs:
        for k, s in split.items():
            if r["qb_id"] in s:
                by[k].append(r)

    pairs = {k: make_pairs(by[k], questions, list(split[k]), rng) for k in split}
    for k in pairs:
        print(f"{k}: {len(pairs[k])} pairs ({sum(p[2] for p in pairs[k])} positive)", flush=True)

    t0 = time.time()
    Xtr, ytr = featurize_pairs(pairs["train"], rng, webspeech_frac=0.5)
    Xva, yva = featurize_pairs(pairs["val"])
    Xte, yte = featurize_pairs(pairs["test"])
    print(f"featurized in {time.time() - t0:.0f}s", flush=True)

    hparams = {"hidden": 256, "dropout": 0.3}
    model = dan_judge.build_model(**hparams)
    opt = torch.optim.Adam(model.parameters(), lr=2e-3, weight_decay=1e-6)
    sched = torch.optim.lr_scheduler.ReduceLROnPlateau(opt, factor=0.5, patience=2)
    lossf = torch.nn.BCEWithLogitsLoss()
    best, best_state, bad = 1e9, None, 0
    idx = list(range(len(Xtr)))
    for ep in range(args.epochs):
        model.train()
        rng.shuffle(idx)
        tot = 0.0
        for i in range(0, len(idx), 256):
            b = [Xtr[j] for j in idx[i:i + 256]]
            if len(b) < 2:
                continue
            logits = model(dan_judge.collate(b))
            loss = lossf(logits, torch.tensor([ytr[j] for j in idx[i:i + 256]], dtype=torch.float32))
            opt.zero_grad(); loss.backward(); opt.step()
            tot += loss.item() * len(b)
        pv = predict(model, Xva)
        vl = float(lossf(torch.logit(torch.tensor(pv).clamp(1e-6, 1 - 1e-6)), torch.tensor(yva, dtype=torch.float32)))
        sched.step(vl)
        print(f"epoch {ep + 1}: train {tot / len(idx):.4f}  val {vl:.4f}", flush=True)
        if vl < best - 1e-4:
            best, bad = vl, 0
            best_state = {k: v.clone() for k, v in model.state_dict().items()}
        else:
            bad += 1
            if bad >= 4:
                break
    model.load_state_dict(best_state)
    pva, pte = predict(model, Xva), predict(model, Xte)

    # ---- the regular judge, for baselines and for calibrating the rescue threshold ----
    import bert_matcher
    bert_matcher.start_loading()
    while not bert_matcher.is_ready():
        time.sleep(1)
    MIN_SIM, MIN_SCORE = 90, 0.5

    def judge(text, q):
        if not text.strip():
            return False
        v = bert_matcher.judge(text, q["answer"], q.get("transcript") or "", MIN_SIM, MIN_SCORE,
                               tossup=q.get("dataset") == "qanta")
        return bool(v and v["correct"])

    def judge_rows(pairs_, modes):
        rows = defaultdict(list)
        for r, q, _ in pairs_:
            hyps = norm_hyps(r)
            top = hyps[0] if hyps else {"text": "", "words": []}
            exp = asr_noise.expand(hyps, q["answer"], q.get("transcript") or "") if hyps else []
            if "top1" in modes:
                rows["top1"].append(judge(top["text"], q))
            if "unk" in modes:
                rows["unk"].append(judge(asr_noise.unk_corrupt(top)["text"].replace(asr_noise.UNK, " "), q))
            if "nbest" in modes:
                rows["nbest"].append(any(judge(h["text"], q) for h in hyps))
            if "forced" in modes:
                rows["forced"].append(any(judge(h["text"], q) for h in exp))
        return rows

    jv = judge_rows(pairs["val"], {"top1"})["top1"]
    # Threshold: lowest that adds <= max_added_far false accepts over the judge on val negatives.
    neg = [(p, j) for p, j, y in zip(pva, jv, yva) if y == 0]
    cands = sorted({round(p, 4) for p, _ in neg} | {0.999})
    threshold = 0.999
    for t in cands:
        added = sum(1 for p, j in neg if not j and p >= t) / max(1, len(neg))
        if added <= args.max_added_far:
            threshold = t
            break
    print(f"rescue threshold {threshold:.4f}", flush=True)

    def rates(accepts, ys):
        pos = [a for a, y in zip(accepts, ys) if y == 1]
        negs = [a for a, y in zip(accepts, ys) if y == 0]
        return sum(pos) / max(1, len(pos)), sum(negs) / max(1, len(negs))

    report = {}
    modes = {"top1"} if args.skip_baselines else {"top1", "unk", "nbest", "forced"}
    jt = judge_rows(pairs["test"], modes)
    names = {"top1": "judge(top transcript) [current]", "unk": "judge(<unk>-corrupted top) [paper: corrupted]",
             "nbest": "judge(any n-best transcript)", "forced": "judge(any forced-decoded transcript) [paper: fd]"}
    for m in ["top1", "unk", "nbest", "forced"]:
        if m in jt:
            report[names[m]] = rates(jt[m], yte)
    dan_acc = [p >= 0.5 for p in pte]
    report["DAN alone, p>=0.5 [paper: fd + conf]"] = rates(dan_acc, yte)
    report[f"judge(top) OR DAN>={threshold:.3f} [shipped]"] = rates([j or p >= threshold for j, p in zip(jt["top1"], pte)], yte)

    # split by dataset and by variant for the shipped system
    by_split = defaultdict(lambda: ([], []))
    for (r, q, y), j, p in zip(pairs["test"], jt["top1"], pte):
        for key in (f"dataset={q.get('dataset') or 'audita'}", f"variant={r['variant']}" if y else None):
            if key:
                by_split[key][0].append((j, j or p >= threshold)); by_split[key][1].append(y)

    print("\nTEST  (accept rate on correct answers / false-accept rate on wrong answers)")
    for k, (acc, far) in report.items():
        print(f"  {k:55s} {acc:6.1%}  {far:6.2%}")
    print("\n  current -> shipped, by slice:")
    for k, (vals, ys) in sorted(by_split.items()):
        a0, f0 = rates([v[0] for v in vals], ys)
        a1, f1 = rates([v[1] for v in vals], ys)
        print(f"  {k:30s} accept {a0:6.1%} -> {a1:6.1%}   false-accept {f0:6.2%} -> {f1:6.2%}  (n={len(ys)})")

    dan_judge.MODEL_DIR.mkdir(parents=True, exist_ok=True)
    torch.save({"state_dict": model.state_dict(), "hparams": hparams, "threshold": threshold,
                "meta": {"trained": time.strftime("%Y-%m-%d"), "n_train": len(Xtr), "report": report}},
               dan_judge.MODEL_PATH)
    print(f"\nsaved {dan_judge.MODEL_PATH}")


if __name__ == "__main__":
    main()
