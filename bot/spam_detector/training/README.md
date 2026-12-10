# Training pipeline

Research code, excluded from bot lint. Runtime uses only the int8 ONNX model and the
risk/policy artifacts copied into `spam_detector/models/`.

## Inputs

`SPAM_DATA_DIR` is required. There is no `/tmp` or relative scratch default. The
private directory contains:

```
ChatExport_.../                   # Telegram Desktop HTML export, private
big100k.jsonl                     # teacher labels
big100k-student/                  # HF initial checkpoint + tokenizer
tg.parquet                        # alt-gnome
hamkercat-eval.parquet
antispam-eval.parquet
```

`SPAM_INIT_CHECKPOINT` overrides the initial checkpoint directory
(default `$SPAM_DATA_DIR/big100k-student`). The raw export, `vldc-local/` and all
derived files are private: do not commit them.

## Reproduce

Run from this directory; every stage reads/writes inside `$SPAM_DATA_DIR`.

```bash
export SPAM_DATA_DIR=/path/to/spam-model
export SPAM_INIT_CHECKPOINT=/path/to/big100k-student   # optional

python vldc_dataset.py --source "/path/to/ChatExport_..." --out "$SPAM_DATA_DIR/vldc-local"
python vldc_jev.py                 # Jev first/second labels; network + cache
python vldc_review.py              # third review; network + cache
python vldc_postreview.py          # dataset_final.jsonl
python vldc_profile.py --labels "$SPAM_DATA_DIR/vldc-local/dataset_final.jsonl" \
                       --output "$SPAM_DATA_DIR/vldc-local/profile_final.jsonl"
python combined_build.py           # leakage-audited text_train/text_eval
python combined_train_text.py      # ruBERT-tiny2, 2 epochs
python combined_train_risk.py      # HGB on profile_final
python combined_policy.py          # float fusion; policy_model.joblib
python combined_score_train.py     # all-VLDC float scores; all_vldc_scores.jsonl
python export_onnx.py              # int8 ONNX + text_int8_scores.jsonl + parity
python calibrate_runtime_policy.py # int8 thresholds; runtime_policy.json
python replay_heldout.py           # offline replay; no network
```

Optional profile diagnostic (before postreview, or against reviewed labels):

```bash
python vldc_profile.py --labels "$SPAM_DATA_DIR/vldc-local/dataset_reviewed.jsonl" \
                       --output "$SPAM_DATA_DIR/vldc-local/profile.jsonl"
python vldc_profile_eval.py
```

`combined_score_train.py` must run after `combined_policy.py`: it uses the fitted
`policy_model.joblib`. `calibrate_runtime_policy.py` consumes the float split/y
rows, the int8 text scores from `export_onnx.py`, and the risk scores from
`combined_train_risk.py` / `combined_score_train.py`.

## Derived artifacts

```
vldc-local/rows.jsonl
vldc-local/dataset.jsonl
vldc-local/dataset_reviewed.jsonl
vldc-local/dataset_final.jsonl
vldc-local/profile.jsonl
vldc-local/profile_final.jsonl

combined/build.json
combined/text_train.jsonl
combined/text_eval.jsonl
combined/text_model/
combined/text_scores.jsonl
combined/text_train_scores.jsonl
combined/text_metrics.json
combined/risk_model.joblib
combined/risk_features.json
combined/risk_scores.jsonl
combined/risk_train_scores.jsonl
combined/risk_metrics.json
combined/policy_model.joblib
combined/policy.json
combined/policy_scores.jsonl
combined/all_vldc_scores.jsonl
combined/all_vldc_policy.json
combined/text_model_onnx/model.fp32.onnx
combined/text_model_onnx/model.int8.onnx
combined/text_int8_scores.jsonl
combined/text_int8_parity.json
combined/runtime_policy.json
combined/replay_heldout.json
```

## Install runtime artifacts

The runtime never reads `$SPAM_DATA_DIR` or `combined/`; copy the five shipped
files explicitly:

```bash
cp "$SPAM_DATA_DIR/combined/text_model_onnx/model.int8.onnx" ../models/model.int8.onnx
cp "$SPAM_DATA_DIR/combined/text_model/tokenizer.json"      ../models/tokenizer.json
cp "$SPAM_DATA_DIR/combined/risk_model.joblib"              ../models/risk_model.joblib
cp "$SPAM_DATA_DIR/combined/risk_features.json"             ../models/risk_features.json
cp "$SPAM_DATA_DIR/combined/runtime_policy.json"            ../models/runtime_policy.json
```

## Held-out replay

`replay_heldout.py` runs the shipped int8 `Detector` offline on the held-out
`combined/text_eval.jsonl` rows. It rebuilds point-in-time history from every
archived nonservice human original, including media-only messages. Commands are
ignored exactly like the bot, and only text-bearing rows are scored:

- `messages`, `first_seen`, `last_seen`, rolling `hour_messages` (`>= now-3600`,
  equal timestamps ordered by message id), link/media/reply counts and
  `replies_received` are computed before the current message.
- `prior_spam_messages` and `prior_legit_messages` are `None`: no oracle labels and
  no predicted-verdict feedback enter the features.
- Text features come from the public `text_features(text, message)` with a
  `SimpleNamespace` carrying only archived fields; without Telegram entities it
  falls back to URL/mention regexes. Unrepresentable archived media classes fall
  back to the archived `has_media`/`media_types` counts.
- The risk model is the shipped joblib. The 24h `template_*` / `exact_*` campaign
  counters are rebuilt with the same normalization the runtime uses.
- Join date and membership are unknown in the archive. The replay therefore
  reports **model candidates** (`ban`/`review`/`allow`), never live ban
  eligibility or a live ban FPR.
- Metrics are emitted for cal/check/test from the frozen split; thresholds are not
  tuned on the test split.

The shipped thresholds were fitted on the offline risk distribution, which still
had label-derived prior counts. To recalibrate on the live feature contract:

```bash
python replay_heldout.py --scores-out "$SPAM_DATA_DIR/combined/replay_scores.jsonl"
python calibrate_runtime_policy.py --replay "$SPAM_DATA_DIR/combined/replay_scores.jsonl"
# review combined/runtime_policy_live.json, then copy it over models/runtime_policy.json
```

`--replay` keeps the shipped fusion coefficients and only re-derives thresholds
on cal, reporting check/test. Do this before enabling real bans.

No network is used by replay. `vldc_jev.py` and `vldc_review.py` are the only
network stages.

## Notes

- VLDC split is temporal: 70/10/5/15 train/cal/check/test.
- Evaluation text is excluded from every training source by normalized-text
  deduplication.
- `MODEL_CARD.md` has the full model card and limitations.
- Zero FP is empirical on the target-group labels; it is not a mathematical
  guarantee for future messages.
