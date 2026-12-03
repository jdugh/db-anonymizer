from __future__ import annotations

import pytest

from db_anonymizer.errors import SafetyError
from db_anonymizer.sql_filter import SqlStreamFilter, masked_lines, sanitize_tool_error


def _run(lines: list[bytes], **kwargs: bool) -> list[bytes]:
    return list(SqlStreamFilter(**kwargs).filter(lines))


# --------------------------------------------------------------------------------------
# data lines are never interpreted
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("line", [
    b"INSERT INTO `notes` VALUES (1,'CREATE TRIGGER t BEFORE INSERT ON x'),"
    b"(2,'DEFINER=`a`@`b`');\n",
    b"INSERT INTO `t` VALUES (1,'USE prod; GRANT ALL ON *.* TO x; DELIMITER ;;');\n",
    b"INSERT INTO `t` VALUES (1,'SET GLOBAL read_only=0'),(2,'LOAD DATA INFILE \\'/x\\'');\n",
    b"INSERT INTO `t` VALUES (1,'unbalanced \\' quote CREATE PROCEDURE p()');\n",
])
def test_insert_lines_pass_untouched(line: bytes) -> None:
    f = SqlStreamFilter()
    assert f.filter_line(line) is line
    assert f.stats.data_lines == 1
    assert f.stats.definers_removed == 0


# --------------------------------------------------------------------------------------
# views
# --------------------------------------------------------------------------------------
def test_view_definer_stripped_and_invoker_forced() -> None:
    line = b"/*!50013 DEFINER=`root`@`localhost` SQL SECURITY DEFINER */\n"
    f = SqlStreamFilter()
    out = f.filter_line(line)
    assert out is not None
    assert b"DEFINER=" not in out
    assert b"root" not in out
    assert b"SQL SECURITY INVOKER" in out
    assert b"SQL SECURITY DEFINER" not in out
    assert f.stats.definers_removed == 1


def test_view_definer_with_wildcard_host() -> None:
    out = _run([b"/*!50013 DEFINER=`app`@`%` SQL SECURITY DEFINER */\n"])
    assert out == [b"/*!50013 SQL SECURITY INVOKER */\n"]


def test_full_view_block_passes() -> None:
    lines = [
        b"/*!50001 DROP VIEW IF EXISTS `v_users`*/;\n",
        b"/*!50001 SET @saved_cs_client          = @@character_set_client */;\n",
        b"/*!50001 CREATE ALGORITHM=UNDEFINED */\n",
        b"/*!50013 DEFINER=`root`@`%` SQL SECURITY DEFINER */\n",
        b"/*!50001 VIEW `v_users` AS select `users`.`id` AS `id` from `users` */;\n",
    ]
    out = _run(lines)
    assert len(out) == 5
    assert not any(b"DEFINER" in ln for ln in out)


def test_views_disabled_by_policy() -> None:
    with pytest.raises(SafetyError, match="views are disabled"):
        _run([b"/*!50013 DEFINER=`root`@`%` SQL SECURITY DEFINER VIEW */\n"], allow_views=False)


def test_unrecognized_definer_aborts() -> None:
    with pytest.raises(SafetyError, match="unrecognized DEFINER"):
        _run([b"/*!50013 DEFINER = CURRENT_USER SQL SECURITY DEFINER */\n"])


