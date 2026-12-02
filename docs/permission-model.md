# Permission model

How each source's native permissions become **principals** on a document, rule by rule. Every
rule has a fixture test that checks the fake source's oracle against a hand-written expectation,
then checks sync and row-level security against the oracle. Anything not listed here grants
nothing: **unknown means deny**.

Until the real connectors arrive (phases 5–7), these rules are proven on **fake sources only**.
The fakes model each source's documented behaviour; a real-source run will check the models.

## Principals

| Principal | Who holds it |
|---|---|
| `user:<email>` | that person (lower-cased, verified email) |
| `group:<source>:<id>` | members of that source's group, including members of nested groups |
| `domain:<domain>` | everyone whose email is at that domain |
| `public:<source>` | everyone who may use this deployment |
| `repo-team:<org>/<team>` | reserved for `explain` (phase 8); not put on ACLs in v1 |

A document's ACL is a set of principals; a person may read it when they hold **any** of them
(the row-level security policy is an array overlap). Rules that need **all** of several conditions
are flattened to individual users at sync time.

## Google Drive (`gdrive`)

| Native rule | Becomes | Fixture |
|---|---|---|
| user permission (any role) | `user:<email>` | `test_direct_user_share` |
| group permission | `group:gdrive:<group email>`; group members as memberships, nested groups included | `test_nested_group`, `test_group_cycle_ends` |
| a file inherits its folders' permissions | the union up the folder chain | `test_folder_inheritance_three_levels_deep` |
| `inheritedPermissionsDisabled` (limited access) on an item | the chain stops at that item | `test_limited_access_folder_cuts_inheritance`, `test_file_with_inheritance_disabled_keeps_only_its_own` |
| `view = metadata` | nothing (sees that it exists, not its content) | `test_view_metadata_grants_no_content` |
| `expirationTime` at or before now | nothing | `test_expiry_before_and_after_now`, `test_expiry_takes_effect_on_the_next_sync` |
| domain permission, discoverable | `domain:<domain>` | `test_domain_discoverable_vs_link_only` |
| anyone permission, discoverable | `public:gdrive` | `test_anyone_discoverable_vs_link_only` |
| domain or anyone, **link only** (`allowFileDiscovery = false`) | nothing by default; `domain:`/`public:gdrive` with `include_link_shares` | same two tests, and `test_synced_drive_matches_the_oracle[True]` |
| folders | not documents | `test_folders_are_not_documents` |

Not supported, so never granted: shared drives, "publish to the web", target audiences.

## Confluence (`confluence`)

| Native rule | Becomes | Fixture |
|---|---|---|
| space "view" granted to a group | `group:confluence:<name>`; members as memberships | `test_space_read_via_group_and_account` |
| space "view" granted to an account | the account, resolved to `user:<email>` | same |
| no space access | nothing, whatever the page says | `test_no_space_access_means_no_page`, `test_restriction_does_not_grant_beyond_space_access` |
| a view restriction on the page **or any ancestor** | **flattened**: the accounts that have space access AND are in every restriction up the chain | `test_restricted_parent_hides_an_unrestricted_child`, `test_restrictions_on_parent_and_child_intersect` |
| an empty view restriction | nobody | `test_empty_view_restriction_hides_from_everyone` |
| edit restrictions | no effect on reading | `test_edit_restriction_hides_nothing` |
| an account whose email is hidden | no identity link, so no access | `test_hidden_email_is_unverified_identity` |

Flattened ACLs list users, so a group membership change rewrites them on the next sync
(`test_group_change_reaches_a_flattened_acl_on_resync`). Unrestricted pages keep the group as a
group, and a membership change needs no ACL rewrite.

Not supported, so never granted: anonymous access, space-admin override of restrictions, RBAC
content roles.

## GitHub (`github`)

