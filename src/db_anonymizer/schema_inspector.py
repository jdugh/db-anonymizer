"""Read-only schema analysis through INFORMATION_SCHEMA.

Never reads table rows: only metadata (names, types, constraints, comments). The report and
the fingerprint therefore cannot contain personal data.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

from db_anonymizer.database import Database


@dataclass
class Column:
    name: str
    data_type: str
    column_type: str
    nullable: bool
    max_length: int | None
    default_is_null: bool
    extra: str
    comment: str
    generated: bool
    position: int


@dataclass
class ForeignKey:
    name: str
    columns: list[str]
    ref_schema: str
    ref_table: str
    ref_columns: list[str]


@dataclass
class Table:
    name: str
    kind: str  # "table" | "view"
    engine: str | None
    approx_rows: int
    data_bytes: int
    comment: str
    columns: dict[str, Column] = field(default_factory=dict)
    primary_key: list[str] = field(default_factory=list)
    unique_keys: dict[str, list[str]] = field(default_factory=dict)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    view_definition: str | None = None

    def is_unique(self, column: str) -> bool:
        if self.primary_key == [column]:
            return True
        return any(cols == [column] for cols in self.unique_keys.values())

    def in_unique_key(self, column: str) -> bool:
        if column in self.primary_key:
            return True
        return any(column in cols for cols in self.unique_keys.values())


@dataclass
class SchemaObjects:
    triggers: list[dict[str, str]] = field(default_factory=list)
    routines: list[dict[str, str]] = field(default_factory=list)
    events: list[dict[str, str]] = field(default_factory=list)
    routines_accessible: bool = True
    events_accessible: bool = True


@dataclass
class Schema:
    database: str
    server_version: str
    tables: dict[str, Table] = field(default_factory=dict)
    objects: SchemaObjects = field(default_factory=SchemaObjects)

    @property
    def base_tables(self) -> dict[str, Table]:
        return {n: t for n, t in self.tables.items() if t.kind == "table"}

    @property
    def views(self) -> dict[str, Table]:
        return {n: t for n, t in self.tables.items() if t.kind == "view"}

    def fingerprint(self) -> str:
        """Stable hash of the structural schema (names, types, nullability, keys)."""
        canonical: list[Any] = []
        for tname in sorted(self.tables):
            table = self.tables[tname]
            canonical.append([
                tname, table.kind,
                [[c.name, c.column_type.lower(), c.nullable, c.generated]
                 for c in sorted(table.columns.values(), key=lambda c: c.name)],
                table.primary_key,
                sorted([k, v] for k, v in table.unique_keys.items()),
                sorted([fk.columns, fk.ref_table, fk.ref_columns] for fk in table.foreign_keys),
            ])
        canonical.append(sorted(t["name"] for t in self.objects.triggers))
        digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        return f"sha256:{digest}"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["fingerprint"] = self.fingerprint()
        return data


def inspect_schema(db: Database, database: str) -> Schema:
    version = str(db.scalar("SELECT VERSION()"))
    schema = Schema(database=database, server_version=version)

    for name, ttype, engine, rows, data_len, comment in db.fetchall(
        "SELECT TABLE_NAME, TABLE_TYPE, ENGINE, COALESCE(TABLE_ROWS,0), COALESCE(DATA_LENGTH,0), "
        "COALESCE(TABLE_COMMENT,'') FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s "
        "ORDER BY TABLE_NAME",
        (database,),
    ):
        kind = "view" if ttype == "VIEW" else "table"
        schema.tables[name] = Table(name=name, kind=kind, engine=engine, approx_rows=int(rows),
                                    data_bytes=int(data_len),
                                    comment="" if kind == "view" else str(comment))

    for (tname, cname, dtype, ctype, nullable, maxlen, default, extra, comment, gen,
         pos) in db.fetchall(
        "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE, "
        "CHARACTER_MAXIMUM_LENGTH, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT, "
        "COALESCE(GENERATION_EXPRESSION,''), ORDINAL_POSITION "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s ORDER BY TABLE_NAME, "
        "ORDINAL_POSITION",
        (database,),
    ):
        table = schema.tables.get(tname)
        if table is None:
            continue
        table.columns[cname] = Column(
            name=cname, data_type=str(dtype).lower(), column_type=str(ctype),
            nullable=nullable == "YES", max_length=int(maxlen) if maxlen is not None else None,
            default_is_null=default is None, extra=str(extra or ""), comment=str(comment or ""),
            generated=bool(gen) or "GENERATED" in str(extra or "").upper(), position=int(pos),
        )

    for tname, index_name, non_unique, cname in db.fetchall(
        "SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=%s ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX",
        (database,),
    ):
        table = schema.tables.get(tname)
        if table is None or cname is None or int(non_unique) != 0:
            continue
        if index_name == "PRIMARY":
            table.primary_key.append(cname)
        else:
            table.unique_keys.setdefault(index_name, []).append(cname)

    fks: dict[tuple[str, str], ForeignKey] = {}
    for tname, cname, cname_ref_schema, ref_table, ref_col, constraint in db.fetchall(
        "SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_SCHEMA, REFERENCED_TABLE_NAME, "
        "REFERENCED_COLUMN_NAME, CONSTRAINT_NAME FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE TABLE_SCHEMA=%s AND REFERENCED_TABLE_NAME IS NOT NULL "
        "ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION",
        (database,),
    ):
        key = (tname, constraint)
        if key not in fks:
            fks[key] = ForeignKey(constraint, [], cname_ref_schema, ref_table, [])
            if tname in schema.tables:
                schema.tables[tname].foreign_keys.append(fks[key])
        fks[key].columns.append(cname)
        fks[key].ref_columns.append(ref_col)

    for vname, definition in db.fetchall(
        "SELECT TABLE_NAME, VIEW_DEFINITION FROM information_schema.VIEWS WHERE TABLE_SCHEMA=%s",
        (database,),
    ):
        if vname in schema.tables:
            schema.tables[vname].view_definition = str(definition or "")

    for tname, trig, timing, event in db.fetchall(
        "SELECT EVENT_OBJECT_TABLE, TRIGGER_NAME, ACTION_TIMING, EVENT_MANIPULATION "
        "FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s",
        (database,),
    ):
        schema.objects.triggers.append({"table": tname, "name": trig,
                                        "timing": f"{timing} {event}"})
    try:
        for rname, rtype in db.fetchall(
            "SELECT ROUTINE_NAME, ROUTINE_TYPE FROM information_schema.ROUTINES "
            "WHERE ROUTINE_SCHEMA=%s",
            (database,),
        ):
            schema.objects.routines.append({"name": rname, "type": rtype})
    except Exception:  # noqa: BLE001 - privilege dependent, reported as inaccessible
        schema.objects.routines_accessible = False
    try:
        for ename, status in db.fetchall(
            "SELECT EVENT_NAME, STATUS FROM information_schema.EVENTS WHERE EVENT_SCHEMA=%s",
            (database,),
        ):
            schema.objects.events.append({"name": ename, "status": status})
    except Exception:  # noqa: BLE001
        schema.objects.events_accessible = False
    return schema


def external_schema_references(db: Database, database: str) -> dict[str, list[str]]:
    """Views referencing another database (e.g. production) -> {view: [schemas]}.

    Uses VIEW_TABLE_USAGE (MySQL >= 8.0.13) rather than parsing SQL text.
    """
    result: dict[str, list[str]] = {}
    for view, other in db.fetchall(
        "SELECT DISTINCT VIEW_NAME, TABLE_SCHEMA FROM information_schema.VIEW_TABLE_USAGE "
        "WHERE VIEW_SCHEMA=%s AND TABLE_SCHEMA<>%s ORDER BY VIEW_NAME",
        (database, database),
    ):
        result.setdefault(str(view), []).append(str(other))
    return result
