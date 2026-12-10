# pyright: basic
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

Action = Literal["allow", "review", "ban"]


def _sigmoid(value: float) -> float:
    if value >= 0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


def _logit(probability: float) -> float:
    p = min(max(float(probability), 1e-6), 1.0 - 1e-6)
    return math.log(p / (1.0 - p))


def _model_score(value: Any, default: Optional[float]) -> Optional[float]:
    """A valid model score, or `default` for malformed input.

    Nothing outside [0, 1] or non-finite may reach a threshold comparison.
    """
    try:
        score = float(value)
    except TypeError, ValueError:
        return default
    if not math.isfinite(score) or not 0.0 <= score <= 1.0:
        return default
    return score


@dataclass(frozen=True)
class Decision:
    """`confidence` is the model score behind the action, not a calibrated probability."""

    action: Action
    confidence: float
    p_text: float
    p_risk: Optional[float]
    fused: float
    reasons: tuple[str, ...] = field(default_factory=tuple)


class Policy:
    """Pure-Python mirror of the calibrated two-signal decision."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        th = data["thresholds"]
        self.text = float(th["text"])
        self.risk = float(th["risk"])
        self.ban = float(th["ban"])
        self.review = float(th["review"])
        self.review_text = float(th["review_text"])
        self.text_solo = float(th["text_solo"])
        self.coef = [float(x) for x in data["coef"][0]]
        self.intercept = float(data["intercept"][0])

    @classmethod
    def from_file(cls, path: Path) -> "Policy":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def fuse(
        self,
        p_text: float,
        p_risk: Optional[float],
        history_known: bool,
        cold_start: bool,
    ) -> float:
        text = _model_score(p_text, 0.0)
        assert text is not None
        risk = None if p_risk is None else _model_score(p_risk, None)
        risk = 0.5 if risk is None else risk
        return _sigmoid(
            self.intercept
            + self.coef[0] * _logit(text)
            + self.coef[1] * _logit(risk)
            + self.coef[2] * float(history_known)
            + self.coef[3] * float(cold_start)
        )

    def decide(
        self,
        p_text: float,
        p_risk: Optional[float],
        *,
        history_known: bool,
        cold_start: bool,
    ) -> Decision:
        # Malformed scores fall back to the allow side, never to ban/review.
        safe_text = _model_score(p_text, 0.0)
        assert safe_text is not None
        p_text = safe_text
        p_risk = None if p_risk is None else _model_score(p_risk, None)
        fused = self.fuse(p_text, p_risk, history_known, cold_start)
        no_risk = cold_start or not history_known or p_risk is None
        if no_risk:
            ban = p_text >= self.text_solo
            review = p_text >= self.review_text
        else:
            assert p_risk is not None
            ban = fused >= self.ban and p_text >= self.text and p_risk >= self.risk
            review = fused >= self.review or p_text >= self.review_text
        reasons: list[str] = []
        if p_text >= self.text:
            reasons.append("text_high")
        if p_risk is not None and p_risk >= self.risk:
            reasons.append("risk_high")
        if fused >= self.ban:
            reasons.append("fused_high")
        if not history_known:
            reasons.append("no_history")
        if cold_start:
            reasons.append("cold_start")
        if not reasons:
            reasons.append("below_thresholds")
        action: Action = "ban" if ban else "review" if review else "allow"
        # The model score behind the action, not a calibrated probability.
        confidence = fused if history_known and p_risk is not None else p_text
        return Decision(action, confidence, p_text, p_risk, fused, tuple(reasons))
