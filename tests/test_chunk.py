import itertools

from hypothesis import given, settings
from hypothesis import strategies as st

from permission_aware_rag.ingest.chunk import chunk

words = st.text(alphabet="abcdefghij", min_size=1, max_size=12)
paragraph = st.lists(words, min_size=1, max_size=80).map(" ".join)
document = st.lists(paragraph, min_size=0, max_size=12).map("\n\n".join)


def test_empty_text_has_no_chunks() -> None:
    assert chunk("") == []
    assert chunk("   \n\n ") == []


def test_short_text_is_one_chunk() -> None:
    [only] = chunk("Refunds over 500 need approval.")
    assert (only.ordinal, only.text, only.start) == (0, "Refunds over 500 need approval.", 0)


def test_long_text_prefers_paragraph_breaks() -> None:
    paras = [f"Paragraph {i}. " + "word " * 40 for i in range(10)]
    chunks = chunk("\n\n".join(p.strip() for p in paras), max_chars=600, overlap=50)
    assert len(chunks) > 1
    assert all(c.text.startswith("Paragraph") or c.start > 0 for c in chunks)
    assert chunks[0].text.endswith("word")  # cut at a break, not mid-word


@settings(max_examples=200)
@given(document, st.integers(200, 1500), st.integers(0, 150))
def test_chunks_are_bounded_ordered_and_cover_the_text(
    text: str, max_chars: int, overlap: int
) -> None:
    chunks = chunk(text, max_chars=max_chars, overlap=overlap)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert 0 < len(c.text) <= max_chars
        assert text[c.start : c.end] == c.text
    for a, b in itertools.pairwise(chunks):
        assert a.start < b.start  # progress
        assert b.start <= a.end or not text[a.end : b.start].strip()  # gaps are whitespace only
    covered = set().union(*(range(c.start, c.end) for c in chunks)) if chunks else set()
    assert all(i in covered for i, ch in enumerate(text) if not ch.isspace())


def test_deterministic() -> None:
    text = "\n\n".join("alpha beta gamma " * 30 for _ in range(5))
    assert chunk(text) == chunk(text)
