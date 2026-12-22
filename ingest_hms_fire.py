"""Idempotent multi-year NOAA HMS Fire Points loader for CMAP SQL Server (Opedia)."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request

import pandas as pd
import pyodbc

DEFAULT_TABLE_NAME = "tblHMS_Fire_Points"
EXPRESS_LIMIT_MB = 10240.0
HMS_BASE_URL = "https://satepsanone.nesdis.noaa.gov/pub/FIRE/web/HMS/Fire_Points/Text"


def get_db_connection(max_retries: int = 15) -> pyodbc.Connection:
    """Connect to Opedia SQL Server with TLS verification enabled by default."""
    server = os.environ.get("DB_SERVER", "localhost")
    port = os.environ.get("DB_PORT", "1433")
    if "," not in server and port:
        server = f"{server},{port}"
    user = (
        os.environ.get("DB_USER")
        or os.environ.get("DB_WRITE_USER")
        or os.environ.get("AWS_DB_USERNAME")
        or "sa"
    )
    password = (
        os.environ.get("DB_PASSWORD")
        or os.environ.get("DB_WRITE_PASSWORD")
        or os.environ.get("MSSQL_SA_PASSWORD")
        or ""
    )
    database = os.environ.get("DB_NAME", "Opedia")
    tls_verify = os.environ.get("DB_TLS_VERIFY", "true").lower() != "false"
    trust_cert = "no" if tls_verify else "yes"

    last_exc: Exception | None = None
    for attempt in range(max_retries):
        for driver in ["{ODBC Driver 18 for SQL Server}", "{ODBC Driver 17 for SQL Server}"]:
            try:
                conn_str = (
                    f"DRIVER={driver};SERVER={server};DATABASE={database};"
                    f"UID={user};PWD={password};Encrypt=yes;TrustServerCertificate={trust_cert}"
                )
                return pyodbc.connect(conn_str, timeout=15)
            except Exception as exc:
                last_exc = exc
        if attempt < max_retries - 1:
            print(f"DB connection attempt {attempt + 1}/{max_retries} failed; retrying in 2s...")
            time.sleep(2)

    raise RuntimeError(f"Could not connect to SQL Server after {max_retries} attempts: {last_exc}")


def get_database_size_mb(cursor: pyodbc.Cursor) -> float:
    """Return total allocated size (MB) of data files in the current database."""
    cursor.execute(
        "SELECT CAST(SUM(size) * 8.0 / 1024.0 AS float) FROM sys.database_files WHERE type = 0"
    )
    row = cursor.fetchone()
    return float(row[0]) if row and row[0] is not None else 0.0


def ensure_table(cursor: pyodbc.Cursor, table_name: str, truncate: bool = False) -> None:
    """Create the HMS fire points table and unique spatial-temporal index if absent."""
    cursor.execute(
        f"""
        IF OBJECT_ID('dbo.{table_name}', 'U') IS NULL
        BEGIN
            CREATE TABLE dbo.{table_name} (
                [time] datetime NOT NULL,
                [lat] float NOT NULL,
                [lon] float NOT NULL,
                [depth] float NOT NULL,
                [frp] float NULL,
                [satellite] nvarchar(50) NULL,
                [method] nvarchar(50) NULL,
                [ecosystem] int NULL
            );
            CREATE UNIQUE NONCLUSTERED INDEX IX_{table_name}_time_lat_lon_depth
            ON dbo.{table_name} ([time] ASC, [lat] ASC, [lon] ASC, [depth] ASC)
            WITH (IGNORE_DUP_KEY = ON);
        END
        ELSE
        BEGIN
            ALTER INDEX IX_{table_name}_time_lat_lon_depth
            ON dbo.{table_name} SET (IGNORE_DUP_KEY = ON);
        END
        """
    )
    if truncate:
        cursor.execute(f"TRUNCATE TABLE dbo.{table_name};")
    cursor.commit()


def _fetch_day(day: dt.date) -> pd.DataFrame | None:
    url = f"{HMS_BASE_URL}/{day.year}/{day.month:02d}/hms_fire{day.strftime('%Y%m%d')}.txt"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        return None
    except Exception:
        return None

    if not text.strip():
        return None

    df = pd.read_csv(io.StringIO(text), skipinitialspace=True)
    if df.empty or "Lat" not in df.columns or "Lon" not in df.columns:
        return None
    return df


def _parse_year_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    df = pd.concat(frames, ignore_index=True)
    df["lat"] = pd.to_numeric(df["Lat"], errors="coerce")
    df["lon"] = pd.to_numeric(df["Lon"], errors="coerce")
    df = df.dropna(subset=["lat", "lon", "YearDay", "Time"])

    yd = df["YearDay"].astype(str).str.strip().str.zfill(7)
    hm = df["Time"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True).str.zfill(4)
    df["time"] = pd.to_datetime(yd + hm, format="%Y%j%H%M", errors="coerce")
    df = df.dropna(subset=["time"])

    df["depth"] = 0.0
    frp_raw = pd.to_numeric(df.get("FRP"), errors="coerce")
    df["frp"] = frp_raw.where(frp_raw > -900.0, other=None)
    df["satellite"] = df.get("Satellite", pd.Series("", index=df.index)).astype(str).str.strip().str[:50]
    df["method"] = df.get("Method", pd.Series("", index=df.index)).astype(str).str.strip().str[:50]
    df["ecosystem"] = pd.to_numeric(df.get("Ecosystem"), errors="coerce").astype("Int64")

    df = df.drop_duplicates(subset=["time", "lat", "lon", "depth"])
    return df[["time", "lat", "lon", "depth", "frp", "satellite", "method", "ecosystem"]]


def ingest_year(cursor: pyodbc.Cursor, table_name: str, year: int) -> int:
    """Download and idempotently ingest one year of NOAA HMS fire detections month-by-month."""
    cursor.execute(
        f"DELETE FROM dbo.{table_name} WHERE [time] >= ? AND [time] < ?",
        (f"{year}-01-01T00:00:00", f"{year + 1}-01-01T00:00:00"),
    )
    cursor.commit()

    insert_sql = (
        f"INSERT INTO dbo.{table_name} "
        "([time], [lat], [lon], [depth], [frp], [satellite], [method], [ecosystem]) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    )
    cursor.fast_executemany = True

    total_inserted = 0
    year_start = dt.date(year, 1, 1)
    year_end = dt.date(year, 12, 31)
    all_days = [year_start + dt.timedelta(days=i) for i in range((year_end - year_start).days + 1)]

    for idx in range(0, len(all_days), 7):
        days = all_days[idx : idx + 7]
        frames: list[pd.DataFrame] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for res in pool.map(_fetch_day, days):
                if res is not None:
                    frames.append(res)

        if not frames:
            continue

        parsed = _parse_year_frames(frames)
        records = [
            (
                t.to_pydatetime(),
                float(lat),
                float(lon),
                float(depth),
                None if pd.isna(frp) else float(frp),
                sat or None,
                meth or None,
                None if pd.isna(eco) else int(eco),
            )
            for t, lat, lon, depth, frp, sat, meth, eco in parsed.itertuples(index=False, name=None)
        ]
        for i in range(0, len(records), 10000):
            batch = records[i : i + 10000]
            cursor.executemany(insert_sql, batch)
            cursor.commit()
            total_inserted += len(batch)
        del frames, parsed, records

    print(f"Year {year}: inserted {total_inserted:,} fire detections.")
    return total_inserted


def update_catalog_metadata(cursor: pyodbc.Cursor, table_name: str) -> None:
    """Compute aggregate bounds/stats and upsert CMAP catalog tables."""
    cursor.execute(
        f"""
        SELECT
            MIN([time]), MAX([time]),
            MIN([lat]), MAX([lat]),
            MIN([lon]), MAX([lon]),
            MIN([frp]), MAX([frp]),
            AVG([frp]), STDEV([frp]),
            COUNT_BIG(*)
        FROM dbo.{table_name}
        """
    )
    row = cursor.fetchone()
    if not row or row[10] == 0:
        raise RuntimeError(f"No rows found in dbo.{table_name}; cannot register metadata.")

    t_min, t_max, lat_min, lat_max, lon_min, lon_max, frp_min, frp_max, frp_avg, frp_std, count = row
    stats_json = json.dumps(
        {
            "time": {"min": t_min.isoformat(), "max": t_max.isoformat()},
            "lat": {"min": float(lat_min), "max": float(lat_max)},
            "lon": {"min": float(lon_min), "max": float(lon_max)},
            "depth": {"min": 0.0, "max": 0.0},
            "frp": {
                "min": float(frp_min or 0.0),
                "max": float(frp_max or 0.0),
                "mean": float(frp_avg or 0.0),
                "std": float(frp_std or 0.0),
                "count": int(count),
            },
        }
    )

    cursor.execute("SELECT ID FROM tblSensors WHERE Sensor LIKE '%Satellite%'")
    s_row = cursor.fetchone()
    sensor_id = int(s_row[0]) if s_row else 1

    cursor.execute("SELECT ID FROM tblDatasets WHERE Dataset_Name = ?", (table_name,))
    ds_row = cursor.fetchone()
    if ds_row:
        dataset_id = int(ds_row[0])
    else:
        cursor.execute("SELECT ISNULL(MAX(ID), 0) + 1 FROM tblDatasets")
        dataset_id = int(cursor.fetchone()[0])
        cursor.execute(
            """
            INSERT INTO tblDatasets (
                ID, DB, Dataset_Name, Dataset_Long_Name, Variables,
                Data_Source, Distributor, Description, Climatology
            ) VALUES (?, 'Opedia', ?, 'NOAA HMS Satellite Active Fire Detections (2022-2025)',
                      'frp', 'NOAA NESDIS HMS', 'USFS AirFire / NOAA', ?, 0)
            """,
            (
                dataset_id,
                table_name,
                "Multi-year North American satellite active fire detections and Fire Radiative Power from NOAA HMS.",
            ),
        )

    cursor.execute(
        "DELETE FROM tblKeywords WHERE var_ID IN (SELECT ID FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = 'frp')",
        (dataset_id,),
    )
    cursor.execute(
        "DELETE FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = 'frp'", (dataset_id,)
    )
    cursor.execute(
        """
        INSERT INTO tblVariables (
            DB, Dataset_ID, Table_Name, Short_Name, Long_Name, Unit,
            Temporal_Res_ID, Spatial_Res_ID, Temporal_Coverage_Begin, Temporal_Coverage_End,
            Lat_Coverage_Begin, Lat_Coverage_End, Lon_Coverage_Begin, Lon_Coverage_End,
            Grid_Mapping, Make_ID, Sensor_ID, Process_ID, Study_Domain_ID, Comment, Visualize
        ) VALUES (
            'Opedia', ?, ?, 'frp', 'Fire Radiative Power', 'MW',
            1, 1, ?, ?, ?, ?, ?, ?, 'CRS', 1, ?, 2, 3, 'NOAA HMS satellite fire detections.', 1
        )
        """,
        (
            dataset_id,
            table_name,
            t_min.strftime("%Y-%m-%d"),
            t_max.strftime("%Y-%m-%d"),
            str(lat_min),
            str(lat_max),
            str(lon_min),
            str(lon_max),
            sensor_id,
        ),
    )

    cursor.execute("DELETE FROM tblDataset_Stats WHERE Dataset_ID = ?", (dataset_id,))
    cursor.execute(
        "INSERT INTO tblDataset_Stats (Dataset_ID, JSON_stats) VALUES (?, ?)",
        (dataset_id, stats_json),
    )

    cursor.execute(
        "SELECT ID FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = 'frp'", (dataset_id,)
    )
    var_id = int(cursor.fetchone()[0])
    cursor.execute("DELETE FROM tblKeywords WHERE var_ID = ?", (var_id,))
    for kw in ["fire", "wildfire", "FRP", "HMS", "NOAA", "satellite", "thermal anomaly"]:
        cursor.execute("INSERT INTO tblKeywords (var_ID, keywords) VALUES (?, ?)", (var_id, kw))

    cursor.commit()
    print(f"Registered Dataset_ID={dataset_id} ({table_name}) with {count:,} total fire detections.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest NOAA HMS fire detections into CMAP SQL Server.")
    parser.add_argument("--table-name", default=DEFAULT_TABLE_NAME)
    parser.add_argument("--years", nargs="*", type=int, default=[2022, 2023, 2024, 2025])
    parser.add_argument("--truncate", action="store_true")
    parser.add_argument("--max-db-mb", type=float, default=85000.0)
    args = parser.parse_args()

    conn = get_db_connection()
    cursor = conn.cursor()
    ensure_table(cursor, args.table_name, truncate=args.truncate)

    for year in sorted(args.years):
        size_mb = get_database_size_mb(cursor)
        print(f"Current DB size: {size_mb:.1f} MB (guard={args.max_db_mb:.1f} MB, Express cap={EXPRESS_LIMIT_MB:.0f} MB)")
        if size_mb >= args.max_db_mb:
            print(f"Stopping before year {year}: DB size {size_mb:.1f} MB reached guard limit.")
            break
        ingest_year(cursor, args.table_name, year)

    update_catalog_metadata(cursor, args.table_name)
    final_mb = get_database_size_mb(cursor)
    print(f"Final DB size: {final_mb:.1f} MB")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
