# permission-aware-rag

Most RAG systems copy company documents into a vector store and lose the permissions on the way.
permission-aware-rag syncs documents **and their access permissions** from Google Drive,
Confluence and GitHub, and enforces them **inside Postgres** with row-level security, so a query
can only ever see chunks the asking user may open at the source.

> **The invariant:** no query returns a chunk the user cannot open in the source system.

**Status:** phase 1 of 9 (schema, row-level security, identity graph). Not usable yet.

## Licence

MIT. See [LICENSE](LICENSE).
