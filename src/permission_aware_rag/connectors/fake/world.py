"""The synthetic Kestrel Outfitters organisation: people and three fake sources, from a seed.

`kestrel_world(seed)` gives the same world for the same arguments. Every permission rule the fakes
model is PLANTED at least once (so even a 30-document world exercises limited-access folders, link
shares, expiry, nested restrictions, nested teams, hidden and unverified emails), then the rest of
the documents are filled in at random. Documents are split about 50 % Drive, 30 % Confluence,
20 % GitHub.
"""

import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection

from permission_aware_rag.connectors.base import Connector
from permission_aware_rag.connectors.fake.confluence import ConfluenceConnector, FakeConfluence, Ref
from permission_aware_rag.connectors.fake.drive import ROLES, DriveConnector, FakeDrive
from permission_aware_rag.connectors.fake.github import FakeGitHub, GitHubConnector
from permission_aware_rag.leakcheck import Oracle
from permission_aware_rag.sync.full import SyncReport, full_sync

DOMAIN = "kestrel.example"
CONTRACTOR_DOMAIN = "contractor.example"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
DEPARTMENTS = ("engineering", "finance", "support", "leadership", "people-ops")
SPACE_KEYS = {"engineering": "ENG", "finance": "FIN", "support": "SUP", "leadership": "LEAD",
              "people-ops": "PPL"}  # fmt: skip
FIRST_NAMES = (
    "alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi", "ivan", "judy", "kofi",
    "lena", "mallory", "niaj", "olivia", "peggy", "quinn", "rupert", "sybil", "trent", "uma",
    "victor", "wendy", "xavier", "yara", "zane", "amara", "bilal", "chen", "dmitri", "esme",
    "farah", "goran", "hana", "ines", "jamal", "keiko", "liam", "maya", "nikhil", "oren", "priya",
    "rahul", "sana", "tomas", "ursula", "valentina", "wei", "yusuf", "zofia",
)  # fmt: skip
MIN_PEOPLE = len(DEPARTMENTS) + 1
# People outside the org, checked too: nobody may see more than the public documents. They include
# a look-alike domain and a kestrel.example address that has no account in any source.
OUTSIDERS = (
    "stranger@elsewhere.example",
    "alice@notkestrel.example",
    "eve@kestrel.example.evil.example",
    "newhire@kestrel.example",
)
MIN_DOCUMENTS = 24


@dataclass(frozen=True, slots=True)
class Person:
    email: str
    name: str
    team: str  # a department, or "contractor"


@dataclass(slots=True)
class World:
    people: list[Person]
    drive: FakeDrive
    confluence: FakeConfluence
    github: FakeGitHub

    def emails(self) -> list[str]:
        return [p.email for p in self.people]

    def check_emails(self) -> list[str]:
        """Everyone the leak check runs as: the org, plus outsiders with no accounts."""
        return [*self.emails(), *OUTSIDERS]

    def connectors(self, *, include_link_shares: bool = False) -> list[Connector]:
        return [
            DriveConnector(self.drive, include_link_shares=include_link_shares),
            ConfluenceConnector(self.confluence),
            GitHubConnector(self.github),
        ]

    def oracles(self) -> Mapping[str, Oracle]:
        return {"gdrive": self.drive, "confluence": self.confluence, "github": self.github}

    def documents(self) -> int:
        return sum(len(list(o.document_ids())) for o in self.oracles().values())

    def mutate(self, rng: random.Random) -> str:
        fake = rng.choice((self.drive, self.confluence, self.github))
        return fake.mutate(rng)


def sync_world(
    conn: Connection, world: World, *, include_link_shares: bool = False
) -> list[SyncReport]:
    """Full sync of all three sources in the caller's transaction."""
    return [full_sync(conn, c) for c in world.connectors(include_link_shares=include_link_shares)]


