"""A fake Google Drive (My Drive): folders, files, permissions, Google groups.

Native rules modelled (design §11.2 item 5):
- a permission has a type (user, group, domain, anyone), a role (every role can read), an optional
  `view="metadata"` (sees that the item exists, not its content), `allow_discovery` (domain and
  anyone only: False means "anyone with the link"), and an optional expiry;
- an item inherits its parent folder's permissions, unless it has
  `inherited_permissions_disabled` (a limited-access folder), in which case only its own count, and
  its children inherit only from it;
- Google groups contain users and other groups.

Not modelled, so never granted: shared drives, publishing to the web, target audiences.

The change feed (like Drive's changes API) reports items whose content, name, parents, trash state
or permissions changed: a folder's change is reported for the folder, and the connector expands it
to every file below. Group membership is never in the feed (the identity poll sees it), and a grant
expiring is not an event (row-level security hides it at `valid_until`).
"""

import random
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal

from permission_aware_rag.connectors.base import (
    Acl,
    Change,
    ChangeBatch,
    ChangeKind,
    DocumentGone,
    DocumentMeta,
    IdentityLink,
    PrincipalSnapshot,
)
from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.feed import Catch, ChangeLog, batch, version_of

SOURCE = "gdrive"
PermissionType = Literal["user", "group", "domain", "anyone"]
Role = Literal["reader", "commenter", "writer", "owner"]
ROLES: tuple[Role, ...] = ("reader", "commenter", "writer", "owner")


@dataclass(frozen=True, slots=True)
class DrivePermission:
    id: str
    type: PermissionType
    role: Role = "reader"
    target: str | None = None  # email (user, group), domain (domain), None (anyone)
    view: Literal["metadata"] | None = None
    allow_discovery: bool = True
    expires_at: datetime | None = None


@dataclass(slots=True)
class DriveItem:
    id: str
    name: str
    is_folder: bool
    parent: str | None
    content: str = ""
    permissions: list[DrivePermission] = field(default_factory=list)
    inherited_permissions_disabled: bool = False


