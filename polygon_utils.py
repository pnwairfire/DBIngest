"""Shared polygon geometry processing, timestamp parsing, and SQL Server helpers for CMAP."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import re
import time
from typing import Any

import pyodbc
import shapely
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, mapping, shape

EXPRESS_LIMIT_MB = 10240.0

_HMS_DT_RE = re.compile(r"^\s*(\d{4})(\d{3})\s+(\d{1,4})\s*$")


@dataclasses.dataclass(frozen=True)
class PreparedPolygon:
    """Validated, simplified, coordinate-rounded polygon ready for SQL Server storage."""

    centroid_lat: float
    centroid_lon: float
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    vertex_count: int
    geometry_geojson: str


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


def parse_flexible_datetime(value: Any) -> dt.datetime | None:
    """Parse epoch ms/s, ISO-8601 strings, YYYY-MM-DD, or NOAA HMS 'YYYYDDD HHMM' into naive UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            return value.astimezone(dt.UTC).replace(tzinfo=None)
        return value
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)

    if isinstance(value, int | float):
        if value <= 0:
            return None
        # ArcGIS FeatureServer returns epoch milliseconds (e.g. 1671214229000)
        ts_sec = float(value) / 1000.0 if abs(value) > 1e11 else float(value)
        try:
            return dt.datetime.fromtimestamp(ts_sec, tz=dt.UTC).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None

    text = str(value).strip()
    if not text:
        return None

    # Numeric string check
    if text.isdigit() and len(text) >= 10:
        return parse_flexible_datetime(int(text))

    # NOAA HMS "YYYYDDD HHMM" format (e.g., "2024207 1830")
    m = _HMS_DT_RE.match(text)
    if m:
        year = int(m.group(1))
        doy = int(m.group(2))
        hhmm = m.group(3).zfill(4)
        hour = int(hhmm[:2])
        minute = int(hhmm[2:4])
        try:
            base = dt.datetime(year, 1, 1) + dt.timedelta(days=doy - 1, hours=hour, minutes=minute)
            return base
        except ValueError:
            return None

    # ISO-8601 / standard date strings
    iso_candidate = text.replace("Z", "+00:00")
    if "/" in iso_candidate and "T" not in iso_candidate:
        iso_candidate = iso_candidate.replace("/", "-")
    try:
        parsed = dt.datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is not None:
            return parsed.astimezone(dt.UTC).replace(tzinfo=None)
        return parsed
    except ValueError:
        return None


def normalize_smoke_density(value: Any) -> str:
    """Normalize NOAA HMS smoke density codes or labels to 'Light', 'Medium', or 'Heavy'."""
    if value is None:
        return "Light"
    if isinstance(value, int | float) and not isinstance(value, bool):
        num = float(value)
        if num >= 20.0:
            return "Heavy"
        if num >= 10.0:
            return "Medium"
        return "Light"

    s = str(value).strip().lower()
    if any(tok in s for tok in ("heavy", "dense", "thick", "21", "27")):
        return "Heavy"
    if any(tok in s for tok in ("med", "moderate", "16", "10")):
        return "Medium"
    if any(tok in s for tok in ("light", "thin", "5")):
        return "Light"
    try:
        return normalize_smoke_density(float(s))
    except ValueError:
        return "Light"


def _extract_polygonal(geom: Any) -> Polygon | MultiPolygon | None:
    """Extract only Polygon/MultiPolygon parts from an arbitrary Shapely geometry."""
    if geom is None or geom.is_empty:
        return None
    if isinstance(geom, Polygon):
        return geom if not geom.is_empty else None
    if isinstance(geom, MultiPolygon):
        polys = [p for p in geom.geoms if isinstance(p, Polygon) and not p.is_empty]
        if not polys:
            return None
        return polys[0] if len(polys) == 1 else MultiPolygon(polys)
    if isinstance(geom, GeometryCollection):
        polys: list[Polygon] = []
        for sub in geom.geoms:
            extracted = _extract_polygonal(sub)
            if isinstance(extracted, Polygon):
                polys.append(extracted)
            elif isinstance(extracted, MultiPolygon):
                polys.extend(list(extracted.geoms))
        if not polys:
            return None
        return polys[0] if len(polys) == 1 else MultiPolygon(polys)
    return None


def _round_ring(coords: Any, precision: int) -> list[list[float]] | None:
    rounded: list[list[float]] = []
    for pt in coords:
        lon = round(float(pt[0]), precision)
        lat = round(float(pt[1]), precision)
        pair = [lon, lat]
        if not rounded or rounded[-1] != pair:
            rounded.append(pair)
    if rounded and rounded[0] != rounded[-1]:
        rounded.append(list(rounded[0]))
    if len(rounded) < 4:
        return None
    return rounded


