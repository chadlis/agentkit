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


# A recursive CTE is off the allow-list (SQLITE_RECURSIVE), as in Hypotrail: a cross join of the 3 invoices 16 times (43 million rows) is long enough on any runner.
LONG = "SELECT count(*) FROM " + ", ".join(f"Invoice i{n}" for n in range(16))


def test_a_recursive_query_is_denied(database):
    assert query(database, "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 3) SELECT x FROM n")["error"]["code"] == sql_tool.DENIED_ACTION


def test_the_instruction_cap_stops_a_long_query(database):
    sql = LONG
    result = query(database, sql, sql_tool.QueryCaps(max_instructions=50_000))
    assert result["error"]["code"] == sql_tool.INSTRUCTION_LIMIT


def test_the_time_cap_stops_a_long_query(database):
    sql = LONG
    # No instruction cap in the way: only the time cap can stop it.
    result = query(database, sql, sql_tool.QueryCaps(time_seconds=0.01, max_instructions=10**15))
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


# Drift: the copied policy against Hypotrail's SQL tool at the checkout the end-to-end tests use (the pinned commit in CI).
# The intentional differences are listed in `docs/design.md` ("The tool-using agent"); none of them is compared here.

import ast  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402

from agentkit import conductor  # noqa: E402
from conftest import hypotrail_checkout  # noqa: E402

HYPOTRAIL_SQL_TOOL = Path("src") / "hypotrail" / "agentic" / "sql_tool.py"
HYPOTRAIL_DATA = Path("src") / "hypotrail" / "core" / "data.py"
OWN = Path(sql_tool.__file__)


def twin_or_skip(message: str):
    if os.environ.get("AGENTKIT_REQUIRE_TWIN") == "1":
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture(scope="module")
def hypotrail_tool() -> ast.Module:
    path = hypotrail_checkout() / HYPOTRAIL_SQL_TOOL
    if not path.is_file():
        twin_or_skip(f"no Hypotrail SQL tool at {path}: set HYPOTRAIL_CHECKOUT to a Hypotrail checkout")
    return ast.parse(path.read_text(encoding="utf-8"))


def constant(node: ast.AST):
    """The value of a constant expression of literals and arithmetic: no name is looked up, nothing is called but `frozenset`."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset" and len(node.args) == 1:
        return frozenset(ast.literal_eval(node.args[0]))
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Add)):
        left, right = constant(node.left), constant(node.right)
        return left * right if isinstance(node.op, ast.Mult) else left + right
    return ast.literal_eval(node)


def module_constants(tree: ast.Module) -> dict:
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                found[node.targets[0].id] = constant(node.value)
            except (ValueError, TypeError):
                pass
    return found


def class_named(tree: ast.Module, *names: str) -> ast.ClassDef:
    return next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name in names)


def function_named(scope, name: str) -> ast.FunctionDef:
    return next(node for node in ast.walk(scope) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)


def body_of(function: ast.FunctionDef) -> str:
    """The function's statements without its docstring, as an AST dump: comments, layout and names of the function itself do not count."""
    body = function.body[1:] if function.body and isinstance(function.body[0], ast.Expr) and isinstance(function.body[0].value, ast.Constant) else function.body
    return "\n".join(ast.dump(statement) for statement in body)


