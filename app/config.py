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
    # Job discovery
    discovery_enabled: bool = True
    discovery_config_path: str = "./discovery.json"
    discovery_interval_minutes: int = 360
    discovery_auto_queue: bool = False  # create Applications for newly discovered jobs
    discovery_max_enrich_per_source: int = 50  # detail-page fetches per source per run
    discovery_min_delay_seconds: float = 2.0  # per-host politeness delay
    discovery_user_agent: str = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    # Aggregators whose ToS prohibit scraping. OFF until explicitly approved.
    linkedin_enabled: bool = False
    indeed_enabled: bool = False
    aggregator_max_results_per_search: int = 100
    # Adzuna job search API (free key: https://developer.adzuna.com)
    adzuna_app_id: str | None = None
    adzuna_app_key: str | None = None
    # Job-alert emails read over IMAP (Gmail: imap.gmail.com + an app password)
    email_imap_host: str = "imap.gmail.com"
    email_imap_port: int = 993
    email_imap_user: str | None = None
    email_imap_password: str | None = None
    email_imap_folder: str = "INBOX"
    email_alerts_lookback_days: int = 7
    # GeoNames city data for the home-area location focus (downloaded on first use)
    geonames_dir: str = "./data/geonames"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def data_dir(self) -> Path:
        return Path("./data")

settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
