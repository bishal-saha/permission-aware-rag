"""A real embedding model, end to end. Skipped unless the `local` extra is installed and
PARAG_TEST_MODEL names a model (CI's `model` job uses all-MiniLM-L6-v2; the default is granite):

    uv sync --extra local
    PARAG_TEST_MODEL=sentence-transformers/all-MiniLM-L6-v2 uv run pytest -m model
"""

import importlib.util
import math
import os

import pytest

MODEL = os.environ.get("PARAG_TEST_MODEL", "")
pytestmark = [
    pytest.mark.model,
    pytest.mark.skipif(
        not MODEL or importlib.util.find_spec("sentence_transformers") is None,
        reason="set PARAG_TEST_MODEL and install the local extra",
    ),
]


@pytest.fixture(scope="module")
def embedder():  # type: ignore[no-untyped-def]
    from permission_aware_rag.ingest.embed import make_embedder

    return make_embedder(MODEL)


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_dimension_and_normalisation(embedder) -> None:  # type: ignore[no-untyped-def]
    assert embedder.name == MODEL
    assert embedder.dim == 384
    [v] = embedder.embed(["Refunds over 500 need a team lead's approval."])
    assert len(v) == 384
    assert math.isclose(sum(x * x for x in v), 1.0, rel_tol=1e-3)


def test_meaning_not_just_words(embedder) -> None:  # type: ignore[no-untyped-def]
    q, refund, budget = embedder.embed(
        [
            "Who has to sign off on giving a customer their money back?",
            "Refunds over 500 need a team lead's approval.",
            "The FY27 marketing budget is 1.2M, down 8% on FY26.",
        ]
    )
    assert cosine(q, refund) > cosine(q, budget)
