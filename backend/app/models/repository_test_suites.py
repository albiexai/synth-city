"""Configuration of test suites scoped to one GitHub repository."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


TestDetector = Literal[
    "pytest", "unittest", "javascript", "playwright", "google_test", "catch2",
    "check", "go", "rust", "junit", "xunit", "regex",
]
_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
_Glob = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
MAX_SOURCE_REGEX_LENGTH = 160
# An atom consumes one character. Parentheses, alternation and assertions are
# excluded. Backslash escapes outside a class are limited to one-character atoms.
_ATOM = re.compile(r"\\[dDsSwW.^$*+?()[\]{}|\\-]|\[(?:\\[^\r\n]|[^\]\\\r\n])+\]|[^*+?(){}|\\\[\]$^\r\n]")


def compile_source_regex(pattern: str) -> re.Pattern[str]:
    """Compile the supported dialect for matching one source line at a time."""
    message = (
        "Use a regex of at most 160 characters starting with ^. "
        "Use literals, character classes, and at most one *, + or ?. "
        "An ending $ is optional."
    )
    if not 2 <= len(pattern) <= MAX_SOURCE_REGEX_LENGTH or not pattern.startswith("^"):
        raise ValueError(message)
    offset = 1
    repeated = False
    while offset < len(pattern):
        if pattern[offset:] == "$":
            break
        atom = _ATOM.match(pattern, offset)
        if atom is None:
            raise ValueError(message)
        offset = atom.end()
        if offset < len(pattern) and pattern[offset] in "*+?":
            if repeated:
                raise ValueError(message)
            repeated = True
            offset += 1
    try:
        compiled = re.compile(pattern)
    except re.error:
        raise ValueError(message) from None
    if compiled.match(""):
        raise ValueError("A source regex must consume at least one character.")
    return compiled


class RepositoryTestSuite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: _Name
    workflow: _Name
    job: _Name
    report_glob: _Glob | None = None
    artifact_glob: _Glob | None = None
    source_globs: list[_Glob] = Field(default_factory=list, max_length=16)
    detector: TestDetector | None = None
    source_regex: str | None = Field(default=None, max_length=MAX_SOURCE_REGEX_LENGTH)

    @field_validator("report_glob", "artifact_glob", "source_globs")
    @classmethod
    def relative_globs(cls, value):
        globs = value if isinstance(value, list) else [value]
        for glob in globs:
            if glob is not None and (
                any(part in {"", ".", ".."} for part in glob.split("/"))
                or "\\" in glob or ":" in glob or any(ord(char) < 32 for char in glob)
            ):
                raise ValueError("Use relative globs without path traversal.")
        return value

    @model_validator(mode="after")
    def consistent_options(self):
        if self.artifact_glob and not self.report_glob:
            raise ValueError("An artifact glob requires a report file glob.")
        if (self.detector == "regex") != (self.source_regex is not None):
            raise ValueError("A source regex is required exactly when the custom detector is selected.")
        if self.source_regex is not None:
            compile_source_regex(self.source_regex)
        return self


def _unique_names(suites: list[RepositoryTestSuite]) -> list[RepositoryTestSuite]:
    if len({suite.name.casefold() for suite in suites}) != len(suites):
        raise ValueError("Suite names must be unique within the repository.")
    return suites


RepositoryTestSuites = Annotated[
    list[RepositoryTestSuite], Field(max_length=32), AfterValidator(_unique_names)
]