| Native rule | Becomes | Fixture |
|---|---|---|
| public repo | `public:github` | `test_public_repo_is_readable_by_anyone` |
| private repo | its effective collaborators (`affiliation=all`) as logins, resolved to `user:<email>` | below |
| … org owners | included | `test_private_repo_owner_only_by_default` |
| … base permission `read` | every org member included | `test_base_read_covers_members_not_outsiders` |
| … outside collaborators | included | `test_outside_collaborator` |
| … team grant, and every team nested under it | members included (not the parent team's members when only the child is granted) | `test_team_grant`, `test_child_team_inherits_parent_grant_not_the_reverse` |
| leaving the org | leaves every team | `test_leaving_the_org_leaves_teams` |
| unverified email | no identity link, so no access | `test_unverified_email_is_unverified_identity` |
| a login's email changes | access moves with it on the next sync | `test_reassigned_email_moves_access` |

Teams and the base permission do not appear on ACLs; they are kept for `explain` (phase 8).
Not supported, so never granted: internal repos, custom repository roles, enterprise access.

## Identity

Sources that do not identify people by email (Confluence account ids, GitHub logins) hand the
sync **source user ids**. The sync resolves them through `identity_links`, and only a link the
source marks **verified** counts. An unresolvable user gets no access and is counted in the sync
report (`unresolved_users`).

## How changes reach parag

Events only speed things up; the reconcile is the safety net. Each fake records an event only
where its real API reports one, and every kind of native change is tagged with the pass that
catches it (`connectors/fake/feed.py`, `CATCHES` in each fake). The incremental leak test holds
the mapping to that, and `bench/revocation_latency.py` times it.

| Source | Change feed (`changes`) | Identity poll (`identity`) | Only the reconcile | Time alone |
|---|---|---|---|---|
| Drive (changes API) | share added or removed, role or `view` changed, link discovery changed, limited access toggled, move, new file, edit, rename, delete (a folder's change reaches every file below it) | Google group membership (never in the Drive feed) | `include_link_shares` changed (parag's own mapping) | a share's `expirationTime` passing (row-level security hides the document at that moment) |
| Confluence (v1: CQL polling) | page edited, renamed or created | group membership, an account's email shown or hidden (flattened ACLs are re-read) | view restrictions, space permissions, moves, deletions | - |
| GitHub (App webhooks) | `push` (files), `member` (collaborators), `team_add` / `team` (a team's repo grant, re-parenting), `membership` / `organization` (team and org membership), `repository` (visibility) | an account's email or its verification (not org events) | the org base permission (no webhook) | - |

A change feed that loses its history (a cursor too old) says so (`complete=False`), and the pass
queues a reconcile instead of guessing.

## The oracle's answers

| Answer | Meaning | parag must |
|---|---|---|
| `read` | the source lets this person open it | return it |
| `none` | the source does not | never return it |
| `link-only` | only through an unlisted link share | not return it (unless `include_link_shares`) |
| `unverified-identity` | the source allows the account, but parag cannot tie it to the person | not return it |

The leak check fails on any **leak** (returned, not allowed) and on any **over-denial** (allowed,
not returned): see `src/permission_aware_rag/leakcheck.py`.

## Fidelity notes (to check against the real sources)

Each of these is modelled conservatively (it can only cause over-denial, never a leak) and is
checked in the real-source phase:

- **Drive:** limited-access folders are modelled in My Drive; confirm that
  `inheritedPermissionsDisabled` behaves the same there as in shared drives (phase 6). Deleted
  permissions (`permission.deleted`), `view=published` and trashed files are not modelled; the real
  connector must skip them.
- **Confluence:** archived and trashed pages and deactivated accounts are not modelled (phase 7).
- **GitHub:** base permissions above `read`, internal repos and pending invitations are not
  modelled; whether a removed org member keeps a direct collaborator grant is confirmed in phase 5.
  Repository renames, transfers and deletions and team deletions are not modelled in the feed
  either; repo-level events expand to the repo's current files only.
- **Drive folder deletion:** the fake reports every file below a deleted folder. If the real feed
  reports only the trashed folder, the files below cannot be found from it once it is gone; the
  real connector must keep the folder tree (or re-read the whole source) when a folder vanishes.
