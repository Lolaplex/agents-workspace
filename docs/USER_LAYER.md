# USER_LAYER.md — The User Plane

## The four scopes

| Scope | Path | Lifetime | Sync |
| --- | --- | --- | --- |
| **Host** | `<host>` (`~/.agents`) | per machine | never |
| **User** | `<host>/users/<uid>/` | per human, across workspaces | `local` or `synced` — never `shared` |
| **Workspace** | `<host>/workspaces/<id>/` | disposable project/room | `local`/`synced`/`shared` |
| **Repo** | host-local checkouts | per project | git |

The Host is pure infrastructure (keys, secrets, run, cache, logs).
A Workspace is a disposable room agents work in. The **User** plane is the
orthogonal layer in between: the memory, rules, skills, persona templates,
calendar and profile a human carries with them across every workspace and
— when `sync_policy = "synced"` — across devices.

```
<host>/users/<uid>/
  user.json            # id, did, display_name, sync_policy, sync_hosts
  main_client.json     # singular primary client profile (lazy, fixed id)
  memory/              # USER.md, PROJECTS.md, profile.md, notes/, ...
  rules/  skills/  persona-templates/  specialists/
  config.json  calendar.json  store.db
```

Init is strictly lazy: `user.json` only, never empty domain dirs. The
main-client profile is also lazy: readers use `ensure_main_client()` /
`migrate_main_client_plane()` and get exactly one fixed-id
`main_client` entity. Its schema is `id`, `name` (default `"Klanker"`),
`avatar`, `default_model`, `system_prompt`, `voice_profile`, `created_at`.
`id` and `created_at` are immutable, unknown fields are rejected by the
update helper, and there is no delete API. Workspace personas are background
specialists; migration marks their manifests `role: "specialist"` and moves
legacy free-text role values to `role_description` once.

Personal specialists live as slug-bound JSON manifests in the lazy
`specialists/` domain (`<slug>.json`). `write_user_specialist()` validates
the canonical slug, pins `id` to that slug and `role` to `"specialist"`,
requires JSON-serializable object data, and writes atomically;
`list_user_specialists()` returns valid rows sorted by slug and omits
malformed, reserved, or id-mismatched files fail-closed;
`delete_user_specialist()` removes exactly one manifest. The singular client
identity is not a specialist: `default` and `main_client` are reserved and
rejected by both write and delete paths.

## Owner-user convergence

`Host.owner_user_id()` resolves the host's owner deterministically:
`agents.json["owner_user"]` > first valid id in `users.json` > the single
existing `<host>/users/<uid>` dir > a freshly minted `u_<12hex>` id
(persisted atomically). Every device a human pairs converges on the same
owner id instead of minting a new one.

`Host.resolve_user()` maps `""`/`"web"`/`"local"` to the owner, explicit
ids to `<host>/users/<uid>`, and `users.json` aliases to their user key.
Unknown references fail closed (`ValueError`).

## The user-plane privacy boundary

`AGENTS_USER` / `AGENTS_USER_DIR` name at most one explicitly active user
plane. They are never inherited as ambient authority:

- **Containers** never receive them (`runtime._SAFE_AGENTS_ENV` does not
  list them either — containers never inherit host user paths).
- **Solo workspaces** keep the legacy host-owner default for
  non-container roles.
- **Shared workspaces** (`sync_policy = "shared"` **or** more than one
  member in `members.json`) have no owner fallback. A caller may export
  only an explicitly resolved actor plane via `user=` when that uid is
  initialized on the executing host; values inherited in `base` are still
  stripped and never become authority by themselves.
- The member count is fail-closed: a corrupt, unreadable, or malformed
  `members.json` can conceal member rows, so `is_shared()` treats it as
  **shared** (no ambient owner plane). Only a *missing* file is a
  legitimately empty registry. Privacy gates count via
  `read_members_strict()`; `read_members()` stays the tolerant best-effort
  listing for display and read-only lookups, and is useless for counting
  by design.
- `denied_paths(ws)` blocks **all** of `<host>/users/` for ambient shared
  execution. With an active explicit actor uid it isolates every *other*
  user's dir while permitting the actor plane itself; the active user's
  `store.db` remains denied (same contract as `ws/store.db`). Solo
  workspaces use the same other-user isolation plus owner defaulting.

## Typed speaker-profile cards

Member rows in `<ws>/members.json` may carry a bounded `profile` card:
`display_name` (≤80, one line), `language` (BCP-47-ish, ≤16), `tone`
(`normal`/`concise`/`terse`), `style_note` (≤120, one line). Unknown keys
(`system_prompt`, …) are rejected — guests can never smuggle free-form
prompt text through a member row. Profiles survive `add_member` /
`upsert_known_as` upserts and are managed via `set_member_profile`.

## Migration: `--user-split`

`agents-workspace migrate --user-split [--workspace <id>] [--user <uid>]
[--dry-run] [--yes]` moves user-plane artifacts out of a workspace into
`<host>/users/<uid>/`:

- moves: `memory/USER.md`, `PROJECTS.md`, scan/ingest state, `notes/`,
  `projects/`, `staging/`, … plus `rules/`, `skills/`, `calendar.json`
- stays: `traces/`, `personas/`, `store.db`, `memory/projection/`,
  `.index/`, sync state, `members.json`, `workspace.json` — all
  workspace-scoped data is untouched

Every run appends a JSON log under `<host>/logs/`; `--rollback <log>`
reverses the split byte-exactly, identical to the legacy host migration.

## CLI

```
agents-workspace user info [--json]      # resolved user + domain paths
agents-workspace user list [--json]      # all initialized users
agents-workspace user init [--id <uid>] [--name <n>] [--did <did>]
agents-workspace user set-owner <uid>
```
