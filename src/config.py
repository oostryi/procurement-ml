from pathlib import Path
from pydantic import BaseModel


class CrawlerConfig(BaseModel):
    base_url: str
    feed_path: str
    db_path: Path
    raw_dir: Path
    min_interval_s: float = 0.2
    max_retries: int = 6
    page_limit: int = 100
    max_pages: int | None = None  # None = unlimited; set for smoke tests / partial crawls
    descending: bool = False  # True = newest→oldest; use a separate db_path from ascending crawls


class TenderCrawlerConfig(CrawlerConfig):
    base_url: str = "https://public-api.prozorro.gov.ua"
    feed_path: str = "/api/2.5/tenders"
    db_path: Path = Path("data/raw/tenders.db")
    raw_dir: Path = Path("data/raw/tenders")
    # Float-epoch for 2023-01-01T00:00:00Z; used only on the first run (no committed offset).
    # The API returns a compound-string cursor after the first page, which is stored as TEXT.
    start_offset: str | None = "1672531200.0"


class MonitoringCrawlerConfig(CrawlerConfig):
    base_url: str = "https://audit-api.prozorro.gov.ua"
    feed_path: str = "/api/2.5/monitorings"
    db_path: Path = Path("data/raw/monitorings.db")
    raw_dir: Path = Path("data/raw/monitorings")


class ReconstructionConfig(BaseModel):
    tenders_dir: Path = Path("data/raw/tenders")
    monitorings_dir: Path = Path("data/raw/monitorings")
    output_path: Path = Path("data/derived/base_table.parquet")
    # CPV filter applied at item level (Stage 0 confirmed no tender-level classification field)
    cpv_level: str = "item"
    # procurementMethodType allowlist — English API strings (findings.md §9 side-finding:
    # confirmed "belowThreshold" in prod; likely "aboveThresholdUA" etc. for above-threshold).
    # Run Stage 4 once against real data and check _log_field_distribution output to verify
    # the exact set; update this list before treating Stage 4 output as production-ready.
    procurement_method_types: list[str] = [
        "aboveThresholdUA",
        "aboveThresholdEU",
        "aboveThreshold",
        "competitiveOrdering",
        "simple.defense",
    ]
    # mainProcurementCategory allowlist — OCDS uses English lowercase.
    # UI labels: Послуги=services, Товари=goods, Роботи=works.
    # Tenders with null or any other value are excluded from the modelling population.
    main_procurement_categories: list[str] = ["services", "goods", "works"]
    # Proxy path — grey-zone fields (e.g. value.amount) are excluded by default because
    # post-signing mutation cannot be observed from a single current-state snapshot.
    # Set True to admit them with a leakage_risk annotation (for sensitivity analysis only).
    admit_grey_with_flag: bool = False


class LabelConfig(BaseModel):
    base_table_path: Path = Path("data/derived/base_table.parquet")
    monitorings_dir: Path = Path("data/raw/monitorings")
    output_path: Path = Path("data/derived/labeled_base_table.parquet")
    # ISO date snapshot; None = use today (all available monitoring data)
    label_asof: str | None = None
    # option1: unmonitored tenders count as negative (default)
    # option2: monitored-only — unmonitored rows are excluded
    mode: str = "option1"
    # Tenders whose (label_asof − cutoff_date_signed) < this threshold are
    # flagged immature_label=True. Default 90 days; revisit after Stage 0
    # lag distribution is computed from real crawled data.
    immature_threshold_days: int = 90


class FeatureConfig(BaseModel):
    labeled_table_path: Path = Path("data/derived/labeled_base_table.parquet")
    output_path: Path = Path("data/derived/feature_matrix.parquet")
    # None = use all history prior to each tender's reference timestamp
    reputation_window_days: int | None = None


class SplitConfig(BaseModel):
    feature_matrix_path: Path = Path("data/derived/feature_matrix.parquet")
    # Needed only for grouped-buyer split (buyer_code is excluded from the feature matrix).
    labeled_table_path: Path = Path("data/derived/labeled_base_table.parquet")
    output_dir: Path = Path("data/derived/splits")
    # Temporal windows (doc 09 §3.1):
    #   train  = 2023-01→2024-05 AND 2025-01→2025-09 (two blocks separated by excluded gap)
    #   excluded gap (excluded_training_periods) = 2024-06→2024-12 (chaotic SASU/UF-intro period)
    #   val    = 2025-10→2025-12
    #   test   = 2026-01→2026-03
    # train_end covers both training blocks; the gap is carved out via excluded_training_periods.
    train_end: str = "2025-09-30"
    val_start: str = "2025-10-31"  # 30-day grey zone (Oct 1–30) excluded between train and val
    val_end: str = "2025-12-31"
    gap_days: int = 30
    test_start: str = "2026-01-01"
    test_end: str = "2026-03-31"
    grouped_buyer_split: bool = True
    random_seed: int = 42
    # Periods excluded from training (rows in these windows are not assigned to any split).
    # Default: June–Dec 2024 — chaotic SASU audit / UF-introduction period (doc 09 §3.1).
    excluded_training_periods: list[list[str]] = [["2024-06-01", "2024-12-31"]]


class TrainingConfig(BaseModel):
    splits_dir: Path = Path("data/derived/splits")
    output_dir: Path = Path("models")
    model_family: str = "xgboost"  # xgboost | lightgbm | random_forest
    shap_selection_rounds: int = 3
    shap_drop_threshold: float = 0.0
    random_seed: int = 42


class EvaluationConfig(BaseModel):
    splits_dir: Path = Path("data/derived/splits")
    model_dir: Path = Path("models")
    output_dir: Path = Path("reports")
    precision_at_k: list[int] = [50, 100, 200]
    # None = use the most recently built model run (by built_at in train_manifest.json)
    run_id: str | None = None
    # Max acceptable absolute PR-AUC drop on the grouped-buyer split before the gate fails.
    # A drop beyond this indicates buyer-identity memorization (v1's failure mode).
    memorization_drop_tolerance: float = 0.10
