from sqlalchemy import inspect

from app.config import DatabaseConfig
from app.database.connection import make_engine
from app.utils.deadline import run_bounded


class SchemaReader:
    def __init__(self, config: DatabaseConfig):
        self.config = config

    def read(self, timeout: float) -> str:
        return run_bounded(lambda: self._read(timeout), timeout)

    def _read(self, timeout: float) -> str:
        with make_engine(self.config, timeout).connect() as connection:
            inspector = inspect(connection)
            sections = [f"Database: {self.config.name}"]
            for table in sorted(inspector.get_table_names()):
                primary_key = set(inspector.get_pk_constraint(table).get("constrained_columns") or [])
                columns = []
                for column in inspector.get_columns(table):
                    suffix = ", PRIMARY KEY" if column["name"] in primary_key else ""
                    columns.append(f"- {column['name']}: {column['type']}{suffix}")
                sections.append("\n".join([f"Table: {table}", "Columns:", *columns]))
            return "\n\n".join(sections)
