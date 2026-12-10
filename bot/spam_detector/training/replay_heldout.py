"""Offline held-out replay with the live feature and policy contract.

No network, no oracle prior labels, no join-date or membership claims. History is
rebuilt from archived nonservice human originals only, then the shipped int8
Detector is called with the same feature names used by the Telegram handler.
"""
import argparse
import json
import sys
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from bot.spam_detector.features import (  # noqa: E402
    exact_key,
    history_features,
    template_key,
    text_features,
)
from paths import data_dir  # noqa: E402

MEDIA_ALIASES = {
    'photo': 'photo',
    'video': 'video',
    'video_message': 'video',
    'round_video': 'video_note',
    'file': 'document',
    'document': 'document',
    'audio_file': 'audio',
    'voice_message': 'voice',
    'sticker': 'sticker',
    'animation': 'animation',
    'video_note': 'video_note',
}


def _message(row: dict[str, Any], authors: dict[int, str | None]) -> SimpleNamespace:
    """Only archived Telegram fields; no entities, so text_features uses regex fallbacks."""
    author = row.get('author_hint')
    reply = None
    if row.get('is_reply'):
        target = authors.get(int(row['reply_to'])) if row.get('reply_to') is not None else None
        reply = SimpleNamespace(from_user=SimpleNamespace(id=target) if target else None)
    attrs: dict[str, Any] = dict(
        entities=None,
        from_user=SimpleNamespace(id=author) if author else None,
        reply_to_message=reply,
        forward_origin=SimpleNamespace() if row.get('forwarded') else None,
    )
    seen = set()
    for kind in row.get('media_types') or []:
        attr = MEDIA_ALIASES.get(str(kind))
        if attr and attr not in seen:
            attrs[attr] = SimpleNamespace()
            seen.add(attr)
    if row.get('has_media') and not seen:
        attrs['document'] = SimpleNamespace()
    return SimpleNamespace(**attrs)


def _shape(row: dict[str, Any], authors: dict[int, str | None]) -> dict[str, Any]:
    features = text_features(row.get('text') or '', _message(row, authors))
    if row.get('has_media'):
        # Archived media classes are not always representable by one Telegram attribute.
        features['has_media'] = 1.0
        features['media_types'] = float(max(1, len(row.get('media_types') or []),
                                           int(features['media_types'])))
    return features


def _stats(history: dict[str, dict[str, Any]], received: dict[str, int],
           author: str | None, now: datetime) -> dict[str, Any] | None:
    if not author or author not in history:
        return None
    h = history[author]
    while h['hour'] and h['hour'][0][0] < now - timedelta(hours=1):
        h['hour'].popleft()
    return dict(
        messages=h['messages'],
        first_seen=h['first_seen'],
        last_seen=h['last_seen'],
        hour_messages=len(h['hour']),
        links=h['links'],
        media=h['media'],
        replies=h['replies'],
        replies_received=received.get(author, 0),
    )


def _update(history: dict[str, dict[str, Any]], received: dict[str, int],
            authors: dict[int, str | None], row: dict[str, Any], now: datetime,
            shape: dict[str, Any]) -> None:
    author = row.get('author_hint')
    authors[row['id']] = author
    if not author:
        return
    h = history.get(author)
    if h is None:
        h = history[author] = dict(messages=0, first_seen=now, last_seen=None, hour=deque(),
                                   links=0, media=0, replies=0)
    h['messages'] += 1
    h['last_seen'] = now
    h['hour'].append((now, row['id']))
    h['links'] += bool(shape['link_count'] > 0)
    h['media'] += bool(shape['has_media'] > 0)
    h['replies'] += bool(shape['is_reply'] > 0)
    if shape['is_reply'] > 0:
        target = authors.get(int(row['reply_to'])) if row.get('reply_to') is not None else None
        if target and target != author:
            received[target] += 1


def _prune(queue: deque[tuple[datetime, str | None]], now: datetime) -> None:
    while queue and queue[0][0] < now - timedelta(hours=24):
        queue.popleft()


def _campaign(queue: deque[tuple[datetime, str | None]]) -> tuple[int, int]:
    return len(queue), len({author for _, author in queue if author})


