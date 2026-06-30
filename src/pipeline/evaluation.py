"""Stage 9 — evaluation and memorization audit (held-out test set only).

Metrics reported:
  - PR-AUC (primary headline; threshold-independent, suited for imbalanced data)
  - Precision@k / decile lift (capacity-aware: "if SASU can audit k tenders...")
  - Calibration (Brier score + reliability curve)
  - Grouped-buyer PR-AUC (memorization gate — v1's failure made into a test)

Every headline metric is annotated with:
  - Population scope: UF-funded CPV procurements only (not all Ukrainian procurement)
  - label_asof: label snapshot date (maturity caveat for recent test windows)
  - Target framing: P(SASU investigates and confirms a violation) — not "is corrupt"

Output: reports/{run_id}/evaluation.md + evaluation.json
"""

import dataclasses
import json
import logging
import pickle
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    precision_recall_curve,
)

from procurement_ml import manifest
from procurement_ml.config import EvaluationConfig

logger = logging.getLogger(__name__)

_POPULATION_CAVEAT = (
    "All metrics apply to the item-CPV-restricted, UF-funded-CPV population only "
    "(not all Ukrainian procurement)."
)
_TARGET_FRAMING = (
    "Target: P(SASU would investigate and confirm a violation) — not 'is corrupt'."
)
_PU_FRAMING = (
    "The 'negative' class mixes true negatives with undetected violations "
    "(Positive-Unlabeled structure). Option-2 (monitored-only) comparison is "
    "required alongside option-1 results before concluding about model quality."
)


def run(config: EvaluationConfig) -> None:
    run_dir = _find_run_dir(config)
    artifacts = _load_artifacts(run_dir)
    train_manifest_data = artifacts["train_manifest"]
    features = artifacts["features"]
    model = artifacts["model"]
    model_family = artifacts["model_family"]
    calibrator = artifacts["calibrator"]
    shap_importance = artifacts["shap_importance"]
    run_id = train_manifest_data["extra"]["run_id"]

    test_path = config.splits_dir / "test.parquet"
    if not test_path.exists():
        raise FileNotFoundError(f"Test split not found: {test_path}")
    test_df = pq.read_table(str(test_path)).to_pandas()
    logger.info("Loaded test split: %d rows", len(test_df))

    label_asof = _load_label_asof(config.splits_dir)

    temporal_metrics = _compute_metrics(
        test_df, features, model, model_family, calibrator, config.precision_at_k
    )
    logger.info("Temporal PR-AUC: %s", temporal_metrics.get("pr_auc"))

    grouped_dir = config.splits_dir.parent / "splits_grouped"
    grouped_test_path = grouped_dir / "test.parquet"
    grouped_metrics: dict = {}
    if grouped_test_path.exists():
        grouped_df = pq.read_table(str(grouped_test_path)).to_pandas()
        logger.info("Loaded grouped-buyer test split: %d rows", len(grouped_df))
        grouped_metrics = _compute_metrics(
            grouped_df, features, model, model_family, calibrator, config.precision_at_k
        )
        logger.info("Grouped-buyer PR-AUC: %s", grouped_metrics.get("pr_auc"))
    else:
        logger.warning(
            "Grouped-buyer split not found at %s; memorization gate not applicable",
            grouped_test_path,
        )

    memorization = _memorization_verdict(
        temporal_metrics, grouped_metrics, shap_importance,
        config.memorization_drop_tolerance,
    )

    maturity = _maturity_stats(test_df)

    report = {
        "run_id": run_id,
        "label_asof": label_asof,
        "population_caveat": _POPULATION_CAVEAT,
        "target_framing": _TARGET_FRAMING,
        "pu_framing": _PU_FRAMING,
        "model_family": model_family,
        "n_features": len(features),
        "temporal_test": temporal_metrics,
        "grouped_buyer_test": grouped_metrics,
        "memorization": memorization,
        "maturity": maturity,
    }

    out_dir = config.output_dir / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "evaluation.json").write_text(
        json.dumps(report, indent=2, default=_json_default)
    )
    (out_dir / "evaluation.md").write_text(_render_markdown(report))

    m = manifest.Manifest(
        stage="evaluation",
        git_sha=manifest.git_sha(),
        config_hash=manifest.config_hash(config),
        input_paths=[str(run_dir), str(config.splits_dir)],
        output_path=str(out_dir),
        row_count=len(test_df),
        built_at=manifest.now_utc(),
        extra={
            "run_id": run_id,
            "temporal_pr_auc": temporal_metrics.get("pr_auc"),
            "grouped_pr_auc": grouped_metrics.get("pr_auc"),
            "memorization_passed": memorization.get("passed"),
            "label_asof": label_asof,
        },
    )
    (out_dir / "eval_manifest.json").write_text(
        json.dumps(dataclasses.asdict(m), indent=2)
    )
    logger.info("Stage 9 done: report written to %s", out_dir)

    # Write report before raising so the evidence is always preserved.
    if memorization.get("gate_applicable") and not memorization.get("passed"):
        drop = memorization["drop"]
        raise RuntimeError(
            f"Memorization gate FAILED: grouped-buyer PR-AUC "
            f"({memorization['grouped_pr_auc']:.4f}) is more than "
            f"{config.memorization_drop_tolerance:.2f} below temporal PR-AUC "
            f"({memorization['temporal_pr_auc']:.4f}). Drop={drop:.4f}. "
            "Model likely memorized buyer identity. Report written to "
            f"{out_dir} — investigate before shipping."
        )


