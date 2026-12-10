# Runtime model files

| file | purpose |
|---|---|
| `model.int8.onnx` | ruBERT-tiny2 spam text classifier, int8, 27.9 MB |
| `tokenizer.json` | matching tokenizer |
| `risk_model.joblib` | HistGradientBoosting behaviour model |
| `risk_features.json` | feature order for the risk model |
| `runtime_policy.json` | thresholds/coefficients calibrated on int8 scores |

The float `policy.json` from the training run is not shipped: the runtime reads `runtime_policy.json`.

## Operating point

Int8 calibration on 84,766 scored VLDC rows (720 spam, 84,046 legit):

- `p_text >= 0.993986`
- `p_risk >= 0.603674`
- fused `>= 0.9999213`
- cold start / no history: text-only `p_text >= 0.993986`
- review band: fused `>= 0.963051` or text `>= 0.667178`

Result: **0 false positives** on those 84,766 rows; 22/720 spam caught. Held-out test: 0 FP / 2 TP on 12,693 rows. The labels are Jev-assisted; this is empirical, not a future guarantee.

## CPU

Measured on this machine with `SPAM_ORT_THREADS=1` (`python -m spam_detector.bench`, full `Detector.decide`):

- model + tokenizer + risk + policy load: 0.90 s
- text + risk + policy: median 10.7 ms, p95 29.5 ms, max 84.1 ms
- process peak RSS: 244 MB

A 1 vCPU / 512 MB VPS is enough. Use `SPAM_ORT_THREADS=1`; do not install Torch/Transformers in the bot image.
