"""Settings loaded from the environment (.env). Secrets are never printed or logged."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    model_id: str
    inference_base_url: str
    nvidia_api_key: str = field(repr=False)
    checkpoint_db_url: str = field(repr=False)
    guardrail_mode: str


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or REPO_ROOT / ".env", override=False)
    mode = os.getenv("GUARDRAIL_MODE", "enforce")
    if mode not in ("enforce", "audit"):
        raise ValueError(f"GUARDRAIL_MODE must be 'enforce' or 'audit', got {mode!r}")
    return Settings(
        model_id=os.getenv("MODEL_ID", "nvidia/nemotron-3-ultra-550b-a55b"),
        inference_base_url=os.getenv("INFERENCE_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        nvidia_api_key=os.getenv("NVIDIA_API_KEY", ""),
        checkpoint_db_url=os.getenv("CHECKPOINT_DB_URL", ""),
        guardrail_mode=mode,
    )
