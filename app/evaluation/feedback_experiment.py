"""实验一。启动一次性 MySQL，逐项核对反馈发生位置、类别和原始代码。"""
import argparse
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pymysql

from app.agent.orchestrator import Orchestrator
from app.config import DatabaseConfig, RunConfig
from app.database.connection import check_database
from app.database.sql_executor import SQLExecutor
from app.evaluation.benchmark_runner import load_cases
from app.evaluation.result_comparator import ResultComparator
from app.schemas import Strategy
from app.utils.logger import ExperimentLogger


@contextmanager
def isolated_mysql():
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


def scenarios():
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
        Scenario("connection", "SELECT 1", "CONNECTION_ERROR", 2003, stage="connection", source="driver"),
        Scenario("permission", "SELECT name FROM employee", "PERMISSION_ERROR", 1142),
        Scenario("semantic", cases["case_006"].initial_sql, "SUCCESS", rows=1,
                 reference=cases["case_006"].reference_sql),
        Scenario("validation", "SELECT 1; SELECT 2", "SAFETY_ERROR", stage="validation", source="validator"),
    ]


def run_experiment(db: DatabaseConfig, repetitions: int) -> bool:
    version = check_database(db)
    experiment_id = str(uuid4())
    logger = ExperimentLogger(Path("logs/experiment_1") / experiment_id, (db.password.get_secret_value(),))
    config = RunConfig(sql_timeout=5, max_retries=0, max_repairs=0)
    rows = []
    print(f"MySQL {version}   {logger.directory}")
    with socket.socket() as offline:
        # 占用一个未监听的本机端口，制造真实连接拒绝，无需停止数据库。
        offline.bind(("127.0.0.1", 0))
        regular = SQLExecutor(db, config.max_rows)
        special = {
            "timeout": SQLExecutor(db, config.max_rows, server_timeout_ms=50),
            "connection": SQLExecutor(db.model_copy(update={"port": offline.getsockname()[1]}), config.max_rows),
            "permission": SQLExecutor(db.model_copy(update={"user": "limited"}), config.max_rows),
        }
        for repetition in range(1, repetitions + 1):
            for case in scenarios():
                executor = special.get(case.name, regular)
                agent = Orchestrator(executor.execute, config, database_name=db.name)
                run = agent.run(case.sql, strategy=Strategy.DIRECT)
                run.case_id, run.repetition, run.experiment_id = case.name, repetition, experiment_id
                attempt = run.attempts[0]
                feedback = attempt.feedback
                if case.reference:
                    reference = regular.execute(case.reference, config.sql_timeout)
                    comparison = ResultComparator().compare(run.result, reference, ordered=False)
                    run.result_correct, run.evaluation_reason = comparison.correct, comparison.reason
                passed = (
                    feedback.error_type == case.expected and feedback.error_code == case.code
                    and feedback.row_count == case.rows and feedback.stage == case.stage
                    and feedback.source == case.source and attempt.submitted == (case.stage == "execution")
                    and (case.reference is None or run.result_correct is False)
                    and (run.final_status == "success") == (case.expected == "SUCCESS")
                )
                logger.log_run(run, {"mysql_version": version, "expected": case.expected, "passed": passed,
                                     "server_timeout_ms": executor.server_timeout_ms, "sql_timeout": config.sql_timeout})
                row = dict(repetition=repetition, case_id=case.name, expected=case.expected,
                           stage=feedback.stage, source=feedback.source, submitted=attempt.submitted,
                           actual=feedback.error_type.value, code=feedback.error_code, rows=feedback.row_count,
                           correct=run.result_correct, passed=passed, run_id=run.run_id)
                rows.append(row)
                print(repetition, case.name, feedback.stage, feedback.source, feedback.error_type,
                      feedback.error_code, feedback.row_count, "PASS" if passed else "FAIL")
    logger.log_summary(rows)
    print(f"{sum(row['passed'] for row in rows)}/{len(rows)} passed")
    return all(row["passed"] for row in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=1)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    with isolated_mysql() as database:
        success = run_experiment(database, args.repetitions)
    raise SystemExit(0 if success else 1)
