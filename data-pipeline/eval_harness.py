"""Offline ML evaluation harness computing EER (VoiceGuard), macro-F1 (ShadowTrace), and MAE (ChainEye)."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def compute_eer(y_true: list[int], y_score: list[float]) -> float:
    """Compute Equal Error Rate where FAR crosses FRR over score thresholds."""
    if len(y_true) != len(y_score) or not y_true:
        raise ValueError("y_true and y_score must be non-empty equal-length lists")
    positives = sum(1 for y in y_true if y == 1)
    negatives = sum(1 for y in y_true if y == 0)
    if positives == 0 or negatives == 0:
        raise ValueError("y_true must contain both positive (1) and negative (0) samples")

    thresholds = sorted(set(y_score) | {0.0, 1.0})
    best_diff = 1.0
    best_eer = 1.0
    for thr in thresholds:
        fa = sum(1 for yt, ys in zip(y_true, y_score) if yt == 0 and ys >= thr)
        fr = sum(1 for yt, ys in zip(y_true, y_score) if yt == 1 and ys < thr)
        far = fa / negatives
        frr = fr / positives
        diff = abs(far - frr)
        if diff < best_diff:
            best_diff = diff
            best_eer = (far + frr) / 2.0
    return round(best_eer, 6)


def compute_macro_f1(y_true: list[str], y_pred: list[str]) -> float:
    """Compute unweighted macro-averaged F1 across all ground-truth labels."""
    if len(y_true) != len(y_pred) or not y_true:
        raise ValueError("y_true and y_pred must be non-empty equal-length lists")
    labels = sorted(set(y_true) | set(y_pred))
    tp = Counter()
    fp = Counter()
    fn = Counter()
    for yt, yp in zip(y_true, y_pred):
        if yt == yp:
            tp[yt] += 1
        else:
            fp[yp] += 1
            fn[yt] += 1
    f1s: list[float] = []
    for lbl in labels:
        denom = 2 * tp[lbl] + fp[lbl] + fn[lbl]
        f1s.append((2 * tp[lbl] / denom) if denom > 0 else 0.0)
    return round(sum(f1s) / len(f1s), 6)


def compute_mae(y_true: list[float], y_pred: list[float]) -> float:
    """Compute Mean Absolute Error (e.g. hours until withdrawal or continuous score error)."""
    if len(y_true) != len(y_pred) or not y_true:
        raise ValueError("y_true and y_pred must be non-empty equal-length lists")
    return round(sum(abs(a - b) for a, b in zip(y_true, y_pred)) / len(y_true), 6)


def evaluate_bundle(data: dict[str, Any]) -> dict[str, Any]:
    """Compute structured metrics across whichever model validation sets are supplied."""
    report: dict[str, Any] = {"schema": "eob-eval-report-v1", "models": {}}

    if "voiceguard" in data:
        vg = data["voiceguard"]
        report["models"]["voiceguard"] = {
            "metric": "eer",
            "eer": compute_eer(vg["y_true"], vg["y_score"]),
            "samples": len(vg["y_true"]),
        }

    if "shadowtrace" in data:
        st = data["shadowtrace"]
        report["models"]["shadowtrace"] = {
            "metric": "macro_f1",
            "macro_f1": compute_macro_f1(st["y_true"], st["y_pred"]),
            "samples": len(st["y_true"]),
        }

    if "chaineye" in data:
        ce = data["chaineye"]
        report["models"]["chaineye"] = {
            "metric": "mae",
            "mae": compute_mae(ce["y_true"], ce["y_pred"]),
            "samples": len(ce["y_true"]),
        }

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate trained EOB checkpoints into JSON metrics.")
    parser.add_argument("--input", "-i", type=Path, required=True, help="JSON validation dataset")
    parser.add_argument("--output", "-o", type=Path, default=None, help="Optional JSON report path")
    args = parser.parse_args(argv)

    payload = json.loads(args.input.read_text(encoding="utf-8"))
    report = evaluate_bundle(payload)
    out_text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(out_text + "\n", encoding="utf-8")
    else:
        print(out_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