class FakeDrive:
    def __init__(self, domain: str, now: datetime) -> None:
        self.domain = domain
        self.now = now
        self.users: set[str] = set()  # Google accounts (emails) the fake knows about
        self.groups: dict[str, set[str]] = {}  # group email -> member emails (users or groups)
        self.items: dict[str, DriveItem] = {}
        self._ids = 0
        self.log = ChangeLog()

    # ---- building -------------------------------------------------------------------------

    def _next(self, prefix: str) -> str:
        self._ids += 1
        return f"{prefix}{self._ids}"

    def add_user(self, email: str) -> None:
        self.users.add(email)

    def add_group(self, email: str, members: Iterable[str] = ()) -> None:
        self.groups.setdefault(email, set()).update(members)

    def add_member(self, group: str, member: str) -> None:
        self.groups[group].add(member)

    def remove_member(self, group: str, member: str) -> None:
        self.groups[group].discard(member)

    def add_folder(
        self, name: str, parent: str | None = None, *, item_id: str | None = None
    ) -> str:
        item_id = item_id or self._next("fo")
        self.items[item_id] = DriveItem(item_id, name, is_folder=True, parent=parent)
        return item_id

    def add_file(
        self, name: str, content: str, parent: str | None = None, *, item_id: str | None = None
    ) -> str:
        item_id = item_id or self._next("fi")
        self.items[item_id] = DriveItem(item_id, name, False, parent, content)
        self.log.record(ChangeKind.DOCUMENT, item_id)
        return item_id

    def edit(self, file_id: str, content: str) -> None:
        self.items[file_id].content = content
        self.log.record(ChangeKind.DOCUMENT, file_id)

    def rename(self, item_id: str, name: str) -> None:
        self.items[item_id].name = name
        self.log.record(ChangeKind.DOCUMENT, item_id)

    def share(
        self,
        item_id: str,
        type_: PermissionType,
        target: str | None = None,
        *,
        role: Role = "reader",
        view: Literal["metadata"] | None = None,
        allow_discovery: bool = True,
        expires_at: datetime | None = None,
    ) -> str:
        perm = DrivePermission(
            self._next("p"), type_, role, target, view, allow_discovery, expires_at
        )
        self.items[item_id].permissions.append(perm)
        self.log.record(ChangeKind.PERMISSIONS, item_id)
        return perm.id

    def unshare(self, item_id: str, permission_id: str) -> None:
        item = self.items[item_id]
        item.permissions = [p for p in item.permissions if p.id != permission_id]
        self.log.record(ChangeKind.PERMISSIONS, item_id)

    def set_inherit(self, item_id: str, *, disabled: bool) -> None:
        self.items[item_id].inherited_permissions_disabled = disabled
        self.log.record(ChangeKind.PERMISSIONS, item_id)

    def move(self, item_id: str, new_parent: str | None) -> None:
        if new_parent is not None and (
            new_parent == item_id or item_id in self._ancestors(new_parent)
        ):
            raise ValueError("cannot move a folder into itself")
        self.items[item_id].parent = new_parent
        self.log.record(ChangeKind.PERMISSIONS, item_id)

    def delete(self, item_id: str) -> None:
        for child in [i.id for i in self.items.values() if i.parent == item_id]:
            self.delete(child)
        if self.items.pop(item_id, None) is not None:
            self.log.record(ChangeKind.DOCUMENT, item_id)

    def advance(self, delta: timedelta) -> None:
        self.now += delta

    def _ancestors(self, item_id: str) -> Iterator[str]:
        parent = self.items[item_id].parent
        while parent is not None:
            yield parent
            parent = self.items[parent].parent

    def files(self) -> list[str]:
        return sorted(i.id for i in self.items.values() if not i.is_folder)

    def document_ids(self) -> list[str]:
        return self.files()

    def folders(self) -> list[str]:
        return sorted(i.id for i in self.items.values() if i.is_folder)

    # ---- the oracle: one person, native rules, bottom up -----------------------------------

    def _person_in_group(self, email: str, group: str, seen: set[str]) -> bool:
        if group in seen:
            return False
        seen.add(group)
        for member in self.groups.get(group, ()):
            if member == email:
                return True
            if member in self.groups and self._person_in_group(email, member, seen):
                return True
        return False

    def _grant(self, perm: DrivePermission, email: str) -> Access:
        if perm.view == "metadata":
            return Access.NONE  # can see the item exists, cannot open it
        if perm.expires_at is not None and perm.expires_at <= self.now:
            return Access.NONE
        link = Access.READ if perm.allow_discovery else Access.LINK_ONLY
        match perm.type:
            case "user":
                return Access.READ if perm.target == email else Access.NONE
            case "group":
                if perm.target is None:
                    return Access.NONE
                return (
                    Access.READ
                    if self._person_in_group(email, perm.target, set())
                    else (Access.NONE)
                )
            case "domain":
                return link if email.rpartition("@")[2] == perm.target else Access.NONE
            case "anyone":
                return link
        return Access.NONE  # pragma: no cover - unknown type: deny

    def can_read(self, email: str, file_id: str) -> Access:
        item = self.items.get(file_id)
        if item is None or item.is_folder:
            return Access.NONE
        best = Access.NONE
        node: DriveItem | None = item
        while node is not None:
            for perm in node.permissions:
                grant = self._grant(perm, email)
                if grant is Access.READ:
                    return Access.READ
                if grant is Access.LINK_ONLY:
                    best = Access.LINK_ONLY
            if node.inherited_permissions_disabled or node.parent is None:
                break
            node = self.items[node.parent]
        return best

    # ---- random native changes -------------------------------------------------------------

    # What catches each of mutate's choices (see feed.Catch).
    CATCHES: tuple[Catch, ...] = (
        "changes", "changes", "changes", "changes", "identity", "identity", "clock", "changes",
        "changes", "changes", "changes", "changes", "changes",
    )  # fmt: skip

    def mutate(self, rng: random.Random) -> str:
        """Apply one random native change and describe it (for failure reports)."""
        return self.mutate_caught(rng)[0]

    def mutate_caught(self, rng: random.Random, choice: int | None = None) -> tuple[str, Catch]:
        """One random native change: its description and what catches it. `choice` picks the
        kind of change (modulo the number of kinds); by default `rng` does."""
        choice = rng.randrange(len(self.CATCHES)) if choice is None else choice % len(self.CATCHES)
        description = self._mutate(choice, rng)
        return description, ("none" if description == "noop" else self.CATCHES[choice])

    def _mutate(self, choice: int, rng: random.Random) -> str:
        people = sorted(self.users)
        groups = sorted(self.groups)
        items = sorted(self.items)
        folders = self.folders()
        if choice == 0 and items:
            item = rng.choice(items)
            type_: PermissionType = rng.choice(("user", "user", "group", "domain", "anyone"))
            target = {
                "user": rng.choice(people) if people else None,
                "group": rng.choice(groups) if groups else None,
                "domain": rng.choice((self.domain, "contractor.example")),
                "anyone": None,
            }[type_]
            if type_ in ("user", "group") and target is None:
                return "noop"
            discovery = rng.random() < 0.6 if type_ in ("domain", "anyone") else True
            self.share(item, type_, target, role=rng.choice(ROLES), allow_discovery=discovery)
            return f"drive: share {item} with {type_}:{target} discovery={discovery}"
        if choice == 1:
            shared = [(i.id, p.id) for i in self.items.values() for p in i.permissions]
            if shared:
                item, perm_id = rng.choice(sorted(shared))
                self.unshare(item, perm_id)
                return f"drive: unshare {perm_id} on {item}"
        if choice == 2 and folders:
            folder = rng.choice(folders)
            disabled = not self.items[folder].inherited_permissions_disabled
            self.set_inherit(folder, disabled=disabled)
            return f"drive: {folder} inherited_permissions_disabled={disabled}"
        if choice == 3 and items:
            item = rng.choice(items)
            targets = [None, *(f for f in folders if f != item and item not in self._ancestors(f))]
            dest = rng.choice(targets)
            self.move(item, dest)
            return f"drive: move {item} to {dest}"
        if choice == 4 and groups:
            group = rng.choice(groups)
            member = rng.choice([*people, *groups])
            self.add_member(group, member)
            return f"drive: add {member} to group {group}"
        if choice == 5 and groups:
            group = rng.choice(groups)
            if self.groups[group]:
                member = rng.choice(sorted(self.groups[group]))
                self.remove_member(group, member)
                return f"drive: remove {member} from group {group}"
        if choice == 6:
            hours = rng.randrange(1, 72)
            self.advance(timedelta(hours=hours))
            return f"drive: clock +{hours}h"
        if choice == 7:
            perms = [
                (i.id, p)
                for i in self.items.values()
                for p in i.permissions
                if p.type in ("user", "group")
            ]
            if perms:
                item_id, perm = rng.choice(sorted(perms, key=lambda x: x[1].id))
                expires = self.now + timedelta(hours=rng.randrange(-5, 48))
                self._replace(item_id, replace(perm, expires_at=expires))
                return f"drive: {perm.id} on {item_id} expires {expires.isoformat()}"
        if choice == 8:
            parent = rng.choice([None, *folders])
            file_id = self.add_file(f"Note {self._ids}", f"note {self._ids}", parent)
            return f"drive: new file {file_id} in {parent}"
        if choice == 9 and items:
            item = rng.choice(items)
            self.delete(item)
            return f"drive: delete {item}"
        if choice == 10:
            files = self.files()
            if files:
                file_id = rng.choice(files)
                self.edit(file_id, self.items[file_id].content + " (edited)")
                return f"drive: edit {file_id}"
        if choice == 11:
            perms = [(i.id, p) for i in self.items.values() for p in i.permissions]
            if perms:
                item_id, perm = rng.choice(sorted(perms, key=lambda x: x[1].id))
                if perm.type in ("domain", "anyone") and rng.random() < 0.5:
                    new = replace(perm, allow_discovery=not perm.allow_discovery)
                else:
                    new = replace(perm, view=None if perm.view else "metadata")
                self._replace(item_id, new)
                return f"drive: {perm.id} on {item_id} -> {new}"
        if choice == 12:
            files = self.files()
            if files:
                file_id = rng.choice(files)
                self.rename(file_id, self.items[file_id].name + " v2")
                return f"drive: rename {file_id}"
        return "noop"

    def _replace(self, item_id: str, perm: DrivePermission) -> None:
        item = self.items[item_id]
        item.permissions = [perm if p.id == perm.id else p for p in item.permissions]
        self.log.record(ChangeKind.PERMISSIONS, item_id)


