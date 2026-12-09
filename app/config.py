"""运行配置：全部可由环境变量覆盖，便于 Docker Compose 与本地脚本共用。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    data_dir: Path
    samples_dir: Path
    host: str
    port: int
    review_step_delay: float

    @classmethod
    def from_env(cls) -> "Config":
        data_dir = Path(os.environ.get("TORQUE_DATA_DIR", str(REPO_ROOT / "data")))
        samples_dir = Path(os.environ.get("TORQUE_SAMPLES_DIR", str(REPO_ROOT / "samples")))
        return cls(
            data_dir=data_dir,
            samples_dir=samples_dir,
            host=os.environ.get("TORQUE_HOST", "0.0.0.0"),
            port=int(os.environ.get("TORQUE_PORT", "8000")),
            review_step_delay=float(os.environ.get("TORQUE_REVIEW_DELAY", "0.02")),
        )
