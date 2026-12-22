"""实验一和实验二共用的临时数据库、故障条件与案例输入。"""
import argparse
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pymysql

from app.config import DatabaseConfig
from app.database.sql_executor import SQLExecutor
from app.evaluation.benchmark_runner import load_cases
from app.schemas import AttemptRecord


@contextmanager
def isolated_mysql(*, observer_password: str | None = None) -> Iterator[DatabaseConfig]:
    binary = shutil.which("mysqld")
    if not binary:
        raise SystemExit("请将 MySQL 8 的 bin 目录加入 PATH")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # 一次性账户与数据目录，忽略本机服务配置，不使用项目 .env。
    password = secrets.token_hex(24)
    stop_password = secrets.token_hex(24)
    with tempfile.TemporaryDirectory(prefix="sql-feedback-") as folder:
        root = Path(folder)
        init = root / "bootstrap.sql"
        demo = Path("data/init_demo.sql").read_text(encoding="utf-8")
        # MySQL init-file 要求每行一条语句。这里只读取项目自带的固定演示脚本。
        lines = " ".join(line for line in demo.splitlines() if not line.startswith("--"))
        statements = [part.strip() + ";" for part in lines.split(";") if part.strip()]
        statements.extend([
            f"CREATE USER 'reader'@'127.0.0.1' IDENTIFIED BY '{password}';",
            "GRANT SELECT ON sql_agent_db.* TO 'reader'@'127.0.0.1';",
            f"CREATE USER 'limited'@'127.0.0.1' IDENTIFIED BY '{password}';",
            "GRANT SELECT ON sql_agent_db.department TO 'limited'@'127.0.0.1';",
            f"CREATE USER 'stopper'@'127.0.0.1' IDENTIFIED BY '{stop_password}';",
            "GRANT SHUTDOWN ON *.* TO 'stopper'@'127.0.0.1';",
        ])
        if observer_password is not None:
            if not observer_password.isascii() or not observer_password.isalnum():
                raise ValueError("Observer password must be alphanumeric")
            statements.extend([
                f"CREATE USER 'observer'@'127.0.0.1' IDENTIFIED BY '{observer_password}';",
                "GRANT PROCESS ON *.* TO 'observer'@'127.0.0.1';",
                "GRANT SELECT ON mysql.general_log TO 'observer'@'127.0.0.1';",
                "GRANT SELECT, UPDATE, LOCK TABLES ON sql_agent_db.* TO 'observer'@'127.0.0.1';",
                "SET GLOBAL log_output = 'TABLE';", "SET GLOBAL general_log = ON;",
            ])
        init.write_text("\n".join(statements) + "\n", encoding="utf-8")
        base = [binary, "--no-defaults", f"--datadir={root.as_posix()}/data",
                f"--log-error={root.as_posix()}/server.log"]
        subprocess.run([*base, "--initialize"], check=True, timeout=60)
        server = subprocess.Popen([
            *base, "--mysqlx=OFF", "--skip-name-resolve", "--bind-address=127.0.0.1",
            f"--port={port}", f"--init-file={init.as_posix()}",
        ])
        admin = None
        try:
            deadline = time.monotonic() + 30
            while server.poll() is None and time.monotonic() < deadline:
                try:
                    admin = pymysql.connect(host="127.0.0.1", port=port, user="stopper",
                                            password=stop_password, connect_timeout=2, read_timeout=5)
                    break
                except pymysql.OperationalError:
                    time.sleep(0.2)
            if admin is None:
                raise RuntimeError("独立 MySQL 启动失败，请检查 mysqld 版本和临时目录权限")
            yield DatabaseConfig(port=port, user="reader", password=password)
        finally:
            try:
                if admin is not None:
                    with admin, admin.cursor() as cursor:
                        cursor.execute("SHUTDOWN")
                    server.wait(timeout=20)
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=10)


@dataclass(frozen=True)
class Scenario:
    name: str
    sql: str
    expected: str
    code: int | None = None
    rows: int | None = None
    stage: str = "execution"
    source: str = "mysql"
    reference: str | None = None
    send_status: Literal["not_sent", "server_confirmed"] = "server_confirmed"


def scenarios() -> list[Scenario]:
    cases = {case.case_id: case for case in load_cases(Path("data/benchmark.json"))}
    # 聚合必须扫描大量组合，避免 LIMIT 或客户端截断提前结束。仅在临时库运行。
    joins = " CROSS JOIN ".join(f"employee e{i}" for i in range(10))
    return [
        Scenario("normal", cases["case_001"].initial_sql, "SUCCESS", rows=5),
        Scenario("syntax", cases["case_004"].initial_sql, "SYNTAX_ERROR", 1064),
        Scenario("column", cases["case_002"].initial_sql, "UNKNOWN_COLUMN", 1054),
        Scenario("table", cases["case_003"].initial_sql, "UNKNOWN_TABLE", 1146),
        Scenario("empty", cases["case_005"].initial_sql, "SUCCESS", rows=0),
        Scenario("timeout", f"SELECT SUM(e0.age + e9.age) FROM {joins}", "TIMEOUT", 3024),
        Scenario("connection", "SELECT 1", "CONNECTION_ERROR", 2003, stage="connection", source="driver",
                 send_status="not_sent"),
        Scenario("permission", "SELECT name FROM employee", "PERMISSION_ERROR", 1142),
        Scenario("semantic", cases["case_006"].initial_sql, "SUCCESS", rows=1,
                 reference=cases["case_006"].reference_sql),
        Scenario("validation", "SELECT 1; SELECT 2", "SAFETY_ERROR", stage="validation", source="validator",
                 send_status="not_sent"),
    ]


@contextmanager
def experiment_executors(
    db: DatabaseConfig, max_rows: int,
) -> Iterator[tuple[SQLExecutor, dict[str, SQLExecutor]]]:
    # 占用一个未监听的端口，制造真实连接拒绝，无需停止 MySQL。
    with socket.socket() as offline:
        offline.bind(("127.0.0.1", 0))
        regular = SQLExecutor(db, max_rows)
        special = {
            "timeout": SQLExecutor(db, max_rows, server_timeout_ms=50),
            "connection": SQLExecutor(db.model_copy(update={"port": offline.getsockname()[1]}), max_rows),
            "permission": SQLExecutor(db.model_copy(update={"user": "limited"}), max_rows),
        }
        yield regular, special


def matches_feedback(attempt: AttemptRecord, expected: Scenario) -> bool:
    feedback = attempt.feedback
    return (
        feedback.error_type == expected.expected and feedback.error_code == expected.code
        and feedback.stage == expected.stage and feedback.source == expected.source
        and feedback.io.send_status == expected.send_status
        and attempt.submitted == (expected.send_status == "server_confirmed")
    )


def run_cli(description: str | None, run_experiment: Callable[[DatabaseConfig, int], bool]) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--repetitions", type=int, default=1)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    with isolated_mysql() as database:
        return 0 if run_experiment(database, args.repetitions) else 1
