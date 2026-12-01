"""Principal ids: who a permission is granted to.

Every source permission is mapped to one of five kinds of principal, written as a string:

    user:<email>               a person, by verified email (lower-cased)
    group:<source>:<id>        a group inside one source (Drive group, Confluence group, ...)
    domain:<domain>            everyone with an email address at that domain
    public:<source>            everyone who may use this deployment, for one source
    repo-team:<org>/<team>     a GitHub team

The strings are stored on every chunk (`acl_principals`) and passed to Postgres in a setting
(`parag.principals`) separated by newlines. So a principal must never contain a control
character: one smuggled newline would turn one principal into two.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

# \A and \Z, not ^ and $: in Python, $ also matches just before a trailing newline.
SOURCE_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,31}\Z")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN_RE = re.compile(rf"\A{_LABEL}(?:\.{_LABEL})+\Z")
MAX_LENGTH = 512


class InvalidPrincipal(ValueError):
    """A string that is not a well-formed principal id."""


class PrincipalKind(StrEnum):
    USER = "user"
    GROUP = "group"
    DOMAIN = "domain"
    PUBLIC = "public"
    REPO_TEAM = "repo-team"


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) < 0xA0 for ch in text)


@dataclass(frozen=True, slots=True)
class Principal:
    kind: PrincipalKind
    value: str

    def __post_init__(self) -> None:
        _validate(self.kind, self.value)

    def __str__(self) -> str:
        return f"{self.kind}:{self.value}"

    @classmethod
    def parse(cls, text: str) -> "Principal":
        kind_text, sep, value = text.partition(":")
        if not sep:
            raise InvalidPrincipal(f"no kind prefix: {text!r}")
        try:
            kind = PrincipalKind(kind_text)
        except ValueError:
            raise InvalidPrincipal(f"unknown principal kind: {kind_text!r}") from None
        return cls(kind, value)


def _validate(kind: PrincipalKind, value: str) -> None:
    if not value:
        raise InvalidPrincipal(f"empty {kind} principal")
    if len(value) > MAX_LENGTH:
        raise InvalidPrincipal(f"{kind} principal longer than {MAX_LENGTH} characters")
    if _has_control_chars(value):
        raise InvalidPrincipal(f"control character in {kind} principal")
    if value != value.strip():
        raise InvalidPrincipal(f"leading or trailing whitespace in {kind} principal")
    match kind:
        case PrincipalKind.USER:
            local, at, domain = value.rpartition("@")
            if not at or not local or value != value.lower() or not DOMAIN_RE.match(domain):
                raise InvalidPrincipal(f"not a lower-case email address: {value!r}")
            if any(ch.isspace() for ch in value):
                raise InvalidPrincipal(f"whitespace in email: {value!r}")
        case PrincipalKind.GROUP:
            source, sep, group_id = value.partition(":")
            if (
                not sep
                or not SOURCE_RE.match(source)
                or group_id != group_id.strip()
                or not group_id
            ):
                raise InvalidPrincipal(f"group must be <source>:<id>: {value!r}")
        case PrincipalKind.DOMAIN:
            if not DOMAIN_RE.match(value):
                raise InvalidPrincipal(f"not a lower-case domain: {value!r}")
        case PrincipalKind.PUBLIC:
            if not SOURCE_RE.match(value):
                raise InvalidPrincipal(f"not a source name: {value!r}")
        case PrincipalKind.REPO_TEAM:
            org, sep, team = value.partition("/")
            parts = (org, team)
            if not sep or "/" in team or any(not p or p != p.strip() for p in parts):
                raise InvalidPrincipal(f"repo-team must be <org>/<team>: {value!r}")


def user(email: str) -> Principal:
    """The principal for a person. Emails are compared lower-cased."""
    return Principal(PrincipalKind.USER, email.strip().lower())


def group(source: str, group_id: str) -> Principal:
    return Principal(PrincipalKind.GROUP, f"{source}:{group_id}")


def domain(name: str) -> Principal:
    return Principal(PrincipalKind.DOMAIN, name.strip().lower())


def public(source: str) -> Principal:
    return Principal(PrincipalKind.PUBLIC, source)


def repo_team(org: str, team: str) -> Principal:
    return Principal(PrincipalKind.REPO_TEAM, f"{org}/{team}")


def email_domain(email: str) -> str:
    """The domain part of a (valid) user email."""
    return user(email).value.rpartition("@")[2]
