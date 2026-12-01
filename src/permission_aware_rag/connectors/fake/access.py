"""What the source says about one person and one document (the oracle's answer)."""

from enum import StrEnum


class Access(StrEnum):
    READ = "read"
    """The source lets the person open it: parag must return it."""
    NONE = "none"
    """The source does not: parag must never return it."""
    LINK_ONLY = "link-only"
    """Only through an unlisted link share (anyone/domain with discovery off). The person can open
    it if they have the link, but parag cannot know who has it, so by default it is not returned.
    With `include_link_shares` it is treated as READ."""
    UNVERIFIED_IDENTITY = "unverified-identity"
    """The source lets this account open it, but parag cannot tie the account to the person's
    email (hidden or unverified email). Not returned: fail closed."""


def must_return(access: Access, *, include_link_shares: bool) -> bool:
    return access is Access.READ or (include_link_shares and access is Access.LINK_ONLY)
