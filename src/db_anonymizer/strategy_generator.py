"""Heuristic detection of sensitive columns and generation of a draft strategy file.

The draft MUST be reviewed by a human. Unknown columns are marked ``todo`` (never assumed
safe); in strict mode, a ``todo`` blocks every run. Only metadata is used (no row is read).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import yaml

from db_anonymizer.schema_inspector import Column, Schema, Table


@dataclass(frozen=True)
class Rule:
    pattern: str
    category: str
    proposal: dict[str, Any]


def _r(pattern: str, category: str, **proposal: Any) -> Rule:
    return Rule(pattern, category, proposal)


# Ordered: first match wins. Patterns apply to normalized column names (and comments).
RULES: list[Rule] = [
    _r(r"pass(word|wd)?|mot_?de_?passe|mdp|pwd|hash_?pass", "password",
       strategy="fixed", value="!anonymized-disabled"),
    _r(r"token|secret|api_?key|apikey|private_?key|salt|otp|totp|2fa|refresh|access_?key"
       r"|signature|webhook_?secret|client_?secret", "secret", strategy="null"),
    _r(r"e_?mail|courriel|mail$|^mail", "email", strategy="deterministic", group="email"),
    _r(r"^(first_?name|firstname|prenom|given_?name)$|prenom", "first_name",
       strategy="faker", provider="first_name"),
    _r(r"^(last_?name|lastname|surname|nom|nom_?famille|family_?name|nom_?usage)$",
       "last_name", strategy="deterministic", group="last_name"),
    _r(r"^(full_?name|name_?full|nom_?complet|display_?name|contact_?name|nom_?prenom)$",
       "full_name", strategy="faker", provider="name"),
    _r(r"civilit|salutation|title$|genre|gender|sexe", "civility",
       strategy="faker", provider="random_element", args={"elements": ["M.", "Mme"]}),
    _r(r"phone|t[eé]l[eé]?phone|^tel|mobile|portable|fax|gsm", "phone",
       strategy="deterministic", group="phone"),
    _r(r"birth|naissance|^dob$|date_?nais", "birth_date",
       strategy="faker", provider="date_of_birth", args={"minimum_age": 18, "maximum_age": 90}),
    _r(r"iban|bic|swift|rib|bank|banque|card_?num|carte|cb_", "bank",
       strategy="null"),
    _r(r"siret", "siret", strategy="deterministic", group="siret"),
    _r(r"siren|tva|vat|n_?tva", "company_id", strategy="deterministic", group="siren"),
    _r(r"social|secu|nir|ssn|insee_?person|passport|passeport|cni|identity|permis",
       "personal_id", strategy="null"),
    _r(r"company|soci[eé]t[eé]|raison_?sociale|entreprise|business_?name|denomination",
       "company", strategy="faker", provider="company"),
    _r(r"(^|_)ip(_|$)|ip_?addr|remote_?addr|user_?agent", "network",
       strategy="faker", provider="ipv4_private"),
    _r(r"url|website|site_?web|link|callback|webhook", "url", strategy="null"),
    _r(r"comment|note|remarque|observation|description|message|memo|body|content|texte",
       "free_text", strategy="empty"),
    _r(r"file|fichier|path|chemin|filename|attachment|piece_?jointe|document", "file_name",
       strategy="todo"),
    _r(r"smtp|mailer|sms|twilio|sendgrid|mailgun", "outbound_config", strategy="null"),
    _r(r"(^|_)(lat|latitude)$", "geo_lat", strategy="todo"),
    _r(r"(^|_)(lng|lon|long|longitude)$", "geo_lon", strategy="todo"),
    _r(r"adresse|address|addr|rue|street|voie|cp$|code_?postal|postcode|zip|ville|city|"
       r"commune|insee", "address", strategy="todo"),
    _r(r"external_?id|ext_?id|_ref$|reference|uuid|guid", "external_id", strategy="todo"),
]

GROUPS = {
    "email": {"kind": "email", "normalize": ["trim", "lower"], "domain": "example.invalid"},
    "last_name": {"kind": "faker", "provider": "last_name", "normalize": ["trim", "lower",
                                                                          "strip_accents"]},
    "phone": {"kind": "digits", "normalize": ["digits"], "keep_prefix": 2},
    "siret": {"kind": "digits", "normalize": ["digits"]},
    "siren": {"kind": "digits", "normalize": ["digits"]},
}

SENSITIVE_TABLE_HINTS = re.compile(
    r"session|token|password_reset|oauth|webhook|log|audit|cache|geocod|isochron|job|queue|"
    r"failed_jobs|notification", re.IGNORECASE)


def _normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", name.lower())


def classify_column(table: Table, column: Column) -> tuple[str, dict[str, Any]] | None:
    name = _normalize(column.name)
    haystack = name + " " + _normalize(column.comment)
    for rule in RULES:
        if re.search(rule.pattern, name) or (column.comment and re.search(rule.pattern,
                                                                          haystack)):
            return rule.category, dict(rule.proposal)
    return None


def _technical(table: Table, column: Column) -> bool:
    name = column.name.lower()
    if column.name in table.primary_key:
        return True
    if any(column.name in fk.columns for fk in table.foreign_keys):
        return True
    if name in {"created_at", "updated_at", "deleted_at", "created", "updated", "version",
                "status", "state", "type", "position", "sort", "ordre", "enabled", "active",
                "is_active", "deleted"}:
        return True
    return name.endswith("_id") and column.data_type in {"int", "bigint", "smallint",
                                                           "mediumint", "tinyint"}


@dataclass
class Detection:
    table: str
    column: str
    category: str
    proposal: dict[str, Any]


def analyze(schema: Schema) -> tuple[dict[str, Any], list[Detection], list[str]]:
    """Return (strategy draft dict, detections, decisions needed)."""
    tables: dict[str, Any] = {}
    detections: list[Detection] = []
    decisions: list[str] = []
    used_groups: set[str] = set()
    for tname, table in schema.base_tables.items():
        if SENSITIVE_TABLE_HINTS.search(tname):
            decisions.append(f"table {tname}: looks like technical/derived data -> consider "
                             "'truncate' (sessions, tokens, logs, caches, geocoding results)")
        columns: dict[str, Any] = {}
        for cname, column in table.columns.items():
            if column.generated:
                columns[cname] = "keep"
                continue
            is_key = column.name in table.primary_key or any(
                column.name in fk.columns for fk in table.foreign_keys)
            hit = None if is_key else classify_column(table, column)
            if hit is not None and not (_technical(table, column) and hit[0] in {
                    "external_id", "file_name"}):
                category, proposal = hit
                if proposal.get("strategy") == "deterministic":
                    used_groups.add(proposal["group"])
                if proposal.get("strategy") == "null" and not column.nullable:
                    proposal = ({"strategy": "empty"} if column.data_type in {
                        "varchar", "char", "text", "longtext", "mediumtext"} else
                        {"strategy": "todo", "reason": "NOT NULL column"})
                if proposal.get("strategy") == "todo":
                    proposal.setdefault("reason", f"detected as {category}: decide")
                    decisions.append(f"{tname}.{cname}: {category} -> decision required")
                detections.append(Detection(tname, cname, category, proposal))
                columns[cname] = proposal
            elif _technical(table, column):
                columns[cname] = "keep"
            else:
                columns[cname] = {"strategy": "todo", "reason": "unrecognized column"}
                decisions.append(f"{tname}.{cname}: unrecognized -> decision required")
        tables[tname] = {"action": "anonymize", "columns": columns}
    draft = {
        "version": 1,
        "schema_fingerprint": schema.fingerprint(),
        "locale": "fr_FR",
        "groups": {g: GROUPS[g] for g in sorted(used_groups)},
        "tables": tables,
        "address_sets": {},
    }
    if any(d.category in {"address", "geo_lat", "geo_lon"} for d in detections):
        decisions.append("address columns detected: declare them in 'address_sets' "
                         "(geographic donut masking) and remove them from 'columns'")
    return draft, detections, decisions


HEADER = """# Draft anonymization strategy generated by db-anonymizer generate-strategy.
# !!! HUMAN REVIEW REQUIRED BEFORE USE !!!
# - 'todo' entries block every run in strict mode: replace each with an explicit decision.
# - Detections are heuristics based on names/types/comments only; they are not a guarantee.
# - Columns marked 'keep' (keys, timestamps...) must also be reviewed.
# - Update 'schema_fingerprint' only after reviewing a schema change.
"""


def render_draft(draft: dict[str, Any]) -> str:
    return HEADER + yaml.safe_dump(draft, sort_keys=False, allow_unicode=True, width=100)
