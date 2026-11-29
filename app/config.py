from pathlib import Path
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

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def data_dir(self) -> Path:
        return Path("./data")

settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
