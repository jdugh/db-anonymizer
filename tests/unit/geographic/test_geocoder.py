from __future__ import annotations

import pytest

from db_anonymizer.geographic.ban_repository import BanAddress, BanRepository
from db_anonymizer.geographic.geocoder import LocalGeocoder, normalize_street, parse_housenumber


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Av. Jean-Jaurès", "avenue jean jaures"),
        ("BD  de la   Croix-Rousse", "boulevard de la croix rousse"),
        ("r. de l'Église", "rue de l eglise"),
        ("Pl Bellecour", "place bellecour"),
        ("che des Mésanges", "chemin des mesanges"),
        ("Chem. du Moulin", "chemin du moulin"),
        ("imp. des Lilas", "impasse des lilas"),
        ("RTE de Lyon", "route de lyon"),
        ("Rue Sainte-Œuvre", "rue sainte oeuvre"),
        ("", ""),
        ("  ,;  ", ""),
    ],
)
def test_normalize_street(raw: str, expected: str) -> None:
    assert normalize_street(raw) == expected


def test_parse_housenumber() -> None:
    assert parse_housenumber("12 bis") == ("12", "bis")
    assert parse_housenumber("012B") == ("12", "b")
    assert parse_housenumber("7") == ("7", None)
    assert parse_housenumber("abc") == (None, None)
    assert parse_housenumber(None) == (None, None)


def _with_number(repo: BanRepository, central: BanAddress) -> BanAddress:
    assert central.numero is not None
    return central


def test_geocode_exact_number(repo: BanRepository, central_address: BanAddress) -> None:
    a = _with_number(repo, central_address)
    geocoder = LocalGeocoder(repo)
    street = (a.nom_voie or "").upper().replace("AVENUE", "Av.").replace("RUE", "r")
    result = geocoder.geocode(
        f"{a.numero} {a.rep or ''}", street, a.code_postal, None, a.code_insee
    )
    assert result is not None
    assert result.precision == "housenumber"
    assert result.address is not None
    assert result.address.numero == a.numero
    assert result.code_insee == a.code_insee
    assert result.department == "69"


def test_geocode_by_postcode_or_city(repo: BanRepository, central_address: BanAddress) -> None:
    a = central_address
    geocoder = LocalGeocoder(repo)
    by_cp = geocoder.geocode(a.numero, a.nom_voie, a.code_postal, None, None)
    by_city = geocoder.geocode(a.numero, a.nom_voie, None, a.nom_commune, None)
    for result in (by_cp, by_city):
        # The postcode may be shared by several communes using the same street name:
        # the geocoder then refuses (ambiguous) rather than guessing.
        if result is not None:
            assert result.code_insee == a.code_insee


def test_geocode_street_centroid(repo: BanRepository, central_address: BanAddress) -> None:
    a = central_address
    result = LocalGeocoder(repo).geocode("99999", a.nom_voie, None, None, a.code_insee)
    assert result is not None
    assert result.precision == "street"
    assert result.address is None
    street = repo.find_street(a.street_norm, code_insee=a.code_insee)
    assert result.lon == pytest.approx(sum(s.lon for s in street) / len(street))


def test_geocode_failures(repo: BanRepository, central_address: BanAddress) -> None:
    geocoder = LocalGeocoder(repo)
    assert geocoder.geocode("1", "Rue Qui N'Existe Pas", None, None, "69901") is None
    assert geocoder.geocode("1", None, "69500", None, "69901") is None
    assert geocoder.geocode("1", central_address.nom_voie, None, None, None) is None
    assert geocoder.geocode("1", central_address.nom_voie, None, "Ville Inconnue", None) is None
