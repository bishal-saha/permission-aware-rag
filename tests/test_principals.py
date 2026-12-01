import pytest
from hypothesis import given
from hypothesis import strategies as st

from permission_aware_rag.principals import (
    InvalidPrincipal,
    Principal,
    PrincipalKind,
    domain,
    email_domain,
    group,
    public,
    repo_team,
    user,
)


@pytest.mark.parametrize(
    ("principal", "text"),
    [
        (user("Alice@Kestrel.Example"), "user:alice@kestrel.example"),
        (group("gdrive", "eng@kestrel.example"), "group:gdrive:eng@kestrel.example"),
        (group("confluence", "a1b2-c3"), "group:confluence:a1b2-c3"),
        (domain("Kestrel.Example"), "domain:kestrel.example"),
        (public("github"), "public:github"),
        (repo_team("kestrel", "platform"), "repo-team:kestrel/platform"),
    ],
)
def test_examples_format_and_parse_back(principal: Principal, text: str) -> None:
    assert str(principal) == text
    assert Principal.parse(text) == principal


@pytest.mark.parametrize(
    "text",
    [
        "alice@kestrel.example",  # no kind
        "role:admin",  # unknown kind
        "user:",  # empty
        "user:Alice@kestrel.example",  # not lower-cased
        "user:alice",  # not an email
        "user:alice@localhost",  # domain without a dot
        "user:al ice@kestrel.example",  # whitespace
        "user:a@kestrel.example\nuser:ceo@kestrel.example",  # smuggled second principal
        "group:gdrive",  # no id
        "group:GDrive:eng",  # bad source name
        "group:gdrive:eng\x00",  # control character
        "domain:kestrel",  # not a domain
        "public:",  # empty
        "public:Drive",  # bad source name
        "repo-team:kestrel",  # no team
        "repo-team:kestrel/a/b",  # too many parts
        "group:gdrive:" + "x" * 600,  # too long
    ],
)
def test_rejects_malformed_principals(text: str) -> None:
    with pytest.raises(InvalidPrincipal):
        Principal.parse(text)


def test_email_domain() -> None:
    assert email_domain("Bob@Finance.Kestrel.Example") == "finance.kestrel.example"


def test_c1_control_characters_are_rejected() -> None:
    with pytest.raises(InvalidPrincipal):
        group("gdrive", "eng\x85")  # NEL, a newline in some readers


group_ids = st.text(
    alphabet=st.characters(min_codepoint=0x20, blacklist_categories=("Cs", "Cc")),
    min_size=1,
    max_size=40,
).filter(lambda s: s == s.strip())  # edge whitespace is rejected by design
sources = st.from_regex(r"\A[a-z][a-z0-9_-]{0,10}\Z")


@given(sources, group_ids)
def test_group_round_trip(source: str, group_id: str) -> None:
    p = group(source, group_id)
    parsed = Principal.parse(str(p))
    assert parsed == p
    assert parsed.kind is PrincipalKind.GROUP
    assert "\n" not in str(p)
