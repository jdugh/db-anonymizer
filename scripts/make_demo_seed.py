"""Generate demo/seed.sql: a FICTITIOUS CRM-like database for the demo environment.

All data is synthetic (Faker fr_FR with a fixed seed + the synthetic BAN fixture). No real
person, company or address is involved. Output is deterministic.

    python scripts/make_demo_seed.py
"""

from __future__ import annotations

import csv
import gzip
import json
import random
from pathlib import Path

from faker import Faker

ROOT = Path(__file__).resolve().parent.parent
BAN_FIXTURE = ROOT / "tests" / "fixtures" / "ban" / "adresses-69.csv.gz"
OUTPUT = ROOT / "demo" / "seed.sql"

SCHEMA = """
SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

CREATE TABLE countries (
  code CHAR(2) PRIMARY KEY,
  name VARCHAR(64) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE users (
  id INT AUTO_INCREMENT PRIMARY KEY,
  email VARCHAR(190) NOT NULL UNIQUE,
  first_name VARCHAR(80) NOT NULL,
  last_name VARCHAR(80) NOT NULL,
  phone VARCHAR(20) NULL,
  password_hash VARCHAR(255) NOT NULL,
  api_token VARCHAR(64) NULL UNIQUE,
  last_login_ip VARCHAR(45) NULL,
  role VARCHAR(20) NOT NULL DEFAULT 'agent',
  created_at DATETIME NOT NULL
) ENGINE=InnoDB;

CREATE TABLE business_introducers (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_name VARCHAR(120) NOT NULL,
  siret CHAR(14) NULL UNIQUE,
  contact_email VARCHAR(190) NULL,
  contact_phone VARCHAR(20) NULL,
  iban VARCHAR(34) NULL,
  website VARCHAR(255) NULL,
  notes TEXT NULL,
  created_at DATETIME NOT NULL
) ENGINE=InnoDB;

CREATE TABLE contacts (
  id INT AUTO_INCREMENT PRIMARY KEY,
  civility VARCHAR(5) NULL,
  first_name VARCHAR(80) NOT NULL,
  last_name VARCHAR(80) NOT NULL,
  email VARCHAR(190) NULL,
  phone VARCHAR(20) NULL,
  birth_date DATE NULL,
  introducer_id INT NULL,
  owner_user_id INT NULL,
  created_at DATETIME NOT NULL,
  CONSTRAINT fk_contacts_introducer FOREIGN KEY (introducer_id) REFERENCES business_introducers(id),
  CONSTRAINT fk_contacts_owner FOREIGN KEY (owner_user_id) REFERENCES users(id)
) ENGINE=InnoDB;

CREATE TABLE properties (
  id INT AUTO_INCREMENT PRIMARY KEY,
  contact_id INT NOT NULL,
  street_number VARCHAR(10) NULL,
  street_repetition VARCHAR(10) NULL,
  street_name VARCHAR(150) NULL,
  address_complement VARCHAR(150) NULL,
  full_address VARCHAR(255) NULL,
  postcode VARCHAR(5) NULL,
  city VARCHAR(100) NULL,
  insee_code VARCHAR(5) NULL,
  latitude DECIMAL(9,6) NULL,
  longitude DECIMAL(9,6) NULL,
  location POINT SRID 4326 NULL,
  ban_id VARCHAR(40) NULL,
  surface_m2 INT NULL,
  CONSTRAINT fk_properties_contact FOREIGN KEY (contact_id) REFERENCES contacts(id)
) ENGINE=InnoDB;

CREATE TABLE cases (
  id INT AUTO_INCREMENT PRIMARY KEY,
  reference VARCHAR(20) NOT NULL UNIQUE,
  property_id INT NOT NULL,
  status VARCHAR(20) NOT NULL,
  comments TEXT NULL,
  metadata JSON NULL,
  created_at DATETIME NOT NULL,
  CONSTRAINT fk_cases_property FOREIGN KEY (property_id) REFERENCES properties(id)
) ENGINE=InnoDB;

CREATE TABLE isochrones (
  id INT AUTO_INCREMENT PRIMARY KEY,
  property_id INT NOT NULL,
  minutes INT NOT NULL,
  geojson LONGTEXT NOT NULL,
  computed_at DATETIME NOT NULL
) ENGINE=InnoDB;

CREATE TABLE sessions (
  id VARCHAR(64) PRIMARY KEY,
  user_id INT NOT NULL,
  token VARCHAR(128) NOT NULL,
  payload TEXT NOT NULL,
  last_activity DATETIME NOT NULL
) ENGINE=InnoDB;

CREATE TABLE app_settings (
  name VARCHAR(64) PRIMARY KEY,
  value VARCHAR(255) NULL
) ENGINE=InnoDB;

CREATE TABLE audit_log (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  user_id INT NULL,
  action VARCHAR(50) NOT NULL,
  details TEXT NULL,
  created_at DATETIME NOT NULL
) ENGINE=InnoDB;

CREATE VIEW v_contact_cities AS
  SELECT c.id AS contact_id, p.city AS city, p.postcode AS postcode
  FROM contacts c JOIN properties p ON p.contact_id = c.id;

DELIMITER ;;
CREATE TRIGGER trg_cases_audit AFTER INSERT ON cases FOR EACH ROW
BEGIN
  INSERT INTO audit_log (user_id, action, details, created_at)
  VALUES (NULL, 'case_created', NEW.reference, NOW());
END;;
DELIMITER ;
"""


