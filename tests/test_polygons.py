"""Unit tests for polygon geometry processing and Fire Perimeter / HMS Smoke ingestion parsers."""

from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import pathlib
import zipfile

import shapefile

from ingest_fire_perimeters import iter_geojson_file_features, parse_perimeter_feature
from ingest_hms_smoke import parse_hms_smoke_zip_bytes
from polygon_utils import (
    normalize_smoke_density,
    parse_flexible_datetime,
    prepare_polygon_geometry,
)


def test_parse_flexible_datetime_formats() -> None:
    # NIFC WFIGS epoch milliseconds
    assert parse_flexible_datetime(1671214229000) == dt.datetime(2022, 12, 16, 18, 10, 29)
    # NOAA HMS YYYYDDD HHMM
    assert parse_flexible_datetime("2024207 1830") == dt.datetime(2024, 7, 25, 18, 30)
    # ISO-8601 UTC
    assert parse_flexible_datetime("2024-07-25T18:00:00Z") == dt.datetime(2024, 7, 25, 18, 0, 0)
    assert parse_flexible_datetime("2024-07-25") == dt.datetime(2024, 7, 25, 0, 0, 0)
    assert parse_flexible_datetime(None) is None
    assert parse_flexible_datetime("") is None


def test_normalize_smoke_density() -> None:
    assert normalize_smoke_density("Light") == "Light"
    assert normalize_smoke_density(5) == "Light"
    assert normalize_smoke_density("Medium") == "Medium"
    assert normalize_smoke_density(16) == "Medium"
    assert normalize_smoke_density("Heavy") == "Heavy"
    assert normalize_smoke_density("Dense") == "Heavy"
    assert normalize_smoke_density(27) == "Heavy"


def test_prepare_polygon_geometry_simplifies_and_rounds() -> None:
    # Collinear intermediate vertices + high-precision floats
    raw_geom = {
        "type": "Polygon",
        "coordinates": [
            [
                [-121.12345678, 44.12345678],
                [-121.05000001, 44.12345679],
                [-121.00000009, 44.12345678],
                [-121.00000009, 44.25000004],
                [-121.12345678, 44.25000004],
                [-121.12345678, 44.12345678],
            ]
        ],
    }
    prepared = prepare_polygon_geometry(raw_geom, tolerance=0.001, precision=4)
    assert prepared is not None
    assert prepared.min_lon == -121.1235
    assert prepared.max_lon == -121.0
    assert prepared.min_lat == 44.1235
    assert prepared.max_lat == 44.25
    assert prepared.vertex_count == 5  # Collinear midpoint simplified away (4 corners + closing pt)

    parsed_geojson = json.loads(prepared.geometry_geojson)
    assert parsed_geojson["type"] == "Polygon"
    for lon, lat in parsed_geojson["coordinates"][0]:
        assert round(lon, 4) == lon
        assert round(lat, 4) == lat


def test_prepare_polygon_repairs_bowtie_self_intersection() -> None:
    # Bowtie / figure-8 self-intersecting ring
    bowtie = {
        "type": "Polygon",
        "coordinates": [
            [
                [-120.0, 40.0],
                [-119.0, 41.0],
                [-120.0, 41.0],
                [-119.0, 40.0],
                [-120.0, 40.0],
            ]
        ],
    }
    prepared = prepare_polygon_geometry(bowtie, tolerance=0.0005, precision=4)
    assert prepared is not None
    parsed = json.loads(prepared.geometry_geojson)
    assert parsed["type"] in ("Polygon", "MultiPolygon")
    assert prepared.min_lon == -120.0
    assert prepared.max_lon == -119.0


