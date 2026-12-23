"""Idempotent multi-year AirNow PM2.5 loader for CMAP SQL Server (Opedia)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pyodbc

DEFAULT_TABLE_NAME = "tblAirNow"
EXPRESS_LIMIT_MB = 10240.0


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
    """Create the CMAP observation table and spatial-temporal indexes if absent."""
    cursor.execute(
        f"""
        IF OBJECT_ID('dbo.{table_name}', 'U') IS NULL
        BEGIN
            CREATE TABLE dbo.{table_name} (
                [time] datetime NOT NULL,
                [lat] float NOT NULL,
                [lon] float NOT NULL,
                [depth] float NOT NULL,
                [deviceDeploymentID] nvarchar(100) NOT NULL,
                [pm25] float NULL
            );
            CREATE UNIQUE NONCLUSTERED INDEX IX_{table_name}_time_lat_lon_depth
            ON dbo.{table_name} ([time] ASC, [lat] ASC, [lon] ASC, [depth] ASC);
        END;

        IF NOT EXISTS (
            SELECT 1
            FROM sys.indexes
            WHERE name = 'IX_{table_name}_time_desc_lat_lon_cover'
              AND object_id = OBJECT_ID('dbo.{table_name}')
        )
        BEGIN
            CREATE NONCLUSTERED INDEX IX_{table_name}_time_desc_lat_lon_cover
            ON dbo.{table_name} ([time] DESC, [lat] ASC, [lon] ASC)
            INCLUDE ([pm25], [depth], [deviceDeploymentID]);
        END;
        """
    )
    if truncate:
        cursor.execute(f"TRUNCATE TABLE dbo.{table_name};")
    cursor.commit()


def discover_year_files_s3(
    bucket: str, prefix: str, years: list[int] | None
) -> list[tuple[int, Path, Path]]:
    """Download AirNow data/meta files from S3 to /tmp/airnow_s3 and return (year, data_path, meta_path)."""
    import boto3

    s3 = boto3.client("s3")
    clean_prefix = prefix.strip("/")
    paginator = s3.get_paginator("list_objects_v2")
    keys: dict[str, str] = {}
    for page in paginator.paginate(Bucket=bucket, Prefix=clean_prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            keys[Path(key).name] = key

    year_re = re.compile(r"airnow_data_(\d{4})\.(parquet|csv)$")
    matched: dict[int, tuple[str, str]] = {}
    for name in sorted(keys):
        m = year_re.match(name)
        if not m:
            continue
        yr = int(m.group(1))
        if years and yr not in years:
            continue
        ext = m.group(2)
        meta_name = (
            f"airnow_meta_{yr}.parquet"
            if f"airnow_meta_{yr}.parquet" in keys
            else f"airnow_meta_{yr}.csv"
        )
        if meta_name not in keys:
            continue
        if yr not in matched or ext == "parquet":
            matched[yr] = (name, meta_name)

    cache_dir = Path("/tmp/airnow_s3")
    cache_dir.mkdir(parents=True, exist_ok=True)
    result: list[tuple[int, Path, Path]] = []
    for yr in sorted(matched):
        data_name, meta_name = matched[yr]
        local_data = cache_dir / data_name
        local_meta = cache_dir / meta_name
        print(f"Downloading s3://{bucket}/{keys[data_name]} and {keys[meta_name]}...")
        s3.download_file(bucket, keys[data_name], str(local_data))
        s3.download_file(bucket, keys[meta_name], str(local_meta))
        result.append((yr, local_data, local_meta))
    return result


def discover_year_files(
    data_dirs: list[Path], years: list[int] | None
) -> list[tuple[int, Path, Path]]:
    """Find (year, data_path, meta_path) tuples preferring .parquet over .csv."""
    found: dict[int, tuple[Path, Path]] = {}
    year_re = re.compile(r"airnow_data_(\d{4})\.(parquet|csv)$")

    for d in data_dirs:
        if not d.exists():
            continue
        for p in sorted(d.iterdir()):
            m = year_re.match(p.name)
            if not m:
                continue
            yr = int(m.group(1))
            if years and yr not in years:
                continue
            ext = m.group(2)
            meta_pq = d / f"airnow_meta_{yr}.parquet"
            meta_csv = d / f"airnow_meta_{yr}.csv"
            meta = meta_pq if meta_pq.exists() else meta_csv
            if not meta.exists():
                continue
            # Prefer parquet if both exist
            if yr not in found or ext == "parquet":
                found[yr] = (p, meta)

    return [(yr, *found[yr]) for yr in sorted(found)]


def _read_frame(path: Path) -> pd.DataFrame:
    if path.suffix == ".parquet":
        return pd.read_parquet(path)
    return pd.read_csv(path)


def ingest_year(
    cursor: pyodbc.Cursor,
    table_name: str,
    year: int,
    data_path: Path,
    meta_path: Path,
    chunk_rows: int = 500,
) -> int:
    """Idempotently ingest one year of AirNow data into dbo.<table_name>."""
    print(f"\n--- Ingesting year {year}: data={data_path.name}, meta={meta_path.name} ---")
    meta_df = _read_frame(meta_path)
    coords = {
        str(row["deviceDeploymentID"]): (float(row["latitude"]), float(row["longitude"]), 0.0)
        for _, row in meta_df.iterrows()
        if pd.notna(row.get("latitude")) and pd.notna(row.get("longitude"))
    }
    lat_map = {k: v[0] for k, v in coords.items()}
    lon_map = {k: v[1] for k, v in coords.items()}
    depth_map = {k: v[2] for k, v in coords.items()}

    # Clear any existing rows for this calendar year for idempotency
    cursor.execute(
        f"DELETE FROM dbo.{table_name} WHERE [time] >= ? AND [time] < ?",
        (f"{year}-01-01T00:00:00", f"{year + 1}-01-01T00:00:00"),
    )
    cursor.commit()

    insert_sql = (
        f"INSERT INTO dbo.{table_name} ([time], [lat], [lon], [depth], [deviceDeploymentID], [pm25]) "
        "VALUES (?, ?, ?, ?, ?, ?)"
    )
    cursor.fast_executemany = True

    total_inserted = 0
    if data_path.suffix == ".parquet":
        pf = pq.ParquetFile(data_path)
        chunks = (batch.to_pandas() for batch in pf.iter_batches(batch_size=chunk_rows))
    else:
        chunks = pd.read_csv(data_path, chunksize=chunk_rows)

    for chunk in chunks:
        station_cols = [c for c in chunk.columns if c != "datetime" and c in coords]
        if not station_cols:
            continue
        melted = chunk.melt(
            id_vars=["datetime"],
            value_vars=station_cols,
            var_name="deviceDeploymentID",
            value_name="pm25",
        ).dropna(subset=["pm25"])

        if melted.empty:
            continue

        melted["time"] = pd.to_datetime(melted["datetime"], utc=True).dt.tz_convert(None)
        melted["lat"] = melted["deviceDeploymentID"].map(lat_map)
        melted["lon"] = melted["deviceDeploymentID"].map(lon_map)
        melted["depth"] = melted["deviceDeploymentID"].map(depth_map)
        melted = melted.dropna(subset=["lat", "lon"])
        # Deduplicate on CMAP unique index key (time, lat, lon, depth) within chunk
        melted = melted.drop_duplicates(subset=["time", "lat", "lon", "depth"])

        records = list(
            zip(
                melted["time"].dt.to_pydatetime(),
                melted["lat"].astype(float),
                melted["lon"].astype(float),
                melted["depth"].astype(float),
                melted["deviceDeploymentID"].astype(str),
                melted["pm25"].astype(float),
                strict=True,
            )
        )
        for i in range(0, len(records), 10000):
            batch = records[i : i + 10000]
            cursor.executemany(insert_sql, batch)
            cursor.commit()
            total_inserted += len(batch)

    print(f"Year {year}: inserted {total_inserted:,} observations.")
    return total_inserted


def update_catalog_metadata(cursor: pyodbc.Cursor, table_name: str) -> None:
    """Compute aggregate bounds/stats and upsert CMAP catalog tables."""
    cursor.execute(
        f"""
        SELECT
            MIN([time]), MAX([time]),
            MIN([lat]), MAX([lat]),
            MIN([lon]), MAX([lon]),
            MIN([pm25]), MAX([pm25]),
            AVG([pm25]), STDEV([pm25]),
            COUNT_BIG(*)
        FROM dbo.{table_name}
        """
    )
    row = cursor.fetchone()
    if not row or row[10] == 0:
        raise RuntimeError(f"No rows found in dbo.{table_name}; cannot register metadata.")

    t_min, t_max, lat_min, lat_max, lon_min, lon_max, pm_min, pm_max, pm_avg, pm_std, count = row
    stats_json = json.dumps(
        {
            "time": {"min": t_min.isoformat(), "max": t_max.isoformat()},
            "lat": {"min": float(lat_min), "max": float(lat_max)},
            "lon": {"min": float(lon_min), "max": float(lon_max)},
            "depth": {"min": 0.0, "max": 0.0},
            "pm25": {
                "min": float(pm_min),
                "max": float(pm_max),
                "mean": float(pm_avg or 0.0),
                "std": float(pm_std or 0.0),
                "count": int(count),
            },
        }
    )

    cursor.execute("SELECT ID FROM tblDatasets WHERE Dataset_Name = ?", (table_name,))
    ds_row = cursor.fetchone()
    if ds_row:
        dataset_id = ds_row[0]
    else:
        cursor.execute("SELECT ISNULL(MAX(ID), 0) + 1 FROM tblDatasets")
        max_row = cursor.fetchone()
        dataset_id = int(max_row[0]) if max_row and max_row[0] is not None else 1
        cursor.execute(
            """
            INSERT INTO tblDatasets (
                ID, DB, Dataset_Name, Dataset_Long_Name, Variables,
                Data_Source, Distributor, Description, Climatology
            ) VALUES (?, 'Opedia', ?, 'AirNow Hourly Ambient PM2.5 Concentration (2020-2025)',
                      'pm25', 'US EPA AirNow', 'USFS AirFire / US EPA', ?, 0)
            """,
            (
                dataset_id,
                table_name,
                "Multi-year hourly PM2.5 observations from the US EPA AirNow monitoring network.",
            ),
        )

    cursor.execute(
        "DELETE FROM tblKeywords WHERE var_ID IN (SELECT ID FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = 'pm25')",
        (dataset_id,),
    )
    cursor.execute(
        "DELETE FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = 'pm25'", (dataset_id,)
    )
    cursor.execute(
        """
        INSERT INTO tblVariables (
            DB, Dataset_ID, Table_Name, Short_Name, Long_Name, Unit,
            Temporal_Res_ID, Spatial_Res_ID, Temporal_Coverage_Begin, Temporal_Coverage_End,
            Lat_Coverage_Begin, Lat_Coverage_End, Lon_Coverage_Begin, Lon_Coverage_End,
            Grid_Mapping, Make_ID, Sensor_ID, Process_ID, Study_Domain_ID, Comment, Visualize
        ) VALUES (
            'Opedia', ?, ?, 'pm25', 'Ambient PM2.5 Concentration', 'UG/M3',
            1, 1, ?, ?, ?, ?, ?, ?, 'CRS', 1, 2, 2, 3, 'US EPA AirNow hourly data.', 1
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
        ),
    )

    cursor.execute("DELETE FROM tblDataset_Stats WHERE Dataset_ID = ?", (dataset_id,))
    cursor.execute(
        "INSERT INTO tblDataset_Stats (Dataset_ID, JSON_stats) VALUES (?, ?)",
        (dataset_id, stats_json),
    )

    cursor.execute(
        "SELECT ID FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = 'pm25'", (dataset_id,)
    )
    var_row = cursor.fetchone()
    if var_row is None:
        raise RuntimeError(f"Failed to retrieve tblVariables.ID for Dataset_ID={dataset_id}")
    var_id = int(var_row[0])
    cursor.execute("DELETE FROM tblKeywords WHERE var_ID = ?", (var_id,))
    for kw in [
        "PM2.5",
        "air quality",
        "smoke",
        "wildfire",
        "aerosol",
        "particulate matter",
        "AirNow",
        "EPA",
    ]:
        cursor.execute("INSERT INTO tblKeywords (var_ID, keywords) VALUES (?, ?)", (var_id, kw))

    cursor.execute(
        "SELECT TOP 1 Region_ID FROM tblRegions "
        "WHERE Region_Name LIKE '%North America%' OR Region_Name LIKE '%Global%' "
        "ORDER BY CASE WHEN Region_Name LIKE '%North America%' THEN 0 ELSE 1 END"
    )
    reg_row = cursor.fetchone()
    if reg_row is not None:
        region_id = int(reg_row[0])
        cursor.execute("DELETE FROM tblDataset_Regions WHERE Dataset_ID = ?", (dataset_id,))
        cursor.execute(
            "INSERT INTO tblDataset_Regions (Dataset_ID, Region_ID) VALUES (?, ?)",
            (dataset_id, region_id),
        )

    cursor.commit()
    print(f"Registered Dataset_ID={dataset_id} ({table_name}) with {count:,} total rows.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest AirNow PM2.5 data into CMAP SQL Server.")
    parser.add_argument("--table-name", default=DEFAULT_TABLE_NAME)
    parser.add_argument("--years", nargs="*", type=int, default=None)
    parser.add_argument("--truncate", action="store_true")
    parser.add_argument("--max-db-mb", type=float, default=85000.0)
    parser.add_argument("--s3-bucket", default=os.environ.get("INGEST_S3_BUCKET", ""))
    parser.add_argument("--s3-prefix", default=os.environ.get("INGEST_S3_PREFIX", "airnow"))
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    if args.s3_bucket:
        year_files = discover_year_files_s3(args.s3_bucket, args.s3_prefix, args.years)
    else:
        year_files = discover_year_files(
            [repo_root / "data", repo_root / "DB" / "data"], args.years
        )
    if not year_files:
        print("No AirNow data files found.", file=sys.stderr)
        return 1

    conn = get_db_connection()
    cursor = conn.cursor()
    ensure_table(cursor, args.table_name, truncate=args.truncate)

    for year, data_path, meta_path in year_files:
        size_mb = get_database_size_mb(cursor)
        print(
            f"Current DB size: {size_mb:.1f} MB (guard={args.max_db_mb:.1f} MB, Express cap={EXPRESS_LIMIT_MB:.0f} MB)"
        )
        if size_mb >= args.max_db_mb:
            print(f"Stopping before year {year}: DB size {size_mb:.1f} MB reached guard limit.")
            break
        ingest_year(cursor, args.table_name, year, data_path, meta_path)

    update_catalog_metadata(cursor, args.table_name)
    final_mb = get_database_size_mb(cursor)
    print(f"Final DB size: {final_mb:.1f} MB")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