def q(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{text}'"


def insert(table: str, columns: list[str], rows: list[list[object]], raw: set[str] | None = None
           ) -> str:
    raw = raw or set()
    lines = []
    for row in rows:
        values = ", ".join(str(v) if c in raw else q(v)
                           for c, v in zip(columns, row, strict=True))
        lines.append(f"({values})")
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES\n" + ",\n".join(lines) + ";\n"


def main() -> None:
    fake = Faker("fr_FR")
    Faker.seed(20261203)
    rng = random.Random(20261203)  # noqa: S311 - synthetic data generation
    with gzip.open(BAN_FIXTURE, "rt", encoding="utf-8") as handle:
        ban = [r for r in csv.DictReader(handle, delimiter=";")
               if r["lon"] and r["code_insee"] != "69990"]
    out = [SCHEMA]
    out.append(insert("countries", ["code", "name"], [["FR", "France"], ["BE", "Belgique"],
                                                       ["CH", "Suisse"]]))
    shared_emails = [fake.unique.email() for _ in range(40)]

    users = []
    for i in range(1, 21):
        first, last = fake.first_name(), fake.last_name()
        users.append([i, shared_emails[i - 1] if i <= 10 else fake.unique.email(), first, last,
                      fake.phone_number(), "$2y$10$" + fake.sha256()[:53],
                      fake.sha256()[:40] if i % 2 else None, fake.ipv4_public(),
                      "admin" if i == 1 else "agent", fake.date_time_this_decade().isoformat(" ")])
    out.append(insert("users", ["id", "email", "first_name", "last_name", "phone",
                                "password_hash", "api_token", "last_login_ip", "role",
                                "created_at"], users))

    introducers = []
    for i in range(1, 31):
        introducers.append([
            i, fake.company(), fake.unique.siret().replace(" ", ""),
            shared_emails[i + 5] if i <= 25 else fake.email(), fake.phone_number(), fake.iban(),
            fake.url(), f"Contact {fake.name()} - {fake.phone_number()}",
            fake.date_time_this_decade().isoformat(" ")])
    out.append(insert("business_introducers", ["id", "company_name", "siret", "contact_email",
                                               "contact_phone", "iban", "website", "notes",
                                               "created_at"], introducers))

    contacts = []
    for i in range(1, 301):
        contacts.append([
            i, rng.choice(["M.", "Mme", None]), fake.first_name(), fake.last_name(),
            shared_emails[i % 40] if i % 7 == 0 else (fake.email() if i % 5 else None),
            fake.phone_number() if i % 3 else None,
            fake.date_of_birth(minimum_age=20, maximum_age=90).isoformat(),
            rng.randint(1, 30) if i % 4 == 0 else None, rng.randint(1, 20),
            fake.date_time_this_decade().isoformat(" ")])
    out.append(insert("contacts", ["id", "civility", "first_name", "last_name", "email",
                                   "phone", "birth_date", "introducer_id", "owner_user_id",
                                   "created_at"], contacts))

    properties = []
    for i in range(1, 301):
        a = ban[rng.randrange(len(ban))]
        geocoded = i % 10 != 0  # 10% without coordinates -> local geocoding
        no_address = i == 300
        number = a["numero"] if not no_address else None
        properties.append([
            i, i, number, a["rep"] or None if not no_address else None,
            a["nom_voie"] if not no_address else None,
            rng.choice([None, None, "Bâtiment B", "Appartement 12", "3e étage"]),
            f"{a['numero']}{a['rep']} {a['nom_voie']}, {a['code_postal']} {a['nom_commune']}"
            if not no_address else None,
            a["code_postal"] if not no_address else None,
            a["nom_commune"] if not no_address else None,
            a["code_insee"] if not no_address else None,
            float(a["lat"]) if geocoded and not no_address else None,
            float(a["lon"]) if geocoded and not no_address else None,
            (f"ST_GeomFromText('POINT({a['lon']} {a['lat']})', 4326, 'axis-order=long-lat')"
             if geocoded and not no_address else "NULL"),
            a["id"] if geocoded and not no_address else None,
            rng.randint(20, 250)])
    out.append(insert("properties", ["id", "contact_id", "street_number", "street_repetition",
                                     "street_name", "address_complement", "full_address",
                                     "postcode", "city", "insee_code", "latitude", "longitude",
                                     "location", "ban_id", "surface_m2"], properties,
                      raw={"location"}))

    cases = []
    for i in range(1, 401):
        meta = {"source": rng.choice(["web", "phone", "introducer"]),
                "contact": {"email": fake.email(), "phone": fake.phone_number()},
                "visit": {"slot": rng.choice(["am", "pm"]), "instructions": fake.sentence()},
                "tags": [rng.choice(["dpe", "amiante", "plomb", "gaz"])]}
        cases.append([i, f"DOS-{2026}-{i:05d}", rng.randint(1, 300),
                      rng.choice(["new", "planned", "done", "invoiced"]),
                      f"Appeler {fake.name()} au {fake.phone_number()}" if i % 3 else None,
                      json.dumps(meta, ensure_ascii=False),
                      fake.date_time_this_year().isoformat(" ")])
    out.append(insert("cases", ["id", "reference", "property_id", "status", "comments",
                                "metadata", "created_at"], cases))

    out.append(insert("isochrones", ["property_id", "minutes", "geojson", "computed_at"], [
        [i, 15, json.dumps({"type": "Polygon", "coordinates": []}), "2026-11-01 10:00:00"]
        for i in range(1, 51)]))
    out.append(insert("sessions", ["id", "user_id", "token", "payload", "last_activity"], [
        [fake.sha256()[:40], rng.randint(1, 20), fake.sha256(), "user session payload",
         "2026-12-01 09:00:00"] for _ in range(30)]))
    out.append(insert("app_settings", ["name", "value"], [
        ["app_name", "Demo CRM"], ["smtp_host", "smtp.example-provider.fr"],
        ["smtp_user", "crm@" + "demo-company.fr"], ["smtp_password", fake.password(length=16)],
        ["sms_api_key", fake.sha256()[:32]], ["webhook_url", "https://hooks.example.fr/crm"],
        ["items_per_page", "25"]]))
    out.append(insert("audit_log", ["user_id", "action", "details", "created_at"], [
        [rng.randint(1, 20), "login", f"login from {fake.ipv4_public()}", "2026-12-01 08:00:00"]
        for _ in range(100)]))
    out.append("SET FOREIGN_KEY_CHECKS = 1;\n")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text("-- FICTITIOUS demo data generated by scripts/make_demo_seed.py\n"
                      + "\n".join(out), encoding="utf-8", newline="\n")
    print(f"written {OUTPUT} ({OUTPUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