# ---------------------------------------------------------------------------
# Model discovery and loading
# ---------------------------------------------------------------------------

def _find_run_dir(config: EvaluationConfig) -> Path:
    """Return the model run directory to evaluate.

    Uses config.run_id if set; otherwise picks the most recently built run
    (sorted by built_at in each run's train_manifest.json).
    """
    if config.run_id is not None:
        run_dir = config.model_dir / config.run_id
        if not run_dir.exists():
            raise FileNotFoundError(f"Model run not found: {run_dir}")
        return run_dir

    candidates: list[tuple[str, Path]] = []
    if config.model_dir.exists():
        for d in config.model_dir.iterdir():
            if d.is_dir():
                manifest_path = d / "train_manifest.json"
                if manifest_path.exists():
                    try:
                        m = json.loads(manifest_path.read_text())
                        candidates.append((m.get("built_at", ""), d))
                    except (json.JSONDecodeError, OSError):
                        pass

    if not candidates:
        raise FileNotFoundError(f"No model runs found in {config.model_dir}")

    candidates.sort(key=lambda x: x[0], reverse=True)
    chosen = candidates[0][1]
    logger.info("Using model run: %s", chosen)
    return chosen


def _load_artifacts(run_dir: Path) -> dict:
    """Load model, features, calibrator, and SHAP importance from a run directory."""
    train_manifest_data = json.loads((run_dir / "train_manifest.json").read_text())
    model_family = train_manifest_data["extra"]["model_family"]

    feature_set = json.loads((run_dir / "feature_set.json").read_text())
    features: list[str] = feature_set["features"]

    model = _load_model(run_dir, model_family)
    calibrator = pickle.loads((run_dir / "calibration.pkl").read_bytes())

    shap_rows = pq.read_table(str(run_dir / "shap" / "importance.parquet")).to_pylist()
    shap_importance = {r["feature"]: float(r["mean_abs_shap"]) for r in shap_rows}

    return {
        "train_manifest": train_manifest_data,
        "features": features,
        "model": model,
        "model_family": model_family,
        "calibrator": calibrator,
        "shap_importance": shap_importance,
    }


def _load_model(run_dir: Path, model_family: str):
    if model_family == "xgboost":
        import xgboost as xgb
        model = xgb.XGBClassifier()
        model.load_model(str(run_dir / "model.json"))
        return model
    if model_family == "lightgbm":
        import lightgbm as lgb
        return lgb.Booster(model_file=str(run_dir / "model.txt"))
    if model_family == "random_forest":
        return pickle.loads((run_dir / "model.pkl").read_bytes())
    raise ValueError(f"Unknown model_family: {model_family!r}")


