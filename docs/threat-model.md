# Threat model (phase 1 draft)

This grows with the project. Phase 1 covers the database layer only.

## The invariant

> No query returns a chunk the user cannot open in the source system.

In phase 1 this reduces to: **a query connection sees only rows whose `acl_principals` overlap
the principals set for its transaction**, and sees nothing when none are set.

## Trust boundary

| Trusted | Not trusted |
|---|---|
| The query service code that calls `scoped()` with a user's expanded principals | The caller's question text; anything a source returns |
| Postgres, its roles and policies | Any SQL not written by the service |
| The identity of the caller, as established by the service (IdP token or trusted header, phase 3) | |

## What enforces it

1. **Row-level security** on `parag.documents` and `parag.chunks`, `ENABLE` + `FORCE`, with one
   read policy for `parag_query`: `acl_principals && (SELECT parag.current_principals())`.
2. **Fail closed:** `current_principals()` returns an empty array when the setting is unset, empty
   or blank. It never raises.
3. **Transaction-local principals:** `set_config('parag.principals', …, true)` inside `scoped()`,
   which is read-only and always rolls back.
4. **Role hygiene, checked at connect time** (`make_query_engine`, `parag db doctor`): the query
   login is not a superuser, cannot become a superuser or a `BYPASSRLS` role, does not own (and
   cannot become the owner of) any table in `parag`, is a member of `parag_query`, is not a member
   of `parag_ingest`, and cannot write content tables.
5. **No definer-rights views** in `parag` (a test fails if one appears).
6. **Principal ids are validated** before they reach the setting: no control characters, so no
   newline can split one principal into two.

## Known limits (stated, not hidden)

- **`set_config` is available to any SQL the query role runs.** A SQL-injection bug in the query
  service could widen its own principals. Row-level security cannot defend against SQL written by
  the trusted service; the defence is that the service never builds SQL from caller input (bound
  parameters only) and never accepts SQL from callers.
- **The query role can read the identity tables** (`memberships`, `sources`, `identity_state`) to
  expand principals. Group membership is therefore visible to the service, not to end users.
- **Counts and timing.** Row-level security filters rows, but an API that returns totals or takes
  measurably longer for hidden matches can leak their existence. The query API (phase 3) returns no
  totals; timing is measured in the benchmarks.
- **Copied content.** If a user who may read a document pastes it somewhere else, the copy has the
  permissions of where it was pasted. Out of scope.
