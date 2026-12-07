"""Repeatable CMAP SQL Server schema initialization and least-privilege role setup."""

import glob
import os
import re
import sys

import pyodbc


def _connect(
    server: str, database: str, user: str, password: str, tls_verify: bool
) -> pyodbc.Connection:
    trust_cert = "no" if tls_verify else "yes"
    conn_str = (
        f"DRIVER={{ODBC Driver 18 for SQL Server}};"
        f"SERVER={server};DATABASE={database};UID={user};PWD={password};"
        f"Encrypt=yes;TrustServerCertificate={trust_cert}"
    )
    conn = pyodbc.connect(conn_str, timeout=15)
    conn.autocommit = True
    return conn


def _exec_sql_batches(cursor: pyodbc.Cursor, sql_text: str, ignore_errors: bool = False) -> None:
    for stmt in re.split(r"^\s*GO\s*$", sql_text, flags=re.MULTILINE | re.IGNORECASE):
        stmt = stmt.strip()
        if not stmt:
            continue
        try:
            cursor.execute(stmt)
        except Exception as exc:
            if not ignore_errors:
                raise
            if "already an object named" not in str(exc):
                print(f"  [ignored] {exc}")


def _run_dir(
    cursor: pyodbc.Cursor, base_path: str, rel_dir: str, ignore_errors: bool = False
) -> None:
    directory = os.path.join(base_path, rel_dir)
    files = sorted(glob.glob(os.path.join(directory, "**", "*.sql"), recursive=True))
    print(f"Running {len(files)} scripts in {rel_dir}...")
    for file_path in files:
        with open(file_path, encoding="utf-8-sig") as f:
            _exec_sql_batches(cursor, f.read(), ignore_errors=ignore_errors)


def _ensure_uw_reader(
    cursor_master: pyodbc.Cursor, cursor_opedia: pyodbc.Cursor, reader_password: str
) -> None:
    """Create or update least-privilege uw_cmap_reader login and Opedia user."""
    escaped_pw = reader_password.replace("'", "''")
    cursor_master.execute(
        f"""
        IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'uw_cmap_reader')
            CREATE LOGIN [uw_cmap_reader] WITH PASSWORD = N'{escaped_pw}', CHECK_POLICY = ON;
        ELSE
            ALTER LOGIN [uw_cmap_reader] WITH PASSWORD = N'{escaped_pw}';
        """
    )
    cursor_opedia.execute(
        """
        IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'uw_cmap_reader')
            CREATE USER [uw_cmap_reader] FOR LOGIN [uw_cmap_reader];
        ALTER ROLE [db_datareader] ADD MEMBER [uw_cmap_reader];
        GRANT EXECUTE ON SCHEMA::[dbo] TO [uw_cmap_reader];
        """
    )
    print("Configured least-privilege uw_cmap_reader login (db_datareader + EXECUTE on dbo).")


def main() -> int:
    server = os.environ["DB_SERVER"]
    port = os.environ.get("DB_PORT", "1433")
    if "," not in server and port:
        server = f"{server},{port}"
    user = os.environ["DB_USER"]
    password = os.environ["DB_PASSWORD"]
    tls_verify = os.environ.get("DB_TLS_VERIFY", "true").lower() != "false"
    base_path = "/app" if os.path.exists("/app/DB/mssql") else "."

    print(f"Connecting to master on {server} (tls_verify={tls_verify})...")
    conn_master = _connect(server, "master", user, password, tls_verify)
    cursor_master = conn_master.cursor()

    with open(os.path.join(base_path, "DB/mssql/db_init.sql"), encoding="utf-8-sig") as f:
        _exec_sql_batches(cursor_master, f.read(), ignore_errors=True)

    print("Connecting to Opedia...")
    conn_opedia = _connect(server, "Opedia", user, password, tls_verify)
    cursor_opedia = conn_opedia.cursor()

    table_dirs = [
        "DB/mssql/build/tables/core",
        "DB/mssql/build/tables/api",
        "DB/mssql/build/tables/model",
        "DB/mssql/build/tables/observation",
        "DB/mssql/build/tables/satellite",
    ]
    for pass_num in (1, 2):
        print(f"Table pass {pass_num}...")
        for d in table_dirs:
            _run_dir(cursor_opedia, base_path, d, ignore_errors=True)

    _run_dir(cursor_opedia, base_path, "DB/mssql/build/udf", ignore_errors=True)
    _run_dir(cursor_opedia, base_path, "DB/mssql/build/usp", ignore_errors=True)

    reader_pw = os.environ.get("UW_READER_PASSWORD", "").strip()
    if reader_pw:
        _ensure_uw_reader(cursor_master, cursor_opedia, reader_pw)
    else:
        print("UW_READER_PASSWORD not set; skipping uw_cmap_reader provisioning.")

    cursor_opedia.close()
    conn_opedia.close()
    cursor_master.close()
    conn_master.close()
    print("Database initialization complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
