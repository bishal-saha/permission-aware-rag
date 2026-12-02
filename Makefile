.PHONY: check fmt test test-unit leak-test leak-test-incremental bench bench-revocation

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

# The same for the incremental machine (change feeds, identity polls, reconciles, the clock).
leak-test-incremental:
	tools/leak-test 10000 "" incremental

# Recall under row-level security by reader breadth, both query paths (needs an empty database and
# the PARAG_* settings; results in bench/results/).
bench:
	uv run python bench/recall_by_breadth.py

# Revocation latency per source and kind of change on the fake sources (needs an empty database and
# all three PARAG_*_DATABASE_URL settings; results in bench/results/).
bench-revocation:
	uv run python bench/revocation_latency.py
