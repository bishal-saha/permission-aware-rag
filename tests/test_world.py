"""The synthetic org: deterministic, the requested size, every rule planted."""

import random

import pytest

from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.world import NOW, World, kestrel_world


def fingerprint(w: World) -> list[tuple[str, str, str, Access]]:
    return [
        (email, src, doc, oracle.can_read(email, doc))
        for email in w.emails()
        for src, oracle in w.oracles().items()
        for doc in oracle.document_ids()
    ]


def acls(w: World) -> list[object]:
    return [
        (c.source, d.external_id, c.fetch_acl(d.external_id))
        for c in w.connectors()
        for d in c.list_documents()
    ]


def test_same_seed_same_world() -> None:
    a, b = kestrel_world(7, people=12, documents=60), kestrel_world(7, people=12, documents=60)
    assert fingerprint(a) == fingerprint(b)
    assert acls(a) == acls(b)


def test_different_seed_different_world() -> None:
    a, b = kestrel_world(7, people=12, documents=60), kestrel_world(8, people=12, documents=60)
    assert fingerprint(a) != fingerprint(b)


@pytest.mark.parametrize(("people", "documents"), [(50, 2000), (8, 30), (6, 24)])
def test_requested_size_and_split(people: int, documents: int) -> None:
    w = kestrel_world(3, people=people, documents=documents)
    assert len(w.people) == people
    assert len(set(w.emails())) == people
    assert w.documents() == documents
    assert len(w.drive.document_ids()) == round(documents * 0.5)
    assert len(w.confluence.document_ids()) == round(documents * 0.3)


def test_contractors_live_at_another_domain() -> None:
    w = kestrel_world(3)
    contractors = [p for p in w.people if p.team == "contractor"]
    assert contractors
    assert all(p.email.endswith("@contractor.example") for p in contractors)
    assert all(p.email.endswith("@kestrel.example") for p in w.people if p.team != "contractor")


def test_too_small_is_refused() -> None:
    with pytest.raises(ValueError):
        kestrel_world(1, people=5)
    with pytest.raises(ValueError):
        kestrel_world(1, documents=10)


@pytest.mark.parametrize(("people", "documents"), [(50, 2000), (8, 30)])
def test_every_rule_is_planted(people: int, documents: int) -> None:
    w = kestrel_world(5, people=people, documents=documents)
    d, c, gh = w.drive, w.confluence, w.github
    perms = [p for i in d.items.values() for p in i.permissions]
    assert any(i.inherited_permissions_disabled for i in d.items.values())
    assert any(p.view == "metadata" for p in perms)
    assert any(p.expires_at and p.expires_at > NOW for p in perms)
    assert any(p.expires_at and p.expires_at <= NOW for p in perms)
    assert any(p.type == "domain" and not p.allow_discovery for p in perms)
    assert any(p.type == "anyone" and p.allow_discovery for p in perms)
    assert any(p.type == "anyone" and not p.allow_discovery for p in perms)
    assert any(m in d.groups for members in d.groups.values() for m in members)  # nested
    assert any(p.type == "user" and "@contractor." in (p.target or "") for p in perms)

    def restricted_ancestors(page_id: str) -> int:
        n, node = 0, c.pages[page_id].parent
        while node is not None:
            n += c.pages[node].view is not None
            node = c.pages[node].parent
        return n

    assert any(p.view is None and restricted_ancestors(p.id) for p in c.pages.values())
    assert any(restricted_ancestors(p.id) >= 2 for p in c.pages.values())
    assert any(p.edit is not None for p in c.pages.values())
    assert any(not a.email_visible for a in c.accounts.values())

    assert any(t.parent for t in gh.teams.values())
    assert any(r.visibility == "public" for r in gh.repos.values())
    assert any(r.collaborators for r in gh.repos.values())
    assert any(not a.verified for a in gh.accounts.values())
    assert gh.owners

    answers = {a for *_, a in fingerprint(w)}
    assert answers == set(Access)  # READ, NONE, LINK_ONLY and UNVERIFIED_IDENTITY all occur


def test_mutations_keep_the_world_usable() -> None:
    w = kestrel_world(9, people=8, documents=30)
    rng = random.Random(9)
    for _ in range(300):
        w.mutate(rng)
        fingerprint(w)  # the oracles still answer
        acls(w)  # the connectors still map


def test_content_follows_where_a_document_lives() -> None:
    from permission_aware_rag.connectors.fake.world import TOPICS

    w = kestrel_world(7)
    finance = {s.split("{")[0][:25] for _, s in TOPICS["finance"]}
    folder = next(f for f in w.drive.folders() if w.drive.items[f].name == "Finance")
    in_finance = [i for i in w.drive.files() if w.drive.items[i].parent == folder]
    assert in_finance
    for file_id in in_finance:
        assert any(start in w.drive.items[file_id].content for start in finance)
    fin_pages = [p for p in w.confluence.pages.values() if p.space == "FIN"]
    assert all(any(start in p.content for start in finance) for p in fin_pages)
