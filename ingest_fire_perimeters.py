"""Idempotent NIFC WFIGS & GeoJSON Fire Perimeters loader for CMAP SQL Server (Opedia)."""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import pathlib
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any

import pyodbc

from polygon_utils import (
    EXPRESS_LIMIT_MB,
    get_database_size_mb,
    get_db_connection,
    parse_flexible_datetime,
    prepare_polygon_geometry,
    register_polygon_catalog_metadata,
)

DEFAULT_TABLE_NAME = "tblFire_Perimeters"
NIFC_WFIGS_QUERY_URL = (
    "https://services3.arcgis.com/T4QMspbfLg3qTGWY/arcgis/rest/services/"
    "WFIGS_Interagency_Perimeters/FeatureServer/0/query"
)
NIFC_OUT_FIELDS = ",".join(
    [
        "OBJECTID",
        "GlobalID",
        "poly_IRWINID",
        "attr_IrwinID",
        "poly_IncidentName",
        "attr_IncidentName",
        "poly_GISAcres",
        "poly_Acres_AutoCalc",
        "poly_DateCurrent",
        "poly_PolygonDateTime",
        "poly_CreateDate",
        "attr_FireDiscoveryDateTime",
        "attr_IncidentTypeCategory",
        "attr_POOState",
        "poly_Source",
    ]
)


def ensure_table(cursor: pyodbc.Cursor, table_name: str, truncate: bool = False) -> None:
    """Create dbo.tblFire_Perimeters and its spatial-temporal indexes if absent."""
    cursor.execute(
        f"""
        IF OBJECT_ID('dbo.{table_name}', 'U') IS NULL
        BEGIN
            CREATE TABLE dbo.{table_name} (
                [time]             datetime      NOT NULL,
                [lat]              float         NOT NULL,
                [lon]              float         NOT NULL,
                [depth]            float         NOT NULL DEFAULT 0.0,
                [incident_id]      nvarchar(100) NOT NULL,
                [perimeter_id]     nvarchar(100) NOT NULL,
                [incident_name]    nvarchar(200) NULL,
                [discovery_time]   datetime      NULL,
                [acres]            float         NULL,
                [incident_type]    nvarchar(20)  NULL,
                [state]            nvarchar(10)  NULL,
                [source]           nvarchar(100) NULL,
                [min_lat]          float         NOT NULL,
                [max_lat]          float         NOT NULL,
                [min_lon]          float         NOT NULL,
                [max_lon]          float         NOT NULL,
                [vertex_count]     int           NOT NULL,
                [geometry_geojson] nvarchar(max) NOT NULL
            );

            CREATE UNIQUE NONCLUSTERED INDEX UX_{table_name}_perimeter_id
            ON dbo.{table_name} ([perimeter_id] ASC)
            WITH (IGNORE_DUP_KEY = ON);

            CREATE NONCLUSTERED INDEX IX_{table_name}_time_bbox
            ON dbo.{table_name} ([time] ASC, [min_lat] ASC, [max_lat] ASC, [min_lon] ASC, [max_lon] ASC)
            INCLUDE ([incident_id], [acres]);

            CREATE NONCLUSTERED INDEX IX_{table_name}_incident_time
            ON dbo.{table_name} ([incident_id] ASC, [time] DESC);
        END
        ELSE
        BEGIN
            ALTER INDEX UX_{table_name}_perimeter_id
            ON dbo.{table_name} SET (IGNORE_DUP_KEY = ON);
        END
        """
    )
    if truncate:
        cursor.execute(f"TRUNCATE TABLE dbo.{table_name};")
    cursor.commit()


def _clean_irwin_id(raw: Any) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip().strip("{}").strip().lower()
    return cleaned[:100] if cleaned else None


