"""Apply donut masking to address sets (coherent groups of address columns) in the workspace.

Fail-closed state machine per row (see docs/geographic-masking.md):
coordinates -> donut; no coordinates -> local BAN geocoding -> donut; failures follow
``on_missing_coordinates`` / ``on_failure`` (default: abort). The original address is never
kept silently.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from typing import Any

from db_anonymizer.config import AppConfig
from db_anonymizer.coverage import NUMERIC_TYPES
from db_anonymizer.database import Database, quote_ident
from db_anonymizer.errors import ConfigError, ValidationFailed
from db_anonymizer.geographic import (
    BanRepository,
    DonutMasker,
    DonutParams,
    DonutResult,
    GeoMetrics,
    LocalGeocoder,
    NoCandidateError,
    OriginalAddress,
    department_from_insee,
    normalize_street,
)
from db_anonymizer.schema_inspector import Schema, Table
from db_anonymizer.strategy import AddressSet, StrategyFile

log = logging.getLogger(__name__)

BATCH = 1000
_LOCATING_ROLES = {"housenumber", "street", "full_address", "postcode", "city", "insee",
                   "lat", "lon", "geometry", "ban_id", "department", "region", "rep"}
INDEX_FILENAME = "ban-index.sqlite"
_POINT = re.compile(r"POINT\s*\(\s*(-?[\d.]+)\s+(-?[\d.]+)\s*\)", re.IGNORECASE)


def _department_from_postcode(postcode: str | None) -> str | None:
    if not postcode or not re.fullmatch(r"\d{5}", postcode):
        return None
    if postcode.startswith("97"):
        return postcode[:3]
    if postcode.startswith("20"):
        return "2A" if int(postcode) < 20200 else "2B"
    return postcode[:2]


def _params(cfg: AppConfig, aset: AddressSet) -> tuple[DonutParams, str]:
    base = cfg.anonymization.geographic
    over = aset.params
    params = DonutParams(
        min_distance_m=over.min_distance_m if over.min_distance_m is not None
        else base.min_distance_m,
        max_distance_m=over.max_distance_m if over.max_distance_m is not None
        else base.max_distance_m,
        same_department=over.same_department if over.same_department is not None
        else base.same_department,
        same_city=over.same_city if over.same_city is not None else base.same_city,
        same_postcode=over.same_postcode if over.same_postcode is not None
        else base.same_postcode,
        min_candidates=over.min_candidates if over.min_candidates is not None
        else base.min_candidates,
        on_failure=over.on_failure or base.on_failure,
        max_expansions=base.max_expansions,
        exclude_same_street=over.exclude_same_street if over.exclude_same_street is not None
        else base.exclude_same_street,
        expansion_factor=base.expansion_factor,
    )
    return params, over.on_missing_coordinates or base.on_missing_coordinates


class _Applier:
    def __init__(self, aset_name: str, aset: AddressSet, table: Table, db: Database,
                 masker: DonutMasker, geocoder: LocalGeocoder, metrics: GeoMetrics,
                 key: bytes, on_missing: str) -> None:
        self.name, self.aset, self.table, self.db = aset_name, aset, table, db
        self.masker, self.geocoder, self.metrics = masker, geocoder, metrics
        self.key, self.on_missing = key, on_missing
        self.ring_violations = 0
        self.fields: dict[str, str] = {str(k): v for k, v in aset.fields.items()}
        for role, column in self.fields.items():
            if column not in table.columns:
                raise ConfigError(f"address set {aset_name}: column {column} not in "
                                  f"{table.name}")
            if role == "geometry" and table.columns[column].data_type not in {"point",
                                                                                "geometry"}:
                raise ConfigError(f"address set {aset_name}: {column} is not a geometry column")

    # -- reading ---------------------------------------------------------------------------
    def _select_expr(self, role: str, column: str) -> str:
        c = quote_ident(column)
        if role == "geometry":
            if self.aset.geometry_srid == 4326:
                return f"ST_AsText({c}, 'axis-order=long-lat')"
            return f"ST_AsText({c})"
        return c

    def rows(self) -> Any:
        pk = self.table.primary_key
        roles = list(self.fields)
        cols = [quote_ident(c) for c in pk] + [self._select_expr(r, self.fields[r])
                                                for r in roles]
        order = ", ".join(quote_ident(c) for c in pk)
        last: tuple[Any, ...] | None = None
        while True:
            where = ""
            params: tuple[Any, ...] = ()
            if last is not None:
                where = f"WHERE ({order}) > ({', '.join(['%s'] * len(pk))})"
                params = last
            batch = self.db.fetchall(f"SELECT {', '.join(cols)} FROM "
                                     f"{quote_ident(self.table.name)} {where} ORDER BY {order} "
                                     f"LIMIT {BATCH}", params)
            if not batch:
                return
            for row in batch:
                yield tuple(row[: len(pk)]), dict(zip(roles, row[len(pk):], strict=True))
            last = tuple(batch[-1][: len(pk)])

    # -- per row ---------------------------------------------------------------------------
    @staticmethod
    def _text(value: Any) -> str | None:
        if value is None:
            return None
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        return text.strip() or None

    def _original(self, values: dict[str, Any]) -> OriginalAddress:
        lon = values.get("lon")
        lat = values.get("lat")
        if (lon is None or lat is None) and values.get("geometry"):
            match = _POINT.search(str(values["geometry"]))
            if match:
                lon, lat = float(match.group(1)), float(match.group(2))
        insee = self._text(values.get("insee"))
        postcode = self._text(values.get("postcode"))
        dept = self._text(values.get("department"))
        if dept is None and insee:
            try:
                dept = department_from_insee(insee)
            except ValueError:
                dept = None
        dept = dept or _department_from_postcode(postcode)
        street = self._text(values.get("street"))
        return OriginalAddress(
            lon=float(lon) if lon is not None else None,
            lat=float(lat) if lat is not None else None,
            department=dept, code_insee=insee, code_postal=postcode,
            ban_id=self._text(values.get("ban_id")),
            numero=self._text(values.get("housenumber")),
            nom_voie_norm=normalize_street(street) if street else None,
        )

    def _consistency_key(self, o: OriginalAddress, values: dict[str, Any]) -> bytes:
        material = "|".join(str(x) for x in (
            o.numero, self._text(values.get("rep")), o.nom_voie_norm, o.code_postal,
            o.code_insee, round(o.lon, 6) if o.lon is not None else None,
            round(o.lat, 6) if o.lat is not None else None,
            self._text(values.get("full_address")),
        ))
        return hmac.new(self.key, material.encode(), hashlib.sha256).digest()

    def _resolve(self, original: OriginalAddress, values: dict[str, Any]) -> DonutResult | None:
        if original.lon is None or original.lat is None:
            if self.on_missing == "geocode":
                result = self.geocoder.geocode(original.numero, self._text(values.get("street")),
                                               original.code_postal,
                                               self._text(values.get("city")),
                                               original.code_insee)
                if result is not None:
                    self.metrics.record_failure("geocoded")
                    original = OriginalAddress(
                        result.lon, result.lat, original.department or result.department,
                        original.code_insee or result.code_insee,
                        original.code_postal or result.code_postal, original.ban_id,
                        original.numero, original.nom_voie_norm)
                else:
                    self.metrics.record_failure("geocode_failed")
            if original.lon is None or original.lat is None:
                if self.on_missing == "nullify" or (self.on_missing == "geocode" and
                                                     self.masker.params.on_failure == "nullify"):
                    return None
                raise ValidationFailed(
                    f"address set {self.name}: an address has no coordinates and could not be "
                    "geocoded locally (on_missing_coordinates=abort) - aborting")
        try:
            return self.masker.mask(original, self._consistency_key(original, values))
        except NoCandidateError as exc:
            self.metrics.record_failure("no_candidate")
            raise ValidationFailed(f"address set {self.name}: {exc} (on_failure="
                                   f"{self.masker.params.on_failure})") from None

    def _new_values(self, result: DonutResult | None, values: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if result is None or result.status == "nullified":
            for role, column in self.fields.items():
                if not self.table.columns[column].nullable:
                    raise ValidationFailed(f"address set {self.name}: cannot nullify NOT NULL "
                                           f"column {column}")
                out[role] = None
            return out
        a = result.address if result.address is not None else result.synthetic
        assert a is not None
        region = a.region
        parts = {
            "housenumber": a.numero, "rep": a.rep, "street": a.nom_voie,
            "postcode": a.code_postal, "city": a.nom_commune, "insee": a.code_insee,
            "department": a.department, "region": region[1] if region else None,
            "lat": round(a.lat, 7), "lon": round(a.lon, 7),
            "ban_id": getattr(a, "ban_id", None),
        }
        for role in self.fields:
            if role in parts:
                out[role] = parts[role]
            elif role == "geometry":
                out[role] = f"POINT({a.lon:.7f} {a.lat:.7f})"
            elif role == "complement":
                out[role] = {"null": None, "empty": ""}.get(self.aset.complement,
                                                            values.get("complement"))
            elif role == "full_address":
                text = self.aset.full_address_template.format(
                    **{k: ("" if v is None else v) for k, v in parts.items()})
                out[role] = re.sub(r"\s+", " ", re.sub(r"^[\s,]+|[\s,]+$", "", text)).replace(
                    " ,", ",")
        return self._fit(out)

    def _fit(self, out: dict[str, Any]) -> dict[str, Any]:
        for role, value in list(out.items()):
            column = self.table.columns[self.fields[role]]
            if value is None:
                if not column.nullable and role != "geometry":
                    out[role] = "" if column.data_type not in NUMERIC_TYPES else 0
                continue
            if column.data_type in NUMERIC_TYPES and role in {"housenumber", "postcode",
                                                              "insee", "department"}:
                digits = re.sub(r"\D", "", str(value))
                out[role] = int(digits) if digits else (None if column.nullable else 0)
            elif isinstance(value, str) and column.max_length is not None:
                out[role] = value[: column.max_length]
        return out

    def run(self) -> int:
        pk = self.table.primary_key
        roles = list(self.fields)
        sets = []
        for role in roles:
            column = quote_ident(self.fields[role])
            if role == "geometry":
                axis = ", 'axis-order=long-lat'" if self.aset.geometry_srid == 4326 else ""
                sets.append(f"{column} = IF(%s IS NULL, NULL, ST_GeomFromText(%s, "
                            f"{int(self.aset.geometry_srid)}{axis}))")
            else:
                sets.append(f"{column} = %s")
        where = " AND ".join(f"{quote_ident(c)} = %s" for c in pk)
        sql = f"UPDATE {quote_ident(self.table.name)} SET {', '.join(sets)} WHERE {where}"
        pending: list[tuple[Any, ...]] = []
        updated = 0
        for pk_values, values in list(self.rows()):
            if all(values.get(r) is None for r in roles):
                continue  # no address at all: nothing to hide
            if all(values.get(r) is None for r in roles if r in _LOCATING_ROLES):
                # Only a complement ("3rd floor"): not locatable, apply the complement policy.
                if "complement" in self.fields and self.aset.complement != "keep":
                    new = self._fit({r: (None if r != "complement" else
                                         {"null": None, "empty": ""}[self.aset.complement])
                                     for r in roles})
                    values_ = [new[r] for r in roles for _ in range(2 if r == "geometry" else 1)]
                    pending.append((*values_, *pk_values))
                continue
            original = self._original(values)
            result = self._resolve(original, values)
            if result is not None:
                key = self._consistency_key(original, values).hex()
                self.metrics.record(result, original.department, original.code_insee, key)
                params_ = self.masker.params
                if result.status == "moved" and result.distance_m is not None and not (
                        params_.min_distance_m - 1 <= result.distance_m
                        <= params_.max_distance_m * params_.expansion_factor
                        ** params_.max_expansions + 1):
                    self.ring_violations += 1
            new = self._new_values(result, values)
            params: list[Any] = []
            for role in roles:
                params += [new[role], new[role]] if role == "geometry" else [new[role]]
            pending.append((*params, *pk_values))
            if len(pending) >= BATCH:
                updated += self.db.executemany(sql, pending)
                pending = []
        updated += self.db.executemany(sql, pending)
        return updated


def apply_address_sets(cfg: AppConfig, strategy: StrategyFile, schema: Schema, db: Database,
                       key: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    index = cfg.ban_dir / INDEX_FILENAME
    repo = BanRepository(index)
    try:
        metrics = GeoMetrics()
        geocoder = LocalGeocoder(repo)
        violations = 0
        for name, aset in strategy.address_sets.items():
            table = schema.base_tables.get(aset.table)
            if table is None or not table.primary_key:
                raise ConfigError(f"address set {name}: table missing or without primary key")
            params, on_missing = _params(cfg, aset)
            set_key = hmac.new(key, b"geo:" + name.encode(), hashlib.sha256).digest()
            masker = DonutMasker(repo, params, set_key)
            applier = _Applier(name, aset, table, db, masker, geocoder, metrics, set_key,
                               on_missing)
            updated = applier.run()
            violations += applier.ring_violations
            log.info("address set %s: %d rows updated", name, updated)
        summary = metrics.summary()
        summary["ring_violations"] = violations
        if violations:
            summary["checks_failed"] = f"{violations} displacements outside the configured ring"
        return summary, repo.metadata()
    finally:
        repo.close()
