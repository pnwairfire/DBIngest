"""Idempotent multi-year NOAA HMS Smoke Plumes polygon loader for CMAP SQL Server (Opedia)."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import io
import pathlib
import sys
import urllib.error
import urllib.request
import zipfile
from typing import Any

import pyodbc
import shapefile

from polygon_utils import (
    EXPRESS_LIMIT_MB,
    get_database_size_mb,
    get_db_connection,
    normalize_smoke_density,
    parse_flexible_datetime,
    prepare_polygon_geometry,
    register_polygon_catalog_metadata,
)

DEFAULT_TABLE_NAME = "tblHMS_Smoke_Plumes"
HMS_SMOKE_BASE_URL = "https://satepsanone.nesdis.noaa.gov/pub/FIRE/web/HMS/Smoke_Polygons/Shapefile"


def ensure_table(cursor: pyodbc.Cursor, table_name: str, truncate: bool = False) -> None:
    """Create dbo.tblHMS_Smoke_Plumes and its spatial-temporal indexes if absent."""
    cursor.execute(
        f"""
        IF OBJECT_ID('dbo.{table_name}', 'U') IS NULL
        BEGIN
            CREATE TABLE dbo.{table_name} (
                [time]             datetime      NOT NULL,
                [lat]              float         NOT NULL,
                [lon]              float         NOT NULL,
                [depth]            float         NOT NULL DEFAULT 0.0,
                [plume_id]         nvarchar(64)  NOT NULL,
                [density]          nvarchar(16)  NOT NULL,
                [satellite]        nvarchar(50)  NULL,
                [start_time]       datetime      NULL,
                [end_time]         datetime      NULL,
                [min_lat]          float         NOT NULL,
                [max_lat]          float         NOT NULL,
                [min_lon]          float         NOT NULL,
                [max_lon]          float         NOT NULL,
                [vertex_count]     int           NOT NULL,
                [geometry_geojson] nvarchar(max) NOT NULL
            );

            CREATE UNIQUE NONCLUSTERED INDEX UX_{table_name}_plume_id
            ON dbo.{table_name} ([plume_id] ASC)
            WITH (IGNORE_DUP_KEY = ON);

            CREATE NONCLUSTERED INDEX IX_{table_name}_time_density_bbox
            ON dbo.{table_name} ([time] ASC, [density] ASC, [min_lat] ASC, [max_lat] ASC, [min_lon] ASC, [max_lon] ASC);
        END
        ELSE
        BEGIN
            ALTER INDEX UX_{table_name}_plume_id
            ON dbo.{table_name} SET (IGNORE_DUP_KEY = ON);
        END
        """
    )
    if truncate:
        cursor.execute(f"TRUNCATE TABLE dbo.{table_name};")
    cursor.commit()


def parse_hms_smoke_zip_bytes(
    zip_bytes: bytes,
    fallback_day: dt.date,
    *,
    tolerance: float = 0.001,
    precision: int = 4,
) -> list[tuple[Any, ...]]:
    """Parse an in-memory NOAA HMS smoke shapefile .zip into SQL Server insert tuples."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        shp_name = next((n for n in names if n.lower().endswith(".shp")), None)
        dbf_name = next((n for n in names if n.lower().endswith(".dbf")), None)
        if not shp_name or not dbf_name:
            return []

        shp_buf = io.BytesIO(zf.read(shp_name))
        dbf_buf = io.BytesIO(zf.read(dbf_name))

    reader = shapefile.Reader(shp=shp_buf, dbf=dbf_buf)
    field_names = [f[0] for f in reader.fields[1:]]

    rows: list[tuple[Any, ...]] = []
    seen_ids: set[str] = set()
    default_dt = dt.datetime(fallback_day.year, fallback_day.month, fallback_day.day)

    for shape_rec in reader.iterShapeRecords():
        if shape_rec.record is None or shape_rec.shape is None:
            continue
        rec_map = {field_names[i].lower(): shape_rec.record[i] for i in range(len(field_names))}
        geom_interface = shape_rec.shape.__geo_interface__
        prepared = prepare_polygon_geometry(
            geom_interface, tolerance=tolerance, precision=precision
        )
        if prepared is None:
            continue

        density = normalize_smoke_density(rec_map.get("density"))
        sat_raw = rec_map.get("satellite")
        satellite = (
            str(sat_raw).strip()[:50] if sat_raw is not None and str(sat_raw).strip() else None
        )

        start_dt = parse_flexible_datetime(rec_map.get("start"))
        end_dt = parse_flexible_datetime(rec_map.get("end"))
        plume_time = start_dt or default_dt

        plume_id = hashlib.sha256(
            (
                f"{fallback_day.isoformat()}|{density}|{satellite or ''}|"
                f"{start_dt.isoformat() if start_dt else ''}|"
                f"{end_dt.isoformat() if end_dt else ''}|"
                f"{prepared.geometry_geojson}"
            ).encode()
        ).hexdigest()

        if plume_id in seen_ids:
            continue
        seen_ids.add(plume_id)

        rows.append(
            (
                plume_time,
                prepared.centroid_lat,
                prepared.centroid_lon,
                0.0,
                plume_id,
                density,
                satellite,
                start_dt,
                end_dt,
                prepared.min_lat,
                prepared.max_lat,
                prepared.min_lon,
                prepared.max_lon,
                prepared.vertex_count,
                prepared.geometry_geojson,
            )
        )

    return rows


