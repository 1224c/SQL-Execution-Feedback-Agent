import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field, SecretStr


class DatabaseConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=3306, ge=1, le=65535)
    user: str = ""
    password: SecretStr = SecretStr("")
    name: str = "sql_agent_db"
    charset: str = "utf8mb4"
    connect_timeout: float = Field(default=5, gt=0, le=60)


class LLMConfig(BaseModel):
    api_key: SecretStr = SecretStr("")
    base_url: str | None = None
    model: str = ""
    temperature: float = Field(default=0, ge=0, le=2)
    timeout: float = Field(default=60, gt=0, le=3600)


class RunConfig(BaseModel):
    repair_enabled: bool = True
    max_repairs: int = Field(default=3, ge=0)
    max_retries: int = Field(default=1, ge=0)
    max_timeout_retries: int = Field(default=0, ge=0)
    sql_timeout: float = Field(default=5, gt=0, le=3600)
    task_timeout: float = Field(default=90, gt=0, le=86400)
    max_rows: int = Field(default=1000, ge=1)
    min_repair_confidence: float = Field(default=0.6, ge=0, le=1)


class Settings(BaseModel):
    db: DatabaseConfig
    llm: LLMConfig
    run: RunConfig
    log_dir: Path = Path("logs")

    @classmethod
    def load(cls) -> "Settings":
        load_dotenv(dotenv_path=Path.cwd() / ".env")

        def from_env(model: type[BaseModel], prefix: str = "") -> dict[str, str]:
            return {
                field: value
                for field in model.model_fields
                if (value := os.getenv(prefix + field.upper()))
            }

        return cls.model_validate({
            "db": from_env(DatabaseConfig, "DB_"),
            "llm": from_env(LLMConfig, "LLM_"),
            "run": from_env(RunConfig),
            "log_dir": os.getenv("LOG_DIR") or "logs",
        })
