"""French departments and regions (static reference, current 2016+ regions)."""

from __future__ import annotations

import re

_INSEE_RE = re.compile(r"^(?:\d{2}|2[AB])\d{3}$")

# Region code -> (name, departments).
_REGIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "01": ("Guadeloupe", ("971",)),
    "02": ("Martinique", ("972",)),
    "03": ("Guyane", ("973",)),
    "04": ("La Réunion", ("974",)),
    "06": ("Mayotte", ("976",)),
    "11": ("Île-de-France", ("75", "77", "78", "91", "92", "93", "94", "95")),
    "24": ("Centre-Val de Loire", ("18", "28", "36", "37", "41", "45")),
    "27": ("Bourgogne-Franche-Comté", ("21", "25", "39", "58", "70", "71", "89", "90")),
    "28": ("Normandie", ("14", "27", "50", "61", "76")),
    "32": ("Hauts-de-France", ("02", "59", "60", "62", "80")),
    "44": (
        "Grand Est",
        ("08", "10", "51", "52", "54", "55", "57", "67", "68", "88"),
    ),
    "52": ("Pays de la Loire", ("44", "49", "53", "72", "85")),
    "53": ("Bretagne", ("22", "29", "35", "56")),
    "75": (
        "Nouvelle-Aquitaine",
        ("16", "17", "19", "23", "24", "33", "40", "47", "64", "79", "86", "87"),
    ),
    "76": (
        "Occitanie",
        ("09", "11", "12", "30", "31", "32", "34", "46", "48", "65", "66", "81", "82"),
    ),
    "84": (
        "Auvergne-Rhône-Alpes",
        ("01", "03", "07", "15", "26", "38", "42", "43", "63", "69", "73", "74"),
    ),
    "93": ("Provence-Alpes-Côte d'Azur", ("04", "05", "06", "13", "83", "84")),
    "94": ("Corse", ("2A", "2B")),
}

DEPARTMENT_TO_REGION: dict[str, tuple[str, str]] = {
    dep: (code, name) for code, (name, deps) in _REGIONS.items() for dep in deps
}


def department_from_insee(insee: str) -> str:
    """Return the department code of an INSEE commune code.

    Metropolitan departments have 2 characters (``2A``/``2B`` for Corsica),
    overseas departments and collectivities (``97x``/``98x``) have 3.
    Raises ``ValueError`` for malformed codes.
    """
    code = insee.strip().upper()
    if not _INSEE_RE.fullmatch(code):
        raise ValueError("invalid INSEE commune code")
    if code.startswith(("97", "98")):
        return code[:3]
    return code[:2]


def region_for_department(dep: str) -> tuple[str, str] | None:
    """Return ``(region_code, region_name)`` or ``None`` (unknown, overseas collectivity)."""
    return DEPARTMENT_TO_REGION.get(dep.strip().upper())
