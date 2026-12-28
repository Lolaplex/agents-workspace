---
type: belief
id: frag-corrupt-members-registry-fails-closed
provenance: QA-verified privacy-gate inversion — a corrupt members.json read as solo and opened the user plane in a potentially shared workspace
ts: 2026-12-11
---

# A corrupt members registry fails closed, never solo

`members.json` is the artifact the shared-workspace privacy gate counts.
Any read of it that cannot account for every byte — malformed JSON, wrong
top-level shape, a row that is not a member object — is not an empty
registry: it is an unknown one. Unknown membership resolves toward
maximum privacy.

The failure that planted this belief: the tolerant reader returned `[]`
for a corrupt file, and `is_shared()` even caught every exception into
`False` — the exact inversion of fail-closed, commented as "unreadable
members is solo, not shared". A workspace whose member file was corrupted
opened the user plane (`AGENTS_USER` export, memory resolution, rules
layering) in what could be a multi-member workspace.

The ruling has three parts:

1. A *missing* file is a legitimate empty registry — no rows were written
   yet. Absence is the only shape that may read as zero members.
2. An existing but unparseable or misshapen file is corruption. Even a
   row-level defect (a non-dict entry, an id-less object) can conceal a
   member, so for counting there is no such thing as partial validity:
   strict reads are all-or-nothing, pinned in
   `tests/test_members.py::MembersStrict`.
3. The tolerant best-effort listing still exists for display and
   read-only lookups, but it is useless for counting by design — and any
   operation that *rewrites* the registry (add/remove/upsert/revoke/
   profile/migrate) must read strict, because rewriting from a tolerant
   read amplifies corruption into silent membership loss, and a registry
   rebuilt below two members flips the gate open for real. Repair is a
   pure write (`write_members`), never a tolerant read-modify-write.

The same shape recurs across the codebase's ownership fields — reads are
fail-closed everywhere (`sync_policy`, `sync_hosts`, `execution`). Member
counting was the one gate that inverted the direction because it reused a
display-grade reader for a security decision. The general ruling: the
privacy gate may never consume a best-effort parse of the artifact it
guards; strictness belongs to the question, not to convenience.

Open question: corruption currently only closes the gate silently —
should `agents-workspace doctor` surface a corrupt `members.json` as a
loud repair prompt so operators learn the registry needs rewriting rather
than experiencing an unexplained loss of the user plane?
