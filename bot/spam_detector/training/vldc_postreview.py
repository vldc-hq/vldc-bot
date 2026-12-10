"""Resolve bot commands and reaction-only rows without another provider call."""
from collections import Counter, defaultdict
import json
import re

from vldc_dataset import OUT, write_json

ONLY = re.compile(r'^(?:\[(?:LINK|MENTION|NUMBER|EMAIL)\]\s*)+$')

def resolve(rec, target):
    text = rec['text'].strip()
    if re.match(r'^/\w+', text):
        return 'not_message', 'command'
    if ONLY.fullmatch(target.strip()):
        return 'legit', 'link_only'
    if len(text) <= 3:
        return 'legit', 'reaction'
    if len(text) <= 10 and not re.search(r'\w', text):
        return 'legit', 'symbols'
    return None, None

def main():
    rows = {}
    for line in (OUT / 'dataset_reviewed.jsonl').open():
        rec = json.loads(line); rows[rec['id']] = rec
    review = [json.loads(line) for line in (OUT / 'review_final.jsonl').open()]
    counts = Counter(); remaining = []
    for r in review:
        rec = rows[r['id']]
        label, reason = resolve(rec, r['target'])
        if label:
            rec.update(label=label, label_status='postrule', weak_reason=reason, needs_review=False)
        else:
            rec.update(label=None, label_status='review_required', needs_review=True)
            remaining.append(r)
            counts['review_required'] += 1
    for rec in rows.values():
        counts[(rec.get('label'), rec.get('label_status'))] += 1
    with (OUT / 'dataset_final.jsonl').with_suffix('.tmp').open('w') as f:
        for mid in sorted(rows):
            f.write(json.dumps(rows[mid], ensure_ascii=False, separators=(',', ':')) + '\n')
    (OUT / 'dataset_final.jsonl').with_suffix('.tmp').replace(OUT / 'dataset_final.jsonl')
    with (OUT / 'review_final2.jsonl').with_suffix('.tmp').open('w') as f:
        for r in remaining:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    (OUT / 'review_final2.jsonl').with_suffix('.tmp').replace(OUT / 'review_final2.jsonl')
    groups = defaultdict(list)
    for r in remaining:
        groups[' '.join(re.findall(r'\w+', r['target'].casefold())[:12])].append(r)
    with (OUT / 'review_digest2.jsonl').with_suffix('.tmp').open('w') as f:
        for group in sorted(groups.values(), key=len, reverse=True):
            f.write(json.dumps(dict(count=len(group), examples=group[:3]), ensure_ascii=False) + '\n')
    (OUT / 'review_digest2.jsonl').with_suffix('.tmp').replace(OUT / 'review_digest2.jsonl')
    write_json(OUT / 'postreview.json', dict(counts={str(k): v for k, v in counts.items()}, remaining=len(remaining)))
    print(json.dumps(dict(remaining=len(remaining), counts={str(k): v for k, v in counts.items()}), indent=2))

if __name__ == '__main__':
    assert resolve(dict(text='/banme@VLDC_bot'), '[MENTION]') == ('not_message', 'command')
    assert resolve(dict(text='https://x.test'), '[LINK]') == ('legit', 'link_only')
    assert resolve(dict(text='F'), 'F') == ('legit', 'reaction')
    assert resolve(dict(text='обычное сообщение'), 'обычное сообщение') == (None, None)
    main()
