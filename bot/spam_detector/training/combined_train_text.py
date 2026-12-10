"""Fine-tune ruBERT-tiny on every labeled source, with VLDC held out temporally."""
import json
import os, math, time
from pathlib import Path
import numpy as np
import torch
import torch.nn as nn
from transformers import AutoModelForSequenceClassification, AutoTokenizer
from sklearn.metrics import average_precision_score, roc_auc_score

from paths import data_dir

ROOT = data_dir(); OUT = ROOT / 'combined'
INIT = Path(os.getenv('SPAM_INIT_CHECKPOINT', ROOT / 'big100k-student'))
if not INIT.is_dir():
    raise SystemExit(f'missing initial checkpoint (HF format): {INIT}')
for path in (OUT / 'text_train.jsonl', OUT / 'text_eval.jsonl'):
    if not path.exists():
        raise SystemExit(f'missing text input: {path}')
MAXLEN = 192; BATCH = 128; EPOCHS = 2; LR = 2e-5; SEED = 20261210
torch.manual_seed(SEED); np.random.seed(SEED)
device = torch.device('mps' if torch.backends.mps.is_available() else 'cpu')
tok = AutoTokenizer.from_pretrained(INIT)
model = AutoModelForSequenceClassification.from_pretrained(INIT, num_labels=1).to(device)
model.config.problem_type = 'regression'
pad_id = tok.pad_token_id or 0


def read(path):
    rows = [json.loads(line) for line in Path(path).open()]
    return rows


def encode(rows):
    ids = np.zeros((len(rows), MAXLEN), dtype=np.int32)
    for i in range(0, len(rows), 1024):
        batch = [r['text'] for r in rows[i:i+1024]]
        enc = tok(batch, truncation=True, max_length=MAXLEN, padding='max_length', return_tensors='np')
        ids[i:i+len(batch)] = enc['input_ids'].astype(np.int32)
    return ids


def batches(n, bs, shuffle=True):
    idx = np.random.permutation(n) if shuffle else np.arange(n)
    for i in range(0, n, bs):
        yield idx[i:i+bs]


def evaluate(ids, rows, bs=256):
    model.eval(); out = np.zeros(len(rows), dtype=np.float32)
    with torch.no_grad():
        for i in range(0, len(rows), bs):
            x = torch.from_numpy(ids[i:i+bs]).long().to(device)
            mask = (x != pad_id).long()
            logits = model(input_ids=x, attention_mask=mask).logits.squeeze(-1)
            out[i:i+bs] = torch.sigmoid(logits).float().cpu().numpy()
    return out


def metrics(y, p, tau):
    y = np.asarray(y); p = np.asarray(p); pred = p >= tau
    return dict(n=len(y), spam=int(y.sum()), fp=int((pred & (y == 0)).sum()),
                tp=int((pred & (y == 1)).sum()), fn=int(((~pred) & (y == 1)).sum()),
                tn=int(((~pred) & (y == 0)).sum()),
                recall=float((pred & (y == 1)).sum() / max(1, y.sum())),
                precision=float((pred & (y == 1)).sum() / max(1, pred.sum())),
                fpr=float((pred & (y == 0)).sum() / max(1, (y == 0).sum())),
                ap=float(average_precision_score(y, p)) if len(set(y)) > 1 else None,
                auc=float(roc_auc_score(y, p)) if len(set(y)) > 1 else None)


def main():
    train = read(OUT / 'text_train.jsonl'); ev = read(OUT / 'text_eval.jsonl')
    print('encode train', len(train), flush=True); t0 = time.time()
    tr_ids = encode(train); tr_y = np.array([r['label'] for r in train], dtype=np.float32)
    print('train encoded', time.time() - t0, flush=True)
    t0 = time.time(); ev_ids = encode(ev)
    print('eval encoded', time.time() - t0, flush=True)
    opt = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=0.01)
    steps = math.ceil(len(train) / BATCH) * EPOCHS
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: min(1.0, (s + 1) / (steps * .05)) * max(0.0, (steps - s) / (steps * .95)))
    lossf = nn.BCEWithLogitsLoss(pos_weight=torch.tensor([2.0], device=device))
    step = 0; t0 = time.time()
    for ep in range(EPOCHS):
        model.train()
        for bi in batches(len(train), BATCH):
            x = torch.from_numpy(tr_ids[bi]).long().to(device)
            mask = (x != pad_id).long()
            y = torch.from_numpy(tr_y[bi]).to(device)
            logits = model(input_ids=x, attention_mask=mask).logits.squeeze(-1)
            loss = lossf(logits, y)
            opt.zero_grad(); loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step(); sched.step(); step += 1
            if step % 100 == 0:
                print(f'ep{ep} step{step}/{steps} loss{loss.item():.4f} {(time.time()-t0)/step:.3f}s/step', flush=True)
        # quick VLDC cal check
        cal = [i for i, r in enumerate(ev) if r['source'] == 'vldc' and r['split'] == 'cal']
        if cal:
            p = evaluate(ev_ids[cal], [ev[i] for i in cal])
            print('cal AP', average_precision_score([ev[i]['label'] for i in cal], p), flush=True)
    model.save_pretrained(OUT / 'text_model'); tok.save_pretrained(OUT / 'text_model')
    print('scoring eval', flush=True); p = evaluate(ev_ids, ev)
    for r, s in zip(ev, p): r['score'] = float(s)
    with (OUT / 'text_scores.jsonl').open('w') as f:
        for r in ev: f.write(json.dumps(r, ensure_ascii=False) + '\n')
    v = [r for r in ev if r['source'] == 'vldc']
    def neg(split): return np.array([r['score'] for r in v if r['split'] == split and r['label'] == 0])
    def pos(split): return np.array([r['score'] for r in v if r['split'] == split and r['label'] == 1])
    tau_cal = float(neg('cal').max() + 1e-6) if len(neg('cal')) else 1.0
    tau_cc = float(max(neg('cal').max(), neg('check').max()) + 1e-6) if len(neg('cal')) and len(neg('check')) else tau_cal
    tau_review = float(np.quantile(neg('cal'), .99)) if len(neg('cal')) else .5
    res = dict(tau_cal=tau_cal, tau_cal_check=tau_cc, tau_review=tau_review,
               vldc={sp: metrics([r['label'] for r in v if r['split'] == sp],
                                 [r['score'] for r in v if r['split'] == sp], tau_cal) for sp in ('cal', 'check', 'test')},
               vldc_at_cc={sp: metrics([r['label'] for r in v if r['split'] == sp],
                                       [r['score'] for r in v if r['split'] == sp], tau_cc) for sp in ('check', 'test')},
               sources={})
    for src in ('vldc', 'teacher', 'alt_gnome', 'hamkercat', 'antispam'):
        rows = [r for r in ev if r['source'] == src and r['split'] in ('val', 'test')]
        for sp in ('val', 'test'):
            part = [r for r in rows if r['split'] == sp]
            if part:
                res['sources'].setdefault(src, {})[sp] = metrics([r['label'] for r in part], [r['score'] for r in part], tau_cal)
    (OUT / 'text_metrics.json').write_text(json.dumps(res, indent=2) + '\n')
    print(json.dumps({k: res[k] for k in ('tau_cal', 'tau_cal_check', 'tau_review', 'vldc', 'vldc_at_cc')}, indent=2))


if __name__ == '__main__':
    main()
