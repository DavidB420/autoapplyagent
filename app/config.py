from pathlib import Path
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    database_url: str = "sqlite:///./data/job_agent.db"
    host: str = "0.0.0.0"
    port: int = 8000
    worker_poll_seconds: float = 3.0
    max_applications_per_run: int = 10
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    auto_submit: bool = False

    # ATS apply worker
    browser_headless: bool = True  # set false to watch / step in on NEEDS_HUMAN
    credentials_key: str | None = None  # Fernet key for stored ATS logins
    max_applications_per_day: int = 20
    apply_delay_min_seconds: float = 60  # randomized pause between application starts
    apply_delay_max_seconds: float = 300
    paused_session_timeout_minutes: float = 60  # close a paused browser page after this

    @field_validator("max_applications_per_day")
    @classmethod
    def daily_cap_nonnegative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("MAX_APPLICATIONS_PER_DAY must be zero or greater")
        return value

    @model_validator(mode="after")
    def validate_apply_delay(self):
        if self.apply_delay_min_seconds < 0 or self.apply_delay_max_seconds < 0:
            raise ValueError("application delays must be zero or greater")
        if self.apply_delay_min_seconds > self.apply_delay_max_seconds:
            raise ValueError("APPLY_DELAY_MIN_SECONDS cannot exceed APPLY_DELAY_MAX_SECONDS")
        if self.paused_session_timeout_minutes < 0:
            raise ValueError("PAUSED_SESSION_TIMEOUT_MINUTES must be zero or greater")
        return self

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def data_dir(self) -> Path:
        return Path("./data")

settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
