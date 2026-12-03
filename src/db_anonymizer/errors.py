"""Exception hierarchy mapped to explicit process exit codes.

Every error raised intentionally by the tool derives from ``AnonymizerError`` and carries an
exit code, so that the CLI and the scheduler can distinguish "nothing happened" from
"the destination was restored" from "manual intervention required".

Error messages MUST NOT contain data values coming from databases.
"""

from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    UNEXPECTED = 1
    CONFIG = 2
    SAFETY = 3
    VALIDATION = 4
    LOCKED = 5
    PUBLISH_ROLLED_BACK = 6
    PUBLISH_RESTORE_FAILED = 7
    INTERRUPTED = 130


class AnonymizerError(Exception):
    """Base class of all expected failures."""

    exit_code: ExitCode = ExitCode.UNEXPECTED


class ConfigError(AnonymizerError):
    """Invalid or inconsistent configuration / strategy file / CLI usage."""

    exit_code = ExitCode.CONFIG


class SafetyError(AnonymizerError):
    """A safety check refused to continue (same database, unauthorized target, ...)."""

    exit_code = ExitCode.SAFETY


class CoverageError(SafetyError):
    """Some tables or columns have no explicit anonymization policy (strict mode)."""


class ValidationFailed(AnonymizerError):
    """Blocking data validation failed: nothing has been published."""

    exit_code = ExitCode.VALIDATION


class LockBusyError(AnonymizerError):
    exit_code = ExitCode.LOCKED


class ExternalToolError(AnonymizerError):
    """mysql / mysqldump / pynonymizer returned an error."""


class PublishRolledBack(AnonymizerError):
    """Publication failed; the destination was restored from its backup."""

    exit_code = ExitCode.PUBLISH_ROLLED_BACK


class PublishRestoreFailed(AnonymizerError):
    """Publication failed AND the automatic restore failed: manual action required."""

    exit_code = ExitCode.PUBLISH_RESTORE_FAILED


class Interrupted(AnonymizerError):
    exit_code = ExitCode.INTERRUPTED
