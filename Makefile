.PHONY: check fmt test test-unit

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
