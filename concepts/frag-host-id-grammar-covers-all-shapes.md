---
type: belief
id: frag-host-id-grammar-covers-all-shapes
provenance: sigmanas host re-minted host_id on every container recreate; pinning identity to agents-keys DID surfaced the default_host 400
ts: 2026-12-10
---

# Host-id grammars must accept every shape host_id() can emit

`Host.host_id()` resolves `agents.json` > agents-keys DID > minted
`host_<uuid4hex>` — so the host-id space is three shapes, not one. Any
validator guarding a field that stores a host id (`default_host`,
`origin_host_id`, peer ids) must accept all of them, or DID-bound hosts
become second-class: un-settable, un-bindable, silently dropped on read.

The failure that planted this belief: `_HOST_ID_RE` forbade ":" and
capped at 64 chars. A NAS pinned to `did:key:...` (the durable answer to
`agents.json` being wiped between container recreates) could not be named
as `default_host` — PATCH answered 400 even though `host_id()` returned
exactly that value. The grammar now mirrors `_ORIGIN_HOST_ID_RE`.

The general ruling: the id space a producer emits is the contract; a
validator narrower than that contract is a bug at the write boundary,
not a safety feature. When a new id shape lands (DID today), extend the
grammar — never special-case the shape at call sites.

Open question: should there be ONE shared host-id grammar constant so a
fourth shape cannot drift validators apart again?
