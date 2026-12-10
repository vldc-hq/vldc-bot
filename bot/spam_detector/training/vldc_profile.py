"""Point-in-time author/message features from the private archive; no names in the model."""
from collections import defaultdict, deque
from datetime import datetime
import argparse
import json
from pathlib import Path
import re
import unicodedata

from vldc_dataset import OUT, write_json

MAX_CHARS = 192
LINK = re.compile(r'(?i)(?:https?://|t\.me/|www\.)')
MENTION = re.compile(r'(?<!\w)@\w{2,}')
PRICE = re.compile(r'(?i)(?:\d[\d\s.,]{2,}\s*(?:₽|руб|\$|долл|евро|usd|eur|бакс|тысяч))')
CONTACT = re.compile(r'(?i)(?:@\w{2,}|\+?\d[\d ()-]{8,}\d|t\.me/|wa\.me/|discord\.gg/)')
URLISH = re.compile(r'(?i)(?:https?://\S+|t\.me/\S+|@\w+|www\.\S+|\+?\d[\d ()-]{7,}\d|\d+)')
WORD = re.compile(r'\w+')
EMOJI = lambda ch: unicodedata.category(ch) in ('So', 'Sk') or ord(ch) >= 0x1F000


def emoji_ratio(text):
    visible = [ch for ch in text if not ch.isspace()]
    return sum(map(EMOJI, visible)) / max(1, len(visible))


def uppercase_ratio(text):
    letters = [ch for ch in text if ch.isalpha()]
    return sum(ch.isupper() for ch in letters) / max(1, len(letters))


def template_key(text):
    # Collapse the variable parts of a campaign message while keeping its wording.
    words = WORD.findall(URLISH.sub(' marker ', unicodedata.normalize('NFKC', text[:MAX_CHARS]).casefold()))
    return ' '.join(words[:16])


def exact_key(text):
    return ' '.join(unicodedata.normalize('NFKC', text[:MAX_CHARS]).casefold().split())


def prune(queue, now):
    while queue and (now - queue[0][0]).total_seconds() > 86400:
        queue.popleft()


def features(row, author, now, history, templates, exact, labels, reply_authors):
    text = row.get('text') or ''
    known = author is not None
    h = history.get(author) if known else None
    f = dict(kind=row['kind'], title_known=known, text_len=len(text), emoji_ratio=emoji_ratio(text),
             uppercase_ratio=uppercase_ratio(text), link_count=len(LINK.findall(text)),
             mention_count=len(MENTION.findall(text)), has_price=bool(PRICE.search(text)),
             has_contact=bool(CONTACT.search(text)), has_media=row.get('has_media', False),
             media_types=len(row.get('media_types') or []), is_reply=row.get('is_reply', False),
             forwarded=row.get('forwarded', False), newline_count=text.count('\n'),
             seconds_since_join=None)  # HTML export cannot link membership events to an author.
    if h:
        f.update(prior_messages=h['count'], prior_age_h=(now - h['first']).total_seconds() / 3600,
                 prior_gap_h=None if h['last'] is None else (now - h['last']).total_seconds() / 3600,
                 prior_hour_messages=len(h['hour']), prior_link_messages=h['links'],
                 prior_media_messages=h['media'], prior_reply_messages=h['replies'],
                 prior_spam_messages=h['spam'], prior_legit_messages=h['legit'],
                 prior_replies_received=h['received'])
    else:
        for name in ('prior_messages', 'prior_age_h', 'prior_gap_h', 'prior_hour_messages', 'prior_link_messages',
                     'prior_media_messages', 'prior_reply_messages', 'prior_spam_messages', 'prior_legit_messages',
                     'prior_replies_received'):
            f[name] = None
    if text:
        t = template_key(text)
        e = exact_key(text)
        template_q = templates[t]
        exact_q = exact[e]
        prune(template_q, now)
        prune(exact_q, now)
        f.update(template_24h=len(template_q), template_authors_24h=len({a for _, a in template_q if a}),
                 exact_24h=len(exact_q), exact_authors_24h=len({a for _, a in exact_q if a}),
                 reply_same_author=None if not row.get('is_reply') else reply_authors.get(row.get('reply_to')) == author)
        template_q.append((now, author))
        exact_q.append((now, author))
    else:
        for name in ('template_24h', 'template_authors_24h', 'exact_24h', 'exact_authors_24h', 'reply_same_author'):
            f[name] = None
    f['label'] = labels.get(row['id'])
    return f


