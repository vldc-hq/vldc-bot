"""Tiny CPU benchmark for the full detector; safe to run on a VPS."""

import resource
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from .features import text_features
from .models import Detector
from .settings import MODEL_DIR

TEXTS = [
    "привет, как дела?",
    "Срочно! Заработок от 5000$ в день, пиши в личку @manager",
    "кто-нибудь знает хороший курс по Go?",
    "куплю крипту дешево",
]


def _features(text: str, prior_messages: int) -> dict[str, Any]:
    row: dict[str, Any] = text_features(text)
    row.update(
        {
            "prior_messages": prior_messages,
            "prior_age_h": 72.0 if prior_messages else None,
            "prior_gap_h": 1.0 if prior_messages else None,
            "prior_hour_messages": 1.0 if prior_messages else 0.0,
            "prior_link_messages": 0.0,
            "prior_media_messages": 0.0,
            "prior_reply_messages": 0.0,
            "prior_spam_messages": 0.0,
            "prior_legit_messages": 0.0,
            "prior_replies_received": 0.0,
            "seconds_since_join": 86400.0 if prior_messages else None,
            "messages_since_join": float(prior_messages),
        }
    )
    return row


def _peak_rss_mb() -> float:
    """Peak resident memory in MiB, with the units actually reported by the OS."""
    if sys.platform == "darwin":
        # macOS reports ru_maxrss in bytes.
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    status = Path("/proc/self/status")
    if status.exists():
        for line in status.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmHWM:"):
                return float(line.split()[1]) / 1024
    # Linux/BSD report ru_maxrss in KiB.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def main() -> None:
    started = time.perf_counter()
    detector = Detector()
    load = time.perf_counter() - started

    cases = [
        (text, _features(text, 0 if index % 2 == 0 else 40))
        for index, text in enumerate(TEXTS * 10)
    ]
    latencies: list[float] = []
    for text, features in cases:
        started = time.perf_counter()
        detector.decide(text, features)
        latencies.append((time.perf_counter() - started) * 1000)

    onnx_mb = (MODEL_DIR / "model.int8.onnx").stat().st_size / (1024 * 1024)
    ordered = sorted(latencies)
    print(f"load_s={load:.3f}")
    print(f"decide_ms_median={statistics.median(latencies):.2f}")
    print(
        f"decide_ms_p95={ordered[min(int(len(ordered) * .95), len(ordered) - 1)]:.2f}"
    )
    print(f"decide_ms_max={max(latencies):.2f}")
    print(f"peak_rss_mb={_peak_rss_mb():.1f}")
    print(f"onnx_mb={onnx_mb:.1f}")


if __name__ == "__main__":
    main()
