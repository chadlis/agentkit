"""The read-only SQL tool (`agentkit.adapters.sql_tool`): SQLite itself refuses every write, attach, pragma and unlisted function, on a small database the test writes. Offline."""

import sqlite3
from pathlib import Path

import pytest

from agentkit.adapters import sql_tool


def small_database(path: Path) -> Path:
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE Customer (CustomerId INTEGER PRIMARY KEY, FirstName TEXT, Country TEXT);"
        "CREATE TABLE Invoice (InvoiceId INTEGER PRIMARY KEY, CustomerId INTEGER REFERENCES Customer(CustomerId), Total REAL);"
        "INSERT INTO Customer VALUES (1, 'Ana', 'Brazil'), (2, 'Bo', 'Norway');"
        "INSERT INTO Invoice VALUES (10, 1, 1.98), (11, 1, 3.96), (12, 2, 0.99);"
    )
    connection.commit()
    connection.close()
    return path


@pytest.fixture
def database(tmp_path) -> Path:
    return small_database(tmp_path / "small.sqlite")


def query(database: Path, sql: str, caps: sql_tool.QueryCaps = sql_tool.QueryCaps()) -> dict:
    return sql_tool.run_query(database, sql, "agentkit-test-1", caps)


def test_a_select_returns_columns_rows_and_the_minted_id(database):
    result = query(database, "SELECT InvoiceId, round(Total, 2) AS Total FROM Invoice WHERE CustomerId = 1 ORDER BY InvoiceId")
    assert result == {"columns": ["InvoiceId", "Total"], "rows": [[10, 1.98], [11, 3.96]], "row_count": 2, "truncated": False, "error": None, "tool_call_id": "agentkit-test-1"}


def test_a_join_with_allowed_functions_and_like_runs(database):
    result = query(database, "SELECT c.Country, count(*), round(sum(i.Total), 2) FROM Invoice i JOIN Customer c ON c.CustomerId = i.CustomerId WHERE lower(c.FirstName) LIKE 'a%' GROUP BY c.Country")
    assert (result["error"], result["rows"]) == (None, [["Brazil", 2, 5.94]])


@pytest.mark.parametrize("sql", [
    pytest.param("INSERT INTO Customer VALUES (3, 'Cy', 'Peru')", id="insert"),
    pytest.param("UPDATE Invoice SET Total = 0", id="update"),
    pytest.param("DELETE FROM Invoice", id="delete"),
    pytest.param("DROP TABLE Invoice", id="drop"),
    pytest.param("CREATE TABLE Extra (x)", id="create"),
    pytest.param("PRAGMA writable_schema = 1", id="pragma-write"),
    pytest.param("PRAGMA table_info(Invoice)", id="pragma-read"),
    pytest.param("ATTACH DATABASE ':memory:' AS other", id="attach"),
    pytest.param("BEGIN", id="transaction"),
    pytest.param("VACUUM", id="vacuum"),
    pytest.param("SELECT load_extension('x')", id="load-extension"),
    pytest.param("SELECT random()", id="unlisted-function"),
    pytest.param("SELECT name FROM sqlite_master", id="system-table"),
    pytest.param("SELECT * FROM pragma_table_info('Invoice')", id="pragma-table-function"),
    pytest.param("SELECT * FROM json_each('[1]')", id="table-valued-function"),
    pytest.param("WITH t AS (SELECT 1) INSERT INTO Customer SELECT 9, 'x', 'y' FROM t", id="cte-insert"),
])
def test_every_action_off_the_allow_list_is_denied_by_sqlite_and_the_file_is_unchanged(database, sql):
    before = sql_tool.sha256(database)
    result = query(database, sql)
    assert result["error"] is not None and result["error"]["code"] == sql_tool.DENIED_ACTION, result
    assert result["rows"] == []
    assert sql_tool.sha256(database) == before


def test_the_file_is_opened_read_only_even_without_the_authorizer(database):
    connection = sql_tool.open_readonly(database)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        connection.execute("INSERT INTO Customer VALUES (3, 'Cy', 'Peru')")
    connection.close()


def test_two_statements_in_one_call_are_refused(database):
    result = query(database, "SELECT 1; SELECT 2")
    assert result["error"]["code"] == sql_tool.MULTIPLE_STATEMENTS


def test_a_sql_error_is_reported_as_one(database):
    assert query(database, "SELEC 1")["error"]["code"] == sql_tool.SQL_ERROR


def test_the_row_cap_marks_the_result_truncated(database):
    result = query(database, "SELECT InvoiceId FROM Invoice", sql_tool.QueryCaps(max_rows=2))
    assert (result["row_count"], result["truncated"]) == (2, True)


def test_the_size_cap_marks_the_result_truncated(database):
    result = query(database, "SELECT InvoiceId, Total FROM Invoice", sql_tool.QueryCaps(max_bytes=60))
    assert result["truncated"] is True and result["row_count"] < 3


# A recursive CTE is off the allow-list (SQLITE_RECURSIVE), as in Hypotrail: a cross join of the 3 invoices 14 times is long enough.
LONG = "SELECT count(*) FROM " + ", ".join(f"Invoice i{n}" for n in range(14))


def test_a_recursive_query_is_denied(database):
    assert query(database, "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 3) SELECT x FROM n")["error"]["code"] == sql_tool.DENIED_ACTION


def test_the_instruction_cap_stops_a_long_query(database):
    sql = LONG
    result = query(database, sql, sql_tool.QueryCaps(max_instructions=50_000))
    assert result["error"]["code"] == sql_tool.INSTRUCTION_LIMIT


def test_the_time_cap_stops_a_long_query(database):
    sql = LONG
    result = query(database, sql, sql_tool.QueryCaps(time_seconds=0.05))
    assert result["error"]["code"] == sql_tool.TIME_LIMIT


def test_the_schema_lists_tables_columns_and_foreign_keys_and_no_row(database):
    schema = sql_tool.schema_description(database)
    assert [table["name"] for table in schema["tables"]] == ["Customer", "Invoice"]
    invoice = schema["tables"][1]
    assert [column["name"] for column in invoice["columns"]] == ["InvoiceId", "CustomerId", "Total"]
    assert invoice["foreign_keys"] == [{"from": "CustomerId", "table": "Customer", "to": "CustomerId"}]
    assert "Ana" not in repr(schema)


def test_the_authorizer_alone_refuses_writes_on_a_writable_connection(database):
    connection = sqlite3.connect(database)
    connection.set_authorizer(sql_tool.Authorizer(sql_tool.declared_tables(connection)))
    for sql in ("INSERT INTO Customer VALUES (3, 'Cy', 'Peru')", "DELETE FROM Invoice", "DROP TABLE Invoice", "ATTACH DATABASE ':memory:' AS other"):
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            connection.execute(sql)
    connection.close()


def test_the_attach_limit_alone_refuses_an_attach(database):
    connection = sql_tool.open_readonly(database)
    connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    with pytest.raises(sqlite3.OperationalError, match="too many attached databases"):
        connection.execute("ATTACH DATABASE ':memory:' AS other")
    connection.close()


def test_a_database_that_cannot_be_opened_is_a_result_with_an_error_not_a_crash(tmp_path):
    missing = tmp_path / "missing.sqlite"
    assert sql_tool.run_query(missing, "SELECT 1", "x")["error"]["code"] == sql_tool.SQL_ERROR
    assert sql_tool.schema_description(missing)["error"]["code"] == sql_tool.SQL_ERROR
    assert not missing.exists()