def _predict_proba(model, model_family: str, X: np.ndarray) -> np.ndarray:
    """Return predicted probabilities for the positive class."""
    if model_family == "lightgbm":
        return np.asarray(model.predict(X), dtype=float)
    return model.predict_proba(X)[:, 1]


def _load_label_asof(splits_dir: Path) -> str | None:
    manifest_path = splits_dir / "split_manifest.json"
    if manifest_path.exists():
        try:
            data = json.loads(manifest_path.read_text())
            return data.get("extra", {}).get("label_asof")
        except (json.JSONDecodeError, OSError):
            pass
    return None


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def _compute_metrics(
    df: pd.DataFrame,
    features: list[str],
    model,
    model_family: str,
    calibrator,
    precision_at_k_list: list[int],
) -> dict:
    """Compute the full metric suite for one split."""
    available = [f for f in features if f in df.columns]
    if len(available) < len(features):
        missing = set(features) - set(df.columns)
        logger.warning("Features missing from split: %s", missing)

    if not available:
        return {"error": "no features available in this split"}

    X = df[available].fillna(0).to_numpy()
    y_true = df["violation"].fillna(0).astype(int).to_numpy()

    raw_probs = _predict_proba(model, model_family, X)
    cal_probs = np.clip(np.asarray(calibrator.predict(raw_probs), dtype=float), 0.0, 1.0)

    n = len(y_true)
    n_pos = int(y_true.sum())

    pr_auc = float(average_precision_score(y_true, cal_probs)) if n_pos > 0 else None
    brier = float(brier_score_loss(y_true, cal_probs)) if n_pos > 0 else None

    pak: dict = {}
    for k in precision_at_k_list:
        pak[f"precision_at_{k}"] = _precision_at_k(y_true, cal_probs, k)

    return {
        "n_rows": n,
        "n_positives": n_pos,
        "positive_rate": float(n_pos / n) if n > 0 else None,
        "pr_auc": pr_auc,
        "brier_score": brier,
        **pak,
        "calibration": _calibration_data(y_true, cal_probs),
        "decile_lift": _decile_lift(y_true, cal_probs),
        "operating_points": _operating_points(y_true, cal_probs),
    }


def _precision_at_k(
    y_true: np.ndarray, y_scores: np.ndarray, k: int
) -> float | None:
    """Fraction of true positives in the top-k ranked rows."""
    if len(y_true) == 0 or int(y_true.sum()) == 0:
        return None
    k_eff = min(k, len(y_true))
    top_k_idx = np.argsort(y_scores)[::-1][:k_eff]
    return float(y_true[top_k_idx].mean())


def _decile_lift(y_true: np.ndarray, y_scores: np.ndarray) -> list[dict]:
    """Compute positive-rate and lift for each score decile (decile 1 = top scores)."""
    if len(y_true) == 0 or int(y_true.sum()) == 0:
        return []

    n = len(y_true)
    base_rate = float(y_true.mean())
    order = np.argsort(y_scores)[::-1]

    result = []
    for dec in range(1, 11):
        start = int(n * (dec - 1) / 10)
        end = int(n * dec / 10)
        idx = order[start:end]
        dec_rate = float(y_true[idx].mean())
        result.append({
            "decile": dec,
            "positive_rate": dec_rate,
            "lift": dec_rate / base_rate if base_rate > 0 else None,
            "n": len(idx),
        })
    return result


def _calibration_data(
    y_true: np.ndarray, y_scores: np.ndarray, n_bins: int = 10
) -> list[dict]:
    """Reliability diagram data: mean predicted probability vs fraction positive per bin."""
    if len(y_true) == 0:
        return []

    bins = np.linspace(0.0, 1.0, n_bins + 1)
    result = []
    for i in range(n_bins):
        lo, hi = bins[i], bins[i + 1]
        mask = (y_scores >= lo) & (y_scores < hi)
        if i == n_bins - 1:
            mask = (y_scores >= lo) & (y_scores <= hi)
        n_bin = int(mask.sum())
        if n_bin == 0:
            continue
        result.append({
            "bin_lower": float(lo),
            "bin_upper": float(hi),
            "mean_predicted": float(y_scores[mask].mean()),
            "fraction_positive": float(y_true[mask].mean()),
            "n": n_bin,
        })
    return result


