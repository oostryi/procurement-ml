import hashlib
import json
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class Manifest:
    stage: str
    git_sha: str
    config_hash: str
    input_paths: list[str]
    output_path: str
    row_count: int
    built_at: str
    extra: dict = field(default_factory=dict)


def write(manifest: Manifest, output_path: Path) -> None:
    path = output_path.with_suffix("").with_suffix(".manifest.json")
    path.write_text(json.dumps(asdict(manifest), indent=2))


def config_hash(config) -> str:
    return hashlib.sha256(config.model_dump_json().encode()).hexdigest()[:12]


def git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()[:12]
    except Exception:
        return "unknown"


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()
