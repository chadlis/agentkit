"""The read-only SQL tools of the tool-using agent: `describe_schema` and `query_readonly`, on one SQLite file the kit names.

The policy is the one of Hypotrail's Chinook agent (`src/hypotrail/agentic/sql_tool.py`, its AG-03 allow-list and AG-04 caps), re-implemented with the standard library so that the kit does not import Hypotrail or Inspect. SQLite decides what runs; this module never reads the SQL text:

- the file is opened read-only (`mode=ro` URI) for each query, and no database may be attached (`SQLITE_LIMIT_ATTACHED` 0);
- an authorizer allows SELECT, reads of the tables the file itself declares (so never its system tables), and thirteen functions (`count`, `sum`, `avg`, `min`, `max`, `round`, `lower`, `upper`, `coalesce`, `ifnull`, `strftime`, `like`, `glob`); every other action is denied: writes, DDL, ATTACH, PRAGMA, transactions, extension loading, any other function;
- `execute` runs a single statement;
- a progress handler stops a query after 1 s or 100,000,000 VM instructions, and at most 200 rows and 64 KiB of content are returned, marked `truncated`.

A refused or failed statement is a result whose `error.code` is `DENIED_ACTION`, `SQL_ERROR`, `MULTIPLE_STATEMENTS`, `TIME_LIMIT` or `INSTRUCTION_LIMIT`, as Hypotrail's."""

import hashlib
import json
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path

DENIED_ACTION = "DENIED_ACTION"
SQL_ERROR = "SQL_ERROR"
MULTIPLE_STATEMENTS = "MULTIPLE_STATEMENTS"
TIME_LIMIT = "TIME_LIMIT"
INSTRUCTION_LIMIT = "INSTRUCTION_LIMIT"
PROGRESS_INTERVAL = 1000
ALLOWED_FUNCTIONS = frozenset({"count", "sum", "avg", "min", "max", "round", "lower", "upper", "coalesce", "ifnull", "strftime", "like", "glob"})

DESCRIBE_SCHEMA = "describe_schema"
QUERY_READONLY = "query_readonly"
# The tools as the Messages API declares them; the descriptions are Hypotrail's.
DECLARATIONS = (
    {
        "name": DESCRIBE_SCHEMA,
        "description": "Describe the database: its tables, their columns and types, and their foreign-key relations.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": QUERY_READONLY,
        "description": "Run one read-only SQL SELECT statement on the Chinook database.",
        "input_schema": {"type": "object", "properties": {"sql": {"type": "string", "description": "A single SQL SELECT statement."}}, "required": ["sql"], "additionalProperties": False},
    },
)


@dataclass(frozen=True)
class QueryCaps:
    time_seconds: float = 1.0
    max_instructions: int = 100_000_000
    max_rows: int = 200
    max_bytes: int = 64 * 1024

    def as_dict(self) -> dict:
        return asdict(self)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def open_readonly(database: Path) -> sqlite3.Connection:
    """The file, read-only: SQLite refuses every write to it, whatever the SQL."""
    connection = sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    try:
        connection.enable_load_extension(False)
    except AttributeError:
        pass  # a Python built without loadable extensions cannot load one either
    return connection


def declared_tables(connection: sqlite3.Connection) -> frozenset[str]:
    """The tables the file itself declares, read before the authorizer is installed."""
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")
    return frozenset(name for (name,) in rows)


class Authorizer:
    """SQLite's authorizer callback. It remembers a denial, since SQLite reports a denied function as a plain SQL error."""

    def __init__(self, tables: frozenset[str]):
        self.tables = tables
        self.denied = False

    def __call__(self, action, arg1, arg2, database, trigger):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and database in (None, "main") and arg1 in self.tables:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and arg2 and arg2.lower() in ALLOWED_FUNCTIONS:
            return sqlite3.SQLITE_OK
        self.denied = True
        return sqlite3.SQLITE_DENY


class Watcher:
    """SQLite's progress handler: stops the statement at a cap."""

    def __init__(self, caps: QueryCaps):
        self.caps = caps
        self.started = time.monotonic()
        self.instructions = 0
        self.reason = None

    def __call__(self):
        self.instructions += PROGRESS_INTERVAL
        if self.instructions > self.caps.max_instructions:
            self.reason = INSTRUCTION_LIMIT
        elif time.monotonic() - self.started > self.caps.time_seconds:
            self.reason = TIME_LIMIT
        return 1 if self.reason else 0


def _error(error: Exception, authorizer: Authorizer | None, watcher: Watcher) -> dict:
    if watcher.reason is not None:
        code = watcher.reason
    elif authorizer is not None and authorizer.denied:
        code = DENIED_ACTION
    elif isinstance(error, sqlite3.ProgrammingError):
        code = MULTIPLE_STATEMENTS
    else:
        code = SQL_ERROR
    return {"code": code, "type": type(error).__name__, "message": str(error)}


def _within_size(columns: list, rows: list, max_bytes: int) -> list:
    """The longest prefix of the rows whose serialized content fits `max_bytes`."""
    size = len(json.dumps({"columns": columns, "rows": []}, default=str).encode())
    kept = []
    for row in rows:
        size += len(json.dumps(row, default=str).encode()) + 2
        if size > max_bytes:
            break
        kept.append(row)
    return kept


def run_query(database: Path, sql: str, tool_call_id: str, caps: QueryCaps = QueryCaps()) -> dict:
    """One statement under the policy and the caps: `columns`, `rows`, `row_count`, `truncated`, `error` and the `tool_call_id` the kit minted for it."""
    result = {"columns": [], "rows": [], "row_count": 0, "truncated": False, "error": None, "tool_call_id": tool_call_id}
    connection = None
    authorizer = None
    watcher = Watcher(caps)
    try:
        connection = open_readonly(database)
        authorizer = Authorizer(declared_tables(connection))
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.set_authorizer(authorizer)
        connection.set_progress_handler(watcher, PROGRESS_INTERVAL)
        cursor = connection.cursor()
        cursor.execute(sql)
        columns = [description[0] for description in cursor.description or []]
        fetched = [list(row) for row in cursor.fetchmany(caps.max_rows + 1)]
        rows = fetched[: caps.max_rows]
        fitting = _within_size(columns, rows, caps.max_bytes)
        result.update(columns=columns, rows=fitting, row_count=len(fitting), truncated=len(fetched) > caps.max_rows or len(fitting) < len(rows))
    except (sqlite3.Error, ValueError) as error:
        result["error"] = _error(error, authorizer, watcher)
    finally:
        if connection is not None:
            connection.close()
    return result


def schema_description(database: Path) -> dict:
    """The tables of the file with their columns, types and foreign keys, read from SQLite itself; no row. A file that cannot be read gives `{"error": ...}` with `SQL_ERROR`."""
    try:
        return _schema(database)
    except sqlite3.Error as error:
        return {"error": {"code": SQL_ERROR, "type": type(error).__name__, "message": str(error)}}


def _schema(database: Path) -> dict:
    connection = open_readonly(database)
    try:
        names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        tables = []
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            tables.append({
                "name": name,
                "columns": [{"name": c[1], "type": c[2], "not_null": bool(c[3]), "primary_key_position": c[5]} for c in connection.execute(f"PRAGMA table_info({quoted})")],
                "foreign_keys": [{"from": f[3], "table": f[2], "to": f[4]} for f in connection.execute(f"PRAGMA foreign_key_list({quoted})")],
            })
        return {"tables": tables}
    finally:
        connection.close()
