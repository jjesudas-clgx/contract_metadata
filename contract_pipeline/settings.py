"""Runtime settings: the project's .env file plus environment variables, with defaults for the BigQuery dataset.

Environment variables override the .env file. Key names are case-insensitive (LITELLM_API_KEY = litellm_api_key).
Relative paths are resolved against the project root, so the pipeline runs from any working directory.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "config"
PROMPTS_DIR = PROJECT_ROOT / "prompts"
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"

DEFAULTS = {
    "litellm_api_base": "",
    "litellm_api_key": "",
    "litellm_model": "gemini-4-argon-genaicenter-us",
    "litellm_reasoning_effort": "medium",
    "bq_project": "clgx-docintdisco-app-reg-79bd",
    "bq_dataset": "contract_metadata",
    "bq_location": "US",
    "seller_input_dir": "data/seller",
    "vendor_input_dir": "data/vendor",
    "output_dir": "output",
    "contracts_bucket": "",
    "assistant_model": "",
}


def _path(value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else PROJECT_ROOT / p


@dataclass(frozen=True)
class Settings:
    litellm_api_base: str
    litellm_api_key: str = field(repr=False)
    litellm_model: str
    reasoning_effort: str | None
    bq_project: str
    bq_dataset: str
    bq_location: str
    input_dirs: dict[str, Path]
    output_dir: Path
    contracts_bucket: str = ""
    assistant_model: str = ""

    @classmethod
    def load(cls, env_file: str | Path | None = DEFAULT_ENV_FILE) -> Settings:
        values = dict(DEFAULTS)
        if env_file and Path(env_file).is_file():
            values.update({k.lower(): v for k, v in dotenv_values(env_file).items() if k.lower() in DEFAULTS and v})
        values.update({k.lower(): v for k, v in os.environ.items() if k.lower() in DEFAULTS and v})
        effort = values["litellm_reasoning_effort"].strip()
        return cls(
            litellm_api_base=values["litellm_api_base"].strip(),
            litellm_api_key=values["litellm_api_key"].strip(),
            litellm_model=values["litellm_model"].strip(),
            reasoning_effort=None if effort.lower() in ("", "none") else effort,
            bq_project=values["bq_project"].strip(),
            bq_dataset=values["bq_dataset"].strip(),
            bq_location=values["bq_location"].strip(),
            input_dirs={"seller": _path(values["seller_input_dir"]), "vendor": _path(values["vendor_input_dir"])},
            output_dir=_path(values["output_dir"]),
            contracts_bucket=values["contracts_bucket"].strip().rstrip("/"),
            assistant_model=values["assistant_model"].strip() or values["litellm_model"].strip(),
        )

    @property
    def results_dir(self) -> Path:
        return self.output_dir / "results"

    @property
    def reports_dir(self) -> Path:
        return self.output_dir / "reports"

    @property
    def logs_dir(self) -> Path:
        return self.output_dir / "logs"

    @property
    def transcripts_dir(self) -> Path:
        """Cached model transcriptions of scanned documents too large to attach to a call."""
        return self.output_dir / "transcripts"

    @property
    def ledger_path(self) -> Path:
        return self.output_dir / "litellm_spend.json"

    @property
    def assistant_ledger_path(self) -> Path:
        """Spend of the UI's AI assistant, recorded separately from the pipeline's."""
        return self.output_dir / "assistant_spend.json"
