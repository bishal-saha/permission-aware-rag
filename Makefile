.PHONY: check fmt test test-unit leak-test bench

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest

fmt:
	uv run ruff check --fix .
	uv run ruff format .

test:
	uv run pytest

test-unit:
	uv run pytest -m "not db"

# 10,000 random leak-test sequences in parallel shards, one per core up to 8 (logs in .leak-logs/).
leak-test:
	tools/leak-test 10000

# Recall under row-level security by reader breadth, both query paths (needs an empty database and
# the PARAG_* settings; results in bench/results/).
bench:
	uv run python bench/recall_by_breadth.py