def test_parse_perimeter_feature_nifc_wfigs_and_generic() -> None:
    nifc_feature = {
        "type": "Feature",
        "properties": {
            "OBJECTID": 12,
            "GlobalID": "e78d410b-99d1-495e-867e-70d9849988f5",
            "poly_IRWINID": "{EFB046E9-CE8C-4DE6-87A7-E824C33AE187}",
            "poly_IncidentName": "PULLEN CREEK",
            "poly_GISAcres": 19.5,
            "poly_PolygonDateTime": 1668840740000,
            "attr_FireDiscoveryDateTime": 1668819140000,
            "attr_IncidentTypeCategory": "WF",
            "attr_POOState": "US-WA",
            "poly_Source": "2022 NIFS",
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [-122.2, 47.5],
                    [-122.1, 47.5],
                    [-122.1, 47.6],
                    [-122.2, 47.6],
                    [-122.2, 47.5],
                ]
            ],
        },
    }
    row = parse_perimeter_feature(nifc_feature)
    assert row is not None
    assert row[0] == dt.datetime(2022, 11, 19, 6, 52, 20)
    assert row[3] == 0.0  # depth
    assert row[4] == "efb046e9-ce8c-4de6-87a7-e824c33ae187"
    assert row[5] == "e78d410b-99d1-495e-867e-70d9849988f5"
    assert row[6] == "PULLEN CREEK"
    assert row[8] == 19.5
    assert row[9] == "WF"
    assert row[10] == "WA"
    assert row[11] == "2022 NIFS"


def test_iter_geojson_file_features_gzip_and_ndjson(tmp_path: pathlib.Path) -> None:
    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "incident_id": "inc-1",
                    "perimeter_datetime": "2024-08-01T12:00:00Z",
                },
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [[-120, 39], [-119.9, 39], [-119.9, 39.1], [-120, 39.1], [-120, 39]]
                    ],
                },
            }
        ],
    }
    gz_file = tmp_path / "sample.geojson.gz"
    with gzip.open(gz_file, "wt", encoding="utf-8") as fh:
        json.dump(fc, fh)

    feats = list(iter_geojson_file_features(gz_file))
    assert len(feats) == 1
    assert feats[0]["properties"]["incident_id"] == "inc-1"

    ndjson_gz = tmp_path / "progression.geojsonl.gz"
    with gzip.open(ndjson_gz, "wt", encoding="utf-8") as fh:
        for idx in (1, 2):
            feat = {
                "type": "Feature",
                "properties": {
                    "fire_id": "fire-abc",
                    "timeline_datetime": f"2025-08-0{idx} 12:00:00",
                },
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [[-120, 39], [-119.9, 39], [-119.9, 39.1], [-120, 39.1], [-120, 39]]
                    ],
                },
            }
            fh.write(json.dumps(feat) + "\n")

    streamed = list(iter_geojson_file_features(ndjson_gz))
    assert len(streamed) == 2
    assert [f["properties"]["timeline_datetime"] for f in streamed] == [
        "2025-08-01 12:00:00",
        "2025-08-02 12:00:00",
    ]