def _prepare(rows: list[dict[str, Any]], eval_splits: dict[int, str]) -> list[tuple[dict[str, Any], dict[str, Any], str, int]]:
    rows.sort(key=lambda r: (r.get('date_local') or '', int(r.get('id') or 0)))
    authors: dict[int, str | None] = {}
    history: dict[str, dict[str, Any]] = {}
    received: dict[str, int] = defaultdict(int)
    templates: dict[str, deque[tuple[datetime, str | None]]] = defaultdict(deque)
    exact: dict[str, deque[tuple[datetime, str | None]]] = defaultdict(deque)
    samples = []
    seen_ids: set[int] = set()
    for row in rows:
        if row.get('kind') not in ('text', 'no_text') or not row.get('date_local'):
            continue
        seen_ids.add(int(row['id']))
        text = row.get('text') or ''
        if text.startswith('/'):
            # The bot never scores or counts commands.
            continue
        now = datetime.fromisoformat(row['date_local'])
        author = row.get('author_hint')
        shape = _shape(row, authors)
        stats = _stats(history, received, author, now)
        if row['id'] in eval_splits and text:
            label = row.get('label')
            assert label in ('spam', 'legit'), (row['id'], label)
            template = template_key(text)
            exact_text = exact_key(text)
            _prune(templates[template], now)
            _prune(exact[exact_text], now)
            features = dict(shape)
            features.update(history_features(stats, None, now))
            features['template_24h'], features['template_authors_24h'] = _campaign(templates[template])
            features['exact_24h'], features['exact_authors_24h'] = _campaign(exact[exact_text])
            # No oracle labels and no predicted-verdict feedback at deploy time.
            features['prior_spam_messages'] = None
            features['prior_legit_messages'] = None
            samples.append((row, features, eval_splits[row['id']], int(label == 'spam')))
        if text:
            templates[template_key(text)].append((now, author))
            exact[exact_key(text)].append((now, author))
        _update(history, received, authors, row, now, shape)
    missing = set(eval_splits) - seen_ids
    if missing:
        raise SystemExit(f'eval ids absent from dataset: {sorted(missing)[:5]}')
    return samples


def _confusion(labels: list[int], pred: list[bool]) -> dict[str, Any]:
    fp = sum(1 for y, p in zip(labels, pred) if p and not y)
    tp = sum(1 for y, p in zip(labels, pred) if p and y)
    fn = sum(1 for y, p in zip(labels, pred) if not p and y)
    tn = sum(1 for y, p in zip(labels, pred) if not p and not y)
    return dict(fp=fp, tp=tp, fn=fn, tn=tn,
                recall=float(tp / max(1, tp + fn)),
                precision=float(tp / max(1, tp + fp)),
                fpr=float(fp / max(1, fp + tn)))


def _ap(labels: list[int], scores: list[float]) -> float | None:
    positives = sum(labels)
    if positives == 0 or positives == len(labels):
        return None
    order = sorted(range(len(labels)), key=lambda i: scores[i], reverse=True)
    tp = fp = 0
    previous = 0.0
    area = 0.0
    for i in order:
        tp += labels[i]
        fp += 1 - labels[i]
        recall = tp / positives
        area += (recall - previous) * (tp / (tp + fp))
        previous = recall
    return float(area)


def _auc(labels: list[int], scores: list[float]) -> float | None:
    positives = sum(labels)
    negatives = len(labels) - positives
    if positives == 0 or negatives == 0:
        return None
    ranks = [0.0] * len(scores)
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        average = (i + 1 + j + 1) / 2
        for k in range(i, j + 1):
            ranks[order[k]] = average
        i = j + 1
    rank_sum = sum(ranks[i] for i, y in enumerate(labels) if y)
    return float((rank_sum - positives * (positives + 1) / 2) / (positives * negatives))


def _summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    labels = [i['y'] for i in items]
    actions = Counter(i['action'] for i in items)
    text = [i['p_text'] for i in items]
    decision = [i['fused'] if i['p_risk'] is not None else i['p_text'] for i in items]
    risk = [i for i in items if i['p_risk'] is not None]
    return dict(
        n=len(items), spam=sum(labels), legit=len(items) - sum(labels),
        action_counts=dict(actions),
        model_candidate_ban=_confusion(labels, [i['action'] == 'ban' for i in items]),
        model_candidate_review=_confusion(labels, [i['action'] in ('ban', 'review') for i in items]),
        ap=dict(text=_ap(labels, text), risk=_ap([i['y'] for i in risk], [i['p_risk'] for i in risk]),
                decision=_ap(labels, decision)),
        auc=dict(text=_auc(labels, text), risk=_auc([i['y'] for i in risk], [i['p_risk'] for i in risk]),
                 decision=_auc(labels, decision)),
        live_ban_evaluated=False,
        join_known=False,
        membership_known=False,
    )


