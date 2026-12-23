"""Generate distinct, in-country display coordinates for country-level locations."""

import hashlib
import json
import math
import os
from pathlib import Path
import random


DEFAULT_GEOJSON = (
    Path(__file__).resolve().parents[1]
    / "attached_assets"
    / "ne_50m_admin_0_countries_lakes_1797992246925.geojson"
)
MIN_DISTANCE_METERS = 10_000
EARTH_RADIUS_METERS = 6_371_008.8


def _point_on_segment(point, start, end):
    x, y = point
    x1, y1 = start
    x2, y2 = end
    cross = (x - x1) * (y2 - y1) - (y - y1) * (x2 - x1)
    if abs(cross) > 1e-10:
        return False
    return (
        min(x1, x2) - 1e-10 <= x <= max(x1, x2) + 1e-10
        and min(y1, y2) - 1e-10 <= y <= max(y1, y2) + 1e-10
    )


def _ring_contains(point, ring):
    inside = False
    x, y = point
    for index, current in enumerate(ring):
        previous = ring[index - 1]
        x1, y1 = previous[:2]
        x2, y2 = current[:2]
        if _point_on_segment(point, (x1, y1), (x2, y2)):
            return True
        if (y1 > y) != (y2 > y):
            crossing_x = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < crossing_x:
                inside = not inside
    return inside


def _polygon_contains(point, polygon):
    if not polygon or not _ring_contains(point, polygon[0]):
        return False
    return not any(_ring_contains(point, hole) for hole in polygon[1:])


def _geometry_contains(point, geometry):
    if not isinstance(geometry, dict):
        return False
    kind = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if kind == "Polygon":
        return _polygon_contains(point, coordinates)
    if kind == "MultiPolygon":
        return any(_polygon_contains(point, polygon) for polygon in coordinates or [])
    return False


def _features_by_country(path):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise ValueError("invalid_country_geojson")
    by_code = {}
    by_name = {}
    for feature in payload["features"]:
        if not isinstance(feature, dict):
            continue
        props = feature.get("properties")
        if not isinstance(props, dict) or not isinstance(feature.get("geometry"), dict):
            continue
        geometry = feature["geometry"]
        if geometry.get("type") not in {"Polygon", "MultiPolygon"}:
            continue
        code = str(props.get("iso_a2") or "").upper()
        if len(code) == 2 and code != "-9":
            by_code.setdefault(code, []).append(geometry)
        for value in (props.get("admin"), props.get("name"), props.get("name_long")):
            if isinstance(value, str) and value.strip():
                by_name.setdefault(value.strip().casefold(), []).append(geometry)
    return by_code, by_name


def _geometry_parts(geometry):
    if geometry.get("type") == "Polygon":
        return [geometry["coordinates"]]
    if geometry.get("type") == "MultiPolygon":
        return geometry.get("coordinates") or []
    return []


def _part_bbox(polygon):
    points = [point for ring in polygon for point in ring if len(point) >= 2]
    if not points:
        return None
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return min(xs), min(ys), max(xs), max(ys)


def _haversine_meters(left, right):
    lat1, lon1 = map(math.radians, left)
    lat2, lon2 = map(math.radians, right)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    value = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_METERS * math.asin(min(1.0, math.sqrt(value)))


def _valid_coordinate(location):
    latitude = location.get("latitude")
    longitude = location.get("longitude")
    return (
        type(latitude) in (int, float)
        and type(longitude) in (int, float)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    )


def _seed(run_id, event_id):
    digest = hashlib.sha256(f"{run_id}:{event_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _sample_inside(geometries, avoid, rng, attempts_per_part=1200):
    parts = []
    for geometry in geometries:
        for polygon in _geometry_parts(geometry):
            bbox = _part_bbox(polygon)
            if bbox and bbox[0] < bbox[2] and bbox[1] < bbox[3]:
                area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
                parts.append((area, polygon, bbox))
    if not parts:
        return None

    # Trying larger components first avoids spending most attempts on tiny islands.
    parts.sort(key=lambda item: item[0], reverse=True)
    for _, polygon, (min_lon, min_lat, max_lon, max_lat) in parts:
        for _ in range(attempts_per_part):
            lon = rng.uniform(min_lon, max_lon)
            lat = rng.uniform(min_lat, max_lat)
            if not _polygon_contains((lon, lat), polygon):
                continue
            rounded = (round(lat, 6), round(lon, 6))
            if not _polygon_contains((rounded[1], rounded[0]), polygon):
                continue
            if any(
                _haversine_meters(rounded, existing) < MIN_DISTANCE_METERS
                for existing in avoid
            ):
                continue
            return rounded
    return None


def assign_country_coordinates(
    records, run_id, *, geojson_path=None, existing_events=None
):
    """Replace only country-level coordinates in generated map JSON records."""
    country_rows = [
        row
        for row in records
        if isinstance(row, dict)
        and isinstance(row.get("location"), dict)
        and row["location"].get("precision") == "country"
    ]
    report = {
        "source": "natural_earth_geojson",
        "minimum_distance_km": 10,
        "eligible": len(country_rows),
        "generated": 0,
        "unresolved": 0,
    }
    if not country_rows:
        return report

    path = Path(
        geojson_path
        or os.getenv("GEOPULSE_COUNTRY_GEOJSON", "").strip()
        or DEFAULT_GEOJSON
    )
    if not path.is_file():
        report.update(source="unavailable", unresolved=len(country_rows))
        return report

    try:
        by_code, by_name = _features_by_country(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        report.update(source="invalid_geojson", unresolved=len(country_rows))
        return report

    avoid = [
        (float(row["location"]["latitude"]), float(row["location"]["longitude"]))
        for row in records
        if isinstance(row, dict)
        and isinstance(row.get("location"), dict)
        and _valid_coordinate(row["location"])
    ]
    for event in existing_events or []:
        if not isinstance(event, dict):
            continue
        locations = [event.get("primary_location"), *event.get("map_locations", [])]
        for location in locations:
            if isinstance(location, dict) and _valid_coordinate(location):
                point = (float(location["latitude"]), float(location["longitude"]))
                if point not in avoid:
                    avoid.append(point)
    geometries_by_row = {}
    for row in country_rows:
        location = row["location"]
        code = str(location.get("country_code") or "").upper()
        country_name = str(location.get("country") or "").strip().casefold()
        geometries = by_code.get(code) or by_name.get(country_name) or []
        geometries_by_row[id(row)] = geometries

    for row in sorted(country_rows, key=lambda item: str(item.get("event_id") or "")):
        location = row["location"]
        geometries = geometries_by_row[id(row)]
        coordinate = _sample_inside(
            geometries,
            avoid,
            random.Random(_seed(run_id, row.get("event_id", ""))),
        )
        if coordinate is None:
            report["unresolved"] += 1
            continue
        location["latitude"], location["longitude"] = coordinate
        location["coordinate_is_approximate"] = True
        avoid.append(coordinate)
        report["generated"] += 1
    return report