def test_parse_perimeter_feature_airfire_progression_schema() -> None:
    snap1 = {
        "type": "Feature",
        "properties": {
            "fire_id": "00362b0f-1ac2-40fa-9466-828dd44161b9",
            "timeline_datetime": "2025-08-30 17:29:00",
            "incident_name": "BLACKHAWK MOUNTAIN",
            "poly_datetime_current": "2025-08-31 04:57:06",
            "poly_perimeter_datetime": "2025-08-30 17:29:00",
            "attr_source": "IRWIN",
            "attr_incident_size": 9.0,
            "attr_fire_discovery_datetime": "2025-08-30 02:18:00",
            "attr_incident_type_category": "WF",
            "attr_state": "US-WA",
            "date": "2025-08-30",
        },
        "geometry": {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    [
                        [-117.825, 48.861],
                        [-117.820, 48.861],
                        [-117.820, 48.865],
                        [-117.825, 48.865],
                        [-117.825, 48.861],
                    ]
                ]
            ],
        },
    }
    snap2 = {
        "type": "Feature",
        "properties": {
            "fire_id": "00362b0f-1ac2-40fa-9466-828dd44161b9",
            "timeline_datetime": "2025-08-31 17:54:17",
            "incident_name": "BLACKHAWK MOUNTAIN",
            "poly_datetime_current": "2025-08-31 17:54:17",
            "poly_perimeter_datetime": None,
            "attr_source": "IRWIN",
            "attr_incident_size": 55.0,
            "attr_fire_discovery_datetime": "2025-08-30 02:18:00",
            "attr_incident_type_category": "WF",
            "attr_state": "US-WA",
            "date": "2025-08-31",
        },
        "geometry": {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    [
                        [-117.830, 48.860],
                        [-117.818, 48.860],
                        [-117.818, 48.867],
                        [-117.830, 48.867],
                        [-117.830, 48.860],
                    ]
                ]
            ],
        },
    }
    r1 = parse_perimeter_feature(snap1)
    r2 = parse_perimeter_feature(snap2)
    assert r1 is not None and r2 is not None
    # Both share the same incident_id (fire_id) and have distinct perimeter_ids
    assert r1[4] == "00362b0f-1ac2-40fa-9466-828dd44161b9"
    assert r2[4] == "00362b0f-1ac2-40fa-9466-828dd44161b9"
    assert r1[5] != r2[5]
    # Timestamps, discovery_time, acres, type, state, source
    assert r1[0] == dt.datetime(2025, 8, 30, 17, 29, 0)
    assert r2[0] == dt.datetime(2025, 8, 31, 17, 54, 17)
    assert r1[6] == "BLACKHAWK MOUNTAIN"
    assert r1[7] == dt.datetime(2025, 8, 30, 2, 18, 0)
    assert r1[8] == 9.0 and r2[8] == 55.0
    assert r1[9] == "WF" and r2[9] == "WF"
    assert r1[10] == "WA" and r2[10] == "WA"
    assert r1[11] == "IRWIN" and r2[11] == "IRWIN"


def test_parse_hms_smoke_zip_bytes(tmp_path: pathlib.Path) -> None:
    shp_prefix = tmp_path / "hms_smoke20240725"
    w = shapefile.Writer(str(shp_prefix))
    w.field("Satellite", "C", size=20)
    w.field("Density", "C", size=10)
    w.field("Start", "C", size=15)
    w.field("End", "C", size=15)
    w.poly([[(-121.0, 43.0), (-120.0, 43.0), (-120.0, 44.0), (-121.0, 44.0), (-121.0, 43.0)]])
    w.record("GOES-WEST", "Heavy", "2024207 1500", "2024207 1800")
    w.close()

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("hms_smoke20240725.shp", (tmp_path / "hms_smoke20240725.shp").read_bytes())
        zf.writestr("hms_smoke20240725.shx", (tmp_path / "hms_smoke20240725.shx").read_bytes())
        zf.writestr("hms_smoke20240725.dbf", (tmp_path / "hms_smoke20240725.dbf").read_bytes())

    rows = parse_hms_smoke_zip_bytes(zip_buf.getvalue(), dt.date(2024, 7, 25))
    assert len(rows) == 1
    row = rows[0]
    assert row[0] == dt.datetime(2024, 7, 25, 15, 0)
    assert row[5] == "Heavy"
    assert row[6] == "GOES-WEST"
    assert row[7] == dt.datetime(2024, 7, 25, 15, 0)
    assert row[8] == dt.datetime(2024, 7, 25, 18, 0)
    assert json.loads(row[14])["type"] == "Polygon"


def test_prepare_polygon_preserves_validity_after_rounding() -> None:
    """Thin pinched polygons whose vertices collide at 4-decimal rounding remain valid."""
    from shapely.geometry import shape

    pinched = {
        "type": "Polygon",
        "coordinates": [
            [
                [-117.28800, 34.55800],
                [-117.28833, 34.55830],
                [-117.28834, 34.55831],
                [-117.28900, 34.55860],
                [-117.28900, 34.55900],
                [-117.28832, 34.55832],
                [-117.28831, 34.55829],
                [-117.28800, 34.55850],
                [-117.28800, 34.55800],
            ]
        ],
    }
    prepared = prepare_polygon_geometry(pinched, tolerance=0.0, precision=4)
    assert prepared is not None
    geom = shape(json.loads(prepared.geometry_geojson))
    assert geom.is_valid and not geom.is_empty
