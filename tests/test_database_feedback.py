import pytest

from app.agent.feedback_analyzer import analyze
from app.database.sql_validator import validate_sql
from app.schemas import ErrorType, ExecutionResult


@pytest.mark.parametrize("sql", [
    "SELECT name, age FROM employee WHERE age > 25",
    "WITH names AS (SELECT name FROM employee) SELECT name FROM names",
    "SELECT id FROM employee UNION ALL SELECT id FROM department",
    "SELECT 1 WHERE EXISTS (SELECT 1 FROM employee)",
    "SELECT count(*), sum(salary) FROM employee",
    "SELECT '100%; SELECT' AS label;",
    "SELECT 1; -- comment",
])
def test_read_only(sql):
    assert validate_sql(sql, "sql_agent_db").error is None


@pytest.mark.parametrize("sql", [
    "DELETE FROM employee",
    "UPDATE employee SET age = 2",
    "DROP TABLE employee",
    "CREATE TABLE employee (id INT)",
    "ALTER TABLE employee DROP COLUMN name",
    "INSERT INTO employee VALUES (1)",
    "SELECT 1; SELECT 2",
    "SELECT 1;;",
    "SELECT 10--1",
    "SELECT name INTO OUTFILE 'test.csv' FROM employee",
    "SELECT name FROM employee INTO DUMPFILE 'test.csv'",
    "SELECT * FROM employee FOR UPDATE",
    "SELECT * FROM employee LOCK IN SHARE MODE",
    "SELECT 1 INTO @variable",
    "SELECT @variable := 1",
    "SELECT /*! 1 */",
    "SELECT /*+ MAX_EXECUTION_TIME(0) */ 1",
    "SELECT LOAD_FILE('sample.txt')",
    "SELECT GET_LOCK('sample', 1)",
    "SELECT external_schema.some_function()",
    "SELECT * FROM mysql.user",
    "EXPLAIN SELECT 1",
    "",
])
def test_unsafe(sql):
    assert validate_sql(sql, "sql_agent_db").error is not None


@pytest.mark.parametrize(("code", "message", "expected", "transient"), [
    (1054, "unhelpful message", ErrorType.UNKNOWN_COLUMN, False),
    (1146, "not found", ErrorType.UNKNOWN_TABLE, False),
    (1064, "Unknown column", ErrorType.SYNTAX_ERROR, False),
    (3024, "statement time limit exceeded", ErrorType.TIMEOUT, False),
    (2003, "could not connect", ErrorType.CONNECTION_ERROR, True),
    (1049, "Unknown database", ErrorType.CONNECTION_ERROR, False),
    (1142, "denied", ErrorType.PERMISSION_ERROR, False),
    (1292, "type", ErrorType.TYPE_ERROR, False),
    (1205, "lock wait", ErrorType.RESOURCE_ERROR, True),
    (None, "Unknown column foo", ErrorType.UNKNOWN_COLUMN, False),
    (9999, "unclassified", ErrorType.UNKNOWN_ERROR, False),
])
def test_feedback_codes_first(code, message, expected, transient):
    feedback = analyze(ExecutionResult(success=False, error_code=code, error_message=message))
    assert feedback.error_type == expected
    assert feedback.error_message == message
    assert feedback.is_transient == transient


@pytest.mark.parametrize("rows", [[], [(1,)]])
def test_success_and_empty(rows):
    feedback = analyze(ExecutionResult(success=True, rows=rows))
    assert feedback.status == "success"
    assert feedback.error_type == ErrorType.SUCCESS
    assert feedback.row_count == len(rows)
