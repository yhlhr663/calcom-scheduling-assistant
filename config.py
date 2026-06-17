"""Configuration loaded from environment / .env file."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


class ConfigError(RuntimeError):
    """Raised when required configuration is missing."""


@dataclass
class Config:
    calcom_api_key: str
    calcom_base_url: str
    openai_api_key: str
    openai_model: str
    openai_base_url: str | None
    user_name: str
    user_email: str
    user_timezone: str

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            calcom_api_key=os.getenv("CALCOM_API_KEY", "").strip(),
            calcom_base_url=os.getenv("CALCOM_BASE_URL", "https://api.cal.com/v2").strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-5.4").strip(),
            openai_base_url=(os.getenv("OPENAI_BASE_URL") or "").strip() or None,
            user_name=os.getenv("USER_NAME", "").strip(),
            user_email=os.getenv("USER_EMAIL", "").strip(),
            user_timezone=os.getenv("USER_TIMEZONE", "America/Los_Angeles").strip(),
        )

    def validate(self) -> list[str]:
        """Return a list of human-readable problems (empty if all good)."""
        problems: list[str] = []
        if not self.calcom_api_key:
            problems.append("CALCOM_API_KEY is not set.")
        if not self.openai_api_key:
            problems.append("OPENAI_API_KEY is not set.")
        return problems

    def require(self) -> "Config":
        problems = self.validate()
        if problems:
            raise ConfigError(
                "Missing configuration:\n  - "
                + "\n  - ".join(problems)
                + "\n\nCopy .env.example to .env and fill in the values."
            )
        return self
