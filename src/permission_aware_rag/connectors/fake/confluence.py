"""A fake Confluence Cloud: spaces, page trees, view and edit restrictions, flat groups.

Native rules modelled (design §11.2 item 5):
- a space grants read ("view space") to accounts and groups;
- a page may carry a VIEW restriction (a set of accounts and groups) and an EDIT restriction;
- an account can read a page when it can view the space AND, for every page from the page up to the
  space root that has a view restriction, it is in that restriction (directly or through a group);
- edit restrictions never limit viewing;
- groups are flat (Confluence groups do not nest);
- an account's email may be hidden by its privacy settings: parag then cannot tie it to a person.

Not modelled, so never granted: anonymous access, space admins reading restricted pages, RBAC
"content roles" (detected and refused by the real connector, phase 7).

Changes (v1 polls, like CQL `lastmodified > cursor`): only page edits, renames and new pages are
reported. Restrictions, space permissions, moves and deletions are not (the reconcile finds them);
groups and hidden emails reach parag through the identity poll.
"""

import random
from dataclasses import dataclass, field
from typing import Literal

from permission_aware_rag.connectors.base import (
    Acl,
    Change,
    ChangeBatch,
    DocumentGone,
    DocumentMeta,
    IdentityLink,
    PrincipalSnapshot,
)
from permission_aware_rag.connectors.base import ChangeKind as Kind
from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.feed import Catch, ChangeLog, batch, version_of

SOURCE = "confluence"
Ref = tuple[Literal["account", "group"], str]


@dataclass(slots=True)
class Account:
    id: str
    email: str  # the person's real email (the fake knows; the API may not show it)
    email_visible: bool = True


@dataclass(slots=True)
class Page:
    id: str
    space: str
    parent: str | None
    title: str
    content: str
    view: frozenset[Ref] | None = None
    edit: frozenset[Ref] | None = None


@dataclass(slots=True)
class Space:
    key: str
    read: set[Ref] = field(default_factory=set)


