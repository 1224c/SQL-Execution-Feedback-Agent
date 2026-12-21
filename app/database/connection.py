from dataclasses import dataclass

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from app.config import DatabaseConfig
from app.utils.deadline import run_bounded


@dataclass(frozen=True)
class DatabaseIssue:
    code: int | None
    message: str


def describe_error(exc: Exception) -> DatabaseIssue:
    original = exc.orig if isinstance(exc, DBAPIError) else exc
    if original.args and isinstance(original.args[0], int):
        return DatabaseIssue(original.args[0], str(original.args[-1]))
    return DatabaseIssue(None, str(original) or type(original).__name__)


def make_engine(config: DatabaseConfig, timeout: float) -> Engine:
    if not config.user:
        raise ValueError("DB_USER is required")
    url = URL.create(
        "mysql+pymysql", username=config.user, password=config.password.get_secret_value(),
        host=config.host, port=config.port, database=config.name, query={"charset": config.charset},
    )
    # 独立连接便于在结果截断时直接丢弃连接，避免通过回滚读完整个结果集。
    return create_engine(
        url, poolclass=NullPool, hide_parameters=True,
        connect_args={
            "connect_timeout": min(config.connect_timeout, timeout),
            "read_timeout": timeout,
            "write_timeout": timeout,
        },
    )


def check_database(config: DatabaseConfig) -> str:
    def probe() -> str:
        with make_engine(config, config.connect_timeout).connect() as connection:
            return str(connection.exec_driver_sql("SELECT VERSION()").scalar_one())

    return run_bounded(probe, config.connect_timeout)
