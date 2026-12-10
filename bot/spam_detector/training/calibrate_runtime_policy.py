"""Fit or recalibrate the runtime policy.

Default mode fits coefficients + thresholds from the offline int8/risk scores
(`combined/all_vldc_scores.jsonl`, `combined/text_int8_scores.jsonl`,
`combined/risk_scores.jsonl`, `combined/risk_train_scores.jsonl`).

`--replay path` keeps the shipped fusion coefficients and only recalibrates the
thresholds on the live-contract scores written by `replay_heldout.py --scores-out`.
That is the honest path before enabling real bans: live history has no
`prior_spam_messages` / `prior_legit_messages`, so offline risk scores are not
the live distribution.
"""
import argparse
import json
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score

from paths import data_dir

ROOT = data_dir()
OUT = ROOT / 'combined'
BASE = OUT / 'all_vldc_scores.jsonl'
INT8 = OUT / 'text_int8_scores.jsonl'
RISK = OUT / 'risk_scores.jsonl'
RISK_TRAIN = OUT / 'risk_train_scores.jsonl'
DEFAULT_POLICY = Path(__file__).resolve().parents[1] / 'models/runtime_policy.json'


def logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def _neg(g, k):
    return np.array([r[k] for r in g if r['y'] == 0 and r.get(k) is not None])


def _max_negative(g, key):
    values = _neg(g, key)
    return float(values.max() + 1e-6) if len(values) else 1.0


def _quantile_negative(g, key, q):
    values = _neg(g, key)
    return float(np.quantile(values, q)) if len(values) else 1.0


def thresholds(cal):
    T = _max_negative(cal, 'p_text')
    R = _max_negative(cal, 'p_risk')
    B = _max_negative(cal, 'fused')
    TR = _quantile_negative(cal, 'fused', .99)
    TRT = _quantile_negative(cal, 'p_text', .99)
    solo = [r for r in cal if not r['history_known']]
    S = _max_negative(solo, 'p_text') if solo else T
    return dict(text=T, risk=R, ban=B, review=TR, review_text=TRT, text_solo=S)


def _pred(r, th):
    if r['history_known']:
        return (r['fused'] >= th['ban'] and r['p_text'] >= th['text']
                and r['p_risk'] is not None and r['p_risk'] >= th['risk'])
    return r['p_text'] >= th['text_solo']


def metrics(rows, th):
    y = np.array([r['y'] for r in rows]).astype(bool)
    p = np.array([_pred(r, th) for r in rows])
    return dict(n=len(y), spam=int(y.sum()), fp=int((p & ~y).sum()), tp=int((p & y).sum()),
                fn=int((~p & y).sum()), tn=int((~p & ~y).sum()),
                recall=float((p & y).sum() / max(1, y.sum())),
                precision=float((p & y).sum() / max(1, p.sum())),
                fpr=float((p & ~y).sum() / max(1, (~y).sum())),
                ap=float(average_precision_score(y, [r['fused'] for r in rows])),
                auc=float(roc_auc_score(y, [r['fused'] for r in rows])))


def _splits(rows):
    return {name: [r for r in rows if r['split'] == name]
            for name in ('cal', 'check', 'test')}


def _report(res):
    print(json.dumps({k: res[k] for k in ('thresholds', 'cal', 'check', 'test', 'all')}, indent=2))


def offline():
    for path in (BASE, INT8, RISK, RISK_TRAIN):
        if not path.exists():
            raise SystemExit(f'missing calibration input: {path}')
    base = [json.loads(line) for line in BASE.open()]
    sc = {r['id']: r['score'] for r in map(json.loads, INT8.open())}
    risk = {r['id']: r for r in map(json.loads, RISK.open())}
    risk.update({r['id']: r for r in map(json.loads, RISK_TRAIN.open())})
    missing = [r['id'] for r in base if r['id'] not in sc or r['id'] not in risk]
    if missing:
        raise SystemExit(f'missing int8/risk scores for {len(missing)} rows, e.g. {missing[:3]}')
    rows = []
    for r in base:
        q = risk[r['id']]
        rows.append(dict(split=r['split'], y=r['y'], p_text=float(sc[r['id']]), p_risk=q['score'],
                         history_known=q['history_known'], cold_start=q['cold_start']))
    splits = _splits(rows)
    cal = splits['cal']
    X = np.array([[logit(r['p_text']), logit(r['p_risk']), r['history_known'], r['cold_start']]
                  for r in cal])
    y = np.array([r['y'] for r in cal])
    lr = LogisticRegression(class_weight='balanced', max_iter=1000, random_state=20261210).fit(X, y)
    Xall = np.array([[logit(r['p_text']), logit(r['p_risk']), r['history_known'], r['cold_start']]
                     for r in rows])
    for r, v in zip(rows, lr.predict_proba(Xall)[:, 1]):
        r['fused'] = float(v)
    th = thresholds(cal)
    res = dict(thresholds=th, coef=lr.coef_.tolist(), intercept=lr.intercept_.tolist(),
               cal=metrics(cal, th), check=metrics(splits['check'], th),
               test=metrics(splits['test'], th), all=metrics(rows, th),
               text_test_ap=float(average_precision_score(
                   [r['y'] for r in splits['test']], [r['p_text'] for r in splits['test']])))
    (OUT / 'runtime_policy.json').write_text(json.dumps(res, indent=2) + '\n')
    _report(res)


def replay(path):
    rows = [json.loads(line) for line in Path(path).open()]
    shipped = json.loads(DEFAULT_POLICY.read_text())
    splits = _splits(rows)
    th = thresholds(splits['cal'])
    res = dict(thresholds=th, coef=shipped['coef'], intercept=shipped['intercept'],
               cal=metrics(splits['cal'], th), check=metrics(splits['check'], th),
               test=metrics(splits['test'], th), all=metrics(rows, th),
               live_calibrated=True, source=str(path),
               risk_features_null=['prior_spam_messages', 'prior_legit_messages'])
    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / 'runtime_policy_live.json'
    out.write_text(json.dumps(res, indent=2) + '\n')
    _report(res)
    print(f'written {out}; copy to models/runtime_policy.json only after reviewing check/test')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--replay', type=Path)
    args = parser.parse_args()
    if args.replay:
        replay(args.replay)
    else:
        offline()


if __name__ == '__main__':
    main()