def _replay(samples: list[tuple[dict[str, Any], dict[str, Any], str, int]],
            model_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    from bot.spam_detector.models import Detector
    detector = Detector(model_dir)
    items = []
    for row, features, split, y in samples:
        prior = features.get('prior_messages')
        decision = detector.decide(row.get('text') or '', features)
        items.append(dict(split=split, y=y, action=decision.action, p_text=float(decision.p_text),
                          p_risk=None if decision.p_risk is None else float(decision.p_risk),
                          fused=float(decision.fused),
                          history_known=prior is not None and prior > 0,
                          cold_start=prior == 0))
    live = set(text_features('', None)) | set(history_features(None, None, datetime(2026, 1, 1)))
    live |= {'template_24h', 'template_authors_24h', 'exact_24h', 'exact_authors_24h'}
    missing = [name for name in detector.risk_model.features
               if name not in live and name not in ('history_known', 'cold_start')]
    return items, missing


def build(dataset_path: Path, eval_path: Path) -> list[tuple[dict[str, Any], dict[str, Any], str, int]]:
    rows = [json.loads(line) for line in dataset_path.open()]
    eval_splits = {}
    for line in eval_path.open():
        row = json.loads(line)
        if row.get('source') == 'vldc':
            eval_splits[int(row['id'])] = row['split']
    return _prepare(rows, eval_splits)


def self_check() -> None:
    base = datetime(2026, 1, 1, 12, 0, 0)
    minute = timedelta(minutes=1)
    hour = timedelta(hours=1)
    rows = [
        dict(id=1, kind='text', date_local=base.isoformat(), author_hint='a', label='legit',
             text='привет https://x.test', is_reply=False, reply_to=None, forwarded=True,
             has_media=False, media_types=[]),
        dict(id=2, kind='text', date_local=(base + 10 * minute).isoformat(), author_hint='a',
             label='spam', text='спам', is_reply=False, reply_to=None, forwarded=False,
             has_media=False, media_types=[]),
        dict(id=3, kind='no_text', date_local=(base + 15 * minute).isoformat(), author_hint='b',
             label='legit', text='', is_reply=False, reply_to=None, forwarded=False,
             has_media=True, media_types=['photo']),
        dict(id=4, kind='text', date_local=(base + 20 * minute).isoformat(), author_hint='b',
             label='legit', text='ответ', is_reply=True, reply_to=1, forwarded=False,
             has_media=False, media_types=[]),
        dict(id=5, kind='text', date_local=(base + 2 * hour).isoformat(), author_hint='a',
             label='legit', text='ещё', is_reply=False, reply_to=None, forwarded=False,
             has_media=False, media_types=[]),
        dict(id=6, kind='text', date_local=(base + 2 * hour + timedelta(seconds=1)).isoformat(),
             author_hint='b', label='legit', text='/start', is_reply=False, reply_to=None,
             forwarded=False, has_media=False, media_types=[]),
        dict(id=7, kind='text', date_local=(base + 3 * hour).isoformat(), author_hint='c',
             label='legit', text='первое', is_reply=False, reply_to=None, forwarded=False,
             has_media=False, media_types=[]),
        dict(id=8, kind='text', date_local=(base + 4 * hour).isoformat(), author_hint='a',
             label='legit', text='сам', is_reply=True, reply_to=1, forwarded=False,
             has_media=False, media_types=[]),
        dict(id=9, kind='text', date_local=(base + 30 * minute).isoformat(), author_hint='b',
             label='legit', text='привет https://x.test', is_reply=False, reply_to=None,
             forwarded=False, has_media=False, media_types=[]),
    ]
    samples = _prepare(rows, {row['id']: 'test' for row in rows})
    by_id = {row['id']: features for row, features, _, _ in samples}
    assert len(samples) == 7 and 3 not in by_id and 6 not in by_id
    assert by_id[9]['template_24h'] == 1 and by_id[9]['template_authors_24h'] == 1
    assert by_id[9]['exact_24h'] == 1 and by_id[9]['exact_authors_24h'] == 1
    assert by_id[2]['template_24h'] == 0
    assert by_id[1]['link_count'] == 1 and by_id[1]['forwarded'] == 1
    assert by_id[2]['prior_messages'] == 1 and by_id[2]['prior_hour_messages'] == 1
    assert by_id[2]['prior_link_messages'] == 1 and by_id[2]['prior_gap_h'] == 10 / 60
    assert by_id[4]['prior_messages'] == 1 and by_id[4]['prior_media_messages'] == 1
    assert by_id[4]['prior_replies_received'] == 0 and by_id[4]['reply_same_author'] == 0
    assert by_id[5]['prior_messages'] == 2 and by_id[5]['prior_hour_messages'] == 0
    assert by_id[5]['prior_replies_received'] == 1
    assert by_id[7]['prior_messages'] == 0 and by_id[7]['prior_age_h'] is None
    assert by_id[8]['prior_messages'] == 3 and by_id[8]['reply_same_author'] == 1
    assert by_id[8]['prior_replies_received'] == 1
    for features in by_id.values():
        assert features['prior_spam_messages'] is None
        assert features['prior_legit_messages'] is None
        assert features['seconds_since_join'] is None
        assert features['messages_since_join'] == features['prior_messages']
    items = [
        dict(y=1, action='ban', p_text=.9, p_risk=.8, fused=.95),
        dict(y=0, action='allow', p_text=.1, p_risk=.1, fused=.2),
        dict(y=1, action='review', p_text=.8, p_risk=.7, fused=.9),
        dict(y=0, action='review', p_text=.3, p_risk=.2, fused=.4),
    ]
    summary = _summary(items)
    assert summary['model_candidate_ban']['fp'] == 0
    assert summary['model_candidate_ban']['tp'] == 1
    assert summary['model_candidate_review']['fp'] == 1
    assert summary['model_candidate_review']['tp'] == 2
    assert summary['ap']['text'] == 1.0 and summary['auc']['text'] == 1.0
    assert summary['live_ban_evaluated'] is False


def main() -> None:
    self_check()
    parser = argparse.ArgumentParser()
    parser.add_argument('--model-dir', type=Path, default=Path(__file__).resolve().parents[1] / 'models')
    parser.add_argument('--eval', type=Path)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--scores-out', type=Path)
    args = parser.parse_args()
    root = data_dir()
    dataset = root / 'vldc-local/dataset_final.jsonl'
    eval_path = args.eval or root / 'combined/text_eval.jsonl'
    for path in (dataset, eval_path, args.model_dir):
        if not path.exists():
            raise SystemExit(f'missing replay input: {path}')
    samples = build(dataset, eval_path)
    items, missing = _replay(samples, args.model_dir)
    result = dict(
        dataset=str(dataset), eval=str(eval_path), model_dir=str(args.model_dir),
        methodology=[
            'point-in-time history from archived nonservice human originals, including media-only; commands are ignored like the bot',
            'stats before each message: messages, first/last seen, rolling hour >= now-3600, link/media/reply counts, replies received',
            'prior_spam_messages and prior_legit_messages are None: no oracle labels or predicted verdict feedback',
            'text_features(text, message) with SimpleNamespace; no Telegram entities, so URL/mention regex fallback',
            'shipped risk model with live history and 24h template/exact campaign counters; only text-bearing messages are scored',
            'join date and membership are unknown: output is model candidates, not live ban eligibility or live ban FPR',
            'test/cal/check split is combined/text_eval.jsonl; labels are evaluation-only',
        ],
        risk_features_missing=missing,
        risk_features_null=['prior_spam_messages', 'prior_legit_messages'],
        splits={split: _summary([i for i in items if i['split'] == split])
                for split in ('cal', 'check', 'test') if any(i['split'] == split for i in items)},
    )
    out = args.out or root / 'combined/replay_heldout.json'
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    if args.scores_out:
        args.scores_out.write_text(''.join(json.dumps(i, ensure_ascii=False) + '\n' for i in items))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