def strings_in(scope) -> set[str]:
    return {node.value for node in ast.walk(scope) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def test_the_allow_list_error_codes_and_progress_interval_are_hypotrails(hypotrail_tool):
    theirs, ours = module_constants(hypotrail_tool), module_constants(ast.parse(OWN.read_text(encoding="utf-8")))
    for name in ("ALLOWED_FUNCTIONS", "DENIED_ACTION", "SQL_ERROR", "MULTIPLE_STATEMENTS", "TIME_LIMIT", "INSTRUCTION_LIMIT", "PROGRESS_INTERVAL"):
        assert ours[name] == theirs[name], name
    assert sql_tool.ALLOWED_FUNCTIONS == theirs["ALLOWED_FUNCTIONS"]


def test_the_query_caps_are_hypotrails(hypotrail_tool):
    caps = class_named(hypotrail_tool, "QueryCaps")
    theirs = {node.target.id: constant(node.value) for node in caps.body if isinstance(node, ast.AnnAssign)}
    assert sql_tool.QueryCaps().as_dict() == theirs


def test_the_authorizer_decides_as_hypotrails(hypotrail_tool):
    ours = ast.parse(OWN.read_text(encoding="utf-8"))
    assert body_of(function_named(class_named(ours, "Authorizer"), "__call__")) == body_of(function_named(class_named(hypotrail_tool, "_Authorizer"), "__call__"))
    assert body_of(function_named(ours, "declared_tables")) == body_of(function_named(hypotrail_tool, "declared_tables"))


def test_the_restrictions_of_a_connection_and_the_fetch_are_hypotrails(hypotrail_tool):
    # No attached database, the authorizer, and the progress handler, as `restrict_connection` and `run_query` set them.
    theirs = function_named(hypotrail_tool, "restrict_connection")
    assert "connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)" in ast.unparse(theirs)
    assert "connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)" in ast.unparse(function_named(ast.parse(OWN.read_text(encoding="utf-8")), "run_query"))
    for name in ("_within_size",):
        assert body_of(function_named(ast.parse(OWN.read_text(encoding="utf-8")), name)) == body_of(function_named(hypotrail_tool, name))
    fetch = {"cursor.fetchmany(caps.max_rows + 1)", "connection.set_progress_handler(watcher, PROGRESS_INTERVAL)", "cursor.execute(sql)"}
    for source in (ast.unparse(function_named(hypotrail_tool, "run_query")), ast.unparse(function_named(ast.parse(OWN.read_text(encoding="utf-8")), "run_query"))):
        assert all(line in source for line in fetch)


def test_the_schema_reads_the_same_tables_and_pragmas(hypotrail_tool):
    ours = function_named(ast.parse(OWN.read_text(encoding="utf-8")), "_schema")
    theirs = function_named(hypotrail_tool, "schema_description")
    assert strings_in(ours) == strings_in(theirs) - {theirs.body[0].value.value}


def test_the_tool_descriptions_are_hypotrails(hypotrail_tool):
    declared = {declaration["name"]: declaration for declaration in sql_tool.DECLARATIONS}
    describe = function_named(function_named(hypotrail_tool, "describe_schema"), "execute")
    query_tool = function_named(function_named(hypotrail_tool, "query_readonly"), "execute")
    assert declared["describe_schema"]["description"] == ast.get_docstring(describe)
    summary, _, arguments = ast.get_docstring(query_tool).partition("\n\nArgs:\n")
    assert declared["query_readonly"]["description"] == summary
    assert arguments.strip() == "sql: " + declared["query_readonly"]["input_schema"]["properties"]["sql"]["description"]


def test_the_file_is_opened_as_hypotrail_opens_it():
    path = hypotrail_checkout() / HYPOTRAIL_DATA
    if not path.is_file():
        twin_or_skip(f"no Hypotrail data module at {path}: set HYPOTRAIL_CHECKOUT to a Hypotrail checkout")
    theirs = ast.unparse(function_named(ast.parse(path.read_text(encoding="utf-8")), "open_sqlite_readonly"))
    ours = ast.unparse(function_named(ast.parse(OWN.read_text(encoding="utf-8")), "open_readonly"))
    for line in ("'?mode=ro'", "uri=True", "connection.enable_load_extension(False)"):
        assert line in theirs and line in ours, line


# Run by the Python that runs Hypotrail (`conductor.hypotrail_command`): the kit's own, or a Python 3.13 of its own beside a kit on 3.12.
THEIR_RESULTS = """import importlib.util, sys, types
path, database, sql = sys.argv[1:]
import hypotrail.core.data  # the read-only opener the tool imports
inspect_tool = types.ModuleType("inspect_ai.tool")
inspect_tool.Tool, inspect_tool.tool = object, lambda function: function
for name, module in (("anyio", types.ModuleType("anyio")), ("inspect_ai", types.ModuleType("inspect_ai")), ("inspect_ai.tool", inspect_tool)):
    sys.modules.setdefault(name, module)
spec = importlib.util.spec_from_file_location("hypotrail_sql_tool_at_checkout", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(repr({"query": module.run_query(database, sql), "schema": module.schema_description(database)}))
"""


def hypotrail_sql_tool_results(database: Path, sql: str) -> dict:
    """What Hypotrail's SQL tool module at the checkout returns for `sql` and for the schema, loaded without Inspect: `run_query` and `schema_description` need neither Inspect nor anyio, so the two are stood in for, and only the tools' wrappers would use them."""
    path = hypotrail_checkout() / HYPOTRAIL_SQL_TOOL
    python = conductor.hypotrail_command()[0]
    found = subprocess.run([python, "-c", "import hypotrail.core.data"], capture_output=True, text=True)
    if found.returncode != 0:
        twin_or_skip(f"Hypotrail is not installed for {python}: uv pip install ./hypotrail, or name a Python that has it in {conductor.HYPOTRAIL_PYTHON}")
    if not path.is_file():
        twin_or_skip(f"no Hypotrail SQL tool at {path}: set HYPOTRAIL_CHECKOUT to a Hypotrail checkout")
    done = subprocess.run([python, "-c", THEIR_RESULTS, str(path), str(database), sql], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return ast.literal_eval(done.stdout)


@pytest.mark.parametrize("sql", [
    "SELECT InvoiceId, round(Total, 2) FROM Invoice ORDER BY InvoiceId",
    "SELECT c.Country, count(*) FROM Invoice i JOIN Customer c ON c.CustomerId = i.CustomerId WHERE c.FirstName LIKE 'A%' GROUP BY c.Country",
    "DELETE FROM Invoice", "ATTACH DATABASE ':memory:' AS other", "PRAGMA table_info(Invoice)", "SELECT random()",
    "SELECT name FROM sqlite_master", "SELECT 1; SELECT 2", "SELEC 1",
    "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 3) SELECT x FROM n",
])
def test_both_tools_give_the_same_result_on_the_same_file(database, sql):
    theirs = hypotrail_sql_tool_results(database, sql)
    # Hypotrail's results cross a process as their `repr`, read back as the same Python values.
    ours, their = sql_tool.run_query(database, sql, "agentkit-test-1"), theirs["query"]
    assert their.pop("tool_call_id").startswith("hypotrail-") and ours.pop("tool_call_id") == "agentkit-test-1"
    assert ours == their
    assert sql_tool.schema_description(database) == theirs["schema"]