def _round_geojson_mapping(
    geom_map: dict[str, Any], precision: int
) -> tuple[dict[str, Any] | None, int]:
    gtype = geom_map.get("type")
    coords = geom_map.get("coordinates", [])
    vertex_count = 0

    if gtype == "Polygon":
        rings: list[list[list[float]]] = []
        for idx, ring in enumerate(coords):
            r = _round_ring(ring, precision)
            if r is None:
                if idx == 0:
                    return None, 0
                continue
            rings.append(r)
            vertex_count += len(r)
        return {"type": "Polygon", "coordinates": rings}, vertex_count

    if gtype == "MultiPolygon":
        polys: list[list[list[list[float]]]] = []
        for poly in coords:
            rings = []
            for idx, ring in enumerate(poly):
                r = _round_ring(ring, precision)
                if r is None:
                    if idx == 0:
                        rings = []
                        break
                    continue
                rings.append(r)
                vertex_count += len(r)
            if rings:
                polys.append(rings)
        if not polys:
            return None, 0
        if len(polys) == 1:
            return {"type": "Polygon", "coordinates": polys[0]}, vertex_count
        return {"type": "MultiPolygon", "coordinates": polys}, vertex_count

    return None, 0


def prepare_polygon_geometry(
    geom_input: dict[str, Any] | Any,
    tolerance: float = 0.001,
    precision: int = 4,
) -> PreparedPolygon | None:
    """Repair, simplify, round coordinates, and compute bbox/centroid for a GeoJSON polygon."""
    if geom_input is None:
        return None
    try:
        raw_geom = shape(geom_input) if isinstance(geom_input, dict) else geom_input
    except Exception:
        return None

    if raw_geom is None or raw_geom.is_empty:
        return None

    repaired = shapely.make_valid(raw_geom) if not raw_geom.is_valid else raw_geom
    poly_geom = _extract_polygonal(repaired)
    if poly_geom is None:
        return None

    if tolerance > 0:
        simplified = poly_geom.simplify(tolerance, preserve_topology=True)
        if not simplified.is_empty:
            simplified_valid = (
                shapely.make_valid(simplified) if not simplified.is_valid else simplified
            )
            extracted_simpl = _extract_polygonal(simplified_valid)
            if extracted_simpl is not None:
                poly_geom = extracted_simpl

    grid_size = 10.0 ** (-precision)
    snapped = _extract_polygonal(shapely.set_precision(poly_geom, grid_size))
    if snapped is not None:
        poly_geom = snapped

    rounded_map, vertex_count = _round_geojson_mapping(mapping(poly_geom), precision=precision)
    if rounded_map is None or vertex_count < 4:
        # Fallback to unsimplified geometry if rounding after simplification collapsed a tiny polygon
        raw_poly = _extract_polygonal(repaired)
        if raw_poly is None:
            return None
        fallback_precision = max(precision, 5)
        raw_snapped = _extract_polygonal(
            shapely.set_precision(raw_poly, 10.0 ** (-fallback_precision))
        )
        if raw_snapped is not None:
            raw_poly = raw_snapped
        rounded_map, vertex_count = _round_geojson_mapping(
            mapping(raw_poly), precision=fallback_precision
        )
        if rounded_map is None or vertex_count < 4:
            return None
        poly_geom = shape(rounded_map)
        effective_precision = fallback_precision
    else:
        poly_geom = shape(rounded_map)
        effective_precision = precision

    if not poly_geom.is_valid:
        repaired_rounded = _extract_polygonal(
            shapely.set_precision(shapely.make_valid(poly_geom), 10.0 ** (-effective_precision))
        )
        if repaired_rounded is None:
            return None
        rounded_map, vertex_count = _round_geojson_mapping(
            mapping(repaired_rounded), precision=effective_precision
        )
        if rounded_map is None or vertex_count < 4:
            return None
        poly_geom = shape(rounded_map)

    min_lon, min_lat, max_lon, max_lat = poly_geom.bounds
    if not (-90.0 <= min_lat <= 90.0 and -90.0 <= max_lat <= 90.0):
        return None
    if not (-180.0 <= min_lon <= 180.0 and -180.0 <= max_lon <= 180.0):
        return None

    centroid = poly_geom.centroid
    c_lat = round(float(centroid.y), precision)
    c_lon = round(float(centroid.x), precision)

    return PreparedPolygon(
        centroid_lat=c_lat,
        centroid_lon=c_lon,
        min_lat=round(float(min_lat), precision),
        max_lat=round(float(max_lat), precision),
        min_lon=round(float(min_lon), precision),
        max_lon=round(float(max_lon), precision),
        vertex_count=vertex_count,
        geometry_geojson=json.dumps(rounded_map, separators=(",", ":")),
    )


