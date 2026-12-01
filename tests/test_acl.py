import pytest
from hypothesis import given
from hypothesis import strategies as st

from permission_aware_rag.acl import acl_digest, normalise_acl
from permission_aware_rag.principals import InvalidPrincipal

ACL = ["group:gdrive:eng@kestrel.example", "user:alice@kestrel.example", "public:github"]


def test_normalise_sorts_and_deduplicates() -> None:
    assert normalise_acl([*ACL, ACL[0]]) == tuple(sorted(ACL))


@given(st.permutations(ACL))
def test_digest_does_not_depend_on_order(order: list[str]) -> None:
    assert acl_digest(order) == acl_digest(ACL)


def test_digest_ignores_duplicates() -> None:
    assert acl_digest([*ACL, *ACL]) == acl_digest(ACL)


def test_digest_format() -> None:
    digest = acl_digest(ACL)
    assert digest.startswith("sha256:")
    assert len(digest) == len("sha256:") + 64


def test_empty_acl_is_a_real_state_with_its_own_digest() -> None:
    assert acl_digest([]) != acl_digest(["user:a@x.example"])
    assert acl_digest([]) == acl_digest(())


def test_invalid_principal_is_rejected() -> None:
    with pytest.raises(InvalidPrincipal):
        acl_digest(["user:Alice@X.example"])  # not lower-cased
    with pytest.raises(InvalidPrincipal):
        normalise_acl(["user:a@x.example\ngroup:gdrive:all"])


def test_content_digest_covers_type_and_chunker_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from permission_aware_rag.acl import content_digest
    from permission_aware_rag.ingest import chunk

    base = content_digest("<p>x</p>", "text/html")
    assert content_digest("<p>x</p>", "text/plain") != base
    monkeypatch.setattr(chunk, "CHUNKER_VERSION", "c-test")
    assert content_digest("<p>x</p>", "text/html") != base
