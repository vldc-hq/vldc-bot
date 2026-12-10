"""Point-in-time behaviour risk model for the target group."""
import json
import numpy as np
import joblib
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.inspection import permutation_importance

from paths import data_dir

ROOT = data_dir(); OUT = ROOT / 'combined'
LABELS = ROOT / 'vldc-local/dataset_final.jsonl'
PROFILE = ROOT / 'vldc-local/profile_final.jsonl'
for path in (LABELS, PROFILE, OUT / 'text_train.jsonl', OUT / 'text_eval.jsonl'):
    if not path.exists():
        raise SystemExit(f'missing risk input: {path}')
RESERVED = {'id', 'date_local', 'author_hint', 'kind', 'title_known', 'label', 'label_status',
            'needs_review', 'weak_reason', 'rubert_score', 'date'}


def load():
    split = {}
    for name in ('text_train.jsonl', 'text_eval.jsonl'):
        for line in (OUT / name).open():
            r = json.loads(line)
            if r['source'] == 'vldc':
                split[r['id']] = 'train' if name == 'text_train.jsonl' else r['split']
    labels = {}
    for line in LABELS.open():
        r = json.loads(line)
        if r['kind'] == 'text' and r.get('label') in ('spam', 'legit') and r.get('label_status') in ('jev_first', 'jev_second', 'jev_third'):
            labels[r['id']] = int(r['label'] == 'spam')
    rows = []
    for line in PROFILE.open():
        r = json.loads(line)
        if r['id'] in split and r['id'] in labels and r['kind'] == 'text':
            rows.append(dict(r, y=labels[r['id']], split=split[r['id']]))
    rows.sort(key=lambda r: (r['date_local'], r['id']))
    feats = [k for k in rows[0] if k not in RESERVED and k not in ('split', 'y')]
    # Drop all-null columns and non-numeric values.
    feats = [k for k in feats if any(r.get(k) is not None for r in rows) and all(isinstance(r.get(k), (int, float, bool)) or r.get(k) is None for r in rows)]
    for r in rows:
        r['history_known'] = float(r.get('prior_messages') is not None)
        r['cold_start'] = float(r.get('prior_messages') == 0)
    feats += ['history_known', 'cold_start']
    return rows, feats


def matrix(rows, feats):
    X = np.full((len(rows), len(feats)), np.nan, dtype=np.float32)
    for i, r in enumerate(rows):
        for j, f in enumerate(feats):
            v = r.get(f)
            if isinstance(v, (int, float, bool)):
                X[i, j] = float(v)
    return X


def metrics(y, p, tau):
    y = np.asarray(y); p = np.asarray(p); pred = p >= tau
    return dict(n=len(y), spam=int(y.sum()), fp=int((pred & (y == 0)).sum()), tp=int((pred & (y == 1)).sum()),
                fn=int(((~pred) & (y == 1)).sum()), tn=int(((~pred) & (y == 0)).sum()),
                recall=float((pred & (y == 1)).sum() / max(1, y.sum())),
                precision=float((pred & (y == 1)).sum() / max(1, pred.sum())),
                fpr=float((pred & (y == 0)).sum() / max(1, (y == 0).sum())),
                ap=float(average_precision_score(y, p)) if len(set(y)) > 1 else None,
                auc=float(roc_auc_score(y, p)) if len(set(y)) > 1 else None)


def main():
    rows, feats = load()
    tr = [r for r in rows if r['split'] == 'train']; cal = [r for r in rows if r['split'] == 'cal']
    chk = [r for r in rows if r['split'] == 'check']; te = [r for r in rows if r['split'] == 'test']
    print('rows', len(tr), len(cal), len(chk), len(te), 'spam', sum(r['y'] for r in tr), sum(r['y'] for r in te), 'feats', len(feats), flush=True)
    model = HistGradientBoostingClassifier(max_iter=300, learning_rate=.05, max_leaf_nodes=31,
                                           min_samples_leaf=40, l2_regularization=1.0, random_state=20261210)
    model.fit(matrix(tr, feats), np.array([r['y'] for r in tr]))
    for group in (cal, chk, te):
        p = model.predict_proba(matrix(group, feats))[:, 1]
        for r, s in zip(group, p): r['score'] = float(s)
    neg = lambda g: np.array([r['score'] for r in g if r['y'] == 0])
    tau = float(neg(cal).max() + 1e-6) if len(neg(cal)) else 1.0
    tau_cc = float(max(neg(cal).max(), neg(chk).max()) + 1e-6) if len(neg(cal)) and len(neg(chk)) else tau
    tau_review = float(np.quantile(neg(cal), .99)) if len(neg(cal)) else .5
    res = dict(tau_cal=tau, tau_cal_check=tau_cc, tau_review=tau_review,
               cal=metrics([r['y'] for r in cal], [r['score'] for r in cal], tau),
               check=metrics([r['y'] for r in chk], [r['score'] for r in chk], tau),
               test=metrics([r['y'] for r in te], [r['score'] for r in te], tau),
               check_at_cc=metrics([r['y'] for r in chk], [r['score'] for r in chk], tau_cc),
               test_at_cc=metrics([r['y'] for r in te], [r['score'] for r in te], tau_cc),
               features=feats)
    # Permutation importance on a bounded calibration sample.
    sample = cal[:min(3000, len(cal))]
    imp = permutation_importance(model, matrix(sample, feats), np.array([r['y'] for r in sample]), n_repeats=5, random_state=20261210, scoring='average_precision')
    res['importance'] = sorted((dict(feature=f, importance=float(v)) for f, v in zip(feats, imp.importances_mean)), key=lambda x: -x['importance'])[:15]
    joblib.dump(dict(model=model, features=feats, thresholds=dict(ban=tau, ban_cc=tau_cc, review=tau_review)), OUT / 'risk_model.joblib', compress=3)
    (OUT / 'risk_features.json').write_text(json.dumps(feats, indent=2) + '\n')
    (OUT / 'risk_metrics.json').write_text(json.dumps(res, indent=2) + '\n')
    with (OUT / 'risk_scores.jsonl').open('w') as f:
        for r in cal + chk + te:
            f.write(json.dumps(dict(id=r['id'], split=r['split'], label=r['y'], score=r['score'], history_known=r['history_known'], cold_start=r['cold_start'], prior_messages=r.get('prior_messages')), ensure_ascii=False) + '\n')
    print(json.dumps({k: res[k] for k in ('tau_cal', 'tau_cal_check', 'tau_review', 'cal', 'check', 'test', 'check_at_cc', 'test_at_cc', 'importance')}, indent=2)[:4000])


if __name__ == '__main__':
    main()
