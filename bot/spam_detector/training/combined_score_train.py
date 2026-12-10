"""Score VLDC train with both saved models and compute all-VLDC operating points."""
import json
import numpy as np
import joblib
import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

from paths import data_dir

ROOT = data_dir(); OUT = ROOT / 'combined'
PROFILE = ROOT / 'vldc-local/profile_final.jsonl'
for path in (OUT / 'text_model', OUT / 'risk_model.joblib', OUT / 'policy_model.joblib',
             OUT / 'text_train.jsonl', OUT / 'text_eval.jsonl', PROFILE):
    if not path.exists():
        raise SystemExit(f'missing scoring input: {path}')
tok = AutoTokenizer.from_pretrained(OUT / 'text_model')
model = AutoModelForSequenceClassification.from_pretrained(OUT / 'text_model').eval()
dev = torch.device('mps' if torch.backends.mps.is_available() else 'cpu'); model.to(dev)
risk = joblib.load(OUT / 'risk_model.joblib'); feats = risk['features']
policy = joblib.load(OUT / 'policy_model.joblib'); lr = policy['model']
pad = tok.pad_token_id or 0


def logit(p):
    p = np.clip(np.asarray(p, dtype=np.float64), 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def score_texts(texts):
    out = np.zeros(len(texts), dtype=np.float32)
    with torch.no_grad():
        for i in range(0, len(texts), 256):
            enc = tok(texts[i:i+256], truncation=True, max_length=192, padding=True, return_tensors='pt')
            enc = {k: v.to(dev) for k, v in enc.items()}
            out[i:i+256] = torch.sigmoid(model(**enc).logits.squeeze(-1)).float().cpu().numpy()
    return out


train = [json.loads(l) for l in (OUT / 'text_train.jsonl').open()]
train = [r for r in train if r['source'] == 'vldc']
p_text = score_texts([r['text'] for r in train])
with (OUT / 'text_train_scores.jsonl').open('w') as f:
    for r, p in zip(train, p_text): f.write(json.dumps(dict(id=r['id'], label=r['label'], score=float(p))) + '\n')

# Risk features for the same ids.
ids = {r['id'] for r in train}
prof = {}
for line in PROFILE.open():
    r = json.loads(line)
    if r['id'] in ids: prof[r['id']] = r
X = np.full((len(train), len(feats)), np.nan, dtype=np.float32)
for i, r in enumerate(train):
    pr = prof.get(r['id'], {})
    for j, name in enumerate(feats):
        if name == 'history_known': X[i, j] = float(pr.get('prior_messages') is not None)
        elif name == 'cold_start': X[i, j] = float(pr.get('prior_messages') == 0)
        else:
            v = pr.get(name)
            if isinstance(v, (int, float, bool)): X[i, j] = float(v)
p_risk = risk['model'].predict_proba(X)[:, 1]
with (OUT / 'risk_train_scores.jsonl').open('w') as f:
    for r, p in zip(train, p_risk):
        pr = prof.get(r['id'], {})
        f.write(json.dumps(dict(id=r['id'], label=r['label'], score=float(p),
                                history_known=float(pr.get('prior_messages') is not None),
                                cold_start=float(pr.get('prior_messages') == 0))) + '\n')

# Load every split and fuse.
rows = []
for split, tf, rf in [('train', 'text_train_scores.jsonl', 'risk_train_scores.jsonl'),
                      ('cal', 'text_scores.jsonl', 'risk_scores.jsonl'),
                      ('check', 'text_scores.jsonl', 'risk_scores.jsonl'),
                      ('test', 'text_scores.jsonl', 'risk_scores.jsonl')]:
    ts = {r['id']: r for r in map(json.loads, (OUT / tf).open()) if r.get('id') is not None and r.get('split', split) == split}
    rs = {r['id']: r for r in map(json.loads, (OUT / rf).open()) if r.get('id') is not None and r.get('split', split) == split}
    for i, t in ts.items():
        if i not in rs: continue
        pr = rs[i]
        rows.append(dict(id=i, split=split, y=t['label'], p_text=t['score'], p_risk=pr['score'],
                         history_known=pr['history_known'], cold_start=pr['cold_start']))
X = np.array([[logit(r['p_text']), logit(r['p_risk']), r['history_known'], r['cold_start']] for r in rows])
fused = lr.predict_proba(X)[:, 1]
for r, f in zip(rows, fused): r['fused'] = float(f)
T, R, B = policy['thresholds']['text'], policy['thresholds']['risk'], policy['thresholds']['ban']
# Diagnostic strict thresholds use cal+check negatives only; test labels never tune them.
neg_cc = [r for r in rows if r['split'] in ('cal', 'check') and r['y'] == 0]
Ta, Ra, Ba = max(r['p_text'] for r in neg_cc) + 1e-9, max(r['p_risk'] for r in neg_cc) + 1e-9, max(r['fused'] for r in neg_cc) + 1e-9


def m(rs, pred):
    y = np.array([r['y'] for r in rs]).astype(bool); p = np.array(pred).astype(bool)
    return dict(n=len(y), spam=int(y.sum()), fp=int((p & ~y).sum()), tp=int((p & y).sum()),
                fn=int((~p & y).sum()), tn=int((~p & ~y).sum()),
                recall=float((p & y).sum() / max(1, y.sum())), precision=float((p & y).sum() / max(1, p.sum())),
                fpr=float((p & ~y).sum() / max(1, (~y).sum())))


def rule(rs, t, rr, b):
    return [r['p_text'] >= t and r['p_risk'] >= rr and r['fused'] >= b for r in rs]


res = dict(thresholds=dict(cal_text=T, cal_risk=R, cal_fused=B,
                           cal_check_text=Ta, cal_check_risk=Ra, cal_check_fused=Ba),
           all=dict(current=m(rows, rule(rows, T, R, B)), strict=m(rows, rule(rows, Ta, Ra, Ba))),
           by_split={sp: dict(current=m([r for r in rows if r['split'] == sp], rule([r for r in rows if r['split'] == sp], T, R, B)),
                             strict=m([r for r in rows if r['split'] == sp], rule([r for r in rows if r['split'] == sp], Ta, Ra, Ba)))
                     for sp in ('train', 'cal', 'check', 'test')})
(OUT / 'all_vldc_policy.json').write_text(json.dumps(res, indent=2) + '\n')
with (OUT / 'all_vldc_scores.jsonl').open('w') as f:
    for r in rows: f.write(json.dumps(r) + '\n')
print(json.dumps(res, indent=2))