class DriveConnector:
    """Maps a FakeDrive to principals: the code path the oracle checks."""

    source = SOURCE
    acl_depends_on_identity = False  # groups stay groups; memberships are expanded at query time

    def __init__(self, drive: FakeDrive, *, include_link_shares: bool = False) -> None:
        self.drive = drive
        self.include_link_shares = include_link_shares

    def list_principals(self) -> PrincipalSnapshot:
        pairs: set[tuple[str, str]] = set()
        for group, members in self.drive.groups.items():
            for member in members:
                kind = f"group:{SOURCE}" if member in self.drive.groups else "user"
                pairs.add((f"{kind}:{member.lower()}", f"group:{SOURCE}:{group.lower()}"))
        links = frozenset(IdentityLink(u, u, verified=True) for u in self.drive.users)
        return PrincipalSnapshot(memberships=frozenset(pairs), links=links)

    def list_documents(self) -> list[DocumentMeta]:
        return [m for f in self.drive.files() if (m := self.fetch_meta(f)) is not None]

    def fetch_meta(self, external_id: str) -> DocumentMeta | None:
        item = self.drive.items.get(external_id)
        if item is None or item.is_folder:
            return None
        return DocumentMeta(
            external_id,
            item.name,
            f"https://drive.google.com/file/d/{external_id}",
            version=version_of(item.content),
        )

    def changes(self, since: str | None) -> ChangeBatch:
        entries, cursor, complete = self.drive.log.since(since)
        out: list[Change] = []
        for kind, item_id in entries:
            item = self.drive.items.get(item_id) if item_id is not None else None
            if item is not None and item.is_folder:
                # A folder's change reaches every file below it (permissions are inherited).
                out += [Change(ChangeKind.PERMISSIONS, f) for f in self._files_below(item_id)]
            elif item_id is not None:
                out.append(Change(kind, item_id))  # a file, or an id that no longer exists
        return batch(out, cursor, complete)

    def _files_below(self, folder: str | None) -> list[str]:
        below: list[str] = []
        frontier = [folder]
        while frontier:
            parent = frontier.pop()
            for item in self.drive.items.values():
                if item.parent == parent:
                    if item.is_folder:
                        frontier.append(item.id)
                    else:
                        below.append(item.id)
        return sorted(below)

    @property
    def mapping_key(self) -> str:
        return f"include_link_shares={self.include_link_shares}"

    def _item(self, external_id: str) -> DriveItem:
        item = self.drive.items.get(external_id)
        if item is None or item.is_folder:
            raise DocumentGone(external_id)
        return item

    def fetch_content(self, external_id: str) -> str:
        return self._item(external_id).content

    def fetch_acl(self, external_id: str) -> Acl:
        self._item(external_id)
        principals, valid_until = self._effective(external_id)
        return Acl(principals=principals, valid_until=valid_until)

    def _effective(self, item_id: str) -> tuple[frozenset[str], datetime | None]:
        """The principals that may read an item, and the earliest expiry among the grants that
        put them there (None: nothing expires)."""
        principals: set[str] = set()
        expiries: list[datetime] = []
        node: DriveItem | None = self.drive.items[item_id]
        while node is not None:
            for perm in node.permissions:
                p = self._map(perm)
                if p is not None:
                    principals.add(p)
                    if perm.expires_at is not None:
                        expiries.append(perm.expires_at)
            if node.parent is None or node.inherited_permissions_disabled:
                break
            node = self.drive.items[node.parent]
        return frozenset(principals), min(expiries, default=None)

    def _map(self, perm: DrivePermission) -> str | None:
        """One native permission as a principal, or None when it must grant nothing."""
        if perm.view == "metadata":
            return None
        if perm.expires_at is not None and perm.expires_at <= self.drive.now:
            return None
        if perm.type in ("domain", "anyone") and not (
            perm.allow_discovery or self.include_link_shares
        ):
            return None
        match perm.type:
            case "user":
                return f"user:{perm.target}".lower()
            case "group":
                return f"group:{SOURCE}:{perm.target}".lower()
            case "domain":
                return f"domain:{perm.target}".lower()
            case "anyone":
                return f"public:{SOURCE}"
        return None
