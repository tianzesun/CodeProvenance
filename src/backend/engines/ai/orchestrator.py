"""AIDetectionOrchestrator

Multi-layer AI code detector orchestrator.

Current layers (code-only):
- Layer 1: Binoculars (zero-shot, high precision, low FPR)
- Layer 3: Statistical + Stylometric + Pattern signals (existing 8-signal engine)

Future layers (when data is available):
- Layer 2: Fine-tuned RoBERTa / CodeBERT classifier

The orchestrator runs all available detectors, applies calibrated weights,
and returns a unified result compatible with the existing AI detection pipeline.

This design makes it easy to later support plain-text/essay detection by
adding a TextOrchestrator or a "domain" parameter.
"""

from __future__ import annotations

import logging
import math
from typing import Any, ClassVar

from src.backend.engines.ai.binoculars_detector import (
    BinocularsDetector,
    is_calibrated,
)
from src.backend.engines.similarity.ai_detection import AIDetectionEngine

logger = logging.getLogger(__name__)

# Safe-blend defaults; runtime values come from ai_ensemble_config.yaml.
DEFAULT_ML_BLEND: dict[str, float] = {
    "ml_base_weight": 0.50,
    "ml_min_lines": 25,
    "ml_full_lines": 60,
    "disagreement_gap": 0.35,
    "disagreement_cap": 0.65,
    # Classifier-only conviction guard (enabled by default). When the
    # classifier is far above a heuristic score that carries no evidence, the
    # fused score is capped at ``classifier_only_cap`` instead of
    # ``disagreement_cap``. Measured 2026-10-18 on 174 Kaggle student
    # submissions: capped at 0.35 the medium band drops from 20.1% to 11.5%
    # (high band unchanged at 2.9%) while AI-side recall on 400 AIGCodeSet
    # files moves 6.25% -> 6.0%. A ``classifier_only_cap`` of 0 disables it.
    "corroboration_floor": 0.30,
    "classifier_only_cap": 0.35,
    # Below this many lines the detector abstains instead of scoring. Measured
    # 2026-12-08 on CoDet-M4 Python (899 files): under 15 lines the shipped
    # score ranks AI below human (AUC 0.436; heuristic 0.370), so any number
    # there misleads. 0 disables the gate.
    "min_scoring_lines": 15,
}

# ``error`` code on an abstained result; callers show the file as "not scored".
TOO_SHORT_ERROR = "too_short"


def blend_config(config: dict[str, Any] | None = None) -> dict[str, float]:
    """Merged blend configuration: shipped defaults plus operator overrides.

    One place for the merge so the orchestrator's length-gate disclosure and
    ``blend_ml_heuristic`` can never disagree about the thresholds.
    """
    return {**DEFAULT_ML_BLEND, **(config or {})}


def blend_ml_heuristic(
    ml_score: float,
    heuristic_score: float,
    line_count: int,
    config: dict[str, Any] | None = None,
) -> tuple[float, bool]:
    """Blend a trained-classifier score with the explainable heuristic score.

    The classifier's weight grows with code length because its features
    misfire on short files. When the classifier calls AI while the explainable
    signals call human (the false-positive direction), the blend is capped
    below the high-risk threshold instead of convicting on the classifier
    alone. Disagreement in the other direction is never capped — the heuristic
    fingerprints carry their own precision guards. With the classifier-only
    guard enabled (``classifier_only_cap`` > 0) an unevidenced classifier call
    is held below the medium band instead, because it cannot be corroborated.

    Returns (blended_score, disagreement_capped).
    """
    conf = blend_config(config)
    min_lines = float(conf["ml_min_lines"])
    full_lines = float(conf["ml_full_lines"])
    if line_count <= min_lines:
        length_factor = 0.2
    elif line_count >= full_lines or full_lines <= min_lines:
        # ``full_lines <= min_lines`` is a misconfiguration; the ramp below would
        # divide by zero, so treat it as "full weight above min_lines".
        length_factor = 1.0
    else:
        length_factor = 0.2 + 0.8 * (line_count - min_lines) / (full_lines - min_lines)
    weight = max(0.0, min(1.0, float(conf["ml_base_weight"]) * length_factor))
    blended = weight * ml_score + (1.0 - weight) * heuristic_score

    capped = False
    if (ml_score - heuristic_score) > float(conf["disagreement_gap"]):
        cap = float(conf["disagreement_cap"])
        only_cap = float(conf["classifier_only_cap"])
        if only_cap > 0.0 and heuristic_score < float(conf["corroboration_floor"]):
            cap = min(cap, only_cap)
        if blended > cap:
            blended = cap
            capped = True
    return blended, capped


