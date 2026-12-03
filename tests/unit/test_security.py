from __future__ import annotations

import pytest
from dba_factories import DEST_UUID, SRC_UUID, app_config, identity, minimal_config_dict

from db_anonymizer.config import AppConfig, MySQLConnection, TLSConfig
from db_anonymizer.errors import SafetyError
from db_anonymizer.security import (
    check_destination_allowed,
    check_destination_name,
    check_not_same_database,
    check_publish_privileges,
    check_source_readonly,
    check_tls_policy,
    confirmation_token,
    expected_target_id,
    is_local_host,
    parse_grants,
    same_database,
)

READONLY_GRANTS = [
    "GRANT USAGE ON *.* TO `anon_reader`@`%`",
    "GRANT SELECT, SHOW VIEW ON `crm`.* TO `anon_reader`@`%`",
]


# --------------------------------------------------------------------------------------
# grants
# --------------------------------------------------------------------------------------
def test_parse_grants_scopes() -> None:
    summary = parse_grants([*READONLY_GRANTS, "not a grant", "GRANT `role1`@`%` TO `u`@`%`"])
    assert summary.privileges_by_scope["*.*"] == {"USAGE"}
    assert summary.privileges_by_scope["`crm`.*"] == {"SELECT", "SHOW VIEW"}
    assert len(summary.privileges_by_scope) == 2


def test_privileges_on_wildcard_db_pattern() -> None:
    summary = parse_grants(["GRANT SELECT, INSERT ON `anon\\_%`.* TO `w`@`%`"])
    assert "INSERT" in summary.privileges_on("anon_run1")
    # escaped underscore is a literal underscore, not a single-char wildcard
    assert summary.privileges_on("anonXrun1") == set()
    assert summary.privileges_on("crm") == set()


def test_privileges_on_unescaped_underscore_is_wildcard() -> None:
    summary = parse_grants(["GRANT UPDATE ON `crm_db`.* TO `w`@`%`"])
    assert "UPDATE" in summary.privileges_on("crmXdb")


def test_global_and_table_level_grants_apply() -> None:
    summary = parse_grants(["GRANT DELETE ON *.* TO `u`@`%`",
                            "GRANT UPDATE (`email`), SELECT ON `crm`.`users` TO `u`@`%`"])
    privs = summary.privileges_on("crm")
    assert {"DELETE", "UPDATE", "SELECT"} <= privs


def test_all_privileges_expands() -> None:
    privs = parse_grants(["GRANT ALL PRIVILEGES ON `crm`.* TO `u`@`%`"]).privileges_on("crm")
    assert {"INSERT", "DROP", "ALTER", "CREATE", "SELECT"} <= privs


def test_check_source_readonly_passes_with_select_only() -> None:
    cfg = app_config()
    assert check_source_readonly(cfg, READONLY_GRANTS, "crm") == []


@pytest.mark.parametrize("grant", [
    "GRANT SELECT, INSERT ON `crm`.* TO `r`@`%`",
    "GRANT ALL PRIVILEGES ON *.* TO `r`@`%` WITH GRANT OPTION",
    "GRANT ALL ON `crm`.* TO `r`@`%`",
    "GRANT FILE ON *.* TO `r`@`%`",
    "GRANT SUPER ON *.* TO `r`@`%`",
    "GRANT UPDATE (`email`) ON `crm`.`users` TO `r`@`%`",
    "grant delete on `c%`.* to `r`@`%`",
])
def test_check_source_readonly_rejects_write_privileges(grant: str) -> None:
    cfg = app_config()
    with pytest.raises(SafetyError, match="write privileges on crm"):
        check_source_readonly(cfg, [*READONLY_GRANTS, grant], "crm")


def test_check_source_readonly_warns_when_not_required() -> None:
    data = minimal_config_dict()
    data["safety"]["require_readonly_source"] = False
    cfg = AppConfig.model_validate(data)
    warnings = check_source_readonly(cfg, ["GRANT INSERT ON `crm`.* TO `r`@`%`"], "crm")
    assert len(warnings) == 1
    assert "INSERT" in warnings[0]


def test_check_publish_privileges_reports_missing() -> None:
    assert check_publish_privileges(["GRANT ALL ON `crm_preprod`.* TO `w`@`%`"],
                                    "crm_preprod") == []
    missing = check_publish_privileges(["GRANT SELECT, INSERT ON `crm_preprod`.* TO `w`@`%`"],
                                       "crm_preprod")
    assert "DROP" in missing
    assert "SELECT" not in missing


# --------------------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------------------
def test_same_database_case_sensitivity() -> None:
    a, b = identity(SRC_UUID, 0), identity(SRC_UUID.upper(), 0)
    assert same_database(a, "crm", b, "crm")
    assert not same_database(a, "crm", b, "CRM")
    assert not same_database(a, "crm", identity(DEST_UUID), "crm")


@pytest.mark.parametrize("lctn", [1, 2])
def test_same_database_with_lower_case_table_names(lctn: int) -> None:
    assert same_database(identity(SRC_UUID, lctn), "crm", identity(SRC_UUID, lctn), "CRM")


