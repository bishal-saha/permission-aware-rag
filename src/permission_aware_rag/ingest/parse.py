"""Content to plain text. Phase 3 handles text, Markdown and HTML; PDF arrives with Drive (phase 6).

Markdown is kept as Markdown: headings and lists help both the embedder and the person reading a
cited chunk. HTML loses its tags but keeps its block structure as blank lines.
"""

import re
from html.parser import HTMLParser

# Part of every document's content digest: changing how content is parsed (or adding a content
# type) re-processes every document on the next sync.
PARSER_VERSION = "p2"


class UnsupportedContent(ValueError):
    """A content type parag cannot parse yet. The document is stored, with no chunks."""


_BLOCK = {
    "p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "blockquote",
    "pre", "table", "tr", "ul", "ol", "li", "dl", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6",
    "figure", "figcaption", "hr",
}  # fmt: skip
_SKIP = {"script", "style", "noscript", "template", "head", "title"}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            self._skip = 0  # HTML5 lets </head> be left out: the body still counts
        elif tag in _SKIP:
            self._skip += 1
        elif tag in ("br", "td", "th"):
            self.parts.append("\n")
        elif tag in _BLOCK:
            self.parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK:
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    return "".join(parser.parts)


_SURROGATE = re.compile("[\ud800-\udfff]")


def clean(text: str) -> str:
    """Text Postgres can store: no NUL characters, no lone surrogates (both make an INSERT fail,
    and one such document would otherwise fail its whole sync)."""
    return _SURROGATE.sub("\ufffd", text.replace("\x00", ""))


def normalise(text: str) -> str:
    """One space between words, at most one blank line between paragraphs, no edge whitespace."""
    text = clean(text).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub("[ \t\f\v\u00a0]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse(content: str, mime_type: str) -> str:
    kind = mime_type.split(";", 1)[0].strip().lower()
    if kind in ("text/plain", "text/markdown"):
        return normalise(content)
    if kind == "text/html":
        return normalise(_html_to_text(content))
    raise UnsupportedContent(f"cannot parse {kind!r} yet")
