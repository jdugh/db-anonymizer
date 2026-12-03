"""Shared builders for unit tests (fictitious schemas, configurations, identities)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from db_anonymizer.config import AppConfig
from db_anonymizer.database import ServerIdentity
from db_anonymizer.schema_inspector import Column, ForeignKey, Schema, Table
from db_anonymizer.strategy import StrategyFile

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_CONFIG = REPO_ROOT / "config" / "demo.yml"
DEMO_STRATEGY = REPO_ROOT / "strategies" / "demo.yml"
DEST_UUID = "3e11fa47-71ca-11e1-9e33-c80aa9429562"
SRC_UUID = "8a94f357-aab4-11df-86ab-c80aa9429562"

TEXT_LENGTHS = {"varchar": 255, "char": 10, "text": 65535, "json": None}


def col(name: str, data_type: str = "varchar", *, nullable: bool = True,
        max_length: int | None = -1, generated: bool = False, position: int = 1) -> Column:
    if max_length == -1:
        max_length = TEXT_LENGTHS.get(data_type)
    return Column(name=name, data_type=data_type, column_type=data_type, nullable=nullable,
                  max_length=max_length, default_is_null=True, extra="", comment="",
                  generated=generated, position=position)


def table(name: str, *columns: Column, pk: list[str] | None = None,
          unique: dict[str, list[str]] | None = None,
          fks: list[ForeignKey] | None = None, kind: str = "table") -> Table:
    t = Table(name=name, kind=kind, engine="InnoDB", approx_rows=0, data_bytes=0, comment="")
    for i, c in enumerate(columns, start=1):
        c.position = i
        t.columns[c.name] = c
    t.primary_key = list(pk) if pk is not None else (["id"] if "id" in t.columns else [])
    t.unique_keys = dict(unique or {})
    t.foreign_keys = list(fks or [])
    return t


def fk(name: str, columns: list[str], ref_table: str, ref_columns: list[str],
       ref_schema: str = "crm") -> ForeignKey:
    return ForeignKey(name=name, columns=columns, ref_schema=ref_schema, ref_table=ref_table,
                      ref_columns=ref_columns)


def schema(*tables: Table, database: str = "crm") -> Schema:
    s = Schema(database=database, server_version="8.4.3")
    for t in tables:
        s.tables[t.name] = t
    return s


def strategy(data: dict[str, Any]) -> StrategyFile:
    base: dict[str, Any] = {"version": 1}
    base.update(copy.deepcopy(data))
    return StrategyFile.model_validate(base)


def identity(uuid: str = DEST_UUID, lctn: int = 0) -> ServerIdentity:
    return ServerIdentity(server_uuid=uuid, hostname="db-fictive", port=3306, version="8.4.3",
                          version_comment="MySQL Community Server - GPL",
                          lower_case_table_names=lctn)


def minimal_config_dict(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": 1,
        "project": "test-proj",
        "source": {"type": "mysql", "host": "src-db", "database": "crm",
                   "username": "anon_reader", "password_env": "SRC_PWD"},
        "destination": {"type": "mysql", "host": "dst-db", "database": "crm_preprod",
                        "username": "anon_writer", "password_env": "DST_PWD"},
        "anonymization": {"strategy_file": "strategy.yml"},
        "safety": {"allowed_destinations": [
            {"host": "dst-db", "port": 3306, "database": "crm_preprod",
             "server_uuid": DEST_UUID}]},
    }
    data.update(copy.deepcopy(overrides))
    return data


def app_config(**overrides: Any) -> AppConfig:
    return AppConfig.model_validate(minimal_config_dict(**overrides))


def write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path