DEFAULT_SAFEGUARDS: dict[str, float] = {
    "variance_threshold": 0.10,
    "low_confidence_floor": 0.20,
    "low_confidence_cap": 0.66,
}


def apply_fp_safeguards(
    ai_probability: float,
    confidence: float,
    signals: dict[str, float],
    config: dict[str, Any] | None = None,
) -> tuple[float, float, list[str]]:
    """False-positive safeguards for the live fusion path.

    Ported from ``false_positive_reduction.py`` (the framework path) so the
    live orchestrator gets the same protections: single-signal dominance,
    signal contradiction, and extreme signal variance reduce confidence, and a
    very low safeguarded confidence damps the score toward neutral. The
    framework's variance check could never fire (variance of [0,1] signals is
    capped at 0.25 but the threshold was 0.3); here 0.10 is used so extreme
    spread actually triggers.

    The thresholds come from the ``safeguards`` section of ai_ensemble_config.yaml
    (``config``), defaulting to the values below.

    Returns (probability, confidence, notes).
    """
    conf = {**DEFAULT_SAFEGUARDS, **(config or {})}
    variance_threshold = float(conf["variance_threshold"])
    low_floor = float(conf["low_confidence_floor"])
    low_cap = float(conf["low_confidence_cap"])
    notes: list[str] = []
    penalty = 0.0
    values = [value for value in signals.values() if isinstance(value, (int, float))]
    if len(values) >= 4:
        ai_like = sum(1 for value in values if value > 0.6)
        human_like = sum(1 for value in values if value < 0.4)
        if (ai_like == 1 and human_like >= 6) or (human_like == 1 and ai_like >= 6):
            penalty += 0.3
            notes.append("Single-signal dominance — confidence reduced")
        if any(value > 0.7 for value in values) and any(
            value < 0.3 for value in values
        ):
            penalty += 0.2
            notes.append("Signal contradiction — confidence reduced")
        mean = sum(values) / len(values)
        variance = sum((value - mean) ** 2 for value in values) / len(values)
        if variance > variance_threshold:
            penalty += 0.15
            notes.append("Extreme signal variance — confidence reduced")

    adjusted = max(0.0, min(1.0, confidence - penalty))
    if 0.4 <= ai_probability <= 0.6:
        adjusted = max(adjusted, 0.3)
    if adjusted < low_floor:
        if ai_probability >= 0.70:
            # Low-confidence calls must not land in the high band. The human
            # FP baseline showed flagged-innocent student files carried mean
            # confidence 0.06, yet the old 0.8x+0.1 damper left them at ~0.75
            # — still red. Cap them just below the high threshold instead:
            # "uncertain" must beat "confident and wrong".
            ai_probability = min(ai_probability, low_cap)
        else:
            ai_probability = ai_probability * 0.8 + 0.1
        notes.append("Low confidence — score damped toward neutral")
    return round(ai_probability, 3), round(adjusted, 3), notes


def apply_calibrator(calibrator: Any, probability: float) -> float:
    """Map a fused probability through the learned calibrator, defensively.

    Prefers ``predict_proba`` when the calibrator is a classifier (``predict`` on
    a classifier returns a hard 0/1 label, not a probability). Any failure, or a
    non-finite / out-of-range output, returns the input unchanged.
    """
    value: float | None = None
    proba = getattr(calibrator, "predict_proba", None)
    if callable(proba):
        try:
            value = float(proba([[probability]])[0][1])
        except Exception:
            value = None
    if value is None:
        try:
            value = float(calibrator.predict([probability])[0])
        except Exception:
            return probability
    if not math.isfinite(value):
        return probability
    return max(0.0, min(1.0, value))


