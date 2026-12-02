# Benchmarks

| Script | Measures |
|---|---|
| `recall_by_breadth.py` | Recall@k, fill rate and latency of the HNSW query path against the exact path, at reader breadths from 0.1 % to 100 %, all under row-level security; which path `auto` picks |
| `revocation_latency.py` | For each source and kind of revocation on the fake sources: which pass hides it, how long that pass takes, the worst case under the default schedule and the fail-closed bound (needs the owner connection too, to line the database clock up with the fake Drive's) |

Run against an empty database (the Compose one after `docker compose down -v && up`), with the
same `PARAG_*` settings as the CLI:

```console
$ make bench                      # 100,000 chunks, 50 queries, k = 10
$ uv run python bench/recall_by_breadth.py --chunks 20000 --queries 20   # quicker
$ make bench-revocation           # 2,000 documents, 5 trials per kind of revocation
```

Results are written to `bench/results/` (Markdown + JSON) and printed. See
[docs/benchmarks.md](../docs/benchmarks.md) for the method and how to read them.
