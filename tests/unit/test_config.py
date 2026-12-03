from __future__ import annotations

from pathlib import Path

import pytest
from dba_factories import DEMO_CONFIG, DEST_UUID, minimal_config_dict, write_yaml
from pydantic import ValidationError

from db_anonymizer.config import (
    AppConfig,
    MappingConfig,
    MySQLConnection,
    TLSConfig,
    expand_placeholders,
    load_config,
)
from db_anonymizer.errors import ConfigError


# --------------------------------------------------------------------------------------
# demo configuration
# --------------------------------------------------------------------------------------
def test_load_demo_config_with_uuid_pin() -> None:
    cfg = load_config(DEMO_CONFIG, env={"DEMO_DEST_SERVER_UUID": DEST_UUID})
    assert cfg.project == "demo-crm"
    assert isinstance(cfg.source, MySQLConnection)
    assert cfg.source.username == "anon_reader"
    assert cfg.destination is not None
    assert cfg.destination.database == "crm_preprod"
    assert cfg.safety.allowed_destinations[0].server_uuid == DEST_UUID
    assert cfg.anonymization.plugins == ["db_anonymizer_plugins.demo"]
    assert cfg.base_dir == DEMO_CONFIG.resolve().parent
    # relative strategy path resolved against the configuration directory
    assert cfg.strategy_path.resolve() == (DEMO_CONFIG.parent / "../strategies/demo.yml").resolve()


def test_load_demo_config_default_placeholder_is_empty() -> None:
    cfg = load_config(DEMO_CONFIG, env={})
    assert cfg.safety.allowed_destinations[0].server_uuid == ""


# --------------------------------------------------------------------------------------
# unknown keys are rejected everywhere
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("mutate", [
    lambda d: d.update(unknown_top=1),
    lambda d: d["source"].update(passwd="x"),
    lambda d: d["destination"].update(tls={"enabled": True, "verfy": False}),
    lambda d: d["anonymization"].update(geographic={"enabled": True, "radius": 3}),
    lambda d: d["anonymization"].update(mapping={"scope": "run", "salt": "x"}),
    lambda d: d["safety"]["allowed_destinations"][0].update(alias="x"),
    lambda d: d.update(validation={"sensitive_scan": {"enable": True}}),
    lambda d: d.update(backup={"retention": 3}),
    lambda d: d.update(hooks={"pre_import": []}),
    lambda d: d.update(workspace={"hostname": "x"}),
], ids=["top", "source", "tls", "geographic", "mapping", "allowed_dest", "scan", "backup",
        "hooks", "workspace"])
def test_unknown_keys_rejected(tmp_path: Path, mutate) -> None:
    data = minimal_config_dict()
    mutate(data)
    path = write_yaml(tmp_path / "cfg.yml", data)
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(path, env={})


def test_minimal_config_is_valid(tmp_path: Path) -> None:
    path = write_yaml(tmp_path / "cfg.yml", minimal_config_dict())
    cfg = load_config(path, env={})
    assert cfg.anonymization.strict_mode is True
    assert cfg.anonymization.mapping.scope == "run"


