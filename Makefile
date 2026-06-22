.PHONY: install lint test explore crawl-tenders crawl-monitorings \
        build-base-table assign-labels build-features make-splits train evaluate

DERIVED := data/derived
SPLITS  := $(DERIVED)/splits

# ── Dev setup ───────────────────────────────────────────────────────────────
install:
	pip install -e ".[dev]"

lint:
	ruff check src tests
	ruff format --check src tests

test:
	pytest

# ── Stage 0 (gating — run before any crawler code) ──────────────────────────
explore:
	python scripts/stage0_explore.py

# ── Stages 2-3: crawlers (no file-existence target; always re-entrant) ───────
crawl-tenders:
	python -m procurement_ml crawl-tenders

crawl-monitorings:
	python -m procurement_ml crawl-monitorings

# ── Stages 4-9: derived artifacts with file-existence dependencies ───────────
$(DERIVED)/base_table.parquet:
	python -m procurement_ml build-base-table

$(DERIVED)/labeled_base_table.parquet: $(DERIVED)/base_table.parquet
	python -m procurement_ml assign-labels

$(DERIVED)/feature_matrix.parquet: $(DERIVED)/labeled_base_table.parquet
	python -m procurement_ml build-features

$(SPLITS)/train.parquet: $(DERIVED)/feature_matrix.parquet
	python -m procurement_ml make-splits

build-base-table:  $(DERIVED)/base_table.parquet
assign-labels:     $(DERIVED)/labeled_base_table.parquet
build-features:    $(DERIVED)/feature_matrix.parquet
make-splits:       $(SPLITS)/train.parquet

train: $(SPLITS)/train.parquet
	python -m procurement_ml train

evaluate:
	python -m procurement_ml evaluate
