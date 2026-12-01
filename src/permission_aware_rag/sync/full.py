"""Full sync of one connector: the reconcile pass (see `engine.py`), kept under its phase-2 name.

The caller owns the transaction (`with ingest_engine.begin() as conn: full_sync(conn, c)`), so a
failure anywhere leaves the previous state untouched: readers never see half a sync, and a
half-applied revocation cannot become a half-applied grant.
"""

from permission_aware_rag.sync.engine import SyncReport
from permission_aware_rag.sync.engine import reconcile as full_sync

__all__ = ["SyncReport", "full_sync"]
