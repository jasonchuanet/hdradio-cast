"""Project-specific exceptions."""


class HDCastError(Exception):
    """Base class for expected, user-facing errors."""


class ConfigurationError(HDCastError):
    """The requested pipeline configuration is invalid."""


class DependencyError(HDCastError):
    """A required external program is unavailable."""


class PipelineError(HDCastError):
    """A decoder or transport process failed."""

