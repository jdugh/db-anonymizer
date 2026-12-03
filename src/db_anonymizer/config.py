"""Runtime configuration (connections, safety, execution parameters).

The configuration is strictly validated: unknown keys are rejected everywhere
(``extra="forbid"``) and inconsistent combinations raise ``ConfigError``.

Secrets never appear in the YAML file itself: only the *name* of an environment variable
(``password_env``) or the path of a Docker secret file (``password_file``) is configured.
``${VAR}`` placeholders are expanded for non-secret values (host, database name, ...).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from db_anonymizer.errors import ConfigError

_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_IDENT = re.compile(r"[A-Za-z0-9_$\-]{1,64}")

DEFAULT_DENY_PATTERNS = [
    r"(^|[_\-])(prod|production|prd|live)([_\-]|$)",
    r"^(mysql|sys|information_schema|performance_schema)$",
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TLSConfig(StrictModel):
    enabled: bool = False
    verify: bool = True
    ca_file: Path | None = None
    cert_file: Path | None = None
    key_file: Path | None = None

    @model_validator(mode="after")
    def _check(self) -> TLSConfig:
        if (self.cert_file is None) != (self.key_file is None):
            raise ValueError("tls.cert_file and tls.key_file must be set together")
        return self


class MySQLConnection(StrictModel):
    type: Literal["mysql"] = "mysql"
    host: str
    port: int = Field(default=3306, ge=1, le=65535)
    database: str
    username: str
    password_env: str | None = None
    password_file: Path | None = None
    tls: TLSConfig = TLSConfig()
    connect_timeout_s: int = Field(default=10, ge=1, le=300)
    read_timeout_s: int = Field(default=600, ge=1)
    connect_retries: int = Field(default=3, ge=0, le=10)

    @field_validator("database", "username")
    @classmethod
    def _identifier(cls, value: str) -> str:
        if not _IDENT.fullmatch(value):
            raise ValueError(f"invalid MySQL identifier: {value!r}")
        return value

    @model_validator(mode="after")
    def _one_password_source(self) -> MySQLConnection:
        if self.password_env and self.password_file:
            raise ValueError("set only one of password_env / password_file")
        return self

    @property
    def label(self) -> str:
        """Non-sensitive human label (no credentials)."""
        return f"{self.host}:{self.port}/{self.database}"


class DumpFileSource(StrictModel):
    type: Literal["dump"]
    path: Path


Source = Annotated[MySQLConnection | DumpFileSource, Field(discriminator="type")]


class WorkspaceConfig(StrictModel):
    host: str = "workspace-db"
    port: int = 3306
    username: str = "anonymizer"
    password_env: str | None = "WORKSPACE_DB_PASSWORD"  # noqa: S105 - env var name
    password_file: Path | None = None
    database_prefix: str = Field(default="anon_", pattern=r"^[a-z][a-z0-9_]{1,20}$")
    cleanup: bool = True
    connect_timeout_s: int = 10
    read_timeout_s: int = 3600
    connect_retries: int = Field(default=10, ge=0, le=60)

    def as_connection(self, database: str) -> MySQLConnection:
        return MySQLConnection(
            host=self.host,
            port=self.port,
            database=database,
            username=self.username,
            password_env=self.password_env,
            password_file=self.password_file,
            connect_timeout_s=self.connect_timeout_s,
            read_timeout_s=self.read_timeout_s,
            connect_retries=self.connect_retries,
        )


class PathsConfig(StrictModel):
    workspace_dir: Path = Path("/data/workspace")
    exports_dir: Path = Path("/data/exports")
    backups_dir: Path = Path("/data/backups")
    reports_dir: Path = Path("/data/reports")
    datasets_dir: Path = Path("/data/datasets")


class MappingConfig(StrictModel):
    # "run": random key per execution (default, no cross-run linkage).
    # "persistent": key read from a secret -> stable values across runs (pseudonymisation!).
    scope: Literal["run", "persistent"] = "run"
    key_env: str | None = None
    key_file: Path | None = None

    @model_validator(mode="after")
    def _key(self) -> MappingConfig:
        if self.scope == "persistent" and not (self.key_env or self.key_file):
            raise ValueError("mapping.scope=persistent requires key_env or key_file")
        if self.scope == "run" and (self.key_env or self.key_file):
            raise ValueError("mapping key is only allowed with scope=persistent")
        return self


class PynonymizerConfig(StrictModel):
    seed_rows: int = Field(default=150, ge=10, le=100_000)
    timeout_s: int = Field(default=3600, ge=10)


class GeographicDefaults(StrictModel):
    enabled: bool = False
    ban_dir: Path | None = None  # defaults to <datasets_dir>/ban
    min_distance_m: float = Field(default=500, ge=0)
    max_distance_m: float = Field(default=5000, gt=0)
    same_department: bool = True
    same_city: bool = False
    same_postcode: bool = False
    min_candidates: int = Field(default=20, ge=1)
    on_failure: Literal["abort", "expand_radius", "city_centroid", "nullify"] = "abort"
    exclude_same_street: bool = True
    max_expansions: int = Field(default=2, ge=0, le=5)
    expansion_factor: float = Field(default=2.0, gt=1)
    on_missing_coordinates: Literal["geocode", "abort", "nullify"] = "geocode"

    @model_validator(mode="after")
    def _ring(self) -> GeographicDefaults:
        if self.max_distance_m <= self.min_distance_m:
            raise ValueError("max_distance_m must be greater than min_distance_m")
        return self


class AnonymizationConfig(StrictModel):
    strict_mode: bool = True
    locale: str = "fr_FR"
    strategy_file: Path
    mapping: MappingConfig = MappingConfig()
    pynonymizer: PynonymizerConfig = PynonymizerConfig()
    geographic: GeographicDefaults = GeographicDefaults()
    plugins: list[str] = Field(default_factory=list)  # trusted modules under db_anonymizer_plugins

    @field_validator("plugins")
    @classmethod
    def _trusted_plugins(cls, values: list[str]) -> list[str]:
        for name in values:
            if not re.fullmatch(r"db_anonymizer_plugins(\.[a-z_][a-z0-9_]*)+", name):
                raise ValueError(
                    f"plugin {name!r} must be a module of the trusted package "
                    "'db_anonymizer_plugins'"
                )
        return values


class ObjectsPolicy(StrictModel):
    views: Literal["import", "skip"] = "import"
    triggers: Literal["skip"] = "skip"  # source triggers are never copied (side effects)
    routines: Literal["skip"] = "skip"
    events: Literal["skip"] = "skip"


class SensitiveScanConfig(StrictModel):
    enabled: bool = True
    blocking: bool = True
    sample_rows: int = Field(default=1000, ge=0)
    allowed_email_domains: list[str] = Field(default_factory=lambda: ["example.invalid"])


class ValidationConfig(StrictModel):
    check_schema: bool = True
    check_row_counts: bool = True
    check_foreign_keys: bool = True
    check_unique_constraints: bool = True
    check_not_null: bool = True
    check_original_values: bool = True
    sensitive_scan: SensitiveScanConfig = SensitiveScanConfig()
    verify_source_unchanged: bool = False  # CHECKSUM TABLE before/after (demo/tests)


class AllowedDestination(StrictModel):
    host: str
    port: int = 3306
    database: str
    server_uuid: str | None = None  # optional pin, robust against DNS aliases


class SafetyConfig(StrictModel):
    allowed_destinations: list[AllowedDestination] = Field(default_factory=list)
    deny_destination_patterns: list[str] = Field(
        default_factory=lambda: list(DEFAULT_DENY_PATTERNS))
    require_readonly_source: bool = True
    # Remote MySQL without verified TLS is refused unless explicitly allowed (e.g. a provider
    # that does not offer TLS). Independent from anonymization.strict_mode.
    allow_insecure_remote: bool = False
    forbidden_server_uuids: list[str] = Field(default_factory=list)

    @field_validator("deny_destination_patterns")
    @classmethod
    def _compile(cls, values: list[str]) -> list[str]:
        for pattern in values:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from None
        return values


class BackupConfig(StrictModel):
    enabled: bool = True
    retention_count: int = Field(default=5, ge=1, le=100)
    encryption: Literal["none", "age"] = "none"
    age_recipients_file: Path | None = None
    min_free_space_factor: float = Field(default=3.0, ge=1.0)

    @model_validator(mode="after")
    def _enc(self) -> BackupConfig:
        if self.encryption == "age" and self.age_recipients_file is None:
            raise ValueError("backup.encryption=age requires age_recipients_file")
        return self


class SyncConfig(StrictModel):
    publish_mode: Literal["direct"] = "direct"
    preserve_destination_tables: list[str] = Field(default_factory=list)
    auto_restore_on_failure: bool = True
    # Allow publishing over destination objects owned by another account: a rollback
    # recreates them owned by the publishing account (security context may change).
    allow_definer_remap: bool = False
    schedule_enabled: bool = False
    step_timeout_s: int = Field(default=7200, ge=60)


class ExportConfig(StrictModel):
    keep_count: int = Field(default=3, ge=1, le=100)


class LoggingConfig(StrictModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["json", "text"] = "text"


class HooksConfig(StrictModel):
    pre_anonymize: list[str] = Field(default_factory=list)
    post_anonymize: list[str] = Field(default_factory=list)
    pre_export: list[str] = Field(default_factory=list)
    post_publish: list[str] = Field(default_factory=list)


class AppConfig(StrictModel):
    version: Literal[1]
    project: str = Field(pattern=r"^[a-z0-9][a-z0-9\-_]{0,62}$")
    source: Source
    destination: MySQLConnection | None = None
    workspace: WorkspaceConfig = WorkspaceConfig()
    paths: PathsConfig = PathsConfig()
    anonymization: AnonymizationConfig
    objects: ObjectsPolicy = ObjectsPolicy()
    validation: ValidationConfig = ValidationConfig()
    safety: SafetyConfig = SafetyConfig()
    backup: BackupConfig = BackupConfig()
    export: ExportConfig = ExportConfig()
    sync: SyncConfig = SyncConfig()
    hooks: HooksConfig = HooksConfig()
    logging: LoggingConfig = LoggingConfig()

    # Directory of the configuration file, used to resolve relative paths.
    base_dir: Path = Path()

    @model_validator(mode="after")
    def _consistency(self) -> AppConfig:
        dest = self.destination
        if dest is not None and isinstance(self.source, MySQLConnection):
            src = self.source
            if src.username == dest.username:
                raise ValueError("source and destination must use distinct MySQL accounts")
        if isinstance(self.source, MySQLConnection) \
                and self.source.username == self.workspace.username:
            raise ValueError("source and workspace must use distinct MySQL accounts")
        if dest is not None and dest.username == self.workspace.username:
            raise ValueError("destination and workspace must use distinct MySQL accounts")
        return self

    def resolve(self, path: Path) -> Path:
        return path if path.is_absolute() else (self.base_dir / path)

    @property
    def strategy_path(self) -> Path:
        return self.resolve(self.anonymization.strategy_file)

    @property
    def ban_dir(self) -> Path:
        configured = self.anonymization.geographic.ban_dir
        return self.resolve(configured) if configured else self.paths.datasets_dir / "ban"


def expand_placeholders(value: Any, env: dict[str, str] | None = None) -> Any:
    """Recursively expand ``${VAR}`` / ``${VAR:-default}`` in strings.

    A missing variable without default is an error (strict behaviour).
    """
    environ = os.environ if env is None else env
    if isinstance(value, dict):
        return {k: expand_placeholders(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_placeholders(v, env) for v in value]
    if isinstance(value, str):

        def _sub(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            if name in environ and environ[name] != "":
                return environ[name]
            if default is not None:
                return default
            raise ConfigError(f"environment variable {name} is not set")

        return _PLACEHOLDER.sub(_sub, value)
    return value


def load_yaml_file(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top-level YAML value must be a mapping")
    return data


def format_validation_error(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"])
        lines.append(f"  - {location}: {err['msg']}")
    return "\n".join(lines)


def load_config(path: Path, env: dict[str, str] | None = None) -> AppConfig:
    raw = expand_placeholders(load_yaml_file(path), env)
    if "base_dir" in raw:
        raise ConfigError("'base_dir' is reserved and cannot be set in the configuration file")
    raw["base_dir"] = str(path.resolve().parent)
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration {path}:\n{format_validation_error(exc)}") from exc
