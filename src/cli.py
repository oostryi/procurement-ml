import json
import logging
from pathlib import Path

import typer

from procurement_ml import config as cfg
from procurement_ml.crawlers import monitorings, tenders
from procurement_ml.pipeline import (
    evaluation,
    features,
    labels,
    reconstruction,
    splits,
    training,
)

logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
)

app = typer.Typer(name="procurement-ml", add_completion=False)


def _load(path: Path, model):
    return model.model_validate(json.loads(path.read_text())) if path.exists() else model()


@app.command()
def crawl_tenders(config_path: Path = Path("config/tenders.json")):
    tenders.run(_load(config_path, cfg.TenderCrawlerConfig))


@app.command()
def crawl_monitorings(config_path: Path = Path("config/monitorings.json")):
    monitorings.run(_load(config_path, cfg.MonitoringCrawlerConfig))


@app.command()
def build_base_table(config_path: Path = Path("config/reconstruction.json")):
    reconstruction.run(_load(config_path, cfg.ReconstructionConfig))


@app.command()
def assign_labels(config_path: Path = Path("config/labels.json")):
    labels.run(_load(config_path, cfg.LabelConfig))


@app.command()
def build_features(config_path: Path = Path("config/features.json")):
    features.run(_load(config_path, cfg.FeatureConfig))


@app.command()
def make_splits(config_path: Path = Path("config/splits.json")):
    splits.run(_load(config_path, cfg.SplitConfig))


@app.command()
def train(config_path: Path = Path("config/training.json")):
    training.run(_load(config_path, cfg.TrainingConfig))


@app.command()
def evaluate(config_path: Path = Path("config/evaluation.json")):
    evaluation.run(_load(config_path, cfg.EvaluationConfig))


if __name__ == "__main__":
    app()
