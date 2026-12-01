"""A tiny Kestrel Outfitters workspace for the phase-1 demo (`parag demo seed`).

Four people, five documents across three sources, and one nested group:
bob is in the GitHub team kestrel/platform, which is inside the Drive group engineering.
"""

from datetime import timedelta

from sqlalchemy import Connection, insert, text

from permission_aware_rag.identity.graph import add_membership, add_source
from permission_aware_rag.principals import domain, group, repo_team, user
from permission_aware_rag.store.tables import chunks, documents
from permission_aware_rag.sync import freshness

# The demo is a snapshot with no source behind it to sync from, so its sources are vouched for
# once, for a long time; a real source goes stale (and hidden) when its sync stops.
DEMO_MAX_AGE = timedelta(days=3650)


def vouch_for_demo(conn: Connection, source: str) -> None:
    freshness.ensure_state(conn, source, dict.fromkeys(freshness.KINDS, DEMO_MAX_AGE))
    for kind in freshness.KINDS:
        freshness.set_max_age(conn, source, kind, DEMO_MAX_AGE)
    freshness.vouch(conn, source, freshness.KINDS, freshness.clock(conn))


ALL_STAFF = group("gdrive", "all-staff")
FINANCE = group("gdrive", "finance")
ENGINEERING = group("gdrive", "engineering")
SUPPORT = group("confluence", "support")
PLATFORM = repo_team("kestrel", "platform")
DAVE = user("dave@contractor.example")

PEOPLE = {
    "alice@kestrel.example": "finance",
    "bob@kestrel.example": "engineering (via the GitHub team kestrel/platform)",
    "carol@kestrel.example": "support",
    "dave@contractor.example": "an outside contractor",
}

DOCUMENTS: list[tuple[str, str, str, list[str], str]] = [
    ("gdrive", "handbook", "Staff handbook", [str(ALL_STAFF)],
     "Holiday requests go to your manager two weeks ahead."),
    ("gdrive", "fy27-budget", "FY27 budget", [str(FINANCE)],
     "FY27 marketing budget is 1.2M, down 8% on FY26."),
    ("gdrive", "architecture", "Architecture overview", [str(ENGINEERING)],
     "Checkout talks to payments through the order queue."),
    ("github", "checkout-readme", "checkout-service README", [str(PLATFORM)],
     "Run make dev to start checkout locally."),
    ("confluence", "refunds", "Refund playbook", [str(SUPPORT), str(DAVE)],
     "Refunds over 500 need a team lead's approval."),
]  # fmt: skip


def reset(conn: Connection) -> None:
    conn.execute(
        text(
            "DELETE FROM parag.chunks; DELETE FROM parag.documents; "
            "DELETE FROM parag.identity_links; DELETE FROM parag.memberships; "
            "DELETE FROM parag.sources; "
            # No embeddings are left, so no model is bound to the index any more.
            "DELETE FROM parag.embedding_index; DELETE FROM parag.principal_stats; "
            "UPDATE parag.chunk_stats SET chunks = 0, refreshed_at = now()"
        )
    )


def seed(conn: Connection) -> None:
    for source in ("gdrive", "github", "confluence"):
        add_source(conn, source)
        vouch_for_demo(conn, source)
    add_membership(conn, domain("kestrel.example"), ALL_STAFF)
    add_membership(conn, user("alice@kestrel.example"), FINANCE)
    add_membership(conn, user("bob@kestrel.example"), PLATFORM)
    add_membership(conn, PLATFORM, ENGINEERING)
    add_membership(conn, user("carol@kestrel.example"), SUPPORT)
    for source, external_id, title, acl, body in DOCUMENTS:
        doc_id = conn.execute(
            insert(documents)
            .values(source=source, external_id=external_id, title=title, acl_principals=acl)
            .returning(documents.c.id)
        ).scalar_one()
        conn.execute(
            insert(chunks).values(document_id=doc_id, ordinal=0, text=body, acl_principals=acl)
        )
