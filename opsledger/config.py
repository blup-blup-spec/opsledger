"""Settings. Read from the environment first, then from the .env file."""
import tempfile
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from opsledger.db import ROOT


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT.parent / ".env", env_file_encoding="utf-8-sig",
                                      env_ignore_empty=True, extra="ignore")

    groq_api_key: SecretStr | None = None  # SecretStr hides the key in logs and error messages
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_models: str = "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3.8-27b"

    session_dir: Path = Path(tempfile.gettempdir()) / "opsledger-sessions"

    @property
    def models(self) -> list[str]:
        return [name.strip() for name in self.llm_models.split(",") if name.strip()]
