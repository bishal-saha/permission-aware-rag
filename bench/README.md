# Benchmarks

| Script | Measures |
|---|---|
| `recall_by_breadth.py` | Recall@k, fill rate and latency of the HNSW query path against the exact path, at reader breadths from 0.1 % to 100 %, all under row-level security; which path `auto` picks |

Run against an empty database (the Compose one after `docker compose down -v && up`), with the
same `PARAG_*` settings as the CLI:

```console
$ make bench                      # 100,000 chunks, 50 queries, k = 10
$ uv run python bench/recall_by_breadth.py --chunks 20000 --queries 20   # quicker
```

Results are written to `bench/results/` (Markdown + JSON) and printed. See
[docs/benchmarks.md](../docs/benchmarks.md) for the method and how to read them.
