"""Geographic anonymization: local BAN reference, local geocoding and donut masking."""

from db_anonymizer.geographic.ban_downloader import (
    BanDownloadError,
    BanFileRecord,
    BanManifest,
    download_departments,
    load_manifest,
)
from db_anonymizer.geographic.ban_repository import (
    BanAddress,
    BanIndexError,
    BanRepository,
    Commune,
    IndexStats,
    build_index,
)
from db_anonymizer.geographic.donut import (
    DonutMasker,
    DonutParams,
    DonutResult,
    NoCandidateError,
    OriginalAddress,
    SyntheticAddress,
)
from db_anonymizer.geographic.geocoder import GeocodeResult, LocalGeocoder, normalize_street
from db_anonymizer.geographic.metrics import GeoMetrics, proximity_preservation
from db_anonymizer.geographic.regions import department_from_insee, region_for_department
from db_anonymizer.geographic.spatial import bbox_for_radius, distances_m, geodesic_distance_m

__all__ = [
    "BanAddress",
    "BanDownloadError",
    "BanFileRecord",
    "BanIndexError",
    "BanManifest",
    "BanRepository",
    "Commune",
    "DonutMasker",
    "DonutParams",
    "DonutResult",
    "GeoMetrics",
    "GeocodeResult",
    "IndexStats",
    "LocalGeocoder",
    "NoCandidateError",
    "OriginalAddress",
    "SyntheticAddress",
    "bbox_for_radius",
    "build_index",
    "department_from_insee",
    "distances_m",
    "download_departments",
    "geodesic_distance_m",
    "load_manifest",
    "normalize_street",
    "proximity_preservation",
    "region_for_department",
]
