"""A fake GitHub organisation: members, owners, base permission, nested teams, repos, outside
collaborators. Each repo's files are documents (`<repo>/<path>`).

Native rules modelled (design §11.2 item 5):
- a public repo is readable by anyone;
- a private repo is readable by org owners, by every org member when the base permission is
  `read`, by direct (outside) collaborators, and by members of a team that has a grant on the repo
  or of any team nested under it (child teams inherit their parent's access, not the other way);
- team members are org members; leaving the org leaves every team;
- a team cannot be nested under itself or under one of its own children;
- an account is tied to a person by its email, which may be unverified.

The connector reads the fake API's `collaborators(repo)` (like `affiliation=all`), so teams and base
permission never reach the ACL; they stay for `explain` (phase 8). Not modelled, so never granted:
internal repos, custom repository roles, enterprise-level access.

Changes (like a GitHub App's webhooks): `push` (a file added, edited, deleted), `member`
(collaborators), `team_add` / `team` (a team's grant on a repo, a team re-parented), `membership` /
`organization` (team and org membership), `repository` (visibility). The org base permission has no
webhook (the reconcile finds it); account emails and verification are not org events (the identity
poll sees them).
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

SOURCE = "github"
Visibility = Literal["public", "private"]


@dataclass(slots=True)
class GhAccount:
    login: str
    email: str
    verified: bool = True


@dataclass(slots=True)
class Team:
    name: str
    parent: str | None = None
    members: set[str] = field(default_factory=set)


@dataclass(slots=True)
class Repo:
    name: str
    visibility: Visibility = "private"
    files: dict[str, str] = field(default_factory=dict)
    team_grants: set[str] = field(default_factory=set)
    collaborators: set[str] = field(default_factory=set)


class FakeGitHub:
    def __init__(self, org: str) -> None:
        self.org = org
        self.accounts: dict[str, GhAccount] = {}
        self.members: set[str] = set()
        self.owners: set[str] = set()
        self.base: Literal["none", "read"] = "none"
        self.teams: dict[str, Team] = {}
        self.repos: dict[str, Repo] = {}
        self._ids = 0
        self.log = ChangeLog()

    # ---- building -------------------------------------------------------------------------

    def add_account(self, login: str, email: str, *, verified: bool = True) -> None:
        self.accounts[login] = GhAccount(login, email, verified)

    def add_member(self, login: str, *, owner: bool = False) -> None:
        self.members.add(login)
        if owner:
            self.owners.add(login)
        self.log.record(Kind.IDENTITY)  # organization: member_added

    def remove_member(self, login: str) -> None:
        self.members.discard(login)
        self.owners.discard(login)
        for team in self.teams.values():
            team.members.discard(login)
        self.log.record(Kind.IDENTITY)  # organization: member_removed

    def add_team(self, name: str, parent: str | None = None) -> None:
        self.teams[name] = Team(name)
        self.set_parent(name, parent)

    def set_parent(self, name: str, parent: str | None) -> None:
        node = parent
        while node is not None:
            if node == name:
                raise ValueError("a team cannot be nested under itself")
            node = self.teams[node].parent
        self.teams[name].parent = parent
        self.log.record(Kind.IDENTITY)  # team: edited (parent)

    def add_team_member(self, team: str, login: str) -> None:
        if login not in self.members:
            raise ValueError("team members must be org members")
        self.teams[team].members.add(login)
        self.log.record(Kind.IDENTITY)  # membership: added

    def remove_team_member(self, team: str, login: str) -> None:
        self.teams[team].members.discard(login)
        self.log.record(Kind.IDENTITY)  # membership: removed

    def grant_team(self, team: str, repo: str) -> None:
        self.repos[repo].team_grants.add(team)
        self.log.record(Kind.PERMISSIONS, f"repo:{repo}")  # team_add

    def revoke_team(self, team: str, repo: str) -> None:
        self.repos[repo].team_grants.discard(team)
        self.log.record(Kind.PERMISSIONS, f"repo:{repo}")  # team: removed_from_repository

    def add_collaborator(self, repo: str, login: str) -> None:
        self.repos[repo].collaborators.add(login)
        self.log.record(Kind.PERMISSIONS, f"repo:{repo}")  # member: added

    def remove_collaborator(self, repo: str, login: str) -> None:
        self.repos[repo].collaborators.discard(login)
        self.log.record(Kind.PERMISSIONS, f"repo:{repo}")  # member: removed

    def set_visibility(self, repo: str, visibility: Visibility) -> None:
        self.repos[repo].visibility = visibility
        self.log.record(Kind.PERMISSIONS, f"repo:{repo}")  # repository: publicized / privatized

    def add_repo(self, name: str, visibility: Visibility = "private") -> None:
        self.repos[name] = Repo(name, visibility)

    def add_file(self, repo: str, path: str, content: str) -> str:
        self.repos[repo].files[path] = content
        self.log.record(Kind.DOCUMENT, f"{repo}/{path}")  # push
        return f"{repo}/{path}"

    def edit_file(self, doc_id: str, content: str) -> None:
        repo, _, path = doc_id.partition("/")
        self.repos[repo].files[path] = content
        self.log.record(Kind.DOCUMENT, doc_id)  # push

    def delete_file(self, doc_id: str) -> None:
        repo, _, path = doc_id.partition("/")
        del self.repos[repo].files[path]
        self.log.record(Kind.DOCUMENT, doc_id)  # push

    def document_ids(self) -> list[str]:
        return sorted(f"{r.name}/{p}" for r in self.repos.values() for p in r.files)

    def _split(self, doc_id: str) -> tuple[Repo, str] | None:
        repo_name, _, path = doc_id.partition("/")
        repo = self.repos.get(repo_name)
        if repo is None or path not in repo.files:
            return None
        return repo, path

    # ---- the fake API: what a connector can ask (top down) ---------------------------------

    def collaborators(self, repo_name: str) -> set[str]:
        """Logins with read access, like `GET /repos/{o}/{r}/collaborators?affiliation=all`."""
        repo = self.repos[repo_name]
        logins = set(self.owners) | set(repo.collaborators)
        if self.base == "read":
            logins |= self.members
        granted = set(repo.team_grants)
        frontier = list(granted)
        while frontier:  # a granted team's access flows down to every nested team
            parent = frontier.pop()
            for team in self.teams.values():
                if team.parent == parent and team.name not in granted:
                    granted.add(team.name)
                    frontier.append(team.name)
        for name in granted:
            logins |= self.teams[name].members
        return logins

    # ---- the oracle: one person, native rules, bottom up -----------------------------------

    def _login_can_read(self, login: str, repo: Repo) -> bool:
        if login in self.owners or login in repo.collaborators:
            return True
        if login in self.members and self.base == "read":
            return True
        for team in self.teams.values():
            if login not in team.members:
                continue
            node: str | None = team.name
            while node is not None:  # this team, its parent, its parent's parent …
                if node in repo.team_grants:
                    return True
                node = self.teams[node].parent
        return False

    def can_read(self, email: str, doc_id: str) -> Access:
        found = self._split(doc_id)
        if found is None:
            return Access.NONE
        repo, _ = found
        if repo.visibility == "public":
            return Access.READ
        result = Access.NONE
        for account in self.accounts.values():
            if account.email != email or not self._login_can_read(account.login, repo):
                continue
            if account.verified:
                return Access.READ
            result = Access.UNVERIFIED_IDENTITY
        return result

    # ---- random native changes -------------------------------------------------------------

    # What catches each of mutate's choices (see feed.Catch).
    CATCHES: tuple[Catch, ...] = (
        "reconcile", "changes", "changes", "changes", "changes", "changes", "changes",
        "identity", "identity", "changes", "changes", "changes",
    )  # fmt: skip

    def mutate(self, rng: random.Random) -> str:
        return self.mutate_caught(rng)[0]

    def mutate_caught(self, rng: random.Random, choice: int | None = None) -> tuple[str, Catch]:
        """One random native change: its description and what catches it. `choice` picks the
        kind of change (modulo the number of kinds); by default `rng` does."""
        choice = rng.randrange(len(self.CATCHES)) if choice is None else choice % len(self.CATCHES)
        description = self._mutate(choice, rng)
        nothing = description == "noop" or description.startswith("github: refused")
        return description, ("none" if nothing else self.CATCHES[choice])

    def _mutate(self, choice: int, rng: random.Random) -> str:
        logins = sorted(self.accounts)
        members = sorted(self.members)
        teams = sorted(self.teams)
        repos = sorted(self.repos)
        if choice == 0:
            self.base = "none" if self.base == "read" else "read"
            return f"github: base permission {self.base}"
        if choice == 1 and logins:
            login = rng.choice(logins)
            if login in self.members and rng.random() < 0.5:
                self.remove_member(login)
                return f"github: {login} leaves the org"
            owner = rng.random() < 0.2
            self.add_member(login, owner=owner)
            return f"github: {login} joins the org (owner={owner})"
        if choice == 2 and teams and members:
            team, login = rng.choice(teams), rng.choice(members)
            if login in self.teams[team].members:
                self.remove_team_member(team, login)
                return f"github: {login} leaves team {team}"
            self.add_team_member(team, login)
            return f"github: {login} joins team {team}"
        if choice == 3 and teams:
            team = rng.choice(teams)
            parent = rng.choice([None, *teams])
            try:
                self.set_parent(team, parent)
            except ValueError:
                return f"github: refused nesting {team} under {parent}"
            return f"github: team {team} parent -> {parent}"
        if choice == 4 and teams and repos:
            team, repo = rng.choice(teams), rng.choice(repos)
            if team in self.repos[repo].team_grants:
                self.revoke_team(team, repo)
                return f"github: revoke team {team} on {repo}"
            self.grant_team(team, repo)
            return f"github: grant team {team} on {repo}"
        if choice == 5 and logins and repos:
            login, repo = rng.choice(logins), rng.choice(repos)
            if login in self.repos[repo].collaborators:
                self.remove_collaborator(repo, login)
                return f"github: remove collaborator {login} from {repo}"
            self.add_collaborator(repo, login)
            return f"github: add collaborator {login} to {repo}"
        if choice == 6 and repos:
            r = self.repos[rng.choice(repos)]
            self.set_visibility(r.name, "public" if r.visibility == "private" else "private")
            return f"github: {r.name} is now {r.visibility}"
        if choice == 7 and logins:
            account = self.accounts[rng.choice(logins)]
            account.verified = not account.verified
            return f"github: {account.login} verified={account.verified}"
        if choice == 8 and len(logins) > 1:
            account = self.accounts[rng.choice(logins)]
            other = self.accounts[rng.choice(logins)]
            account.email = other.email  # the login now belongs to someone else
            return f"github: {account.login} email -> {other.email}"
        if choice == 9 and repos:
            self._ids += 1
            doc = self.add_file(rng.choice(repos), f"docs/note-{self._ids}.md", f"n{self._ids}")
            return f"github: new file {doc}"
        if choice == 10:
            docs = self.document_ids()
            if docs:
                doc = rng.choice(docs)
                self.delete_file(doc)
                return f"github: delete {doc}"
        if choice == 11:
            docs = self.document_ids()
            if docs:
                doc = rng.choice(docs)
                repo_name, _, path = doc.partition("/")
                self.edit_file(doc, self.repos[repo_name].files[path] + " (edited)")
                return f"github: edit {doc}"
        return "noop"


class GitHubConnector:
    """Maps a FakeGitHub to principals: the code path the oracle checks."""

    source = SOURCE
    acl_depends_on_identity = True  # ACLs are effective collaborators: teams and org flattened

    def __init__(self, github: FakeGitHub) -> None:
        self.gh = github

    def list_principals(self) -> PrincipalSnapshot:
        links = frozenset(
            IdentityLink(a.login, a.email, a.verified) for a in self.gh.accounts.values()
        )
        return PrincipalSnapshot(links=links)

    def list_documents(self) -> list[DocumentMeta]:
        return [m for d in self.gh.document_ids() if (m := self.fetch_meta(d)) is not None]

    def fetch_meta(self, external_id: str) -> DocumentMeta | None:
        found = self.gh._split(external_id)
        if found is None:
            return None
        repo, path = found
        return DocumentMeta(
            external_id,
            path,
            f"https://github.com/{self.gh.org}/{external_id}",
            version=version_of(repo.files[path]),
        )

    def changes(self, since: str | None) -> ChangeBatch:
        entries, cursor, complete = self.gh.log.since(since)
        out: list[Change] = []
        for kind, item in entries:
            if item is not None and item.startswith("repo:"):
                repo = self.gh.repos.get(item.removeprefix("repo:"))
                files = sorted(repo.files) if repo is not None else []
                out += [Change(kind, f"{repo.name}/{p}") for p in files if repo is not None]
            else:
                out.append(Change(kind, item))
        return batch(out, cursor, complete)

    def fetch_content(self, external_id: str) -> str:
        found = self.gh._split(external_id)
        if found is None:
            raise DocumentGone(external_id)
        repo, path = found
        return repo.files[path]

    def fetch_acl(self, external_id: str) -> Acl:
        found = self.gh._split(external_id)
        if found is None:
            raise DocumentGone(external_id)
        repo = found[0]
        if repo.visibility == "public":
            return Acl(principals=frozenset({f"public:{SOURCE}"}))
        if repo.visibility == "private":
            return Acl(source_users=frozenset(self.gh.collaborators(repo.name)))
        return Acl()  # anything else (internal, unknown): nobody