def test_check_not_same_database() -> None:
    with pytest.raises(SafetyError, match="SAME database"):
        check_not_same_database(identity(SRC_UUID), "crm", identity(SRC_UUID), "crm")
    check_not_same_database(identity(SRC_UUID), "crm", identity(SRC_UUID), "crm_preprod")
    check_not_same_database(identity(SRC_UUID), "crm", identity(DEST_UUID), "crm")


def test_confirmation_token() -> None:
    assert confirmation_token("crm_preprod", identity(DEST_UUID)) == "crm_preprod@3e11fa47"


def test_expected_target_id() -> None:
    assert expected_target_id(app_config()) == "test-proj:crm_preprod"


# --------------------------------------------------------------------------------------
# destination allow list
# --------------------------------------------------------------------------------------
def test_destination_allowed_with_matching_uuid() -> None:
    check_destination_allowed(app_config(), identity(DEST_UUID.upper()), require_uuid=True)


def test_destination_host_comparison_is_case_insensitive() -> None:
    data = minimal_config_dict()
    data["destination"]["host"] = "DST-DB"
    check_destination_allowed(AppConfig.model_validate(data), None, require_uuid=True)


def test_destination_not_listed() -> None:
    data = minimal_config_dict()
    data["safety"]["allowed_destinations"][0]["port"] = 3307
    with pytest.raises(SafetyError, match="not listed"):
        check_destination_allowed(AppConfig.model_validate(data), None, require_uuid=False)


def test_destination_uuid_required_for_sync() -> None:
    data = minimal_config_dict()
    data["safety"]["allowed_destinations"][0]["server_uuid"] = ""
    cfg = AppConfig.model_validate(data)
    with pytest.raises(SafetyError, match=r"requires .*server_uuid"):
        check_destination_allowed(cfg, identity(DEST_UUID), require_uuid=True)
    check_destination_allowed(cfg, identity(DEST_UUID), require_uuid=False)


def test_destination_uuid_mismatch_mentions_dns_alias() -> None:
    with pytest.raises(SafetyError, match="DNS alias"):
        check_destination_allowed(app_config(), identity(SRC_UUID), require_uuid=True)


def test_destination_forbidden_uuid() -> None:
    data = minimal_config_dict()
    data["safety"]["forbidden_server_uuids"] = [DEST_UUID.upper()]
    with pytest.raises(SafetyError, match="forbidden_server_uuids"):
        check_destination_allowed(AppConfig.model_validate(data), identity(DEST_UUID),
                                  require_uuid=True)


@pytest.mark.parametrize("database", ["crm_prod", "production", "prod", "crm-live", "prd_crm",
                                      "mysql", "sys", "CRM_PROD"])
def test_deny_patterns(database: str) -> None:
    data = minimal_config_dict()
    data["destination"]["database"] = database
    data["safety"]["allowed_destinations"][0]["database"] = database
    cfg = AppConfig.model_validate(data)
    with pytest.raises(SafetyError, match="forbidden"):
        check_destination_allowed(cfg, identity(DEST_UUID), require_uuid=True)


@pytest.mark.parametrize("database", ["crm_preprod", "products", "reproduction", "mysql_copy",
                                      "delivery"])
def test_deny_patterns_do_not_overmatch(database: str) -> None:
    data = minimal_config_dict()
    data["destination"]["database"] = database
    check_destination_name(AppConfig.model_validate(data))


def test_no_destination() -> None:
    data = minimal_config_dict()
    del data["destination"]
    cfg = AppConfig.model_validate(data)
    with pytest.raises(SafetyError, match="no destination"):
        check_destination_allowed(cfg, None, require_uuid=False)


# --------------------------------------------------------------------------------------
# TLS policy
# --------------------------------------------------------------------------------------
def _conn(host: str, **tls: bool) -> MySQLConnection:
    return MySQLConnection(host=host, database="crm", username="u", tls=TLSConfig(**tls))


def test_tls_required_for_remote_host() -> None:
    problems = check_tls_policy(_conn("db.example.invalid"), "source")
    assert problems == ["source: remote host db.example.invalid without TLS "
                        "(set tls.enabled=true)"]


def test_tls_verify_disabled_reported() -> None:
    problems = check_tls_policy(_conn("10.1.2.3", enabled=True, verify=False), "destination")
    assert len(problems) == 1
    assert "verification disabled" in problems[0]


def test_tls_ok_when_enabled_and_verified() -> None:
    assert check_tls_policy(_conn("db.example.invalid", enabled=True), "source") == []


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.0.0.2", "::1",
                                  "host.docker.internal", "workspace-db", "demo-source"])
def test_local_hosts_exempt(host: str) -> None:
    assert is_local_host(host)
    assert check_tls_policy(_conn(host), "source") == []


@pytest.mark.parametrize("host", ["10.0.0.5", "192.168.1.20", "db.example.invalid",
                                  "8.8.8.8"])
def test_remote_hosts_not_local(host: str) -> None:
    assert not is_local_host(host)


@pytest.mark.parametrize("host", ["2001:db8::10", "fe80::1"])
def test_remote_ipv6_is_not_local(host: str) -> None:
    assert not is_local_host(host)