class AIDetectionOrchestrator:
    """
    Coordinates multiple AI detection layers and produces a fused result.

    Usage:
        orchestrator = AIDetectionOrchestrator()
        result = orchestrator.analyze(code, language="python")
    """

    # Calibrated weights favoring Binoculars (Layer 1) for its published performance
    # Total weight = 1.0
    _LAYER_WEIGHTS: ClassVar[dict[str, float]] = {
        "binoculars": 0.55,  # Zero-shot SOTA (ICML 2024); dominates when available
        "pattern_library": 0.12,
        "perplexity": 0.10,
        "stylometry": 0.08,
        "burstiness": 0.06,
        "structural_entropy": 0.04,
        "vocabulary_richness": 0.03,
        "whitespace_rhythm": 0.01,
        "docstring_density": 0.01,
    }

    def __init__(self) -> None:
        self.binoculars = BinocularsDetector()
        self.legacy_engine = AIDetectionEngine()
        self._ensemble = None
        self._ensemble_attempted = False

    def _get_ensemble(self) -> Any:
        """Lazily create the tree-sitter/perplexity/ML ensemble scorer.

        Constructing it instantiates the perplexity scorer and attempts to
        load a trained classifier — both cheap no-ops when absent, so deferring
        the import keeps orchestrator construction fast.
        """
        if self._ensemble is None and not self._ensemble_attempted:
            self._ensemble_attempted = True
            try:
                from src.backend.engines.ai.ensemble import AIEnsembleScorer

                self._ensemble = AIEnsembleScorer()
            except Exception as exc:  # pragma: no cover
                logger.info("AI ensemble scorer unavailable: %s", exc)
                self._ensemble = None
        return self._ensemble

    def analyze(self, code: str, language: str = "python") -> dict[str, Any]:
        """
        Run the full multi-layer detection pipeline.

        Returns the same shape as the legacy AIDetectionEngine.analyze()
        plus an extra "layers" key for debugging / UI.
        """
        # A UTF-8 byte-order mark (Notepad and other Windows editors write one) is an
        # encoding artefact, not code, but uploads are decoded as plain "utf-8", which
        # keeps it. Left in, it moved scores on real student files by up to 0.16 and
        # across a band. Removing it shifts no line numbers.
        code = (code or "").removeprefix("﻿")
        # Same count as the blend length gate and the measurement scripts.
        line_count = len(code.splitlines())
        min_lines = int(blend_config(self._blend_config())["min_scoring_lines"])
        if not code or len(code.strip()) < 20 or line_count < min_lines:
            return self._too_short_result(language, line_count, min_lines)

        # Layer 1: Binoculars — only when the active pair's thresholds are
        # trustworthy (published pair, a measured pair in KNOWN_CALIBRATED_PAIRS,
        # or operator-supplied env thresholds). The default Qwen2.5-0.5B pair
        # measured at chance on AIGCodeSet (AI median raw 1.087 vs human 1.065,
        # best single-threshold split 62% — see scripts/probe-binoculars.py), so
        # an uncalibrated pair abstains entirely: no signal, no model load, no
        # vote. Every downstream branch already handles available=False.
        if is_calibrated(self.binoculars.model, self.binoculars.performer):
            bino_result = self.binoculars.analyze(code, language=language)
        else:
            bino_result = {
                "ai_probability": 0.5,
                "confidence": 0.0,
                "raw_score": None,
                "label": "UNCERTAIN (pair not calibrated for code)",
                "available": False,
                "calibrated": False,
            }

        # Layer 3: Legacy multi-signal engine
        legacy_result = self.legacy_engine.analyze(code, language=language)

        # Layer 4: tree-sitter AST + perplexity + (optional) ML ensemble
        ensemble_result: dict[str, Any] = {}
        ensemble = self._get_ensemble()
        if ensemble is not None:
            try:
                ensemble_result = ensemble.score(
                    code,
                    language=language,
                    pattern_library=legacy_result.get("signals", {}).get(
                        "pattern_library", 0.0
                    ),
                )
            except Exception as exc:  # pragma: no cover
                logger.info("AI ensemble scoring failed: %s", exc)
                ensemble_result = {}

        # Merge signals
        signals: dict[str, float] = legacy_result.get("signals", {}).copy()

        if bino_result.get("available"):
            signals["binoculars"] = bino_result["ai_probability"]

        # Enrich with ensemble signals (tree-sitter + stylometry signals).
        if ensemble_result.get("signals"):
            for name in ("ast", "perplexity", "burstiness", "stylometry"):
                if name in ensemble_result["signals"]:
                    signals[name] = ensemble_result["signals"][name]

        # Re-fuse using the orchestrator's weights (which favor Binoculars).
        # Without Binoculars the full grid is too noisy for code (perplexity is
        # ~0 for code, whitespace/vocabulary barely separate), so use the
        # heuristic-only path tuned for the signal ensemble.
        ml_mode = ensemble_result.get("mode") == "ml"
        # Blend the classifier's own probability. The ensemble's fused
        # ``ai_probability`` already mixes in stylometry and burstiness, which
        # _heuristic_fuse counts again, and dilutes the classifier to ~0.2 weight.
        ml_probability = (ensemble_result.get("classifier") or {}).get("ai_probability")
        fusion_debug: dict[str, Any] = {}
        fusion_notes: list[str] = []
        if bino_result.get("available"):
            fused_probability = self._weighted_fuse(signals)
        elif ml_mode and ml_probability is not None:
            # A trained classifier is present — blend it with the explainable
            # heuristic score rather than trusting it outright (see
            # blend_ml_heuristic for the length gate and disagreement cap).
            heuristic_probability = self._heuristic_fuse(signals)
            blend_conf = blend_config(self._blend_config())
            fused_probability, capped = blend_ml_heuristic(
                float(ml_probability),
                heuristic_probability,
                line_count,
                blend_conf,
            )
            fusion_debug = {
                "strategy": "ml_blend",
                "ml_score": round(float(ml_probability), 3),
                "heuristic_score": round(heuristic_probability, 3),
                "line_count": line_count,
                "disagreement_capped": capped,
            }
            if line_count <= float(blend_conf["ml_min_lines"]):
                # The length gate holds the classifier at ~0.10 weight below
                # ``ml_min_lines``, so the fused number is almost entirely the
                # stylistic heuristic. Say so, rather than letting a short file's
                # score read as a verdict from the trained model.
                fusion_notes.append(
                    f"Short file ({line_count} lines) — limited signal: the classifier "
                    "is down-weighted, so this score rests mainly on style heuristics"
                )
            if capped:
                fusion_notes.append(
                    "Classifier/heuristic disagreement — score capped, "
                    "manual review advised"
                )
        else:
            fused_probability = self._heuristic_fuse(signals)
            if (ensemble_result or {}).get("classifier_status") == "feature_mismatch":
                # The code LM scores Python only, so every other language gets the
                # statistical perplexity the classifier was not trained on, and the
                # ensemble drops it. Java, C++ or JS scores used to read the same as
                # Python ones although no measured figure covers them.
                fusion_notes.append(
                    "Classifier not applied to this language — the score rests on style "
                    "heuristics only; the measured accuracy and false-positive figures "
                    "are for Python"
                )

        # Apply the learned calibrator (trained via /api/ai-detect/retrain) to the
        # fused score so shared calibration feedback affects the live path. It
        # runs BEFORE the false-positive safeguards: it used to run after them,
        # so a calibrated score could climb back above the cap the safeguards had
        # just imposed on a low-confidence result.
        calibrator = getattr(self.legacy_engine, "calibrator", None)
        if calibrator is not None:
            fused_probability = apply_calibrator(calibrator, fused_probability)

        # Combine confidence over the layers that actually ran, then apply the
        # false-positive safeguards. A layer that did not run must not
        # contribute a phantom confidence value, and no artificial floor is
        # applied: an honest "very low" confidence is more useful to a
        # reviewer than a clamp that masks it.
        # Score agreement and boundary distance against the probability being
        # safeguarded. The legacy engine's own confidence measures distance
        # from ITS fused score, which usually differs from this one, so a strong
        # orchestrator score could be capped for the legacy engine's doubt.
        # ``pattern_repetition`` is a display alias of ``pattern_library``; the
        # legacy engine leaves it out of its own confidence, and counting both
        # here would double-weight that signal in the agreement and variance terms.
        guard_signals = {k: v for k, v in signals.items() if k != "pattern_repetition"}
        fused_conf = self.legacy_engine._confidence(guard_signals, fused_probability)
        if bino_result.get("available"):
            bino_conf = float(bino_result.get("confidence", 0.5))
            raw_confidence = 0.6 * bino_conf + 0.4 * fused_conf
        else:
            raw_confidence = fused_conf
        fused_probability, safeguarded_confidence, safeguard_notes = (
            apply_fp_safeguards(
                fused_probability,
                raw_confidence,
                guard_signals,
                self._safeguards_config(),
            )
        )
        combined_confidence = safeguarded_confidence

        # Merge indicators (prefer Binoculars evidence when strong)
        indicators = list(legacy_result.get("indicators", []))
        if bino_result.get("available") and bino_result.get("ai_probability", 0) > 0.65:
            indicators = [
                f"Binoculars: {bino_result.get('label', 'AI-like')}"
            ] + indicators
        indicators = fusion_notes + safeguard_notes + indicators

        layers = {
            "binoculars": {
                "ai_probability": bino_result.get("ai_probability"),
                "confidence": bino_result.get("confidence"),
                "available": bino_result.get("available", False),
                # raw ratio + label kept for diagnostics: the mapped
                # probability clamps at the anchors (0.95/0.05), so without
                # the raw score a compressed result cannot be debugged.
                "raw_score": bino_result.get("raw_score"),
                "label": bino_result.get("label"),
                "calibrated": bino_result.get("calibrated"),
            },
            "legacy": {
                "ai_probability": legacy_result.get("ai_probability"),
                "confidence": legacy_result.get("confidence"),
            },
        }
        if calibrator is not None:
            layers["calibration"] = {
                "available": True,
                "samples": int(getattr(self.legacy_engine, "calibrator_samples", 0)),
            }
        if ensemble_result:
            layers["ensemble"] = {
                "ai_probability": ensemble_result.get("ai_probability"),
                "mode": ensemble_result.get("mode"),
                "signals": ensemble_result.get("signals", {}),
                "classifier": ensemble_result.get("classifier"),
                "classifier_status": ensemble_result.get("classifier_status"),
            }
        if fusion_debug:
            layers["fusion"] = fusion_debug

        # Flagged regions from the perplexity/uniformity scanner (line ranges).
        flagged_regions = ensemble_result.get("flagged_regions", [])

        calibration = (
            {
                "available": True,
                "samples": int(getattr(self.legacy_engine, "calibrator_samples", 0)),
            }
            if calibrator is not None
            else {"available": False, "samples": 0}
        )

        using_binoculars = bool(bino_result.get("available"))
        using_ml = ml_mode and ml_probability is not None and not using_binoculars
        result = {
            "ai_probability": round(max(0.0, min(1.0, fused_probability)), 3),
            "confidence": round(max(0.0, min(1.0, combined_confidence)), 3),
            "method": (
                "binoculars" if using_binoculars else "ml" if using_ml else "heuristic"
            ),
            "model": (
                "Binoculars zero-shot detector (ICML 2024) fused with heuristics"
                if using_binoculars
                else (
                    "Trained classifier blended with statistical signals "
                    "(safe-blend fusion)"
                    if using_ml
                    else "Heuristic statistical fingerprint analysis (no trained model)"
                )
            ),
            "signals": {k: round(v, 3) for k, v in signals.items()},
            "signal_labels": self.legacy_engine._signal_labels(signals),
            "indicators": indicators[:8],
            "flagged_lines": legacy_result.get("flagged_lines", [])[:30],
            "flagged_regions": flagged_regions[:10],
            "language": language,
            "calibration": calibration,
            "layers": layers,
        }
        if legacy_result.get("error"):
            # The legacy engine swallows its own exceptions and returns 0.0 with
            # empty signals; pass the failure on so callers do not read the
            # placeholder as a genuine low score.
            result["error"] = legacy_result["error"]
        return result

    @staticmethod
    def _too_short_result(
        language: str, line_count: int, min_lines: int
    ) -> dict[str, Any]:
        """Abstain: too little code to score.

        The 0.0 is a placeholder; ``error`` tells callers to show the file as not
        scored rather than as a low score.
        """
        return {
            "ai_probability": 0.0,
            "confidence": 0.0,
            "method": "abstained",
            "model": "",
            "signals": {},
            "signal_labels": {},
            "indicators": [
                (
                    f"Too short to assess ({line_count} lines; at least "
                    f"{max(min_lines, 1)} needed). Not scored: on files this short "
                    "the detector does worse than chance."
                )
            ],
            "flagged_lines": [],
            "flagged_regions": [],
            "language": language,
            "layers": {},
            "line_count": line_count,
            "error": TOO_SHORT_ERROR,
        }

    def _safeguards_config(self) -> dict[str, Any]:
        """Load false-positive safeguard thresholds from the shared config."""
        try:
            from src.backend.engines.ai.ensemble import AIEnsembleConfig

            return AIEnsembleConfig.get_instance().safeguards_config()
        except Exception:  # pragma: no cover
            return dict(DEFAULT_SAFEGUARDS)

    def _blend_config(self) -> dict[str, Any]:
        """Load safe-blend settings from the shared ensemble config."""
        try:
            from src.backend.engines.ai.ensemble import AIEnsembleConfig

            return AIEnsembleConfig.get_instance().orchestrator_config()
        except Exception:  # pragma: no cover
            return dict(DEFAULT_ML_BLEND)

    def _weighted_fuse(self, signals: dict[str, float]) -> float:
        """Apply orchestrator weights (Binoculars gets the highest weight)."""
        total = 0.0
        weight_sum = 0.0

        for name, w in self._LAYER_WEIGHTS.items():
            if name in signals:
                total += signals[name] * w
                weight_sum += w

        if weight_sum == 0:
            return 0.5

        raw = total / weight_sum

        # Mild calibration (same style as legacy)
        k = 5.5
        calibrated = 1.0 / (1.0 + math.exp(-k * (raw - 0.5)))
        return calibrated

    def _heuristic_fuse(self, signals: dict[str, float]) -> float:
        """Fuse the heuristic signals when Binoculars is unavailable.

        Uses only the signals that meaningfully separate AI from human code:
        fingerprint patterns, docstring over-documentation, stylometry, and
        burstiness. The Binoculars-heavy weight grid dilutes these into noise
        when the 0.40 binoculars weight is missing, so it is bypassed here.

        A sharp boost is applied whenever high-precision fingerprint patterns
        fire (>=0.30), which pushes genuine AI samples decisively above the
        ``0.70`` "high risk" threshold while leaving humans below ``0.30``.
        """
        pattern = signals.get("pattern_library", 0.0)
        docstring = signals.get("docstring_density", 0.0)
        stylometry = signals.get("stylometry", 0.0)
        burstiness = signals.get("burstiness", 0.0)

        raw = 0.45 * pattern + 0.20 * docstring + 0.20 * stylometry + 0.15 * burstiness
        # High-precision fingerprint evidence gets an additional boost, but
        # only when an independent signal corroborates it. On the human FP
        # baseline, one benign comment family alone saturated the pattern
        # signal on 37/37 flagged-innocent files, and this boost amplified
        # that single-family saturation into high-band flags.
        # Perplexity is not a corroborator: under the code LM about half of both
        # AI and novice-student files score >= 0.80 on it, so it let the boost
        # fire on uncorroborated fingerprint hits for a coin-flip share of files.
        corroborated = docstring >= 0.25 or stylometry >= 0.60
        boost = 0.18 * pattern if (pattern >= 0.30 and corroborated) else 0.0
        k = 6.0
        return 1.0 / (1.0 + math.exp(-k * ((raw + boost) - 0.5)))
