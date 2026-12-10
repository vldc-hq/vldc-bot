# Combined spam decision: text + behaviour

Two signals, one policy:

- **Text** — ruBERT-tiny2 fine-tuned on every labeled source. Output `p_text`.
- **Behaviour risk** — HistGradientBoosting on point-in-time VLDC features. Output `p_risk`.
- **Policy** — logistic fusion on calibration, then a strict ban/review rule. Output `action`, `confidence`.

## Training corpus

`combined_build.py`, leakage-audited:

| source | train rows |
|---|---:|
| VLDC strong only | 59,965 |
| teacher / big100k | 69,745 |
| alt_gnome | 14,143 |
| hamkercat | 13,829 |
| antispam | 42,702 |
| **total** | **200,384** |

86,635 evaluation rows. Normalized duplicates are removed; any text in any evaluation split is excluded from training. VLDC uses a temporal 70/10/5/15 train/cal/check/test split.

## Text model

`text_model/` — ruBERT-tiny2 initialised from `big100k-student`, 2 epochs, max 192 tokens, batch 128, `pos_weight=2`.

Float model VLDC test: **AP 0.357, AUC 0.965**. At the float calibration threshold `p_text >= 0.994116`: 3 FP / 7 TP. The shipped int8 text-only test AP is **0.3529** (`runtime_policy.json:text_test_ap`); the int8 policy text gate is `0.993986`.

Per-source test at the float threshold:

| source | recall | FP | AP |
|---|---:|---:|---:|
| teacher | 0.607 | 6 | 0.935 |
| alt_gnome | 0.922 | 0 | 0.999 |
| hamkercat | 0.463 | 2 | 0.977 |
| antispam | 0.673 | 13 | 0.986 |

## Risk model

`risk_model.joblib` — 29 point-in-time features, HGB 300 iters. Trained on 59,965 VLDC rows, calibrated/checked/tested temporally.

| split | rows | spam | AP | AUC |
|---|---:|---:|---:|---:|
| cal | 8,038 | 89 | 0.411 | 0.874 |
| check | 4,070 | 36 | 0.101 | 0.868 |
| test | 12,693 | 76 | 0.234 | 0.840 |

At the calibration zero-FP threshold `p_risk >= 0.603674`: test 4 FP / 6 TP. Risk alone is not zero-FP either.

Top permutation importance (AP): `text_len` .105, `prior_reply_messages` .083, `prior_link_messages` .068, `prior_gap_h` .066, `link_count` .043, `reply_same_author` .043, `uppercase_ratio` .028, `is_reply` .028, `prior_legit_messages` .025, `newline_count` .020.

`text_len` is a message-shape feature, not the transformer's semantics. The shipped model saw `template_*` / `exact_*` campaign counts and prior verdict counts during training. Live inference reconstructs the campaign counts from the message log, but has no prior spam/legit verdicts: `prior_spam_messages` and `prior_legit_messages` are `None`. `replay_heldout.py` rebuilds the same live vector, so its risk scores are not the same operating point as the training card.

## Fusion and policy

`policy_model.joblib` — logistic on `[logit(p_text), logit(p_risk), history_known, cold_start]`. The shipped int8 runtime coefficients are in `spam_detector/models/runtime_policy.json`:

| term | coefficient |
|---|---:|
| logit text | 0.7303 |
| logit risk | 0.5427 |
| history_known | −1.6159 |
| cold_start | 0.0000 |
| intercept | 6.1594 |

Thresholds selected on VLDC calibration, then recalibrated on int8 text scores:

| gate | value |
|---|---:|
| `p_text` | 0.993986 |
| `p_risk` | 0.603674 |
| fused | 0.999921 |
| review fused | 0.963051 |
| review text | 0.667178 |
| text solo | 0.993986 |

Ban = all three gates (or `p_text >= tau_text_solo` when history is missing). Review = fused/review-text band. `spam_detector/policy.py` implements this; `spam_detector/models.py:Detector` wires the int8 text model, risk model and policy.

## Results

Shipped int8 policy on VLDC (from `runtime_policy.json`):

| split | rows | spam | FP | TP | FN | recall | precision |
|---|---:|---:|---:|---:|---:|---:|---:|
| cal | 8,038 | 89 | 0 | 3 | 86 | 0.0337 | 1.000 |
| check | 4,070 | 36 | 0 | 1 | 35 | 0.0278 | 1.000 |
| test | 12,693 | 76 | 0 | 2 | 74 | 0.0263 | 1.000 |
| all scored | 84,766 | 720 | 0 | 22 | 698 | 0.0306 | 1.000 |

Review candidate counts are not stored in the runtime artifact; run `replay_heldout.py` for point-in-time candidate counts. The conservative ban is intentional: auto-ban only the ultra-high-confidence tail, and keep review/shadow windows for the rest.

## Held-out replay

`replay_heldout.py` runs the shipped int8 `Detector` on the frozen held-out rows in `combined/text_eval.jsonl`, with point-in-time history rebuilt from archived nonservice human originals. It sets `prior_spam_messages` and `prior_legit_messages` to `None`, uses the public `text_features`/`history_features` contract, and rebuilds the 24h template/exact campaign counters with the runtime normalization.

Join dates and membership are unknown in the export. Replay output is therefore model candidates only; it does **not** claim live ban eligibility or a live ban FPR. The only network stages are the Jev labeling scripts; replay is local.

The shipped thresholds were fitted on the offline risk distribution, which still had label-derived prior counts. Before enabling real bans, run `replay_heldout.py --scores-out ...` and then `calibrate_runtime_policy.py --replay ...`: the latter keeps the shipped fusion coefficients and recalibrates thresholds on the live feature contract. Review check/test before copying `runtime_policy_live.json` over the shipped policy.

## Zero-FP caveat

Zero FP is empirical on the 84,766 scored VLDC labels. It is not a mathematical guarantee for future messages, and the labels are Jev-assisted, not human ground truth. If a future message is a novel hard negative, the policy can still ban it; keep a review/shadow window.

## Usage

```bash
PYTHONPATH=bot python -c "from spam_detector.models import Detector; print(Detector().decide('...', {'prior_messages': 3, 'prior_link_messages': 0}))"
```

`features` are the point-in-time fields from `spam_detector/features.py`; missing history produces a text-only decision. The result is a `Decision` with `action`, `confidence`, `p_text`, `p_risk`, `fused`, `reasons`.
