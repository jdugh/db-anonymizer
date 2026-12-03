"""Local-only geocoding against the BAN index. Never performs network access."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from db_anonymizer.geographic.ban_repository import BanAddress, BanRepository

_ABBREVIATIONS: dict[str, str] = {
    "av": "avenue",
    "ave": "avenue",
    "bd": "boulevard",
    "bld": "boulevard",
    "blvd": "boulevard",
    "boul": "boulevard",
    "r": "rue",
    "pl": "place",
    "che": "chemin",
    "chem": "chemin",
    "ch": "chemin",
    "imp": "impasse",
    "rte": "route",
    "all": "allee",
    "crs": "cours",
    "fg": "faubourg",
    "fbg": "faubourg",
    "pas": "passage",
    "sq": "square",
    "st": "saint",
    "ste": "sainte",
    "qu": "quai",
    "lot": "lotissement",
    "res": "residence",
    "hle": "halle",
    "mte": "montee",
    "prom": "promenade",
}

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_HOUSENUMBER_RE = re.compile(r"^\s*(\d+)\s*([a-z]*)\s*$")
_REP_ALIASES = {"b": "bis", "t": "ter", "q": "quater"}


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_street(text: str) -> str:
    """Normalize a street name for matching.

    Lowercase, strip accents, drop punctuation, expand common abbreviations
    (``av`` -> ``avenue``, ``bd`` -> ``boulevard``, ``r`` -> ``rue``...) and
    collapse spaces.
    """
    if not text:
        return ""
    lowered = _strip_accents(text).lower().replace("œ", "oe").replace("æ", "ae")
    tokens = _NON_ALNUM_RE.sub(" ", lowered).split()
    return " ".join(_ABBREVIATIONS.get(tok, tok) for tok in tokens)


def normalize_city(text: str) -> str:
    """Normalize a commune name (``Saint-Genis`` == ``st genis``)."""
    return normalize_street(text)


def parse_housenumber(value: str | None) -> tuple[str | None, str | None]:
    """Split ``"12 bis"`` / ``"12B"`` into ``("12", "bis")`` / ``("12", "b")``."""
    if value is None:
        return None, None
    match = _HOUSENUMBER_RE.fullmatch(_strip_accents(value).lower())
    if not match:
        return None, None
    numero = str(int(match.group(1)))
    rep = match.group(2) or None
    return numero, rep


def _rep_equal(a: str | None, b: str | None) -> bool:
    norm_a = _REP_ALIASES.get(a, a) if a else None
    norm_b = _REP_ALIASES.get(b, b) if b else None
    return norm_a == norm_b


@dataclass(frozen=True)
class GeocodeResult:
    lon: float
    lat: float
    precision: Literal["housenumber", "street"]
    address: BanAddress | None
    code_insee: str | None
    code_postal: str | None
    department: str


class LocalGeocoder:
    """Exact-ish lookup in the local BAN index (number match, else street centroid)."""

    def __init__(self, repo: BanRepository) -> None:
        self._repo = repo
        self._city_cache: dict[str, list[str]] | None = None

    def _insee_for_city(self, city: str) -> list[str]:
        if self._city_cache is None:
            cache: dict[str, list[str]] = {}
            for commune in self._repo.communes():
                if commune.nom_commune:
                    cache.setdefault(normalize_city(commune.nom_commune), []).append(
                        commune.code_insee
                    )
            self._city_cache = cache
        return self._city_cache.get(normalize_city(city), [])

    def _candidates(
        self, street_norm: str, postcode: str | None, city: str | None, insee: str | None
    ) -> list[BanAddress]:
        if insee:
            found = self._repo.find_street(street_norm, code_insee=insee.strip().upper())
            if found:
                return found
        if postcode:
            found = self._repo.find_street(street_norm, code_postal=postcode.strip())
            if found:
                return found
        if city:
            codes = self._insee_for_city(city)
            if len(codes) == 1:
                return self._repo.find_street(street_norm, code_insee=codes[0])
        return []

    def geocode(
        self,
        housenumber: str | None,
        street: str | None,
        postcode: str | None,
        city: str | None,
        insee: str | None,
    ) -> GeocodeResult | None:
        """Geocode from the local index only; ``None`` when no safe match exists."""
        street_norm = normalize_street(street or "")
        if not street_norm:
            return None
        candidates = self._candidates(street_norm, postcode, city, insee)
        if not candidates:
            return None
        communes = {c.code_insee for c in candidates}
        if len(communes) > 1:
            # Same street name in several communes of a postcode: ambiguous.
            return None
        numero, rep = parse_housenumber(housenumber)
        if numero is not None:
            exact = [c for c in candidates if c.numero == numero and _rep_equal(c.rep, rep)]
            if not exact:
                exact = [c for c in candidates if c.numero == numero]
            if exact:
                best = exact[0]
                return GeocodeResult(
                    lon=best.lon,
                    lat=best.lat,
                    precision="housenumber",
                    address=best,
                    code_insee=best.code_insee,
                    code_postal=best.code_postal,
                    department=best.department,
                )
        first = candidates[0]
        return GeocodeResult(
            lon=sum(c.lon for c in candidates) / len(candidates),
            lat=sum(c.lat for c in candidates) / len(candidates),
            precision="street",
            address=None,
            code_insee=first.code_insee,
            code_postal=first.code_postal,
            department=first.department,
        )