# --------------------------------------------------------------------------------------
# forbidden statements
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("line", [
    b"/*!50003 CREATE*/ /*!50017 DEFINER=`a`@`b`*/ /*!50003 TRIGGER t BEFORE INSERT ON `x` "
    b"FOR EACH ROW SET NEW.a=1 */;;\n",
    b"/*!50003 TRIGGER `trg` AFTER UPDATE ON `users` FOR EACH ROW */\n",
    b"CREATE DEFINER=`a`@`b` PROCEDURE `p`()\n",
    b"CREATE FUNCTION f() RETURNS INT RETURN 1;\n",
    b"/*!50106 CREATE*/ /*!50117 DEFINER=`a`@`%`*/ /*!50106 EVENT `e` ON SCHEDULE EVERY 1 DAY "
    b"DO DELETE FROM x */ ;;\n",
    b"CREATE DATABASE /*!32312 IF NOT EXISTS*/ `prod` ;\n",
    b"DELIMITER ;;\n",
    b"SET GLOBAL read_only = 0;\n",
    b"SET @@GLOBAL.event_scheduler = ON;\n",
    b"/*!40101 SET GLOBAL sql_mode='' */;\n",
    b"GRANT ALL PRIVILEGES ON *.* TO `x`@`%`;\n",
    b"LOAD DATA LOCAL INFILE '/etc/passwd' INTO TABLE `t`;\n",
    b"SELECT * FROM `t` INTO OUTFILE '/tmp/x';\n",
    b") ENGINE=FEDERATED DEFAULT CHARSET=utf8mb4 CONNECTION='mysql://u:p@prod:3306/crm/users';\n",
    b"CREATE USER `x`@`%` IDENTIFIED BY 'y';\n",
    b"INSTALL PLUGIN x SONAME 'x.so';\n",
    b"SET PERSIST read_only = 0;\n",
], ids=["versioned-trigger", "trigger-part", "procedure", "function", "event", "database",
        "delimiter", "set-global", "set-@@global", "versioned-set-global", "grant", "load-data",
        "outfile", "federated", "create-user", "plugin", "persist"])
def test_forbidden_statements(line: bytes) -> None:
    with pytest.raises(SafetyError, match="dump line 1"):
        SqlStreamFilter().filter_line(line)


@pytest.mark.parametrize("line", [b"USE `crm_prod`;\n", b"  use crm;\n",
                                  b"/*!40000 USE `x`*/;\n"])
def test_use_statement_blocked(line: bytes) -> None:
    with pytest.raises(SafetyError, match="'USE' statement"):
        SqlStreamFilter().filter_line(line)


def test_error_reports_line_number_without_content() -> None:
    f = SqlStreamFilter()
    f.filter_line(b"-- header\n")
    with pytest.raises(SafetyError) as exc_info:
        f.filter_line(b"GRANT SELECT ON `secret_db`.* TO `jane.doe`@`%`;\n")
    assert "dump line 2" in str(exc_info.value)
    assert "jane.doe" not in str(exc_info.value)


# --------------------------------------------------------------------------------------
# no false positives on identifiers / comments / literals
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("line", [
    b"  `grant_amount` decimal(10,2) DEFAULT NULL,\n",
    b"  `event` varchar(50) NOT NULL,\n",
    b"  `trigger` varchar(50) DEFAULT 'CREATE TRIGGER',\n",
    b"  `note` text COMMENT 'use this for the database user',\n",
    b"  `kind` enum('function','procedure','event') NOT NULL,\n",
    b"CREATE TABLE `users` (\n",
    b"  PRIMARY KEY (`id`),\n",
    b"  CONSTRAINT `fk_x` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE\n",
    b") ENGINE=InnoDB AUTO_INCREMENT=5 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;\n",
    b"/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;\n",
    b"/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */;\n",
    b"/*!40103 SET TIME_ZONE='+00:00' */;\n",
    b"LOCK TABLES `users` WRITE;\n",
    b"/*!40000 ALTER TABLE `users` DISABLE KEYS */;\n",
    b"UNLOCK TABLES;\n",
    b"DROP TABLE IF EXISTS `users`;\n",
    b"SET @MYSQLDUMP_TEMP_LOG_BIN = @@SESSION.SQL_LOG_BIN;\n",
    b"insert into `t` values (1);\n",  # not a data prefix: inspected, nothing forbidden
], ids=lambda b: b.decode()[:30])
def test_safe_lines_pass(line: bytes) -> None:
    assert SqlStreamFilter().filter_line(line) == line


@pytest.mark.parametrize("line", [
    b"-- MySQL dump 10.13  Distrib 8.4.3, for Linux (x86_64)\n",
    b"-- Host: demo-source    Database: crm  CREATE TRIGGER GRANT USE\n",
    b"--\n",
    b"\n",
])
def test_comment_and_blank_lines_pass(line: bytes) -> None:
    assert SqlStreamFilter().filter_line(line) == line


