from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
import time
from typing import Iterator, Mapping, Sequence


SQLITE_BUSY_TIMEOUT_MS = 30_000
SQLITE_INITIALIZE_TIMEOUT_SECONDS = 30.0
_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def open_runtime_sqlite(
    path: Path,
    *,
    foreign_keys: bool = False,
) -> sqlite3.Connection:
    """Open an initialized runtime database without changing journal mode."""

    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(
        db_path,
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
    )
    db.row_factory = sqlite3.Row
    db.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA secure_delete=ON")
    if foreign_keys:
        db.execute("PRAGMA foreign_keys=ON")
    return db


@contextmanager
def runtime_sqlite_transaction(
    path: Path,
    *,
    foreign_keys: bool = False,
) -> Iterator[sqlite3.Connection]:
    with closing(open_runtime_sqlite(path, foreign_keys=foreign_keys)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        else:
            db.commit()


def initialize_runtime_sqlite(
    path: Path,
    *,
    schema_statements: Sequence[str],
    meta_table: str,
    schema_version: str,
    reset_required_error: str,
    foreign_keys: bool = False,
) -> None:
    """Enable WAL once, then install and validate one exact schema.

    Schema creation and the version marker share one explicit transaction;
    there is no executescript implicit commit and no migration reader.
    """

    if not _SQL_IDENTIFIER.fullmatch(meta_table):
        raise ValueError("invalid_sqlite_meta_table")
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ensure_runtime_sqlite_wal(db_path)
    with runtime_sqlite_transaction(
        db_path,
        foreign_keys=foreign_keys,
    ) as db:
        for statement in schema_statements:
            db.execute(statement)
        db.execute(
            f"INSERT OR IGNORE INTO {meta_table}(key, value) "
            "VALUES('schema_version', ?)",
            (schema_version,),
        )
        current = db.execute(
            f"SELECT value FROM {meta_table} WHERE key='schema_version'"
        ).fetchone()
        if current is None or str(current["value"]) != schema_version:
            raise RuntimeError(reset_required_error)


def assert_exact_runtime_sqlite_schema(
    path: Path,
    *,
    table_columns: Mapping[str, Sequence[str]],
    meta_table: str,
    schema_version: str,
    reset_required_error: str,
) -> None:
    """Reject a populated database that is not already the exact schema.

    This read-only check deliberately runs before ``CREATE INDEX`` and other
    schema statements.  A clean cutover can therefore report one stable reset
    reason instead of leaking a SQLite error caused by a column that belongs
    only to the current schema.
    """

    expected_tables = {str(name) for name in table_columns}
    if (
        not _SQL_IDENTIFIER.fullmatch(meta_table)
        or meta_table not in expected_tables
        or any(
            _SQL_IDENTIFIER.fullmatch(table) is None
            for table in expected_tables
        )
    ):
        raise ValueError("invalid_sqlite_exact_schema_definition")
    db_path = Path(path)
    if not db_path.is_file():
        return
    try:
        with closing(
            sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            actual_tables = {
                str(row["name"])
                for row in db.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type='table' AND name NOT LIKE 'sqlite_%'"""
                ).fetchall()
            }
            if not actual_tables:
                return
            if actual_tables != expected_tables:
                raise RuntimeError(reset_required_error)
            actual_columns = {
                table: tuple(
                    str(row["name"])
                    for row in db.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                )
                for table in sorted(expected_tables)
            }
            expected_columns = {
                table: tuple(str(column) for column in columns)
                for table, columns in table_columns.items()
            }
            if actual_columns != expected_columns:
                raise RuntimeError(reset_required_error)
            current = db.execute(
                f"SELECT value FROM {meta_table} WHERE key='schema_version'"
            ).fetchone()
            if current is None or str(current["value"]) != schema_version:
                raise RuntimeError(reset_required_error)
    except RuntimeError:
        raise
    except sqlite3.DatabaseError as exc:
        raise RuntimeError(reset_required_error) from exc


def initialize_runtime_sqlite_statements(
    path: Path,
    *,
    schema_statements: Sequence[str],
    foreign_keys: bool = False,
) -> None:
    """Initialize an exact schema that has no version metadata table."""

    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ensure_runtime_sqlite_wal(db_path)
    with runtime_sqlite_transaction(
        db_path,
        foreign_keys=foreign_keys,
    ) as db:
        for statement in schema_statements:
            db.execute(statement)


def ensure_runtime_sqlite_wal(path: Path) -> None:
    deadline = time.monotonic() + SQLITE_INITIALIZE_TIMEOUT_SECONDS
    delay = 0.002
    while True:
        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(path, timeout=0.25)
            db.execute("PRAGMA busy_timeout=250")
            current = str(db.execute("PRAGMA journal_mode").fetchone()[0]).casefold()
            if current != "wal":
                current = str(
                    db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                ).casefold()
            if current != "wal":
                raise RuntimeError("sqlite_wal_mode_required")
            return
        except sqlite3.OperationalError as exc:
            message = str(exc).casefold()
            if not any(token in message for token in ("locked", "busy")):
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError(f"sqlite WAL initialization timeout: {path}") from exc
            time.sleep(delay)
            delay = min(0.1, delay * 1.5)
        finally:
            if db is not None:
                db.close()


def secure_checkpoint_runtime_sqlite(path: Path) -> None:
    """Flush securely-deleted pages and remove historical WAL frames.

    Call only after the redaction transaction commits. A busy checkpoint is a
    failed privacy operation and must be retried by the caller; silently
    retaining the old WAL is not an acceptable success state.
    """

    with closing(open_runtime_sqlite(Path(path))) as db:
        result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result is None or int(result[0]) != 0:
            raise RuntimeError("sqlite_secure_checkpoint_busy")


def sqlite_schema_statements(script: str) -> tuple[str, ...]:
    """Split a trusted SQLite schema script without executescript commits."""

    statements: list[str] = []
    buffer = ""
    for line in str(script).splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    if buffer.strip():
        raise ValueError("incomplete_sqlite_schema_statement")
    return tuple(statements)


__all__ = [
    "assert_exact_runtime_sqlite_schema",
    "ensure_runtime_sqlite_wal",
    "initialize_runtime_sqlite",
    "initialize_runtime_sqlite_statements",
    "open_runtime_sqlite",
    "runtime_sqlite_transaction",
    "secure_checkpoint_runtime_sqlite",
    "sqlite_schema_statements",
]
