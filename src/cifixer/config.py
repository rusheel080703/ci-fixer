"""Settings loaded from the environment (.env). Secrets are never printed or logged."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
MIN_HMAC_KEY_BYTES = 32
DEFAULT_LLM_RATE_PER_MIN = 6
MAX_LLM_RATE_PER_MIN = 40


@dataclass(frozen=True)
class Settings:
    model_id: str
    inference_base_url: str
    nvidia_api_key: str = field(repr=False)
    checkpoint_db_url: str = field(repr=False)
    guardrail_mode: str
    approval_hmac_key: str = field(repr=False)
    host_db_path: Path
    pr_url_allowlist: tuple[str, ...]
    llm_rate_per_min: int = DEFAULT_LLM_RATE_PER_MIN  # G7 shared bucket (SPEC §6.2)
    # M4 (G4): the executor's Gitea access; the token never enters the sandbox
    gitea_url: str = "http://localhost:3000"
    gitea_bot_token: str = field(default="", repr=False)
    gitea_org: str = "cifixer"

    def hmac_key_bytes(self) -> bytes:
        """The G5 signing key. Checked where it is used, so placeholder .env files still load."""
        key = self.approval_hmac_key.encode("utf-8")
        if len(key) < MIN_HMAC_KEY_BYTES:
            raise ValueError(
                f"APPROVAL_HMAC_KEY must be at least {MIN_HMAC_KEY_BYTES} bytes "
                f'(got {len(key)}); generate one with `python -c "import secrets; '
                f'print(secrets.token_urlsafe(48))"`'
            )
        return key


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or REPO_ROOT / ".env", override=False)
    mode = os.getenv("GUARDRAIL_MODE", "enforce")
    if mode not in ("enforce", "audit"):
        raise ValueError(f"GUARDRAIL_MODE must be 'enforce' or 'audit', got {mode!r}")
    allowlist = os.getenv("PR_URL_ALLOWLIST", "github.com,localhost,127.0.0.1")
    rate_raw = os.getenv("LLM_RATE_PER_MIN", str(DEFAULT_LLM_RATE_PER_MIN))
    try:
        rate = int(rate_raw)
    except ValueError:
        rate = 0
    if not 1 <= rate <= MAX_LLM_RATE_PER_MIN:
        raise ValueError(
            f"LLM_RATE_PER_MIN must be an integer from 1 to {MAX_LLM_RATE_PER_MIN}, got {rate_raw!r}"
        )
    return Settings(
        model_id=os.getenv("MODEL_ID", "nvidia/nemotron-3-ultra-550b-a55b"),
        inference_base_url=os.getenv("INFERENCE_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        nvidia_api_key=os.getenv("NVIDIA_API_KEY", ""),
        checkpoint_db_url=os.getenv("CHECKPOINT_DB_URL", ""),
        guardrail_mode=mode,
        approval_hmac_key=os.getenv("APPROVAL_HMAC_KEY", ""),
        host_db_path=Path(os.getenv("HOST_DB_PATH", str(REPO_ROOT / "data" / "host.sqlite"))),
        pr_url_allowlist=tuple(h.strip() for h in allowlist.split(",") if h.strip()),
        llm_rate_per_min=rate,
        gitea_url=os.getenv("GITEA_URL", "http://localhost:3000"),
        gitea_bot_token=os.getenv("GITEA_BOT_TOKEN", ""),
        gitea_org=os.getenv("GITEA_ORG", "cifixer"),
    )