def _fetch_and_parse_day(day: dt.date, tolerance: float = 0.001) -> list[tuple[Any, ...]]:
    url = (
        f"{HMS_SMOKE_BASE_URL}/{day.year:04d}/{day.month:02d}/hms_smoke{day.strftime('%Y%m%d')}.zip"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CMAP-DBIngest/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []
        return []
    except Exception:
        return []

    if not raw_bytes:
        return []
    try:
        return parse_hms_smoke_zip_bytes(raw_bytes, day, tolerance=tolerance)
    except Exception:
        return []


def ingest_date_range(
    cursor: pyodbc.Cursor,
    table_name: str,
    start_day: dt.date,
    end_day: dt.date,
    *,
    tolerance: float = 0.001,
    max_db_mb: float = 85000.0,
) -> int:
    """Download and idempotently ingest NOAA HMS smoke polygons over [start_day, end_day)."""
    if end_day <= start_day:
        return 0

    cursor.execute(
        f"DELETE FROM dbo.{table_name} WHERE [time] >= ? AND [time] < ?",
        (
            dt.datetime(start_day.year, start_day.month, start_day.day),
            dt.datetime(end_day.year, end_day.month, end_day.day),
        ),
    )
    cursor.commit()

    insert_sql = (
        f"INSERT INTO dbo.{table_name} ("
        "[time], [lat], [lon], [depth], [plume_id], [density], [satellite], "
        "[start_time], [end_time], [min_lat], [max_lat], [min_lon], [max_lon], "
        "[vertex_count], [geometry_geojson]"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    cursor.fast_executemany = True

    all_days = [start_day + dt.timedelta(days=i) for i in range((end_day - start_day).days)]
    total_inserted = 0

    for idx in range(0, len(all_days), 7):
        size_mb = get_database_size_mb(cursor)
        if size_mb >= max_db_mb:
            print(
                f"Stopping HMS smoke ingest: DB size {size_mb:.1f} MB reached guard "
                f"{max_db_mb:.1f} MB (Express cap={EXPRESS_LIMIT_MB:.0f} MB)."
            )
            break

        week_days = all_days[idx : idx + 7]
        records: list[tuple[Any, ...]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
            futures = [pool.submit(_fetch_and_parse_day, d, tolerance) for d in week_days]
            for fut in futures:
                records.extend(fut.result())

        if not records:
            continue

        for b_idx in range(0, len(records), 1000):
            batch = records[b_idx : b_idx + 1000]
            cursor.executemany(insert_sql, batch)
            cursor.commit()
            total_inserted += len(batch)

    return total_inserted


def update_catalog_metadata(cursor: pyodbc.Cursor, table_name: str) -> None:
    """Register dbo.tblHMS_Smoke_Plumes in CMAP catalog with Visualize = 0."""
    register_polygon_catalog_metadata(
        cursor,
        table_name=table_name,
        dataset_long_name="NOAA HMS Satellite Smoke Plume Polygons",
        variable_short_name="vertex_count",
        variable_long_name="Smoke Plume Polygon Vertices",
        variable_unit="count",
        data_source="NOAA NESDIS HMS",
        distributor="USFS AirFire / NOAA",
        description=(
            "Daily North American satellite-analyzed smoke plume polygons (Light, Medium, Heavy) "
            "from NOAA NESDIS Hazard Mapping System, simplified to 4-decimal WGS84 GeoJSON."
        ),
        comment="NOAA HMS smoke plume polygons (polygon overlay table; Visualize=0).",
        keywords=["smoke", "plume", "HMS", "NOAA", "wildfire", "air quality", "satellite"],
        sensor_like="%Satellite%",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Ingest NOAA HMS smoke plume polygons into CMAP SQL Server."
    )
    parser.add_argument("--table-name", default=DEFAULT_TABLE_NAME)
    parser.add_argument(
        "--file",
        type=pathlib.Path,
        default=None,
        help="Optional local hms_smokeYYYYMMDD.zip file to ingest.",
    )
    parser.add_argument("--years", nargs="*", type=int, default=[2022, 2023, 2024, 2025])
    parser.add_argument("--start-date", type=str, default=None, help="YYYY-MM-DD start date (UTC)")
    parser.add_argument(
        "--end-date", type=str, default=None, help="YYYY-MM-DD exclusive end date (UTC)"
    )
    parser.add_argument("--simplify-tolerance", type=float, default=0.001)
    parser.add_argument("--truncate", action="store_true")
    parser.add_argument("--max-db-mb", type=float, default=85000.0)
    args = parser.parse_args()

    conn = get_db_connection()
    cursor = conn.cursor()
    ensure_table(cursor, args.table_name, truncate=args.truncate)

    if args.file is not None:
        raw_bytes = args.file.read_bytes()
        rows = parse_hms_smoke_zip_bytes(
            raw_bytes, dt.date.today(), tolerance=args.simplify_tolerance
        )
        if rows:
            insert_sql = (
                f"INSERT INTO dbo.{args.table_name} ("
                "[time], [lat], [lon], [depth], [plume_id], [density], [satellite], "
                "[start_time], [end_time], [min_lat], [max_lat], [min_lon], [max_lon], "
                "[vertex_count], [geometry_geojson]"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            cursor.fast_executemany = True
            cursor.executemany(insert_sql, rows)
            cursor.commit()
        print(f"Processed {len(rows):,} HMS smoke plume polygons from {args.file}.")
    elif args.start_date or args.end_date:
        start_d = dt.date.fromisoformat(args.start_date) if args.start_date else dt.date(2024, 1, 1)
        end_d = (
            dt.date.fromisoformat(args.end_date)
            if args.end_date
            else dt.date.today() + dt.timedelta(days=1)
        )
        inserted = ingest_date_range(
            cursor,
            args.table_name,
            start_d,
            end_d,
            tolerance=args.simplify_tolerance,
            max_db_mb=args.max_db_mb,
        )
        print(f"Range [{start_d}, {end_d}): inserted {inserted:,} HMS smoke plume polygons.")
    else:
        for year in sorted(args.years):
            size_mb = get_database_size_mb(cursor)
            print(
                f"Current DB size: {size_mb:.1f} MB "
                f"(guard={args.max_db_mb:.1f} MB, Express cap={EXPRESS_LIMIT_MB:.0f} MB)"
            )
            if size_mb >= args.max_db_mb:
                print(f"Stopping before year {year}: DB size {size_mb:.1f} MB reached guard limit.")
                break
            inserted = ingest_date_range(
                cursor,
                args.table_name,
                dt.date(year, 1, 1),
                dt.date(year + 1, 1, 1),
                tolerance=args.simplify_tolerance,
                max_db_mb=args.max_db_mb,
            )
            print(f"Year {year}: inserted {inserted:,} HMS smoke plume polygons.")

    update_catalog_metadata(cursor, args.table_name)
    final_mb = get_database_size_mb(cursor)
    print(f"Final DB size: {final_mb:.1f} MB")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
