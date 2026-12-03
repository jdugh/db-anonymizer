"""Geodesic helpers (WGS84, meters). Degrees are never treated as meters."""

from __future__ import annotations

import math

from pyproj import Geod

_GEOD = Geod(ellps="WGS84")

# Smallest radius of curvature of the WGS84 ellipsoid (meridional radius at the
# equator, a * (1 - e^2)). Using it to convert meters to degrees overestimates the
# angular extent everywhere, which keeps bounding boxes conservative.
_MIN_CURVATURE_RADIUS_M = 6_335_439.0
_SAFETY_FACTOR = 1.01
_POLAR_LIMIT_DEG = 89.0

BBox = tuple[float, float, float, float]


def geodesic_distance_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Geodesic distance in meters between two WGS84 points."""
    _, _, dist = _GEOD.inv(lon1, lat1, lon2, lat2)
    return float(dist)


def distances_m(lon: float, lat: float, lons: list[float], lats: list[float]) -> list[float]:
    """Geodesic distances in meters from one point to many points (vectorized)."""
    if len(lons) != len(lats):
        raise ValueError("lons and lats must have the same length")
    if not lons:
        return []
    n = len(lons)
    _, _, dists = _GEOD.inv([lon] * n, [lat] * n, lons, lats)
    return [float(d) for d in dists]


def bbox_for_radius(lon: float, lat: float, radius_m: float) -> BBox:
    """Conservative ``(min_lon, min_lat, max_lon, max_lat)`` containing the whole circle.

    Near the poles or across the antimeridian, the box degrades to the full
    longitude range (still correct, just less selective).
    """
    if radius_m < 0 or not math.isfinite(radius_m):
        raise ValueError("radius must be a finite non-negative number")
    dlat = math.degrees(radius_m / _MIN_CURVATURE_RADIUS_M) * _SAFETY_FACTOR
    min_lat = lat - dlat
    max_lat = lat + dlat
    edge = max(abs(min_lat), abs(max_lat))
    if edge >= _POLAR_LIMIT_DEG:
        return (-180.0, max(min_lat, -90.0), 180.0, min(max_lat, 90.0))
    parallel_radius = _MIN_CURVATURE_RADIUS_M * math.cos(math.radians(edge))
    ratio = radius_m / parallel_radius
    if ratio >= 1.0:
        return (-180.0, min_lat, 180.0, max_lat)
    dlon = math.degrees(math.asin(ratio)) * _SAFETY_FACTOR
    min_lon = lon - dlon
    max_lon = lon + dlon
    if min_lon < -180.0 or max_lon > 180.0:
        return (-180.0, min_lat, 180.0, max_lat)
    return (min_lon, min_lat, max_lon, max_lat)