# --------------------------------------------------------------------------------------
# placeholders
# --------------------------------------------------------------------------------------
def test_missing_placeholder_raises(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["source"]["host"] = "${SRC_HOST}"
    path = write_yaml(tmp_path / "cfg.yml", data)
    with pytest.raises(ConfigError, match="SRC_HOST"):
        load_config(path, env={})


def test_empty_variable_counts_as_missing() -> None:
    with pytest.raises(ConfigError):
        expand_placeholders("${EMPTY}", {"EMPTY": ""})


def test_placeholder_default_and_value() -> None:
    assert expand_placeholders("${H:-fallback}", {}) == "fallback"
    assert expand_placeholders("${H:-fallback}", {"H": "db1"}) == "db1"
    assert expand_placeholders("${H:-}", {}) == ""
    assert expand_placeholders({"a": ["x-${H}-y", 3]}, {"H": "v"}) == {"a": ["x-v-y", 3]}


def test_placeholder_value_is_not_expanded_twice() -> None:
    # A value coming from the environment is inserted literally (single pass).
    assert expand_placeholders("${A}", {"A": "${B}", "B": "nope"}) == "${B}"


def test_placeholder_expanded_in_loaded_config(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["source"]["host"] = "${SRC_HOST}"
    path = write_yaml(tmp_path / "cfg.yml", data)
    cfg = load_config(path, env={"SRC_HOST": "source.example.invalid"})
    assert isinstance(cfg.source, MySQLConnection)
    assert cfg.source.host == "source.example.invalid"


# --------------------------------------------------------------------------------------
# consistency rules
# --------------------------------------------------------------------------------------
def test_base_dir_is_reserved(tmp_path: Path) -> None:
    path = write_yaml(tmp_path / "cfg.yml", minimal_config_dict(base_dir="/etc"))
    with pytest.raises(ConfigError, match="base_dir"):
        load_config(path, env={})


def test_same_username_source_destination_rejected() -> None:
    data = minimal_config_dict()
    data["destination"]["username"] = data["source"]["username"]
    with pytest.raises(ValidationError, match="distinct MySQL accounts"):
        AppConfig.model_validate(data)


def test_same_username_destination_workspace_rejected() -> None:
    data = minimal_config_dict()
    data["destination"]["username"] = "anonymizer"  # workspace default user
    with pytest.raises(ValidationError, match="destination and workspace"):
        AppConfig.model_validate(data)


def test_dump_source_skips_username_check() -> None:
    data = minimal_config_dict(source={"type": "dump", "path": "/data/dumps/x.sql"})
    cfg = AppConfig.model_validate(data)
    assert cfg.source.type == "dump"


def test_persistent_mapping_requires_key() -> None:
    with pytest.raises(ValidationError, match="requires key_env or key_file"):
        MappingConfig(scope="persistent")
    assert MappingConfig(scope="persistent", key_env="MAP_KEY").key_env == "MAP_KEY"


def test_run_mapping_refuses_key() -> None:
    with pytest.raises(ValidationError, match="only allowed with scope=persistent"):
        MappingConfig(scope="run", key_file=Path("/run/secrets/k"))


def test_tls_cert_and_key_must_be_paired() -> None:
    with pytest.raises(ValidationError, match="set together"):
        TLSConfig(enabled=True, cert_file=Path("c.pem"))
    with pytest.raises(ValidationError, match="set together"):
        TLSConfig(enabled=True, key_file=Path("k.pem"))
    ok = TLSConfig(enabled=True, cert_file=Path("c.pem"), key_file=Path("k.pem"))
    assert ok.cert_file == Path("c.pem")


def test_only_one_password_source() -> None:
    with pytest.raises(ValidationError, match="only one of"):
        MySQLConnection(host="h", database="d", username="u", password_env="P",
                        password_file=Path("/run/secrets/p"))


@pytest.mark.parametrize("field,value", [
    ("database", "crm;DROP DATABASE x"),
    ("database", "crm prod"),
    ("database", "`crm`"),
    ("database", ""),
    ("database", "a" * 65),
    ("username", "anon'reader"),
    ("username", "anon reader"),
    ("username", "root@%"),
])
def test_invalid_identifiers(field: str, value: str) -> None:
    kwargs = {"host": "h", "database": "crm", "username": "u", field: value}
    with pytest.raises(ValidationError, match="invalid MySQL identifier"):
        MySQLConnection(**kwargs)


def test_identifier_with_trailing_newline_rejected() -> None:
    with pytest.raises(ValidationError):
        MySQLConnection(host="h", database="crm\n", username="u")


@pytest.mark.parametrize("value", ["crm_preprod", "crm-preprod", "a$b", "A1"])
def test_valid_identifiers(value: str) -> None:
    assert MySQLConnection(host="h", database=value, username=value).database == value


@pytest.mark.parametrize("plugin", [
    "os", "db_anonymizer_plugins", "db_anonymizer_plugins_evil.x", "db_anonymizer_plugins.Demo",
    "db_anonymizer_plugins..x", "db_anonymizer_plugins.x;import os", "x.db_anonymizer_plugins.y",
])
def test_plugins_must_be_trusted_modules(plugin: str) -> None:
    data = minimal_config_dict()
    data["anonymization"]["plugins"] = [plugin]
    with pytest.raises(ValidationError, match="trusted package"):
        AppConfig.model_validate(data)


def test_plugins_accepts_nested_trusted_module() -> None:
    data = minimal_config_dict()
    data["anonymization"]["plugins"] = ["db_anonymizer_plugins.demo",
                                        "db_anonymizer_plugins.app.sub_mod"]
    cfg = AppConfig.model_validate(data)
    assert len(cfg.anonymization.plugins) == 2


def test_invalid_deny_pattern_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["safety"]["deny_destination_patterns"] = ["(unclosed"]
    path = write_yaml(tmp_path / "cfg.yml", data)
    with pytest.raises(ConfigError):
        load_config(path, env={})


def test_geographic_ring_must_be_ordered() -> None:
    data = minimal_config_dict()
    data["anonymization"]["geographic"] = {"min_distance_m": 500, "max_distance_m": 500}
    with pytest.raises(ValidationError, match="max_distance_m"):
        AppConfig.model_validate(data)


def test_project_name_pattern() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate(minimal_config_dict(project="Bad Project"))


def test_config_is_frozen() -> None:
    cfg = AppConfig.model_validate(minimal_config_dict())
    with pytest.raises(ValidationError):
        cfg.project = "other"  # type: ignore[misc]


def test_missing_file_and_bad_yaml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yml", env={})
    bad = tmp_path / "bad.yml"
    bad.write_text("version: [1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(bad, env={})
    scalar = tmp_path / "scalar.yml"
    scalar.write_text("just a string\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        load_config(scalar, env={})


def test_backup_age_requires_recipients() -> None:
    data = minimal_config_dict(backup={"encryption": "age"})
    with pytest.raises(ValidationError, match="age_recipients_file"):
        AppConfig.model_validate(data)
