"""Run the normal pytest entry point with project-owned temporary MySQL only."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.database.connection import check_database
from app.evaluation.experiment_setup import isolated_mysql


def main() -> int:
    os.chdir(ROOT)
    with isolated_mysql() as database:
        args = ["-m", "pytest", *sys.argv[1:]]
        print("Python:", sys.version.split()[0], "MySQL:", check_database(database), flush=True)
        print("Command:", subprocess.list2cmdline([sys.executable, *args]), flush=True)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("DB_", "LLM_")) and key not in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY")}
        env.update(PYTHON_DOTENV_DISABLED="1", PYTHONUTF8="1", RUN_MYSQL_TESTS="1",
                   DB_HOST=database.host, DB_PORT=str(database.port), DB_USER=database.user,
                   DB_PASSWORD=database.password.get_secret_value(), DB_NAME=database.name, DB_CHARSET=database.charset,
                   REPAIR_ENABLED="1", MAX_REPAIRS="3", MAX_RETRIES="1", MAX_ROWS="1000", SQL_TIMEOUT="5",
                   TASK_TIMEOUT="90")
        return subprocess.run([sys.executable, *args], env=env, timeout=180).returncode


if __name__ == "__main__":
    raise SystemExit(main())
