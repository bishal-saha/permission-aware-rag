"""Cut text into overlapping chunks for embedding.

Each chunk is at most `max_chars` characters. A cut is placed, in order of preference, at a
paragraph break, after a sentence, or between words, in the second half of the window, and only
mid-word when a single "word" is longer than the window. The next chunk starts `overlap` characters
before the cut (moved forward to a word start), so a sentence split by a cut is still whole in one
of the two chunks.

`CHUNKER_VERSION` is part of each document's content digest: changing how text is cut re-chunks
(and so re-embeds) every document on the next sync.
"""

import re
from dataclasses import dataclass

CHUNKER_VERSION = "c2"
# A sentence ends at . ! ? followed by space, or at a CJK mark (ideographic full stop, fullwidth
# ! and ?), which no space follows.
_SENTENCE_END = re.compile(r"[.!?][)\"']?\s|[\u3002\uff01\uff1f]")


@dataclass(frozen=True, slots=True)
class Chunk:
    ordinal: int
    text: str
    start: int  # offsets into the parsed text: text[start:end] == chunk.text
    end: int


def _cut(text: str, start: int, hard_end: int, max_chars: int) -> int:
    lo = start + max(1, max_chars // 2)
    window = text[lo:hard_end]
    if (i := window.rfind("\n\n")) >= 0:
        return lo + i
    if matches := list(_SENTENCE_END.finditer(window)):
        return lo + matches[-1].start() + 1
    if (i := max(window.rfind(" "), window.rfind("\n"))) >= 0:
        return lo + i
    return hard_end  # one very long word: cut it


def chunk(text: str, *, max_chars: int = 1200, overlap: int = 150) -> list[Chunk]:
    if max_chars < 2 or not 0 <= overlap < max_chars:
        raise ValueError("need max_chars >= 2 and 0 <= overlap < max_chars")
    n = len(text)
    out: list[Chunk] = []
    start = 0
    while start < n and text[start].isspace():
        start += 1
    while start < n:
        hard_end = min(start + max_chars, n)
        end = n if hard_end == n else _cut(text, start, hard_end, max_chars)
        e = end
        while e > start and text[e - 1].isspace():
            e -= 1
        out.append(Chunk(len(out), text[start:e], start, e))
        if end >= n:
            break
        nxt = max(e - overlap, start + 1)
        if 0 < nxt < e and not text[nxt - 1].isspace() and not text[nxt].isspace():
            space = nxt  # mid-word: move to the next word start (or to the cut)
            while space < e and not text[space].isspace():
                space += 1
            nxt = space
        while nxt < n and text[nxt].isspace():
            nxt += 1
        start = nxt
    return out