def _operating_points(y_true: np.ndarray, y_scores: np.ndarray) -> list[dict]:
    """Precision/recall/F1 at candidate thresholds (illustrative until framing is fixed)."""
    if len(y_true) == 0 or int(y_true.sum()) == 0:
        return []

    precision_arr, recall_arr, thresholds_arr = precision_recall_curve(y_true, y_scores)
    f1_arr = (
        2 * precision_arr[:-1] * recall_arr[:-1]
        / (precision_arr[:-1] + recall_arr[:-1] + 1e-9)
    )
    best_idx = int(np.argmax(f1_arr))
    best_thresh = float(thresholds_arr[best_idx])

    candidate_thresholds = [0.2, 0.3, 0.5, best_thresh]
    seen: set[float] = set()
    result = []
    for raw_thresh in candidate_thresholds:
        thresh = round(raw_thresh, 4)
        if thresh in seen:
            continue
        seen.add(thresh)
        preds = (y_scores >= thresh).astype(int)
        tp = int((preds & y_true.astype(bool)).sum())
        fp = int((preds & ~y_true.astype(bool)).sum())
        fn = int((~preds.astype(bool) & y_true.astype(bool)).sum())
        prec = tp / (tp + fp) if (tp + fp) > 0 else None
        rec = tp / (tp + fn) if (tp + fn) > 0 else None
        f1 = (2 * prec * rec / (prec + rec)) if (prec and rec) else None
        label = "max-F1" if thresh == round(best_thresh, 4) else "illustrative"
        result.append({
            "threshold": thresh,
            "precision": prec,
            "recall": rec,
            "f1": f1,
            "n_flagged": int(preds.sum()),
            "label": label,
        })
    return result


# ---------------------------------------------------------------------------
# Maturity stats
# ---------------------------------------------------------------------------

def _maturity_stats(df: pd.DataFrame) -> dict:
    """Positive rate and immature-label share for a split."""
    n = len(df)
    if n == 0:
        return {"n_rows": 0, "immature_share": None}

    n_immature = (
        int(df["immature_label"].sum()) if "immature_label" in df.columns else 0
    )
    result: dict = {
        "n_rows": n,
        "immature_share": n_immature / n,
    }

    if "immature_label" in df.columns and "violation" in df.columns:
        for is_immature, key in [(True, "immature"), (False, "mature")]:
            subset = df[df["immature_label"] == is_immature]
            labeled = subset[subset["violation"].notna()]
            result[f"positive_rate_{key}"] = (
                float(labeled["violation"].mean()) if len(labeled) > 0 else None
            )

    return result


# ---------------------------------------------------------------------------
# Memorization verdict
# ---------------------------------------------------------------------------

def _memorization_verdict(
    temporal_metrics: dict,
    grouped_metrics: dict,
    shap_importance: dict[str, float],
    tolerance: float,
) -> dict:
    """Compare temporal vs grouped-buyer performance and check SHAP dominance."""
    temporal_pr_auc = temporal_metrics.get("pr_auc")
    grouped_pr_auc = grouped_metrics.get("pr_auc") if grouped_metrics else None

    dominant_feature: str | None = None
    if shap_importance:
        total = sum(shap_importance.values())
        if total > 0:
            top_feat, top_val = max(shap_importance.items(), key=lambda kv: kv[1])
            if top_val / total > 0.5:
                dominant_feature = top_feat

    gate_applicable = temporal_pr_auc is not None and grouped_pr_auc is not None
    drop: float | None = None
    passed: bool | None = None

    if gate_applicable:
        drop = float(temporal_pr_auc - grouped_pr_auc)
        passed = drop <= tolerance
        verdict = (
            f"PASS — grouped-buyer PR-AUC drop {drop:.4f} is within "
            f"tolerance {tolerance:.2f}. Model generalizes to unseen buyers."
            if passed
            else f"FAIL — PR-AUC drop {drop:.4f} exceeds tolerance {tolerance:.2f}. "
                 "Model likely memorized buyer identity. Do not ship."
        )
    else:
        verdict = (
            "NOT APPLICABLE — grouped-buyer split unavailable; "
            "memorization gate could not be evaluated."
        )

    result: dict = {
        "gate_applicable": gate_applicable,
        "passed": passed,
        "temporal_pr_auc": temporal_pr_auc,
        "grouped_pr_auc": grouped_pr_auc,
        "drop": drop,
        "tolerance": tolerance,
        "shap_dominant_feature": dominant_feature,
        "verdict": verdict,
    }

    if dominant_feature:
        result["shap_warning"] = (
            f"Feature '{dominant_feature}' carries >50% of SHAP mass — "
            "memorization suspect even if the grouped-buyer gate passes. "
            "Investigate before shipping."
        )

    return result


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------