def _clean_state(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if s.startswith("US-"):
        s = s[3:]
    return s[:10] if s else None


def _first_present(props: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        val = props.get(k)
        if val is not None and val != "":
            return val
    return None


def parse_perimeter_feature(
    feature: dict[str, Any],
    *,
    tolerance: float = 0.001,
    precision: int = 4,
) -> tuple[Any, ...] | None:
    """Transform a NIFC WFIGS or generic GeoJSON Feature into a SQL insert tuple."""
    if not isinstance(feature, dict):
        return None
    geom_dict = feature.get("geometry")
    props = feature.get("properties") or {}
    if not geom_dict:
        return None

    perim_dt = parse_flexible_datetime(
        _first_present(
            props,
            (
                "poly_PolygonDateTime",
                "timeline_datetime",
                "poly_perimeter_datetime",
                "poly_DateCurrent",
                "poly_datetime_current",
                "poly_CreateDate",
                "perimeter_datetime",
                "DATE_CUR",
                "snapshot_date",
                "date",
                "time",
            ),
        )
    )
    if perim_dt is None:
        return None

    prepared = prepare_polygon_geometry(geom_dict, tolerance=tolerance, precision=precision)
    if prepared is None:
        return None

    resolved_incident_id = _clean_irwin_id(
        _first_present(
            props, ("poly_IRWINID", "attr_IrwinID", "IRWINID", "irwin_id", "incident_id", "fire_id")
        )
    )

    raw_perim_id = _first_present(
        props, ("GlobalID", "perimeter_id", "poly_SourceGlobalID", "OBJECTID")
    )
    if raw_perim_id is not None:
        perimeter_id = str(raw_perim_id).strip().strip("{}").lower()[:100]
    else:
        digest = hashlib.sha256(
            f"{resolved_incident_id or ''}|{perim_dt.isoformat()}|{prepared.geometry_geojson}".encode()
        ).hexdigest()[:32]
        perimeter_id = digest

    incident_id = resolved_incident_id or perimeter_id

    raw_name = _first_present(
        props, ("poly_IncidentName", "attr_IncidentName", "INCIDENT", "incident_name", "name")
    )
    incident_name = (
        str(raw_name).strip()[:200] if raw_name is not None and str(raw_name).strip() else None
    )

    discovery_dt = parse_flexible_datetime(
        _first_present(
            props,
            (
                "attr_FireDiscoveryDateTime",
                "attr_fire_discovery_datetime",
                "discovery_datetime",
                "discovery_time",
            ),
        )
    )

    raw_acres = _first_present(
        props,
        (
            "poly_GISAcres",
            "poly_Acres_AutoCalc",
            "GIS_ACRES",
            "acres",
            "gis_acres",
            "attr_incident_size",
        ),
    )
    acres: float | None = None
    if raw_acres is not None:
        try:
            acres_val = float(raw_acres)
            if acres_val >= 0.0:
                acres = round(acres_val, 2)
        except (TypeError, ValueError):
            acres = None

    raw_type = _first_present(
        props,
        (
            "attr_IncidentTypeCategory",
            "attr_incident_type_category",
            "FEATURE_CA",
            "incident_type",
            "type",
        ),
    )
    incident_type = (
        str(raw_type).strip().upper()[:20]
        if raw_type is not None and str(raw_type).strip()
        else None
    )

    state = _clean_state(
        _first_present(props, ("attr_POOState", "attr_state", "state", "poo_state"))
    )

    raw_source = _first_present(
        props, ("poly_Source", "SOURCE", "source", "attr_source", "collection_method")
    )
    source = (
        str(raw_source).strip()[:100]
        if raw_source is not None and str(raw_source).strip()
        else "NIFC WFIGS"
    )

    return (
        perim_dt,
        prepared.centroid_lat,
        prepared.centroid_lon,
        0.0,
        incident_id,
        perimeter_id,
        incident_name,
        discovery_dt,
        acres,
        incident_type,
        state,
        source,
        prepared.min_lat,
        prepared.max_lat,
        prepared.min_lon,
        prepared.max_lon,
        prepared.vertex_count,
        prepared.geometry_geojson,
    )


def iter_geojson_file_features(path: pathlib.Path) -> Iterator[dict[str, Any]]:
    """Yield GeoJSON features from .geojson, .geojson.gz, .geojsonl/.ndjson, or a directory."""
    if path.is_dir():
        for child in sorted(path.iterdir()):
            if child.is_file() and any(
                child.name.endswith(ext)
                for ext in (".geojson", ".json", ".geojson.gz", ".json.gz", ".geojsonl", ".ndjson")
            ):
                yield from iter_geojson_file_features(child)
        return

    opener = gzip.open if path.name.endswith(".gz") else open
    is_lines = any(
        path.name.endswith(ext) for ext in (".geojsonl", ".ndjson", ".geojsonl.gz", ".ndjson.gz")
    )

    with opener(path, "rt", encoding="utf-8") as fh:
        if is_lines:
            for line in fh:
                stripped = line.strip().lstrip("\x1e")
                if not stripped:
                    continue
                obj = json.loads(stripped)
                if obj.get("type") == "Feature":
                    yield obj
                elif obj.get("type") == "FeatureCollection":
                    yield from obj.get("features", [])
        else:
            doc = json.load(fh)
            if doc.get("type") == "FeatureCollection":
                yield from doc.get("features", [])
            elif doc.get("type") == "Feature":
                yield doc


def iter_nifc_wfigs_features(
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    *,
    page_size: int = 1000,
    max_retries: int = 4,
) -> Iterator[dict[str, Any]]:
    """Paginate public NIFC WFIGS FeatureServer for [start_dt, end_dt) in WGS84 GeoJSON."""
    s_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    e_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    where = (
        f"((poly_PolygonDateTime >= TIMESTAMP '{s_str}' AND poly_PolygonDateTime < TIMESTAMP '{e_str}') "
        f"OR (poly_PolygonDateTime IS NULL AND poly_DateCurrent >= TIMESTAMP '{s_str}' "
        f"AND poly_DateCurrent < TIMESTAMP '{e_str}'))"
    )

    offset = 0
    while True:
        params = urllib.parse.urlencode(
            {
                "where": where,
                "outFields": NIFC_OUT_FIELDS,
                "orderByFields": "OBJECTID ASC",
                "resultOffset": offset,
                "resultRecordCount": page_size,
                "outSR": 4326,
                "f": "geojson",
            }
        )
        url = f"{NIFC_WFIGS_QUERY_URL}?{params}"
        payload: dict[str, Any] | None = None

        for attempt in range(max_retries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "CMAP-DBIngest/1.0"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                if attempt == max_retries - 1:
                    raise RuntimeError(
                        f"NIFC WFIGS query failed at offset {offset}: {exc}"
                    ) from exc
                wait_s = 3 * (attempt + 1)
                print(f"NIFC WFIGS retry {attempt + 1}/{max_retries} in {wait_s}s: {exc}")
                time.sleep(wait_s)

        assert payload is not None
        if "error" in payload:
            raise RuntimeError(f"NIFC WFIGS returned API error: {payload['error']}")

        features = payload.get("features") or []
        if not features:
            break

        yield from features

        exceeded = bool((payload.get("properties") or {}).get("exceededTransferLimit"))
        if len(features) < page_size and not exceeded:
            break
        offset += len(features)


def _insert_feature_stream(
    cursor: pyodbc.Cursor,
    table_name: str,
    features: Iterator[dict[str, Any]],
    *,
    tolerance: float = 0.001,
    batch_size: int = 1000,
    max_db_mb: float = 85000.0,
) -> int:
    insert_sql = (
        f"INSERT INTO dbo.{table_name} ("
        "[time], [lat], [lon], [depth], [incident_id], [perimeter_id], [incident_name], "
        "[discovery_time], [acres], [incident_type], [state], [source], "
        "[min_lat], [max_lat], [min_lon], [max_lon], [vertex_count], [geometry_geojson]"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    cursor.fast_executemany = True

    batch: list[tuple[Any, ...]] = []
    total_inserted = 0

    for feat in features:
        row = parse_perimeter_feature(feat, tolerance=tolerance)
        if row is None:
            continue
        batch.append(row)
        if len(batch) >= batch_size:
            size_mb = get_database_size_mb(cursor)
            if size_mb >= max_db_mb:
                print(
                    f"Stopping fire perimeter insert: DB size {size_mb:.1f} MB reached guard "
                    f"{max_db_mb:.1f} MB (Express cap={EXPRESS_LIMIT_MB:.0f} MB)."
                )
                batch.clear()
                break
            cursor.executemany(insert_sql, batch)
            cursor.commit()
            total_inserted += len(batch)
            batch.clear()

    if batch:
        cursor.executemany(insert_sql, batch)
        cursor.commit()
        total_inserted += len(batch)

    return total_inserted


def download_s3_uri(s3_uri: str) -> pathlib.Path:
    """Download an s3://bucket/key file to /tmp/fire_perimeters_s3 and return its local path."""
    if not s3_uri.startswith("s3://"):
        raise ValueError(f"Expected s3:// URI, got: {s3_uri}")
    bucket_and_key = s3_uri[5:]
    bucket, sep, key = bucket_and_key.partition("/")
    if not sep or not bucket or not key:
        raise ValueError(f"Invalid S3 URI (expected s3://bucket/key): {s3_uri}")

    import boto3

    cache_dir = pathlib.Path("/tmp/fire_perimeters_s3")
    cache_dir.mkdir(parents=True, exist_ok=True)
    basename = pathlib.PurePosixPath(key).name or "perimeters.geojsonl.gz"
    local_path = cache_dir / basename
    print(f"Downloading {s3_uri} -> {local_path}...")
    s3 = boto3.client("s3")
    s3.download_file(bucket, key, str(local_path))
    return local_path


def download_http_url(url: str) -> pathlib.Path:
    """Stream an HTTP(S) URL to /tmp/fire_perimeters_url and return its local path."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Expected http(s) URL, got scheme: {parsed.scheme!r}")

    cache_dir = pathlib.Path("/tmp/fire_perimeters_url")
    cache_dir.mkdir(parents=True, exist_ok=True)
    basename = pathlib.PurePosixPath(parsed.path).name or "perimeters.geojsonl.gz"
    local_path = cache_dir / basename
    print(f"Downloading perimeter file from {parsed.scheme}://{parsed.netloc}/{basename}...")
    req = urllib.request.Request(url, headers={"User-Agent": "CMAP-DBIngest/1.0"})
    with urllib.request.urlopen(req, timeout=300) as resp, open(local_path, "wb") as out_fh:
        shutil.copyfileobj(resp, out_fh)
    return local_path


def update_catalog_metadata(cursor: pyodbc.Cursor, table_name: str) -> None:
    """Register dbo.tblFire_Perimeters in CMAP catalog with Visualize = 0."""
    register_polygon_catalog_metadata(
        cursor,
        table_name=table_name,
        dataset_long_name="NIFC WFIGS Interagency Wildland Fire Perimeters",
        variable_short_name="acres",
        variable_long_name="Mapped Fire Perimeter Area",
        variable_unit="acres",
        data_source="NIFC WFIGS",
        distributor="USFS AirFire / NIFC",
        description=(
            "Authoritative US interagency wildland fire perimeter polygons and daily progression "
            "snapshots from NIFC WFIGS, simplified to 4-decimal WGS84 GeoJSON for contextual map "
            "overlays."
        ),
        comment="NIFC WFIGS interagency fire perimeters (polygon overlay table; Visualize=0).",
        keywords=[
            "fire",
            "wildfire",
            "perimeter",
            "progression",
            "NIFC",
            "WFIGS",
            "IRWIN",
            "burn area",
        ],
        sensor_like="%Satellite%",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Ingest NIFC WFIGS or local GeoJSON fire perimeters into CMAP SQL Server."
    )
    parser.add_argument("--table-name", default=DEFAULT_TABLE_NAME)
    parser.add_argument(
        "--file",
        type=pathlib.Path,
        default=None,
        help="Optional path to local .geojson/.geojson.gz/.geojsonl file or directory.",
    )
    parser.add_argument(
        "--s3-uri",
        type=str,
        default=None,
        help="Optional s3://bucket/key path to a GeoJSON/NDJSON(.gz) fire perimeter file.",
    )
    parser.add_argument(
        "--url",
        type=str,
        default=None,
        help="Optional HTTP(S) URL to a GeoJSON/NDJSON(.gz) fire perimeter file.",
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

    input_path: pathlib.Path | None = None
    input_label: str | None = None
    if args.file is not None:
        if not args.file.exists():
            raise FileNotFoundError(f"Input GeoJSON path does not exist: {args.file}")
        input_path = args.file
        input_label = str(args.file)
    elif args.s3_uri:
        input_path = download_s3_uri(args.s3_uri)
        input_label = args.s3_uri
    elif args.url:
        input_path = download_http_url(args.url)
        input_label = input_path.name

    conn = get_db_connection()
    cursor = conn.cursor()
    ensure_table(cursor, args.table_name, truncate=args.truncate)

    if input_path is not None:
        print(f"Loading fire perimeters from path: {input_path}")
        count = _insert_feature_stream(
            cursor,
            args.table_name,
            iter_geojson_file_features(input_path),
            tolerance=args.simplify_tolerance,
            max_db_mb=args.max_db_mb,
        )
        print(f"Processed {count:,} fire perimeter records from {input_label}.")
    elif args.start_date or args.end_date:
        start_d = dt.date.fromisoformat(args.start_date) if args.start_date else dt.date(2022, 1, 1)
        end_d = (
            dt.date.fromisoformat(args.end_date)
            if args.end_date
            else dt.date.today() + dt.timedelta(days=1)
        )
        start_dt = dt.datetime(start_d.year, start_d.month, start_d.day)
        end_dt = dt.datetime(end_d.year, end_d.month, end_d.day)
        print(f"Fetching NIFC WFIGS perimeters for [{start_d.isoformat()}, {end_d.isoformat()})...")
        count = _insert_feature_stream(
            cursor,
            args.table_name,
            iter_nifc_wfigs_features(start_dt, end_dt),
            tolerance=args.simplify_tolerance,
            max_db_mb=args.max_db_mb,
        )
        print(f"Processed {count:,} fire perimeter records for [{start_d}, {end_d}).")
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
            start_dt = dt.datetime(year, 1, 1)
            end_dt = dt.datetime(year + 1, 1, 1)
            count = _insert_feature_stream(
                cursor,
                args.table_name,
                iter_nifc_wfigs_features(start_dt, end_dt),
                tolerance=args.simplify_tolerance,
                max_db_mb=args.max_db_mb,
            )
            print(f"Year {year}: processed {count:,} NIFC WFIGS fire perimeter records.")

    update_catalog_metadata(cursor, args.table_name)
    final_mb = get_database_size_mb(cursor)
    print(f"Final DB size: {final_mb:.1f} MB")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