@pytest.mark.parametrize("line", [
    b"SET @@GLOBAL.GTID_PURGED=/*!80000 '+'*/ '3e11fa47-71ca-11e1-9e33-c80aa9429562:1-5';\n",
    b"SET @@SESSION.SQL_LOG_BIN= 0;\n",
    b"SET @@SESSION.SQL_LOG_BIN = @MYSQLDUMP_TEMP_LOG_BIN;\n",
    b"/*!50604 SET @@GLOBAL.GTID_PURGED='uuid:1-2'*/;\n",
])
def test_replication_lines_dropped(line: bytes) -> None:
    f = SqlStreamFilter()
    assert f.filter_line(line) is None
    assert f.stats.dropped_lines == 1
    assert _run([line]) == []


def test_stats_counters() -> None:
    f = SqlStreamFilter()
    out = list(f.filter([b"-- c\n", b"INSERT INTO `t` VALUES (1);\n",
                         b"SET @@SESSION.SQL_LOG_BIN= 0;\n",
                         b"/*!50013 DEFINER=`a`@`b` SQL SECURITY DEFINER */\n"]))
    assert len(out) == 3
    assert (f.stats.lines, f.stats.data_lines, f.stats.dropped_lines,
            f.stats.definers_removed) == (4, 1, 1, 1)


# --------------------------------------------------------------------------------------
# error sanitizing
# --------------------------------------------------------------------------------------
def test_sanitize_masks_duplicate_entry() -> None:
    msg = sanitize_tool_error(
        b"mysql: [Warning] Using a password on the command line interface can be insecure.\n"
        b"ERROR 1062 (23000) at line 45: Duplicate entry 'jane@x.fr' for key 'users.email'\n")
    assert "jane@x.fr" not in msg
    assert msg.startswith("MySQL error 1062: ")
    assert "Duplicate entry '***'" in msg
    assert "Using a password" not in msg


def test_sanitize_strips_ansi_and_long_numbers() -> None:
    msg = sanitize_tool_error("\x1b[31mERROR 1406 (22001): Data too long for column 'phone' "
                              "at row 1234567\x1b[0m")
    assert "\x1b" not in msg
    assert "1234567" not in msg
    assert msg.startswith("MySQL error 1406")


def test_sanitize_picks_last_python_exception_line() -> None:
    stderr = (
        "Traceback (most recent call last):\n"
        '  File "x.py", line 3, in <module>\n'
        "    run('jane@x.fr')\n"
        "ValueError: first problem\n"
        "During handling of the above exception, another exception occurred:\n"
        "pymysql.err.IntegrityError: (1062, \"Duplicate entry 'jane@x.fr' for key 'email'\")\n"
    )
    msg = sanitize_tool_error(stderr)
    assert msg.startswith("pymysql.err.IntegrityError")
    assert "jane@x.fr" not in msg


def test_sanitize_prefers_first_mysql_error() -> None:
    msg = sanitize_tool_error("ERROR 1146 (42S02): Table 'crm.a' doesn't exist\n"
                              "ERROR 2013 (HY000): Lost connection\n")
    assert msg.startswith("MySQL error 1146: ")


def test_sanitize_empty_and_truncation() -> None:
    assert sanitize_tool_error(b"") == "no diagnostic output"
    assert sanitize_tool_error("   \n\n") == "no diagnostic output"
    assert len(sanitize_tool_error("error " + "x" * 1000, limit=50)) == 50


def test_sanitize_masks_value_containing_apostrophe() -> None:
    msg = sanitize_tool_error("ERROR 1062 (23000) at line 4: Duplicate entry "
                              "'o'brien@example.fr' for key 'users.email'")
    assert "brien" not in msg


def test_masked_lines() -> None:
    lines = masked_lines(b"\x1b[1mline 'secret-a'\x1b[0m\n\nother \"secret-b\"\n" +
                         b"x" * 400 + b"\n")
    assert lines[0] == "line '***'"
    assert lines[1] == "other '***'"
    assert len(lines[2]) == 300
    assert masked_lines("\n".join(f"l{i}" for i in range(100)), limit=5) == [
        "l95", "l96", "l97", "l98", "l99"]
