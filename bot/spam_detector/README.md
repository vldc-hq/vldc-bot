# Spam detector

Local CPU spam check for the VLDC bot, with a Jev choice-model fallback.

## Behaviour

- Only the configured `CHAT_ID` is moderated. With `CHAT_ID` unset the detector does nothing (fail closed).
- Every new text/caption message is scored; media-only messages are recorded for history but not scored. Commands, bots and edited messages are skipped. An edit is not a new message and must not change history counters.
- Joins are recorded from `ChatMemberHandler` and `NEW_CHAT_MEMBERS`. A rejoin resets the window; an unknown join date is treated as shadow.
- A member whose newest verified join is younger than `SPAM_SHADOW_DAYS` (default 30) is in **shadow mode**. A ban decision writes `Бан @username` and does **not** ban.
- After shadow, a real ban runs only when all hold: the flag is ON, the decision comes from the local model, and the join date is verified. With the flag OFF the bot still reports `Бан @username`.
- The Jev fallback and `SPAM_DETECTOR_MODE=jev` may report a ban; they never execute one.

State per user and chat lives in SQLite:

- `spam_members`: newest verified join date (user-level; the bot moderates one chat).
- `spam_events`: first observed copy of each message with point-in-time link/media/reply flags.
- `spam_templates`: 24-hour template/exact-text campaign counters with distinct authors.
- `spam_settings`: persisted mode and real-ban flag.

The live risk vector is built from `spam_events` before the current message is appended, so it never contains the message being classified, model verdicts, or labels. `prior_spam_messages` and `prior_legit_messages` are `None`; the risk model receives NaN there (honest unknown, not zero).

## Commands

Admin-only switches (`ChatCommandHandler(require_admin=True)`):

| command | effect |
|---|---|
| `/spam_detector` | show mode, real-ban flag, shadow days |
| `/spam_detector_model` | use the local ONNX model |
| `/spam_detector_jev` | use Jev directly |
| `/spam_detector_off` | disable checks |
| `/spam_ban` | alias for status |
| `/spam_ban_on` | enable real bans |
| `/spam_ban_off` | disable real bans |

The flags persist in SQLite, so a restart does not silently re-enable bans. Commands are registered before the catch-all message handler: PTB runs only the first matching handler per group.

## Fallback

`SPAM_DETECTOR_MODE=model` (default) uses the local model. If loading or inference fails, the detector asks **Jev choice** at `https://api.typesafe.ai/v1/systemone` using `TYPESAFE_API_KEY` from the environment. `SPAM_DETECTOR_MODE=jev` skips the local model. `off` disables checks. If Jev is unavailable too, the message is allowed (fail open) and the error is logged.

Jev receives only redacted text (bounded to 2000 chars): URLs including `t.me`, emails, handles and phone numbers are masked; no name or username is sent. Its answer is a verdict, not a probability, so `Decision.confidence` is `0.0` and the source is marked in `reasons`.

## CPU / small VPS

Runtime dependencies are `onnxruntime`, `tokenizers`, `scikit-learn`, `joblib`, `numpy`. Torch/Transformers are training-only. With `SPAM_ORT_THREADS=1` on Apple arm64, full `Detector.decide` (text + risk + policy):

| metric | value |
|---|---|
| model load | 0.90 s |
| decide median | 10.7 ms |
| decide p95 | 29.5 ms |
| decide max | 84.1 ms |
| peak RSS | 244 MB |
| int8 ONNX | 27.9 MB |

The model is int8 ONNX. Load and inference run on one dedicated worker thread; a cancelled request never starts a second load or overlaps native inference, so a burst of updates cannot multiply RSS.

## Files

```
spam_detector/
  models/          int8 ONNX, tokenizer, risk model, runtime policy
  training/        research pipeline, replay, model card (not used at runtime)
  settings.py      env defaults, modes, shadow rule
  features.py      message-shape, campaign and point-in-time history features
  models.py        ONNX/risk loaders, sync Detector, async LocalScorer
  policy.py        pure-Python ban/review policy
  jev.py           redacting Jev choice fallback
  bench.py         full-decision CPU benchmark
```

## Tests

```bash
PYTHONPATH=./bot pytest -q bot/tests/spam_detector_test.py
PYTHONPATH=./bot pytest -q bot/tests/spam_dispatch_test.py
PYTHONPATH=./bot pytest -q bot/tests
```

The suite includes unit, integration and Hypothesis property tests for the policy, features, shadow rule, mode switches, Jev safety, chat isolation, join tracking, event history, campaign counters and single model load.

## Limits

- The 0-FP threshold is empirical on Jev-assisted VLDC labels; it is not a guarantee for future messages.
- Media-only messages are not scored by the text model.
- Edited messages are not re-checked; an attacker can edit a harmless message into spam after it was allowed.
- Offline evaluation is only as deployable as the replay in `training/`; it rebuilds history from observed events and feeds no labels to the risk model.
- The shipped thresholds were fitted on the offline risk distribution, which still had label-derived prior counts. Recalibrate from `replay_heldout.py --scores-out` before enabling real bans; see `training/README.md`.
- The first model load happens on the first message. Keep a review/shadow window after deployment.
