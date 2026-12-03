"""Generate SYNTHETIC BAN-format fixtures for the geographic tests.

All data produced here is fictitious: commune names, street names, INSEE codes,
postcodes, identifiers and coordinates are generated from a fixed seed. Only the
file format (header, separator, gzip, UTF-8) mimics the Base Adresse Nationale
department files. No real address is contained in the output.

Outputs (deterministic):
- tests/fixtures/ban/adresses-69.csv.gz: a dense area around (45.75, 4.85) split
  into 9 fictitious communes, plus a sparse rural commune ~45 km away.
- tests/fixtures/ban/adresses-01.csv.gz: a small neighbouring area just north of
  the dense area (used to test the same_department constraint).

Usage: python scripts/make_ban_fixture.py [output_dir]
"""

from __future__ import annotations

import csv
import gzip
import io
import math
import random
import sys
from pathlib import Path

from pyproj import Transformer

HEADER = [
    "id",
    "id_fantoir",
    "numero",
    "rep",
    "nom_voie",
    "code_postal",
    "code_insee",
    "nom_commune",
    "code_insee_ancienne_commune",
    "nom_ancienne_commune",
    "x",
    "y",
    "lon",
    "lat",
    "type_position",
    "alias",
    "nom_ld",
    "libelle_acheminement",
    "nom_afnor",
    "source_position",
    "source_nom_voie",
    "certification_commune",
    "cad_parcelles",
]

STREET_TYPES = ["Rue", "Avenue", "Boulevard", "Place", "Chemin", "Impasse", "Route", "Allée"]
STREET_NAMES = [
    "des Lilas",
    "du Moulin",
    "des Tilleuls",
    "de la Fontaine",
    "des Acacias",
    "du Lavoir",
    "des Peupliers",
    "de la Gare",
    "du Château",
    "des Écoles",
    "de l'Église",
    "des Vignes",
    "du Stade",
    "des Cerisiers",
    "de la Source",
    "du Parc",
    "des Jardins",
    "de la Colline",
    "des Mésanges",
    "du Pré Vert",
    "des Hirondelles",
    "de la Forge",
    "du Ruisseau",
    "des Glycines",
    "de la Croix Blanche",
    "du Verger",
    "des Platanes",
    "de la Mairie",
]
REPS = ["bis", "ter", "a", "b"]
SEED = 20261203

TO_L93 = Transformer.from_crs("EPSG:4326", "EPSG:2154", always_xy=True)


def _offset(lon: float, lat: float, dx_m: float, dy_m: float) -> tuple[float, float]:
    """Small-offset approximation, good enough to place synthetic points."""
    dlat = dy_m / 111_132.0
    dlon = dx_m / (111_320.0 * math.cos(math.radians(lat)))
    return lon + dlon, lat + dlat


def _row(  # noqa: PLR0917
    rng: random.Random,
    insee: str,
    commune: str,
    postcode: str,
    street: str,
    fantoir: str,
    numero: int,
    lon: float,
    lat: float,
) -> list[str]:
    rep = rng.choice(REPS) if rng.random() < 0.05 else ""
    x, y = TO_L93.transform(lon, lat)
    ban_id = f"{insee}_{fantoir}_{numero:05d}" + (f"_{rep}" if rep else "")
    return [
        ban_id,
        f"{insee}_{fantoir}",
        str(numero),
        rep,
        street,
        postcode,
        insee,
        commune,
        "",
        "",
        f"{x:.2f}",
        f"{y:.2f}",
        f"{lon:.6f}",
        f"{lat:.6f}",
        "entrée",
        "",
        "",
        commune.upper(),
        street.upper(),
        "commune",
        "commune",
        "1",
        "",
    ]


def _commune_rows(  # noqa: PLR0917
    rng: random.Random,
    insee: str,
    commune: str,
    postcode: str,
    center: tuple[float, float],
    half_size_m: float,
    n_streets: int,
    max_numbers: int,
) -> list[list[str]]:
    rows: list[list[str]] = []
    used: set[str] = set()
    for s in range(n_streets):
        while True:
            street = f"{rng.choice(STREET_TYPES)} {rng.choice(STREET_NAMES)}"
            if street not in used:
                used.add(street)
                break
            if len(used) >= len(STREET_TYPES) * len(STREET_NAMES):
                raise RuntimeError("street name space exhausted")
        fantoir = f"{(s * 37 + 1000) % 10000:04d}"
        sx, sy = rng.uniform(-half_size_m, half_size_m), rng.uniform(-half_size_m, half_size_m)
        angle = rng.uniform(0, math.pi)
        length = rng.uniform(150, 900)
        count = rng.randint(max(2, max_numbers // 3), max_numbers)
        for k in range(count):
            t = (k / max(count - 1, 1) - 0.5) * length
            lon, lat = _offset(*center, sx + t * math.cos(angle), sy + t * math.sin(angle))
            rows.append(_row(rng, insee, commune, postcode, street, fantoir, 2 * k + 1, lon, lat))
    return rows


def _write(path: Path, rows: list[list[str]]) -> None:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(buf.getvalue().encode("utf-8"))


def build(out_dir: Path) -> None:
    rng = random.Random(SEED)  # noqa: S311 - deterministic fixture generation
    center = (4.85, 45.75)
    cell = 5_400.0
    names = [
        "Bellerive-sur-Saône",
        "Montclair",
        "Vaugirard-le-Haut",
        "Saint-Orvel",
        "Les Chênaies",
        "Fontanière",
        "Rochebrune",
        "Villenoire",
        "Beaupré-d'Azergues",
    ]
    rows69: list[list[str]] = []
    for i, name in enumerate(names):
        gx, gy = i % 3 - 1, i // 3 - 1
        ccenter = _offset(*center, gx * cell, gy * cell)
        insee = f"69{901 + i:03d}"
        postcode = f"69{(i % 5) * 10 + 500:03d}"
        rows69 += _commune_rows(rng, insee, name, postcode, ccenter, cell / 2, 26, 22)
    # Sparse rural commune, far from everything else (~45 km north-west).
    rural_center = _offset(*center, -32_000.0, 32_000.0)
    rows69 += _commune_rows(
        rng, "69990", "Saint-Isolé-en-Bois", "69690", rural_center, 1_500.0, 3, 4
    )
    # Two rows without coordinates (must be skipped by the indexer).
    for k in range(2):
        bad = _row(rng, "69901", names[0], "69500", "Rue Sans Position", "9999", k + 1, 0, 0)
        bad[10] = bad[11] = bad[12] = bad[13] = ""
        rows69.append(bad)
    _write(out_dir / "adresses-69.csv.gz", rows69)

    rows01: list[list[str]] = []
    north = _offset(*center, 0.0, 9_500.0)
    rows01 += _commune_rows(rng, "01901", "Prévessin-les-Bois", "01700", north, 1_500.0, 12, 14)
    _write(out_dir / "adresses-01.csv.gz", rows01)
    print(f"department 69: {len(rows69)} rows, department 01: {len(rows01)} rows")


if __name__ == "__main__":
    default = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "ban"
    build(Path(sys.argv[1]) if len(sys.argv) > 1 else default)
