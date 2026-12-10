# pyright: basic
# pylint: disable=import-outside-toplevel
import asyncio
import concurrent.futures
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

from .policy import Decision, Policy
from .settings import MODEL_DIR

logger = logging.getLogger(__name__)
# Trained and exported at exactly this length (training/export_onnx.py).
MAX_TOKENS = 192
try:
    ORT_THREADS = max(1, int(os.getenv("SPAM_ORT_THREADS", "1")))
except ValueError:
    ORT_THREADS = 1


def _valid_probability(value: float) -> bool:
    return math.isfinite(value) and 0.0 <= value <= 1.0


class ModelUnavailable(RuntimeError):
    """The local model could not be loaded or scored."""


class TextModel:
    def __init__(self, model_dir: Optional[Path] = None) -> None:
        model_dir = Path(model_dir or MODEL_DIR)
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as err:  # pragma: no cover - dependency setup
            raise ModelUnavailable(f"text runtime is missing: {err}") from err
        onnx_path = model_dir / "model.int8.onnx"
        tokenizer_path = model_dir / "tokenizer.json"
        if not onnx_path.exists() or not tokenizer_path.exists():
            raise ModelUnavailable(f"text model files are missing in {model_dir}")
        options = ort.SessionOptions()
        options.intra_op_num_threads = ORT_THREADS
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        try:
            self.session = ort.InferenceSession(
                str(onnx_path), sess_options=options, providers=["CPUExecutionProvider"]
            )
        except Exception as err:  # pragma: no cover - corrupt model
            raise ModelUnavailable(f"can't load onnx model: {err}") from err
        self.tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self.tokenizer.enable_truncation(max_length=MAX_TOKENS)
        self.tokenizer.enable_padding(length=MAX_TOKENS, pad_id=0, pad_token="[PAD]")
        self._lock = threading.Lock()

    def score(self, text: str) -> float:
        text = (text or "").strip()
        if not text:
            return 0.0
        try:
            with self._lock:
                encoding = self.tokenizer.encode(text)
                import numpy as np

                raw = self.session.run(
                    ["logits"],
                    {
                        "input_ids": np.asarray([encoding.ids], dtype=np.int64),
                        "attention_mask": np.asarray(
                            [encoding.attention_mask], dtype=np.int64
                        ),
                    },
                )[0]
                value = float(np.asarray(raw).reshape(-1)[0])
                probability = float(1.0 / (1.0 + np.exp(-value)))
        except Exception as err:  # pragma: no cover - runtime failure
            raise ModelUnavailable(f"text inference failed: {err}") from err
        if not _valid_probability(probability):
            # A malformed score must never reach the ban/review policy.
            raise ModelUnavailable(f"text model returned invalid score {probability!r}")
        return probability


class RiskModel:
    def __init__(self, model_dir: Optional[Path] = None) -> None:
        model_dir = Path(model_dir or MODEL_DIR)
        try:
            import joblib
        except ImportError as err:  # pragma: no cover
            raise ModelUnavailable(f"joblib is missing: {err}") from err
        path = model_dir / "risk_model.joblib"
        if not path.exists():
            raise ModelUnavailable(f"risk model is missing: {path}")
        try:
            payload = joblib.load(path)
            self.model = payload["model"]
            self.features = list(payload["features"])
        except Exception as err:  # pragma: no cover
            raise ModelUnavailable(f"can't load risk model: {err}") from err

    def score(self, features: Mapping[str, Any]) -> float:
        import numpy as np

        row = []
        has_history = features.get("prior_messages") is not None
        cold = bool(features.get("prior_messages") == 0)
        for name in self.features:
            if name == "history_known":
                row.append(float(has_history))
            elif name == "cold_start":
                row.append(float(cold))
            else:
                value = features.get(name)
                row.append(
                    float(value)
                    if isinstance(value, (int, float, bool))
                    else float("nan")
                )
        try:
            probability = float(
                self.model.predict_proba(np.asarray([row], dtype=np.float32))[:, 1][0]
            )
        except Exception as err:  # pragma: no cover
            raise ModelUnavailable(f"risk inference failed: {err}") from err
        if not _valid_probability(probability):
            raise ModelUnavailable(f"risk model returned invalid score {probability!r}")
        return probability


class Detector:
    """Text + behaviour signals with the calibrated ban/review policy.

    Synchronous; valid for offline replay and for the single-threaded
    :class:`LocalScorer` executor.
    """

    def __init__(self, model_dir: Optional[Path] = None) -> None:
        model_dir = Path(model_dir or MODEL_DIR)
        self.text_model = TextModel(model_dir)
        self.risk_model = RiskModel(model_dir)
        self.policy = Policy.from_file(model_dir / "runtime_policy.json")

    def decide(self, text: str, features: Mapping[str, Any]) -> Decision:
        p_text = self.text_model.score(text)
        prior = features.get("prior_messages")
        history_known = prior is not None and prior > 0
        p_risk = self.risk_model.score(features) if history_known else None
        cold_start = bool(prior == 0)
        return self.policy.decide(
            p_text, p_risk, history_known=history_known, cold_start=cold_start
        )


class LocalScorer:
    """Async facade over :class:`Detector` for the live event loop.

    The model is loaded lazily, exactly once, and all native work runs on one
    dedicated worker thread. A cancelled caller therefore cannot start a second
    load: the submitted load keeps running and later callers await it. Inference
    is queued on the same single thread, so overlapping requests never reach the
    native model at the same time. Callers may cancel freely; the work finishes
    in the background.
    """

    def __init__(self, model_dir: Optional[Path] = None) -> None:
        self._model_dir = Path(model_dir or MODEL_DIR)
        self._detector: Optional[Detector] = None
        self._load: Optional[concurrent.futures.Future[Detector]] = None
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._guard = threading.Lock()

    def _pool(self) -> concurrent.futures.ThreadPoolExecutor:
        with self._guard:
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="spam-model"
                )
            return self._executor

    async def _get_detector(self) -> Detector:
        detector = self._detector
        if detector is not None:
            return detector
        pool = self._pool()
        with self._guard:
            load = self._load
            if load is None:
                load = pool.submit(Detector, self._model_dir)
                self._load = load
        try:
            detector = await asyncio.wrap_future(load)
        except asyncio.CancelledError:
            # The worker is not cancelled with the caller. Keep a running load
            # shared; drop only one that never started.
            with self._guard:
                if load.cancelled() and self._load is load:
                    self._load = None
            raise
        except Exception:
            with self._guard:
                if self._load is load:
                    self._load = None
            raise
        self._detector = detector
        with self._guard:
            if self._load is load:
                self._load = None
        return detector

    async def decide(self, text: str, features: Mapping[str, Any]) -> Decision:
        detector = await self._get_detector()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool(), detector.decide, text, features)
