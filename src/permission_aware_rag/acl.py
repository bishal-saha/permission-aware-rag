"""ACLs as stored: normalised principal lists and their digest.

A document's ACL is a set of principal ids. Stored, it is a sorted list without duplicates, so the
same permissions always give the same bytes, and the digest (SHA-256 of that list, one principal
per line) tells the sync whether anything changed without comparing arrays. An empty ACL is a real
state (nobody may read the document) and has its own digest.
"""

import hashlib
from collections.abc import Iterable

from permission_aware_rag.ingest import chunk as chunker
from permission_aware_rag.ingest import parse as parser
from permission_aware_rag.principals import Principal


def normalise_acl(principals: Iterable[str]) -> tuple[str, ...]:
    """Parsed, de-duplicated and sorted. Raises InvalidPrincipal for a malformed id."""
    return tuple(sorted({str(Principal.parse(p)) for p in principals}))


def acl_digest(principals: Iterable[str]) -> str:
    joined = "\n".join(normalise_acl(principals))
    return "sha256:" + hashlib.sha256(joined.encode()).hexdigest()


def content_digest(content: str, mime_type: str) -> str:
    """Digest of what the chunks are made from: the content, its type, and the parser and chunker
    versions (read at call time, so a version bump re-processes every document on the next sync)."""
    versions = f"{parser.PARSER_VERSION}/{chunker.CHUNKER_VERSION}"
    joined = "\n".join((versions, mime_type, content))
    # surrogatepass: a lone surrogate from a source must not make the digest (and the sync) fail.
    return "sha256:" + hashlib.sha256(joined.encode("utf-8", "surrogatepass")).hexdigest()
