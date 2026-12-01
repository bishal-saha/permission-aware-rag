"""Fake sources for tests and the demo.

Each fake keeps a source's permissions in that source's own native terms (Drive folders and link
shares, Confluence space permissions and page restrictions, GitHub teams and base permissions) and
answers two questions in two separate code paths:

- the connector maps native permissions to principals, set by set, top down (what parag stores);
- the ORACLE, `can_read(email, external_id)`, decides for one person by walking the native rules
  directly, with no principals involved (what the source would allow).

The leak test requires the two to agree for every person and every document. The oracle never
calls connector code: a helper shared by both would hide a bug in both.
"""
