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
    bugswarm_api_base: str
    bugswarm_api_token: str = field(repr=False)
    guardrail_mode: str
    state_dir: Path


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or REPO_ROOT / ".env", override=False)
    mode = os.getenv("GUARDRAIL_MODE", "enforce")
    if mode not in ("enforce", "audit"):
        raise ValueError(f"GUARDRAIL_MODE must be 'enforce' or 'audit', got {mode!r}")
    return Settings(
        model_id=os.getenv("MODEL_ID", "nvidia/nemotron-3-super-120b-a12b"),
        inference_base_url=os.getenv("INFERENCE_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        nvidia_api_key=os.getenv("NVIDIA_API_KEY", ""),
        bugswarm_api_base=os.getenv("BUGSWARM_API_BASE", ""),
        bugswarm_api_token=os.getenv("BUGSWARM_API_TOKEN", ""),
        guardrail_mode=mode,
        state_dir=Path(os.getenv("STATE_DIR", str(REPO_ROOT / "data" / "state"))),
    )
