.PHONY: check fmt test test-unit leak-test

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