class FakeConfluence:
    def __init__(self) -> None:
        self.accounts: dict[str, Account] = {}
        self.groups: dict[str, set[str]] = {}  # name -> account ids
        self.spaces: dict[str, Space] = {}
        self.pages: dict[str, Page] = {}
        self._ids = 0
        self.log = ChangeLog()

    # ---- building -------------------------------------------------------------------------

    def _next(self, prefix: str) -> str:
        self._ids += 1
        return f"{prefix}{self._ids}"

    def add_account(self, email: str, *, email_visible: bool = True) -> str:
        account_id = self._next("acc-")
        self.accounts[account_id] = Account(account_id, email, email_visible)
        return account_id

    def add_group(self, name: str, account_ids: list[str] | tuple[str, ...] = ()) -> None:
        self.groups.setdefault(name, set()).update(account_ids)

    def add_space(self, key: str) -> None:
        self.spaces[key] = Space(key)

    def grant_space(self, key: str, ref: Ref) -> None:
        self.spaces[key].read.add(ref)

    def revoke_space(self, key: str, ref: Ref) -> None:
        self.spaces[key].read.discard(ref)

    def add_page(self, space: str, title: str, content: str, parent: str | None = None) -> str:
        page_id = self._next("pg-")
        self.pages[page_id] = Page(page_id, space, parent, title, content)
        self.log.record(Kind.DOCUMENT, page_id)
        return page_id

    def edit(self, page_id: str, content: str) -> None:
        self.pages[page_id].content = content
        self.log.record(Kind.DOCUMENT, page_id)

    def rename(self, page_id: str, title: str) -> None:
        self.pages[page_id].title = title
        self.log.record(Kind.DOCUMENT, page_id)

    def set_view_restriction(self, page_id: str, refs: set[Ref] | None) -> None:
        self.pages[page_id].view = None if refs is None else frozenset(refs)

    def set_edit_restriction(self, page_id: str, refs: set[Ref] | None) -> None:
        self.pages[page_id].edit = None if refs is None else frozenset(refs)

    def move(self, page_id: str, new_parent: str | None) -> None:
        if new_parent is not None:
            if self.pages[new_parent].space != self.pages[page_id].space:
                raise ValueError("pages move within their space")
            if new_parent == page_id or page_id in self._chain(new_parent):
                raise ValueError("cannot move a page under itself")
        self.pages[page_id].parent = new_parent

    def delete(self, page_id: str) -> None:
        for child in [p.id for p in self.pages.values() if p.parent == page_id]:
            self.delete(child)
        self.pages.pop(page_id, None)

    def _chain(self, page_id: str) -> list[str]:
        """The page and its ancestors, page first."""
        chain = []
        current: str | None = page_id
        while current is not None:
            chain.append(current)
            current = self.pages[current].parent
        return chain

    def document_ids(self) -> list[str]:
        return sorted(self.pages)

    # ---- the oracle: one person, native rules -------------------------------------------------

    def _account_matches(self, account_id: str, refs: frozenset[Ref] | set[Ref]) -> bool:
        for kind, value in refs:
            if kind == "account" and value == account_id:
                return True
            if kind == "group" and account_id in self.groups.get(value, ()):
                return True
        return False

    def _account_can_view(self, account_id: str, page: Page) -> bool:
        if not self._account_matches(account_id, self.spaces[page.space].read):
            return False
        node: Page | None = page
        while node is not None:
            if node.view is not None and not self._account_matches(account_id, node.view):
                return False
            node = self.pages[node.parent] if node.parent is not None else None
        return True

    def can_read(self, email: str, page_id: str) -> Access:
        page = self.pages.get(page_id)
        if page is None:
            return Access.NONE
        result = Access.NONE
        for account in self.accounts.values():
            if account.email != email or not self._account_can_view(account.id, page):
                continue
            if account.email_visible:
                return Access.READ
            result = Access.UNVERIFIED_IDENTITY
        return result

    # ---- random native changes -------------------------------------------------------------

    def _random_ref(self, rng: random.Random) -> Ref | None:
        options: list[Ref] = [("account", a) for a in sorted(self.accounts)]
        options += [("group", g) for g in sorted(self.groups)]
        return rng.choice(options) if options else None

    # What catches each of mutate's choices (see feed.Catch).
    CATCHES: tuple[Catch, ...] = (
        "reconcile", "reconcile", "reconcile", "reconcile", "reconcile", "identity", "reconcile",
        "changes", "reconcile", "identity", "changes", "changes",
    )  # fmt: skip

    def mutate(self, rng: random.Random) -> str:
        return self.mutate_caught(rng)[0]

    def mutate_caught(self, rng: random.Random, choice: int | None = None) -> tuple[str, Catch]:
        """One random native change: its description and what catches it. `choice` picks the
        kind of change (modulo the number of kinds); by default `rng` does."""
        choice = rng.randrange(len(self.CATCHES)) if choice is None else choice % len(self.CATCHES)
        description = self._mutate(choice, rng)
        return description, ("none" if description == "noop" else self.CATCHES[choice])

    def _mutate(self, choice: int, rng: random.Random) -> str:
        pages = sorted(self.pages)
        spaces = sorted(self.spaces)
        groups = sorted(self.groups)
        if choice == 0 and spaces and (ref := self._random_ref(rng)):
            key = rng.choice(spaces)
            self.grant_space(key, ref)
            return f"confluence: grant {ref} on space {key}"
        if choice == 1 and spaces:
            key = rng.choice(spaces)
            if self.spaces[key].read:
                ref = rng.choice(sorted(self.spaces[key].read))
                self.revoke_space(key, ref)
                return f"confluence: revoke {ref} on space {key}"
        if choice in (2, 3) and pages:
            page = rng.choice(pages)
            if choice == 3 or rng.random() < 0.3:
                self.set_view_restriction(page, None)
                return f"confluence: clear view restriction on {page}"
            refs = {r for _ in range(rng.randrange(1, 4)) if (r := self._random_ref(rng))}
            self.set_view_restriction(page, refs)
            return f"confluence: view restriction on {page} = {sorted(refs)}"
        if choice == 4 and pages and (ref := self._random_ref(rng)):
            page = rng.choice(pages)
            self.set_edit_restriction(page, {ref})
            return f"confluence: edit restriction on {page} = {ref}"
        if choice == 5 and groups and self.accounts:
            group = rng.choice(groups)
            account = rng.choice(sorted(self.accounts))
            if account in self.groups[group]:
                self.groups[group].discard(account)
                return f"confluence: remove {account} from {group}"
            self.groups[group].add(account)
            return f"confluence: add {account} to {group}"
        if choice == 6 and pages:
            page = rng.choice(pages)
            space = self.pages[page].space
            targets = [
                p
                for p in pages
                if self.pages[p].space == space and p != page and page not in self._chain(p)
            ]
            dest = rng.choice([None, *targets])
            self.move(page, dest)
            return f"confluence: move {page} under {dest}"
        if choice == 7 and spaces:
            space = rng.choice(spaces)
            in_space = [p for p in pages if self.pages[p].space == space]
            parent = rng.choice([None, *in_space])
            page = self.add_page(space, f"Page {self._ids}", f"page {self._ids}", parent)
            return f"confluence: new page {page} in {space} under {parent}"
        if choice == 8 and pages:
            page = rng.choice(pages)
            self.delete(page)
            return f"confluence: delete {page}"
        if choice == 9 and self.accounts:
            acc = self.accounts[rng.choice(sorted(self.accounts))]
            acc.email_visible = not acc.email_visible
            return f"confluence: {acc.id} email_visible={acc.email_visible}"
        if choice == 10 and pages:
            page = rng.choice(pages)
            self.edit(page, self.pages[page].content + " (edited)")
            return f"confluence: edit {page}"
        if choice == 11 and pages:
            page = rng.choice(pages)
            self.rename(page, self.pages[page].title + " v2")
            return f"confluence: rename {page}"
        return "noop"


