"""Fit a two-signal ban/review policy on VLDC calibration, verify on check and test."""
import json
import numpy as np
import joblib
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score

from paths import data_dir

ROOT = data_dir(); OUT = ROOT / 'combined'
for path in (OUT / 'text_scores.jsonl', OUT / 'risk_scores.jsonl'):
    if not path.exists():
        raise SystemExit(f'missing policy input: {path}')


def logit(p):
    p = np.clip(np.asarray(p, dtype=np.float64), 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def metrics(y, pred):
    y = np.asarray(y).astype(bool); pred = np.asarray(pred).astype(bool)
    return dict(n=len(y), spam=int(y.sum()), fp=int((pred & ~y).sum()), tp=int((pred & y).sum()),
                fn=int((~pred & y).sum()), tn=int((~pred & ~y).sum()),
                recall=float((pred & y).sum() / max(1, y.sum())),
                precision=float((pred & y).sum() / max(1, pred.sum())),
                fpr=float((pred & ~y).sum() / max(1, (~y).sum())))


def main():
    text = {}
    for line in (OUT / 'text_scores.jsonl').open():
        r = json.loads(line)
        if r['source'] == 'vldc':
            text[r['id']] = r
    risk = {}
    for line in (OUT / 'risk_scores.jsonl').open():
        r = json.loads(line); risk[r['id']] = r
    rows = []
    for i, t in text.items():
        if i in risk:
            rows.append(dict(id=i, split=t['split'], y=t['label'], p_text=t['score'],
                             p_risk=risk[i]['score'], history_known=risk[i]['history_known'],
                             cold_start=risk[i]['cold_start']))
    rows.sort(key=lambda r: (r['split'], r['id']))
    assert rows and {r['y'] for r in rows} == {0, 1}
    cal = [r for r in rows if r['split'] == 'cal']
    chk = [r for r in rows if r['split'] == 'check']
    te = [r for r in rows if r['split'] == 'test']
    X = np.array([[logit([r['p_text']])[0], logit([r['p_risk']])[0], r['history_known'], r['cold_start']] for r in cal])
    y = np.array([r['y'] for r in cal])
    # Balanced logistic gives a calibrated-ish fused score without letting 89 positives vanish.
    lr = LogisticRegression(C=1.0, class_weight='balanced', max_iter=1000, random_state=20261210).fit(X, y)
    for group in (cal, chk, te):
        Xg = np.array([[logit([r['p_text']])[0], logit([r['p_risk']])[0], r['history_known'], r['cold_start']] for r in group])
        for r, s in zip(group, lr.predict_proba(Xg)[:, 1]): r['fused'] = float(s)
    neg = lambda g, key: np.array([r[key] for r in g if r['y'] == 0])
    tau_ban = float(neg(cal, 'fused').max() + 1e-6)
    tau_ban_cc = float(max(neg(cal, 'fused').max(), neg(chk, 'fused').max()) + 1e-6)
    tau_review = float(np.quantile(neg(cal, 'fused'), .99))
    tau_text = float(neg(cal, 'p_text').max() + 1e-6)
    tau_text_cc = float(max(neg(cal, 'p_text').max(), neg(chk, 'p_text').max()) + 1e-6)
    tau_risk = float(neg(cal, 'p_risk').max() + 1e-6)
    tau_text_solo = float(neg([r for r in cal if r['history_known'] == 0], 'p_text').max() + 1e-6) if any(r['history_known'] == 0 for r in cal) else tau_text
    tau_review_text = float(np.quantile(neg(cal, 'p_text'), .99))

    def decide(group, tau_fused=tau_ban, tau_t=tau_text, tau_r=tau_risk):
        out = []
        for r in group:
            if r['history_known']:
                ban = (r['fused'] >= tau_fused) and (r['p_text'] >= tau_t) and (r['p_risk'] >= tau_r)
            else:
                ban = r['p_text'] >= tau_text_solo
            review = (r['fused'] >= tau_review) or (r['p_text'] >= tau_review_text)
            out.append((ban, review))
        return out

    def part(group, tau_fused=tau_ban, tau_t=tau_text, tau_r=tau_risk):
        flags = decide(group, tau_fused, tau_t, tau_r)
        ban = [b for b, _ in flags]; rev = [b or rv for b, rv in flags]
        return dict(ban=metrics([r['y'] for r in group], ban),
                    ban_or_review=metrics([r['y'] for r in group], rev),
                    average_precision=float(average_precision_score([r['y'] for r in group], [r['fused'] for r in group])) if len({r['y'] for r in group}) > 1 else None,
                    auc=float(roc_auc_score([r['y'] for r in group], [r['fused'] for r in group])) if len({r['y'] for r in group}) > 1 else None)

    res = dict(tau_ban=tau_ban, tau_ban_cc=tau_ban_cc, tau_review=tau_review, tau_text=tau_text,
               tau_text_cc=tau_text_cc, tau_risk=tau_risk, tau_text_solo=tau_text_solo,
               tau_review_text=tau_review_text, coefficients=lr.coef_.tolist(), intercept=lr.intercept_.tolist(),
               cal=part(cal), check=part(chk), test=part(te), check_at_cc=part(chk, tau_ban_cc, tau_text_cc), test_at_cc=part(te, tau_ban_cc, tau_text_cc))
    joblib.dump(dict(model=lr, thresholds=dict(ban=tau_ban, ban_cc=tau_ban_cc, review=tau_review,
                                             text=tau_text, text_cc=tau_text_cc, risk=tau_risk,
                                             text_solo=tau_text_solo, review_text=tau_review_text)), OUT / 'policy_model.joblib', compress=3)
    (OUT / 'policy.json').write_text(json.dumps(res, indent=2) + '\n')
    with (OUT / 'policy_scores.jsonl').open('w') as f:
        for r in rows: f.write(json.dumps(r, ensure_ascii=False) + '\n')
    print(json.dumps({k: res[k] for k in ('tau_ban', 'tau_ban_cc', 'tau_text', 'tau_risk', 'tau_text_solo', 'cal', 'check', 'test', 'test_at_cc')}, indent=2))


if __name__ == '__main__':
    main()
