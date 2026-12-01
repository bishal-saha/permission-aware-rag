import pytest

from permission_aware_rag.ingest.parse import UnsupportedContent, parse


def test_plain_and_markdown_pass_through_with_whitespace_normalised() -> None:
    text = "  # Refunds\r\n\r\n\r\n\r\nOver 500\t\tneeds   approval.  \n"
    assert parse(text, "text/markdown") == "# Refunds\n\nOver 500 needs approval."
    assert parse(text, "text/plain") == "# Refunds\n\nOver 500 needs approval."


def test_html_keeps_blocks_and_drops_scripts() -> None:
    html = (
        "<html><head><style>p{color:red}</style><script>alert(1)</script></head>"
        "<body><h1>Refunds</h1><p>Over 500 needs <b>approval</b>.</p>"
        "<ul><li>Tom &amp; Jerry</li><li>Caf&eacute;</li></ul>line<br>break</body></html>"
    )
    assert parse(html, "text/html") == (
        "Refunds\n\nOver 500 needs approval.\n\nTom & Jerry\n\nCafé\n\nline\nbreak"
    )


def test_mime_parameters_are_ignored() -> None:
    assert parse("<p>x</p>", "text/html; charset=utf-8") == "x"


def test_unknown_type_is_refused() -> None:
    with pytest.raises(UnsupportedContent):
        parse("%PDF-1.7", "application/pdf")
