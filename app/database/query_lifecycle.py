"""每次 SQL 调用的写入证据与独立的 MySQL 会话收尾。"""
from threading import Lock
from time import monotonic, sleep

import pymysql
from pymysql.constants import COMMAND

from app.config import DatabaseConfig
from app.schemas import ExecutionIO

SERVER_CLEANUP_SECONDS = 2.0


class QueryLifecycle:
    def __init__(self, deadline: float):
        self.deadline = deadline
        self.lock = Lock()
        self.cancelled = False
        self.opening = False
        self.server_uuid: str | None = None
        self.statement_done = False
        self.io = ExecutionIO()

    def check(self) -> None:
        if self.cancelled or monotonic() >= self.deadline:
            raise TimeoutError("SQL deadline reached before database write")

    def connect(self, *args, **kwargs):
        with self.lock:
            self.check()
            self.opening = True
        connection = TrackedConnection(self, *args, **kwargs)
        with self.lock:
            self.io.session_id = connection.thread_id()
            cancelled = self.cancelled
        if cancelled:
            connection.close()
            raise TimeoutError("SQL cancelled while connecting")
        return connection

    def cancel(self) -> tuple[bool, int | None, str | None]:
        with self.lock:
            self.cancelled = True
            return self.opening, self.io.session_id, self.server_uuid

    def confirm_response(self, *, finished: bool = False) -> None:
        with self.lock:
            self.io.send_status = "server_confirmed"
            self.statement_done |= finished


class TrackedConnection(pymysql.connections.Connection):
    def __init__(self, lifecycle: QueryLifecycle, *args, **kwargs):
        self.lifecycle = lifecycle
        self.target_query = False
        self.target_writing = False
        super().__init__(*args, **kwargs)

    def _execute_command(self, command, sql):
        self.target_writing = self.target_query and command == COMMAND.COM_QUERY
        try:
            super()._execute_command(command, sql)
            if self.target_writing:
                with self.lifecycle.lock:
                    self.lifecycle.io.send_status = "sent"
        finally:
            self.target_writing = False

    def _write_bytes(self, data):
        if self.target_writing:
            with self.lifecycle.lock:
                self.lifecycle.check()
                # 从此点到 sendall 返回之间，可能只写出部分数据。
                self.lifecycle.io.send_status = "unknown"
        super()._write_bytes(data)


def terminate_and_confirm(config: DatabaseConfig, session_id: int, server_uuid: str, deadline: float) -> bool:
    remaining = deadline - monotonic()
    if remaining <= 0:
        return False
    with pymysql.connect(
        host=config.host, port=config.port, user=config.user, password=config.password.get_secret_value(),
        charset=config.charset, autocommit=True, connect_timeout=min(remaining, config.connect_timeout),
        read_timeout=remaining, write_timeout=remaining,
    ) as control, control.cursor() as cursor:
        cursor.execute("SELECT @@server_uuid")
        if cursor.fetchone()[0] != server_uuid or monotonic() >= deadline:
            return False
        try:
            control.kill(session_id)
        except pymysql.MySQLError as exc:
            if exc.args[:1] != (1094,):  # 会话可能刚好自行关闭。
                raise
        while monotonic() < deadline:
            cursor.execute("SELECT ID FROM information_schema.PROCESSLIST WHERE ID = %s", (session_id,))
            if cursor.fetchone() is None:
                return True
            sleep(0.01)
    return False
