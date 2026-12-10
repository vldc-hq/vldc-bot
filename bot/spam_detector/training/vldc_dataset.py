"""Local Telegram Desktop group HTML import. Never opens media or sends data."""
import argparse
from collections import Counter, deque
from datetime import datetime
import hmac
import json
import os
from pathlib import Path
import re
import secrets
from time import perf_counter
from urllib.parse import urlsplit

from lxml import html

from paths import data_dir

ROOT = Path.home() / 'Downloads' / 'ChatExport_VLDC [NSFW]'
OUT = data_dir() / 'vldc-local'
PAGE = re.compile(r'messages(\d*)\.html$')
MSG = '//div[contains(concat(" ",normalize-space(@class)," ")," message ")][@id]'
REPLY = re.compile(r'#go_to_message(\d+)$')
PUBLIC_SERVICE = ('joined the group', 'invited', 'left the group', 'removed', 'pinned')
MISSING_NAME = {'', 'deleted account', 'deleted user', 'удалённый аккаунт', 'unknown'}


def node_text(node):
    if node.tag in ('script', 'style'):
        return ''
    return (node.text or '') + ''.join(('\n' if c.tag == 'br' else node_text(c)) + (c.tail or '') for c in node)


def one(node, xpath):
    result = node.xpath(xpath)
    return result[0] if result else None


def normalized_name(node):
    return ' '.join(node_text(node).split()).casefold() if node is not None else ''


def parse_page(file):
    author = None  # Desktop's `joined` CSS class means a consecutive message, not a membership event.
    run = 0
    for m in html.parse(file).xpath(MSG):
        raw_id = m.get('id')
        assert re.fullmatch(r'message-?\d+', raw_id), raw_id
        mid = int(raw_id.removeprefix('message'))
        if 'service' in m.get('class', '').split():
            author, run = None, 0
            t = ' '.join(m.text_content().split()).casefold()
            kind = next((s for s in PUBLIC_SERVICE if s in t), 'day_separator' if mid < 0 else 'other')
            yield dict(id=mid, kind='service', event=kind, page=file.name)
            continue
        body = one(m, './div[@class="body"]')
        assert body is not None, mid
        when = one(body, './div[contains(concat(" ",normalize-space(@class)," ")," date ")]/@title')
        assert when, mid
        date = datetime.strptime(when, '%d %B %Y, %H:%M:%S')
        name_node = one(body, './div[@class="from_name"]')
        if 'joined' not in m.get('class', '').split():
            old = author
            name = normalized_name(name_node)
            avatar = one(m, './div[contains(@class,"userpic_wrap")]//img/@src') or ''
            author = (name, avatar) if name not in MISSING_NAME else None
            run = 0
            assert name_node is not None or old is None or author is None
        elif name_node is not None:
            raise ValueError(f'unexpected explicit name in HTML grouped message: {mid}')
        text_node = one(body, './div[@class="text"]')
        text = node_text(text_node).strip() if text_node is not None else ''
        reply = one(body, './div[contains(@class,"reply_to")]/a/@href')
        ref = REPLY.search(reply) if reply else None
        links = text_node.xpath('.//a/@href') if text_node is not None else []
        media = bool(body.xpath('./*[contains(@class,"media_wrap") or contains(@class,"media_photo")]'))
        media_classes = body.xpath('.//*[contains(@class,"media_wrap")]//*[contains(@class,"media_")]/@class')
        kinds = sorted({c.removeprefix('media_') for s in media_classes for c in s.split() if c.startswith('media_') and c not in ('media_wrap', 'media_placeholder')})
        yield dict(id=mid, kind='text' if text else 'no_text', page=file.name, date_local=date.isoformat(), text=text,
                   reply_to=int(ref[1]) if ref else None, is_reply=bool(reply), forwarded=bool(body.xpath('./*[contains(@class,"forwarded_from")]')),
                   link_count=sum(urlsplit_safe(h) for h in links), mention_count=sum(h.lower().startswith(('tg://user','https://t.me/')) for h in links),
                   has_media=media, media_types=kinds, author_raw=author, prior_in_html_group=run if author else None)
        run += 1


def urlsplit_safe(href):
    try:
        return urlsplit(href).scheme.lower() in ('http', 'https', 'tg', 'mailto', 'tel')
    except ValueError:
        return False