class ConfluenceConnector:
    """Maps a FakeConfluence to principals: the code path the oracle checks."""

    source = SOURCE
    acl_depends_on_identity = True  # restricted pages are flattened to accounts

    def __init__(self, confluence: FakeConfluence) -> None:
        self.c = confluence

    def list_principals(self) -> PrincipalSnapshot:
        # Only accounts whose email the API shows get a link; the rest resolve to nobody.
        links = frozenset(
            IdentityLink(a.id, a.email, verified=True)
            for a in self.c.accounts.values()
            if a.email_visible
        )
        members = frozenset(
            (account, f"group:{SOURCE}:{name}")
            for name, accounts in self.c.groups.items()
            for account in accounts
        )
        return PrincipalSnapshot(user_memberships=members, links=links)

    def list_documents(self) -> list[DocumentMeta]:
        return [m for p in sorted(self.c.pages) if (m := self.fetch_meta(p)) is not None]

    def fetch_meta(self, external_id: str) -> DocumentMeta | None:
        page = self.c.pages.get(external_id)
        if page is None:
            return None
        return DocumentMeta(
            page.id,
            page.title,
            f"https://kestrel.atlassian.net/wiki/pages/{page.id}",
            version=version_of(page.content),
        )

    def changes(self, since: str | None) -> ChangeBatch:
        entries, cursor, complete = self.c.log.since(since)
        return batch([Change(kind, page) for kind, page in entries], cursor, complete)

    def _page(self, external_id: str) -> Page:
        page = self.c.pages.get(external_id)
        if page is None:
            raise DocumentGone(external_id)
        return page

    def fetch_content(self, external_id: str) -> str:
        return self._page(external_id).content

    def _members(self, refs: frozenset[Ref] | set[Ref]) -> set[str]:
        """Every account id a set of refs covers."""
        out: set[str] = set()
        for kind, value in refs:
            out |= {value} if kind == "account" else self.c.groups.get(value, set())
        return out

    def fetch_acl(self, external_id: str) -> Acl:
        page = self._page(external_id)
        space_read = self.c.spaces[page.space].read
        # Walked here, not with the fake's helpers: the oracle and the mapping share no code.
        restrictions: list[frozenset[Ref]] = []
        current: str | None = external_id
        while current is not None:
            node = self.c.pages[current]
            if node.view is not None:
                restrictions.append(node.view)
            current = node.parent
        if not restrictions:
            # Space access alone: keep groups as groups (membership changes need no ACL rewrite).
            return Acl(
                principals=frozenset(f"group:{SOURCE}:{v}" for k, v in space_read if k == "group"),
                source_users=frozenset(v for k, v in space_read if k == "account"),
            )
        # Space access AND every restriction: an intersection cannot be written as the OR-list an
        # ACL is, so flatten it to the accounts that pass all of them. A group membership change
        # then changes this ACL, which the next sync picks up.
        allowed = self._members(space_read)
        for refs in restrictions:
            allowed &= self._members(refs)
        return Acl(source_users=frozenset(allowed))
