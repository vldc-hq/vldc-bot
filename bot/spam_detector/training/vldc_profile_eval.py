"""Temporal check: do point-in-time author/template features add signal over the text score?"""
from collections import defaultdict
import json
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.inspection import permutation_importance
from sklearn.metrics import average_precision_score, roc_auc_score, roc_curve

from vldc_dataset import OUT, write_json

EXCLUDE = {'id', 'date_local', 'author_hint', 'label', 'kind', 'title_known'}
TARGET_FPR = .01


def load(profile_path=OUT / 'profile.jsonl', labels_path=OUT / 'dataset_reviewed.jsonl'):
    labels = {}
    for line in Path(labels_path).open():
        rec = json.loads(line)
        if rec.get('label') in ('spam', 'legit') and rec.get('label_status') in ('jev_first', 'jev_second', 'jev_third'):
            labels[rec['id']] = (rec['label'], rec.get('rubert_score'), rec.get('date_local'))
    rows = []
    for line in Path(profile_path).open():
        rec = json.loads(line)
        if rec['id'] in labels and rec['kind'] == 'text':
            label, score, date = labels[rec['id']]
            rows.append(dict(rec, y=int(label == 'spam'), rubert=score, date=date))
    rows.sort(key=lambda r: (r['date'], r['id']))
    assert rows and {r['y'] for r in rows} == {0, 1}
    return rows


def split(rows):
    n = len(rows); a, b = int(n * .7), int(n * .85)
    return rows[:a], rows[a:b], rows[b:]


def matrix(rows):
    names = sorted({k for r in rows for k in r if k not in EXCLUDE and k not in ('y', 'rubert', 'date')})
    X = np.array([[np.nan if r.get(k) is None else float(r[k]) for k in names] for r in rows], dtype=float)
    return names, X


def metrics(y, score, threshold):
    pred = score >= threshold
    fp = int((pred & (y == 0)).sum()); fn = int((~pred & (y == 1)).sum())
    tp = int((pred & (y == 1)).sum()); tn = len(y) - fp - fn - tp
    return dict(ap=float(average_precision_score(y, score)), auc=float(roc_auc_score(y, score)),
                recall=float(tp / max(1, tp + fn)), precision=float(tp / max(1, tp + fp)),
                fpr=float(fp / max(1, fp + tn)), fp=fp, fn=fn, tp=tp, tn=tn, n=len(y))


def threshold_at(y, score, fpr=TARGET_FPR):
    neg = np.sort(score[y == 0])[::-1]
    return float(np.nextafter(neg[int(len(neg) * fpr)], np.inf))


def evaluate(rows):
    train, val, test = split(rows)
    names, Xtr = matrix(train)
    _, Xva = matrix(val)
    _, Xte = matrix(test)
    ytr, yva, yte = (np.array([r['y'] for r in part]) for part in (train, val, test))
    text_tr, text_va, text_te = (np.array([r['rubert'] for r in part], dtype=float) for part in (train, val, test))
    thr_text = threshold_at(yva, text_va)
    result = dict(sizes=dict(train=len(train), val=len(val), test=len(test)), positive_rate=float(yte.mean()), fpr_target=TARGET_FPR,
                  text_only=metrics(yte, text_te, thr_text))
    result['text_only']['threshold'] = thr_text
    profile_scores = {}
    for name, extra in (('profile', None), ('text_profile', text_te)):
        X = Xtr if extra is None else np.column_stack([Xtr, text_tr])
        Xv = Xva if extra is None else np.column_stack([Xva, text_va])
        Xt = Xte if extra is None else np.column_stack([Xte, text_te])
        model = HistGradientBoostingClassifier(max_iter=250, learning_rate=.06, max_leaf_nodes=31,
                                               l2_regularization=1., early_stopping=False, random_state=7)
        model.fit(X, ytr)
        pv, pt = model.predict_proba(Xv)[:, 1], model.predict_proba(Xt)[:, 1]
        thr = threshold_at(yva, pv)
        result[name] = metrics(yte, pt, thr)
        result[name]['threshold'] = thr
        if name == 'profile':
            profile_scores = dict(val=pv, test=pt)
        if name == 'text_profile':
            sample = np.random.default_rng(7).choice(len(Xv), min(20000, len(Xv)), replace=False)
            imp = permutation_importance(model, Xv[sample], yva[sample], scoring='average_precision',
                                         n_repeats=2, random_state=7, n_jobs=1)
            result['importance'] = sorted((dict(feature=f, importance=float(v)) for f, v in
                                           zip(names + ['rubert'], imp.importances_mean)), key=lambda d: -d['importance'])[:15]
    if profile_scores:
        avg_va = .5 * (text_va + profile_scores['val'])
        avg_te = .5 * (text_te + profile_scores['test'])
        result['fusion_avg'] = metrics(yte, avg_te, threshold_at(yva, avg_va))
        result['fusion_max'] = metrics(yte, np.maximum(text_te, profile_scores['test']),
                                       threshold_at(yva, np.maximum(text_va, profile_scores['val'])))
        result['fusion_min'] = metrics(yte, np.minimum(text_te, profile_scores['test']),
                                       threshold_at(yva, np.minimum(text_va, profile_scores['val'])))
    for bucket, predicate in (('cold_start', lambda r: r.get('prior_messages') == 0),
                              ('template_repeat', lambda r: (r.get('template_24h') or 0) > 1),
                              ('exact_repeat', lambda r: (r.get('exact_24h') or 0) > 1),
                              ('no_history', lambda r: r.get('prior_messages') is None)):
        part = [r for r in test if predicate(r)]
        if len(part) >= 20 and len({r['y'] for r in part}) > 1:
            result[bucket] = dict(n=len(part), spam=sum(r['y'] for r in part),
                                  text_ap=float(average_precision_score([r['y'] for r in part], [r['rubert'] for r in part])))
    by_year = defaultdict(list)
    for r in test:
        by_year[r['date'][:4]].append(r)
    result['by_year'] = {year: dict(n=len(part), spam=sum(r['y'] for r in part),
                                    text_ap=None if len({r['y'] for r in part}) < 2 else round(float(average_precision_score(
                                        [r['y'] for r in part], [r['rubert'] for r in part])), 4))
                         for year, part in sorted(by_year.items()) if len(part) >= 20}
    buckets = [('0', lambda r: r.get('prior_messages') == 0), ('1-4', lambda r: 1 <= (r.get('prior_messages') or 0) <= 4),
               ('5+', lambda r: (r.get('prior_messages') or 0) >= 5)]
    result['history_buckets'] = {}
    for label, predicate in buckets:
        idx = np.array([i for i, r in enumerate(test) if predicate(r)])
        if len(idx) >= 20 and len({yte[i] for i in idx}) > 1:
            result['history_buckets'][label] = dict(n=len(idx), spam=int(yte[idx].sum()),
                                                  text_ap=float(average_precision_score(yte[idx], text_te[idx])),
                                                  profile_ap=float(average_precision_score(yte[idx], profile_scores['test'][idx])))
    return result


if __name__ == '__main__':
    rows = load()
    assert len(rows) > 1000
    result = evaluate(rows)
    write_json(OUT / 'profile_eval.json', result)
    print(json.dumps({k: result[k] for k in ('sizes', 'positive_rate', 'text_only', 'profile', 'text_profile', 'fusion_avg', 'fusion_max', 'fusion_min')}, indent=2))
