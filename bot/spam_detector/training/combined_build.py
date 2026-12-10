"""Build one leakage-audited text corpus from every labeled source."""
import json
from collections import Counter, defaultdict
import unicodedata

import numpy as np
import pyarrow.parquet as pq
from sklearn.model_selection import train_test_split

from paths import data_dir

ROOT = data_dir()
OUT = ROOT / 'combined'
OUT.mkdir(exist_ok=True)
SEED = 20261210
VLDC_FINAL = ROOT / 'vldc-local/dataset_final.jsonl'
TEACHER = ROOT / 'big100k.jsonl'
PUBLIC = [('alt_gnome', ROOT / 'tg.parquet', 'label'),
          ('hamkercat', ROOT / 'hamkercat-eval.parquet', 'text_type'),
          ('antispam', ROOT / 'antispam-eval.parquet', 'is_spam')]
for path in (VLDC_FINAL, TEACHER, *(file for _, file, _ in PUBLIC)):
    if not path.exists():
        raise SystemExit(f'missing training input: {path}')


def key(text):
    return ' '.join(unicodedata.normalize('NFKC', text[:192]).casefold().split())


def add(rows, text, label, source, date=None, split=None):
    rows.append(dict(text=text[:4000], label=int(label), source=source, date=date, split=split))


def random_split(rows, seed):
    idx = np.arange(len(rows))
    y = np.array([r['label'] for r in rows])
    tr, rest = train_test_split(idx, test_size=.3, random_state=seed, stratify=y)
    va, te = train_test_split(rest, test_size=.5, random_state=seed, stratify=y[rest])
    for i in tr: rows[i]['split'] = 'train'
    for i in va: rows[i]['split'] = 'val'
    for i in te: rows[i]['split'] = 'test'


def build():
    rows = []
    # Target group: temporal split, strong labels only.
    vldc = []
    for line in VLDC_FINAL.open():
        r = json.loads(line)
        if r['kind'] == 'text' and r.get('label') in ('spam', 'legit') and r.get('label_status') in ('jev_first', 'jev_second', 'jev_third'):
            vldc.append(dict(text=r['text'], label=int(r['label'] == 'spam'), source='vldc', date=r['date_local'], id=r['id']))
    vldc.sort(key=lambda r: (r['date'], r['id']))
    n = len(vldc); a, b, c = int(n * .70), int(n * .80), int(n * .85)
    for i, r in enumerate(vldc):
        r['split'] = 'train' if i < a else 'cal' if i < b else 'check' if i < c else 'test'
    rows.extend(vldc)
    # Previously labeled teacher corpus.
    teacher = []
    for line in TEACHER.open():
        r = json.loads(line); j = r['jev']
        if j and j['choice'] in ('spam', 'legit'):
            add(teacher, r['text'], j['choice'] == 'spam', 'teacher')
    random_split(teacher, SEED + 1); rows.extend(teacher)
    # Public Telegram and email sets kept as separate sources.
    for source, file, column in PUBLIC:
        part = []
        for r in pq.read_table(file, columns=['text', column]).to_pylist():
            label = r[column] == ('spam' if column == 'text_type' else 1)
            add(part, r['text'] or '', label, source)
        random_split(part, SEED + len(source)); rows.extend(part)
    # Deduplicate normalized text; conflicting labels are removed from every pool.
    by_key = defaultdict(list)
    for r in rows:
        k = key(r['text'])
        if k:
            by_key[k].append(r)
    conflict = {k for k, group in by_key.items() if len({r['label'] for r in group}) > 1}
    eval_rows, train_rows, seen_eval, seen_train = [], [], set(), set()
    for k, group in by_key.items():
        if k in conflict:
            continue
        for r in group:
            if r['split'] == 'train':
                if k not in seen_train:
                    seen_train.add(k); train_rows.append(r)
            elif k not in seen_eval:
                seen_eval.add(k); eval_rows.append(r)
    # Eval text never appears in training, even across sources.
    train_rows = [r for r in train_rows if key(r['text']) not in seen_eval]
    assert not ({key(r['text']) for r in train_rows} & {key(r['text']) for r in eval_rows})
    for r in train_rows: r['split'] = 'train'
    with (OUT / 'text_train.jsonl').open('w') as f:
        for r in train_rows: f.write(json.dumps(r, ensure_ascii=False) + '\n')
    with (OUT / 'text_eval.jsonl').open('w') as f:
        for r in eval_rows: f.write(json.dumps(r, ensure_ascii=False) + '\n')
    summary = dict(conflicts=len(conflict), train=len(train_rows), eval=len(eval_rows),
                   by_source=dict(Counter(r['source'] for r in train_rows)),
                   eval_by_source_split={f'{s}:{sp}': v for (s, sp), v in Counter((r['source'], r['split']) for r in eval_rows).items()},
                   train_labels=dict(Counter(r['label'] for r in train_rows)),
                   eval_labels=dict(Counter(r['label'] for r in eval_rows)))
    (OUT / 'build.json').write_text(json.dumps(summary, indent=2, default=str) + '\n')
    print(json.dumps(summary, indent=2, default=str))


if __name__ == '__main__':
    build()