def _people(rng: random.Random, count: int) -> list[Person]:
    contractors = max(1, count // 10)
    people = []
    for i in range(count):
        first = FIRST_NAMES[i % len(FIRST_NAMES)]
        name = first if i < len(FIRST_NAMES) else f"{first}{i // len(FIRST_NAMES) + 1}"
        if i < contractors:
            people.append(Person(f"{name}@{CONTRACTOR_DOMAIN}", name.title(), "contractor"))
        else:
            dept = DEPARTMENTS[(i - contractors) % len(DEPARTMENTS)]
            people.append(Person(f"{name}@{DOMAIN}", name.title(), dept))
    rng.shuffle(people)
    return people


def _by_team(people: list[Person]) -> dict[str, list[str]]:
    teams: dict[str, list[str]] = {}
    for p in people:
        teams.setdefault(p.team, []).append(p.email)
    return teams


def _drive(rng: random.Random, people: list[Person], files: int) -> FakeDrive:
    d = FakeDrive(DOMAIN, NOW)
    teams = _by_team(people)
    staff = [p.email for p in people if p.team != "contractor"]
    contractors = teams["contractor"]
    for p in people:
        d.add_user(p.email)
    for dept in DEPARTMENTS:
        d.add_group(f"{dept}@{DOMAIN}", teams[dept])
    d.add_group(f"all-staff@{DOMAIN}", [f"{dept}@{DOMAIN}" for dept in DEPARTMENTS])
    engineers = teams["engineering"]
    d.add_group(f"platform@{DOMAIN}", engineers[: max(1, len(engineers) // 2)])
    d.add_member(f"engineering@{DOMAIN}", f"platform@{DOMAIN}")  # nested group

    folders: list[str] = []
    company = d.add_folder("Company")
    d.share(company, "domain", DOMAIN)  # discoverable domain share
    folders.append(company)
    tops: dict[str, str] = {}
    for dept in DEPARTMENTS:
        top = tops[dept] = d.add_folder(dept.title())
        d.share(top, "group", f"{dept}@{DOMAIN}", role="writer")
        folders.append(top)
        for sub in range(rng.randrange(1, 3)):
            folders.append(d.add_folder(f"{dept.title()} {sub + 1}", top))
    board = d.add_folder("Board", tops["leadership"])  # limited-access folder
    d.set_inherit(board, disabled=True)
    d.share(board, "user", rng.choice(staff), role="owner")
    folders.append(board)
    external = d.add_folder("Shared externally")
    d.share(external, "anyone", allow_discovery=False)  # anyone with the link
    folders.append(external)

    # Planted files: one per rule that lives on a file.
    planted: list[tuple[str, Callable[[str], object]]] = [
        ("Salaries", lambda f: d.share(f, "user", rng.choice(staff), view="metadata")),
        ("Audit pack", lambda f: d.share(f, "user", rng.choice(contractors),
                                         expires_at=NOW + timedelta(hours=6))),
        ("Old audit", lambda f: d.share(f, "user", rng.choice(contractors),
                                        expires_at=NOW - timedelta(hours=1))),
        ("Offsite photos", lambda f: d.share(f, "domain", DOMAIN, allow_discovery=False)),
        ("Press kit", lambda f: d.share(f, "anyone")),
        ("Contractor brief", lambda f: d.share(f, "user", rng.choice(contractors))),
    ]  # fmt: skip
    for title, grant in planted[:files]:
        f = d.add_file(title, f"{title.lower()} body", None)
        d.share(f, "user", rng.choice(staff), role="owner")
        grant(f)
    for i in range(files - min(files, len(planted))):
        parent = rng.choice([None, *folders])
        f = d.add_file(f"Doc {i + 1}", f"drive document {i + 1}", parent)
        if parent is None or rng.random() < 0.15:
            d.share(f, "user", rng.choice(staff), role="owner")
        if rng.random() < 0.1:
            target = rng.choice(people).email
            if rng.random() < 0.3:
                d.share(f, "user", target, expires_at=NOW + timedelta(hours=rng.randrange(-24, 96)))
            else:
                d.share(f, "user", target, role=rng.choice(ROLES))
    return d


def _confluence(rng: random.Random, people: list[Person], pages: int) -> FakeConfluence:
    c = FakeConfluence()
    teams = _by_team(people)
    acc = {p.email: c.add_account(p.email) for p in people}
    hidden = rng.choice(teams["contractor"])
    c.accounts[acc[hidden]].email_visible = False  # planted: a hidden email
    for p in people:
        if p.email != hidden and rng.random() < 0.05:
            c.accounts[acc[p.email]].email_visible = False
    for dept in DEPARTMENTS:
        c.add_group(dept, [acc[e] for e in teams[dept]])
    c.add_group("staff", [acc[p.email] for p in people if p.team != "contractor"])
    for dept in DEPARTMENTS:
        key = SPACE_KEYS[dept]
        c.add_space(key)
        c.grant_space(key, ("group", dept))
    c.add_space("KB")
    c.grant_space("KB", ("group", "staff"))
    for e in teams["contractor"]:
        c.grant_space(rng.choice(["KB", "SUP"]), ("account", acc[e]))

    # Planted: a restricted parent with an unrestricted child, a nested restriction that
    # intersects, an edit-only restriction.
    planted = 0
    if pages >= 4:
        parent = c.add_page("SUP", "Escalations", "escalations")
        child = c.add_page("SUP", "Legal holds", "legal holds", parent)
        grandchild = c.add_page("SUP", "Case 42", "case 42", child)
        c.set_view_restriction(parent, {("group", "support"), ("group", "leadership")})
        c.set_view_restriction(child, {("group", "leadership")})
        c.set_view_restriction(grandchild, None)  # unrestricted itself, hidden by its parents
        edit = c.add_page("KB", "Brand voice", "brand voice")
        c.set_edit_restriction(edit, {("group", "people-ops")})
        planted = 4
    space_pages: dict[str, list[str]] = {}
    for i in range(pages - planted):
        space = rng.choice(sorted(c.spaces))
        siblings = space_pages.setdefault(space, [])
        parent_id = rng.choice([None, *siblings]) if siblings else None
        page = c.add_page(space, f"Page {i + 1}", f"confluence page {i + 1}", parent_id)
        siblings.append(page)
        roll = rng.random()
        if roll < 0.1:
            refs: set[Ref] = {
                ("account", acc[rng.choice(people).email]) for _ in range(rng.randrange(1, 4))
            }
            c.set_view_restriction(page, refs)
        elif roll < 0.15:
            c.set_view_restriction(page, {("group", rng.choice(DEPARTMENTS))})
        elif roll < 0.2:
            c.set_edit_restriction(page, {("account", acc[rng.choice(people).email])})
    return c


def _github(rng: random.Random, people: list[Person], files: int) -> FakeGitHub:
    gh = FakeGitHub("kestrel")
    teams = _by_team(people)
    staff = [p for p in people if p.team != "contractor"]
    with_accounts = [p for p in staff if p.team == "engineering" or rng.random() < 0.4]
    with_accounts += [p for p in people if p.team == "contractor"]
    for p in with_accounts:
        gh.add_account(p.email.split("@")[0].replace(".", "-") + "-gh", p.email)
    logins = {a.email: a.login for a in gh.accounts.values()}
    unverified = rng.choice([p.email for p in with_accounts if p.team == "engineering"])
    gh.accounts[logins[unverified]].verified = False  # planted: an unverified email
    for p in with_accounts:
        if p.team != "contractor":
            gh.add_member(logins[p.email])
    owner = rng.choice([p.email for p in with_accounts if p.team == "engineering"])
    gh.add_member(logins[owner], owner=True)
    gh.add_team("engineering")
    gh.add_team("platform", parent="engineering")  # planted: nested team
    gh.add_team("payments", parent="engineering")
    gh.add_team("support-tools")
    for e in teams["engineering"]:
        if e in logins:
            gh.add_team_member("engineering", logins[e])
            gh.add_team_member(rng.choice(["platform", "payments"]), logins[e])
    for e in teams["support"]:
        if e in logins:
            gh.add_team_member("support-tools", logins[e])

    per_repo = max(1, min(5, files // 4))
    repo_count = max(1, -(-files // per_repo))
    made = 0
    for r in range(repo_count):
        name = f"repo-{r + 1}"
        gh.add_repo(name, "public" if r == 0 or rng.random() < 0.1 else "private")
        repo = gh.repos[name]
        if r == 1:
            repo.team_grants.add("engineering")  # planted: inherited by platform/payments
        elif r == 2:
            repo.collaborators.add(logins[rng.choice(teams["contractor"])])  # planted
        else:
            repo.team_grants.update(t for t in gh.teams if rng.random() < 0.25)
            if rng.random() < 0.1:
                repo.collaborators.add(logins[rng.choice(teams["contractor"])])
        for f in range(per_repo):
            if made == files:
                break
            gh.add_file(name, "README.md" if f == 0 else f"docs/page-{f}.md", f"{name} file {f}")
            made += 1
    return gh


# Readable content, so a semantic search over the synthetic org finds something sensible. Each
# document gets a topic from where it lives (its Drive folder, Confluence space or repo), a title
# and 3-5 sentences on that topic. Content uses its own random stream: it never changes permissions.
TOPICS: dict[str, list[tuple[str, str]]] = {
    "finance": [
        ("Marketing budget", "The FY27 marketing budget is {n}.{d}M, down {p}% on FY26."),
        ("Expense policy", "Expense claims over {n}00 need a director's sign-off."),
        ("Quarter close", "Quarter close runs on the third working day after quarter end."),
        ("Travel policy", "The travel policy caps hotel spend at {n}0 per night."),
        ("Payroll calendar", "Payroll runs on the 25th of each month."),
        (
            "Supplier payments",
            "Suppliers are paid on 30-day terms unless the contract says otherwise.",
        ),
    ],
    "engineering": [
        ("Checkout architecture", "Checkout talks to payments through the order queue."),
        ("Release schedule", "Deploys go out on Tuesdays and Thursdays after the {n}:00 stand-up."),
        ("On-call rotation", "The on-call rotation changes every Monday at 09:00."),
        ("Backup tests", "Postgres backups are restored and tested every week."),
        ("Feature flags", "Feature flags live in the config service and expire after {n} weeks."),
        ("Incident review", "Every incident gets a blameless review within {n} days."),
    ],
    "support": [
        ("Refund playbook", "Refunds over {n}00 need a team lead's approval."),
        ("Response targets", "The first-response target is {n} hours on weekdays."),
        (
            "Outage escalation",
            "Escalate outages to the incident channel and page the on-call engineer.",
        ),
        ("Warranty claims", "Warranty claims need the order number and a photo of the fault."),
        ("Chargebacks", "Chargebacks go to finance within two working days."),
        ("Returns", "Returns are accepted within {n}0 days of delivery."),
    ],
    "leadership": [
        ("Board calendar", "The board meets on the first Thursday of each quarter."),
        ("FY27 priorities", "The FY27 priority is opening {n} new stores in the north."),
        ("Acquisition shortlist", "The acquisition shortlist has {n} outdoor brands on it."),
        ("Pricing decisions", "Price changes above {p}% need the CEO's approval."),
        ("Hiring plan", "The hiring plan adds {n} roles in engineering this year."),
    ],
    "people-ops": [
        ("Holiday requests", "Holiday requests go to your manager two weeks ahead."),
        ("Parental leave", "Parental leave is {n} weeks at full pay."),
        ("Performance reviews", "Performance reviews run every spring and autumn."),
        ("New starters", "New starters get a laptop and a buddy on day one."),
        ("Pension", "The company matches pension contributions up to {p}%."),
        ("Salary bands", "Salary bands are reviewed every January."),
    ],
    "company": [
        ("Staff handbook", "The staff handbook covers conduct, leave and security."),
        ("Office guide", "The office opens at 08:00; visitors sign in at reception."),
        ("Brand voice", "Write the way our customers talk: plain, warm and outdoorsy."),
        ("Security basics", "Lock your screen, use the password manager and report phishing."),
        ("Press kit", "The press kit has logos, store photos and the founding story."),
    ],
}
_SPACE_TOPIC = {key: dept for dept, key in SPACE_KEYS.items()} | {"KB": "company"}


def _text(rng: random.Random, topic: str) -> tuple[str, str]:
    options = TOPICS[topic]
    title, first = rng.choice(options)
    others = rng.sample(options, k=min(len(options), rng.randrange(2, 5)))
    sentences = [first, *(s for _, s in others if s != first)]
    fill = {"n": rng.randrange(2, 10), "d": rng.randrange(0, 10), "p": rng.randrange(2, 15)}
    return title, " ".join(s.format(**fill) for s in sentences)


def _drive_topic(d: FakeDrive, item_id: str) -> str:
    node = d.items[item_id].parent
    while node is not None:
        name = d.items[node].name
        if name == "Board":
            return "leadership"
        if name.lower() in DEPARTMENTS and d.items[node].parent is None:
            return name.lower()
        node = d.items[node].parent
    return "company"


def _write_content(world: World, seed: int) -> None:
    rng = random.Random(f"content-{seed}")
    for file_id in world.drive.files():
        item = world.drive.items[file_id]
        title, body = _text(rng, _drive_topic(world.drive, file_id))
        if item.name.startswith("Doc "):
            item.name = f"{title} ({item.name.removeprefix('Doc ')})"
        item.content = f"{item.name}. {body}"
    for page in world.confluence.pages.values():
        title, body = _text(rng, _SPACE_TOPIC.get(page.space, "company"))
        if page.title.startswith("Page "):
            page.title = f"{title} ({page.title.removeprefix('Page ')})"
        page.content = f"{page.title}. {body}"
    for repo in world.github.repos.values():
        for path in repo.files:
            _, body = _text(rng, "engineering")
            repo.files[path] = f"# {repo.name} {path}\n\n{body}"


def kestrel_world(seed: int, *, people: int = 50, documents: int = 2000) -> World:
    if people < MIN_PEOPLE:
        raise ValueError(f"need at least {MIN_PEOPLE} people (one per department + a contractor)")
    if documents < MIN_DOCUMENTS:
        raise ValueError(f"need at least {MIN_DOCUMENTS} documents to plant every rule")
    rng = random.Random(seed)
    folks = _people(rng, people)
    drive_files = round(documents * 0.5)
    pages = round(documents * 0.3)
    gh_files = documents - drive_files - pages
    world = World(
        folks,
        _drive(rng, folks, drive_files),
        _confluence(rng, folks, pages),
        _github(rng, folks, gh_files),
    )
    _write_content(world, seed)
    return world