def _render_markdown(data: dict) -> str:
    lines: list[str] = []

    run_id = data.get("run_id", "unknown")
    label_asof = data.get("label_asof") or "unknown"
    model_family = data.get("model_family", "unknown")
    n_features = data.get("n_features", 0)

    lines += [
        f"# Evaluation Report — run {run_id}",
        "",
        f"> **Population:** {data.get('population_caveat')}",
        f">",
        f"> **Target:** {data.get('target_framing')}",
        f">",
        f"> **Label snapshot:** `{label_asof}` — test metrics estimate "
        "*P(SASU-confirmed violation as known by this date)*; "
        "recent tenders may be under-counted due to right-censoring.",
        "",
        f"**Model:** {model_family} · {n_features} features",
        "",
    ]

    # --- Headline ---
    temporal = data.get("temporal_test", {})
    pr_auc = temporal.get("pr_auc")
    n_rows = temporal.get("n_rows", 0)
    n_pos = temporal.get("n_positives", 0)
    pos_rate = temporal.get("positive_rate")

    lines += [
        "## 1. Headline Metrics (temporal test split)",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| **PR-AUC** *(primary)* | **{_fmt(pr_auc)}** |",
        f"| Brier score | {_fmt(temporal.get('brier_score'))} |",
        f"| Test rows | {n_rows} |",
        f"| Positives | {n_pos} ({_fmt_pct(pos_rate)}) |",
        "",
    ]

    pak_keys = sorted(
        [k for k in temporal if k.startswith("precision_at_")],
        key=lambda k: int(k.split("_")[-1]),
    )
    if pak_keys:
        lines += [
            '### Precision@k — "If SASU can audit k tenders, how many violations does the model surface?"',
            "",
            "| k | Precision@k |",
            "|---|-------------|",
        ]
        for key in pak_keys:
            k_val = key.split("_")[-1]
            lines.append(f"| {k_val} | {_fmt(temporal.get(key))} |")
        lines.append("")

    decile = temporal.get("decile_lift", [])
    if decile:
        lines += [
            "### Decile Lift (decile 1 = highest-scored tenders)",
            "",
            "| Decile | Positive rate | Lift | N |",
            "|--------|---------------|------|---|",
        ]
        for d in decile:
            lift_str = f"{d['lift']:.2f}x" if d.get("lift") is not None else "—"
            lines.append(
                f"| {d['decile']} | {_fmt_pct(d['positive_rate'])} | {lift_str} | {d['n']} |"
            )
        lines.append("")

    # --- Maturity ---
    maturity = data.get("maturity", {})
    lines += [
        "## 2. Label Maturity (test window)",
        "",
        "| | Value |",
        "|--|-------|",
        f"| Immature-label share | {_fmt_pct(maturity.get('immature_share'))} |",
        f"| Positive rate (mature) | {_fmt_pct(maturity.get('positive_rate_mature'))} |",
        f"| Positive rate (immature) | {_fmt_pct(maturity.get('positive_rate_immature'))} |",
        "",
        "> Immature labels are tenders whose monitoring had insufficient time to "
        "conclude by `label_asof`. A lower positive rate in the immature slice "
        "is expected (right-censoring), not a model weakness.",
        "",
    ]

    # --- Memorization ---
    mem = data.get("memorization", {})
    gate_applicable = mem.get("gate_applicable")
    passed = mem.get("passed")
    drop = mem.get("drop")

    if passed is True:
        badge = "✓ PASS"
    elif passed is False:
        badge = "✗ FAIL"
    else:
        badge = "N/A"

    lines += [
        "## 3. Memorization Audit",
        "",
        f"**Generalization gate:** {badge}",
        "",
        "| | PR-AUC |",
        "|--|--------|",
        f"| Temporal test split | {_fmt(mem.get('temporal_pr_auc'))} |",
        f"| Grouped-buyer test split | {_fmt(mem.get('grouped_pr_auc'))} |",
        f"| Drop | {_fmt(drop)} *(tolerance: {mem.get('tolerance')})* |",
        "",
        f"**SHAP dominant feature:** "
        f"{mem.get('shap_dominant_feature') or 'none (no single feature >50% SHAP mass)'}",
        "",
        f"**Verdict:** {mem.get('verdict', '')}",
        "",
    ]

    if mem.get("shap_warning"):
        lines += [f"> ⚠ {mem['shap_warning']}", ""]

    lines += [
        "> Two-pronged audit: SHAP inspects feature-level dominance; "
        "the grouped-buyer gate detects interaction-based memorization that SHAP alone "
        "can miss (v1's failure mode).",
        "",
    ]

    # --- Calibration ---
    cal_rows = temporal.get("calibration", [])
    lines += [
        "## 4. Calibration (reliability diagram)",
        "",
        "| Predicted prob bin | Mean predicted | Fraction positive | N |",
        "|--------------------|----------------|-------------------|---|",
    ]
    for b in cal_rows:
        lines.append(
            f"| [{b['bin_lower']:.1f}, {b['bin_upper']:.1f}) "
            f"| {_fmt(b['mean_predicted'])} "
            f"| {_fmt(b['fraction_positive'])} "
            f"| {b['n']} |"
        )
    brier = temporal.get("brier_score")
    lines += ["", f"**Brier score:** {_fmt(brier)}", ""]

    # --- Operating points ---
    ops = temporal.get("operating_points", [])
    if ops:
        lines += [
            "## 5. Operating Points *(illustrative — threshold not fixed until deployment framing settled)*",
            "",
            "| Threshold | Precision | Recall | F1 | N flagged | Note |",
            "|-----------|-----------|--------|----|-----------|------|",
        ]
        for op in ops:
            lines.append(
                f"| {op['threshold']:.2f} "
                f"| {_fmt(op.get('precision'))} "
                f"| {_fmt(op.get('recall'))} "
                f"| {_fmt(op.get('f1'))} "
                f"| {op.get('n_flagged', '—')} "
                f"| {op.get('label', '')} |"
            )
        lines += [
            "",
            "> **Deployment framing:** For a ranked-list deployment (SASU audits top-k), "
            "no threshold is needed — deliver the ranking and report precision@k. "
            "For a binary-flag deployment, choose the threshold from the precision/recall "
            "trade-off at SASU's tolerated false-positive cost.",
            "",
        ]

    # --- Caveats ---
    lines += [
        "## 6. Caveats",
        "",
        f"1. **Population:** {data.get('population_caveat')}",
        "2. **UF retroactivity:** The `uf_flag` is an interim proxy; "
           "UF-specific metrics may be confounded by the pre/post-programme regime change "
           "and by the broader 'externally funded' proxy.",
        f"3. **PU framing:** {data.get('pu_framing', '')}",
        "4. **Label snapshot:** Metrics are estimates as of `label_asof`. "
           "Re-evaluate as more monitorings conclude on the test-window tenders.",
        "",
    ]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _fmt(value, digits: int = 4) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _fmt_pct(value, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.{digits}f}%"


def _json_default(obj):
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError(f"Not JSON serializable: {type(obj)!r}")
