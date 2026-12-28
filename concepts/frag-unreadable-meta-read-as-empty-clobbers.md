---
type: belief
id: frag-unreadable-meta-read-as-empty-clobbers
provenance: klanker#5 - synced workspace.json collapsed to a bare projection
ts: 2026-12-28
---

# Unreadable meta read as empty clobbers on the next merge write

`_json_dict` folds every read failure — missing file, permission denied,
malformed JSON, non-dict payload — into `{}`. That is the right fail-closed
shape for *readers*. On *write* paths that merge onto the prior record
(`update_workspace`, `Workspace.init`, and the same pattern in
agents-relay `_ensure_workspace_origin`), `{}` stops meaning "no file" and
starts meaning "erase every field the caller did not pass."

Observed live: `docker exec` runs as root while the daemon runs as an
unprivileged user. A root-owned `0600` `workspace.json` read as `{}` in the
daemon, and the next reconcile projection (`klanker
project_workspace_devices` → `update_workspace`) rewrote the record to a
bare `{sync_hosts, sync_policy}` — dropping `id`, `label`, `execution`,
`origin_host_id`. It also self-healed the ownership on write, so the fault
re-armed itself on every external root write.

The ruling: absent file and unreadable file are different states. Merge
writers must refuse when the file exists but cannot be parsed into a dict —
never write a kwargs-only payload over it. Guards belong at the write site
(`update_workspace`, `init`), not inside `_json_dict`, because optional-file
readers legitimately want any-error → `{}`.

Open question: whether JSONDecodeError should get the same refusal or a
quarantine-and-rewrite path. Current ruling: refuse — fail closed, the
operator decides to delete the corrupt file.