def register_polygon_catalog_metadata(
    cursor: pyodbc.Cursor,
    *,
    table_name: str,
    dataset_long_name: str,
    variable_short_name: str,
    variable_long_name: str,
    variable_unit: str,
    data_source: str,
    distributor: str,
    description: str,
    comment: str,
    keywords: list[str],
    sensor_like: str = "%Satellite%",
) -> None:
    """Register a polygon table in CMAP catalog tables with Visualize = 0 for UW compatibility."""
    cursor.execute(
        f"""
        SELECT
            MIN([time]), MAX([time]),
            MIN([min_lat]), MAX([max_lat]),
            MIN([min_lon]), MAX([max_lon]),
            MIN([{variable_short_name}]), MAX([{variable_short_name}]),
            AVG(CAST([{variable_short_name}] AS float)), STDEV(CAST([{variable_short_name}] AS float)),
            COUNT_BIG(*)
        FROM dbo.{table_name}
        """
    )
    row = cursor.fetchone()
    if not row or row[10] == 0:
        print(f"Skipping catalog registration for dbo.{table_name}: table has 0 rows.")
        return

    t_min, t_max, lat_min, lat_max, lon_min, lon_max, v_min, v_max, v_avg, v_std, count = row
    stats_json = json.dumps(
        {
            "time": {"min": t_min.isoformat(), "max": t_max.isoformat()},
            "lat": {"min": float(lat_min), "max": float(lat_max), "count": int(count)},
            "lon": {"min": float(lon_min), "max": float(lon_max)},
            "depth": {"min": 0.0, "max": 0.0},
            variable_short_name: {
                "min": float(v_min or 0.0),
                "max": float(v_max or 0.0),
                "mean": float(v_avg or 0.0),
                "std": float(v_std or 0.0),
                "25%": float(v_min or 0.0),
                "50%": float(v_avg or 0.0),
                "75%": float(v_max or 0.0),
                "count": int(count),
            },
        }
    )

    cursor.execute("SELECT ID FROM tblSensors WHERE Sensor LIKE ?", (sensor_like,))
    s_row = cursor.fetchone()
    sensor_id = int(s_row[0]) if s_row else 1

    cursor.execute("SELECT ID FROM tblDatasets WHERE Dataset_Name = ?", (table_name,))
    ds_row = cursor.fetchone()
    if ds_row:
        dataset_id = int(ds_row[0])
    else:
        cursor.execute("SELECT ISNULL(MAX(ID), 0) + 1 FROM tblDatasets")
        max_row = cursor.fetchone()
        dataset_id = int(max_row[0]) if max_row and max_row[0] is not None else 1
        cursor.execute(
            """
            INSERT INTO tblDatasets (
                ID, DB, Dataset_Name, Dataset_Long_Name, Variables,
                Data_Source, Distributor, Description, Climatology
            ) VALUES (?, 'Opedia', ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                dataset_id,
                table_name,
                dataset_long_name,
                variable_short_name,
                data_source,
                distributor,
                description,
            ),
        )

    cursor.execute(
        "DELETE FROM tblKeywords WHERE var_ID IN (SELECT ID FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = ?)",
        (dataset_id, variable_short_name),
    )
    cursor.execute(
        "DELETE FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = ?",
        (dataset_id, variable_short_name),
    )
    cursor.execute(
        """
        INSERT INTO tblVariables (
            DB, Dataset_ID, Table_Name, Short_Name, Long_Name, Unit,
            Temporal_Res_ID, Spatial_Res_ID, Temporal_Coverage_Begin, Temporal_Coverage_End,
            Lat_Coverage_Begin, Lat_Coverage_End, Lon_Coverage_Begin, Lon_Coverage_End,
            Grid_Mapping, Make_ID, Sensor_ID, Process_ID, Study_Domain_ID, Comment, Visualize
        ) VALUES (
            'Opedia', ?, ?, ?, ?, ?,
            1, 1, ?, ?, ?, ?, ?, ?, 'CRS', 1, ?, 2, 3, ?, 0
        )
        """,
        (
            dataset_id,
            table_name,
            variable_short_name,
            variable_long_name,
            variable_unit,
            t_min.strftime("%Y-%m-%d"),
            t_max.strftime("%Y-%m-%d"),
            str(lat_min),
            str(lat_max),
            str(lon_min),
            str(lon_max),
            sensor_id,
            comment,
        ),
    )

    cursor.execute("DELETE FROM tblDataset_Stats WHERE Dataset_ID = ?", (dataset_id,))
    cursor.execute(
        "INSERT INTO tblDataset_Stats (Dataset_ID, JSON_stats) VALUES (?, ?)",
        (dataset_id, stats_json),
    )

    cursor.execute(
        "SELECT ID FROM tblVariables WHERE Dataset_ID = ? AND Short_Name = ?",
        (dataset_id, variable_short_name),
    )
    var_row = cursor.fetchone()
    if var_row is None:
        return
    var_id = int(var_row[0])
    cursor.execute("DELETE FROM tblKeywords WHERE var_ID = ?", (var_id,))
    for kw in keywords:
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
    print(
        f"Registered polygon Dataset_ID={dataset_id} ({table_name}, Visualize=0) with {count:,} rows."
    )