def build(source=OUT / 'rows.jsonl', labels_path=OUT / 'dataset.jsonl', output=OUT / 'profile.jsonl'):
    rows = [json.loads(line) for line in Path(source).open()]
    rows.sort(key=lambda r: (r['date_local'] or '0', r['id']))
    labels = {}
    if Path(labels_path).exists():
        for line in Path(labels_path).open():
            rec = json.loads(line)
            if rec.get('label') in ('spam', 'legit'):
                labels[rec['id']] = rec['label']
    history, templates, exact, reply_authors = defaultdict(dict), defaultdict(deque), defaultdict(deque), {}
    counts = defaultdict(int)
    temp = Path(output).with_suffix('.tmp')
    with temp.open('w') as out:
        for row in rows:
            now = datetime.fromisoformat(row['date_local']) if row.get('date_local') else None
            if row['kind'] == 'service' or now is None:
                continue
            author = row.get('author_hint')
            h = history.get(author) if author else None
            f = features(row, author, now, history, templates, exact, labels, reply_authors)
            out.write(json.dumps(dict(id=row['id'], date_local=row['date_local'], author_hint=author, **f),
                                 ensure_ascii=False, separators=(',', ':')) + '\n')
            counts[row['kind']] += 1
            counts['known_author'] += bool(author)
            counts['cold_start'] += bool(h is None and author)
            if row.get('is_reply') and row.get('reply_to') in reply_authors:
                target = reply_authors[row['reply_to']]
                if target:
                    history[target]['received'] += 1
            reply_authors[row['id']] = author
            if author:
                h = history[author]
                if not h:
                    h.update(count=0, first=now, last=None, hour=deque(), links=0, media=0, replies=0, spam=0, legit=0, received=0)
                h['count'] += 1
                h['last'] = now
                h['hour'].append(now)
                while h['hour'] and (now - h['hour'][0]).total_seconds() > 3600:
                    h['hour'].popleft()
                h['links'] += bool(LINK.search(row.get('text') or ''))
                h['media'] += bool(row.get('has_media'))
                h['replies'] += bool(row.get('is_reply'))
                label = labels.get(row['id'])
                h['spam'] += label == 'spam'
                h['legit'] += label == 'legit'
    temp.replace(output)
    summary = dict(rows=sum(counts[k] for k in ('text', 'no_text')), text=counts['text'], no_text=counts['no_text'],
                   known_author=counts['known_author'], cold_start=counts['cold_start'], labeled=len(labels),
                   temporal_join_hours=None, note='history is bot-observed only; HTML pseudonyms are not verified Telegram ids')
    write_json(OUT / 'profile_summary.json', summary)
    print(json.dumps(summary, indent=2))


def self_check():
    from collections import defaultdict, deque
    base = datetime(2026, 1, 1)
    rows = [dict(id=1, kind='text', text='привет', date_local=base.isoformat(), author_hint='a', has_media=False,
                 media_types=[], is_reply=False, forwarded=False),
            dict(id=2, kind='text', text='привет', date_local=(base.replace(minute=10)).isoformat(), author_hint='a',
                 has_media=False, media_types=[], is_reply=False, forwarded=False),
            dict(id=3, kind='text', text='другое', date_local=(base.replace(minute=20)).isoformat(), author_hint='b',
                 has_media=False, media_types=[], is_reply=False, forwarded=False)]
    hist, templates, exact, reply = defaultdict(dict), defaultdict(deque), defaultdict(deque), {}
    first = features(rows[0], 'a', base, hist, templates, exact, {}, reply)
    assert first['prior_messages'] is None and first['exact_24h'] == 0
    hist['a'] = dict(count=1, first=base, last=base, hour=deque([base]), links=0, media=0, replies=0, spam=0, legit=0, received=0)
    second = features(rows[1], 'a', base.replace(minute=10), hist, templates, exact, {}, reply)
    assert second['prior_messages'] == 1 and second['prior_gap_h'] == 10 / 60
    assert second['exact_24h'] == 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--rows', type=Path, default=OUT / 'rows.jsonl')
    parser.add_argument('--labels', type=Path, default=OUT / 'dataset.jsonl')
    parser.add_argument('--output', type=Path, default=OUT / 'profile.jsonl')
    args = parser.parse_args()
    self_check()
    build(args.rows, args.labels, args.output)