def write_json(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.replace(path)


def build(source, out):
    start = perf_counter()
    os.umask(0o077)
    out.mkdir(mode=0o700, exist_ok=True)
    if out.stat().st_mode & 0o077:
        raise PermissionError(f'expected private output folder {out}')
    pages = sorted((f for f in source.glob('messages*.html') if PAGE.fullmatch(f.name)),
                   key=lambda f: int(PAGE.fullmatch(f.name)[1] or 1))
    assert pages and [int(PAGE.fullmatch(f.name)[1] or 1) for f in pages] == list(range(1, len(pages) + 1))
    key_file = out / '.author-key'
    if not key_file.exists():
        key_file.write_bytes(secrets.token_bytes(32))
    secret = key_file.read_bytes()
    assert len(secret) == 32

    counts, events, authors, dates = Counter(), Counter(), Counter(), Counter()
    records = set()
    seen_content = set()
    history = {}
    reply_resolved = reply_missing = 0
    first = last = None
    temp = out / 'rows.tmp'
    with temp.open('w', encoding='utf-8') as f:
        for page in pages:
            for row in parse_page(page):
                mid = row['id']
                if mid in records:
                    raise ValueError(f'duplicate exported id {mid}')
                records.add(mid)
                counts[row['kind']] += 1
                if row['kind'] == 'service':
                    events[row['event']] += 1
                    row.update(date_local=None, label=None, label_status='not_message')
                else:
                    stamp = datetime.fromisoformat(row['date_local'])
                    first = stamp if first is None else min(first, stamp)
                    last = stamp if last is None else max(last, stamp)
                    dates[stamp.date().isoformat()] += 1
                    reply_target = row['reply_to']
                    row['reply_available'] = None if not row['is_reply'] else reply_target in seen_content
                    if row['reply_available']:
                        reply_resolved += 1
                    elif row['is_reply']:
                        reply_missing += 1
                    raw = row.pop('author_raw')
                    history_features = None
                    if raw:
                        source_kind = 'name_avatar_hint' if raw[1] else 'name_only_hint'
                        pseudonym = hmac.digest(secret, json.dumps(raw, ensure_ascii=False).encode(), 'sha256').hex()[:24]
                        authors[source_kind] += 1
                        count, first_seen, last_seen, recent = history.get(pseudonym, (0, stamp, None, deque()))
                        age_s = (stamp - first_seen).total_seconds()
                        gap_s = (stamp - last_seen).total_seconds() if last_seen is not None else None
                        if gap_s is not None and gap_s < 0:
                            recent.clear()  # Export wall time has no reliable UTC offset across clock changes.
                            counts['wall_time_reversed'] += 1
                            recent_count = None
                        else:
                            while recent and (stamp - recent[0]).total_seconds() > 3600:
                                recent.popleft()
                            recent_count = len(recent)
                        history_features = dict(prior_messages=count, prior_hour=recent_count,
                                                seconds_since_first_observed=max(age_s, 0),
                                                seconds_since_previous=gap_s if gap_s is None or gap_s >= 0 else None)
                        recent.append(stamp)
                        history[pseudonym] = (count + 1, first_seen, stamp, recent)
                    else:
                        source_kind, pseudonym = None, None
                        authors['unknown'] += 1
                    row.update(author_hint=pseudonym, author_source=source_kind, observed_author_history=history_features,
                               joined_at=None, label=None, label_status='pending' if row['kind'] == 'text' else 'needs_nontext_review')
                    seen_content.add(mid)
                f.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
    assert first is not None and last is not None
    assert len(records) == counts['text'] + counts['no_text'] + counts['service']
    temp.replace(out / 'rows.jsonl')
    days = sorted(dates)
    total = sum(dates.values())
    thresholds = [.7, .85]
    boundaries, consumed = [], 0
    for day in days:
        consumed += dates[day]
        if len(boundaries) < len(thresholds) and consumed / total >= thresholds[len(boundaries)]:
            boundaries.append(day)
    summary = dict(pages=len(pages), source_html_bytes=sum(p.stat().st_size for p in pages), rows=len(records),
                   classes=counts, events=events, author_links=authors, distinct_author_hints=len(history),
                   reply_resolved=reply_resolved, reply_missing=reply_missing,
                   first_local=first.isoformat(), last_local=last.isoformat(),
                   temporal_split_day_ends=boundaries,
                   provenance='export-local wall time; author hints not Telegram ids; join times unknown; excludes deleted/missing messages',
                   elapsed_s=round(perf_counter() - start, 2))
    write_json(out / 'summary.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def self_check():
    node = html.fromstring('<div>А<br/>Б <a href="https://example.test">link</a><script>ignore</script> В</div>')
    assert node_text(node) == 'А\nБ link В'
    assert REPLY.fullmatch('#go_to_message103')[1] == '103'
    assert not urlsplit_safe('javascript:alert(1)')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, default=ROOT)
    parser.add_argument('--out', type=Path, default=OUT)
    args = parser.parse_args()
    self_check()
    build(args.source, args.out)
