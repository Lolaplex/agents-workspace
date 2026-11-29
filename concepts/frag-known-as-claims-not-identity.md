---
type: belief
id: frag-known-as-claims-not-identity
provenance: multi-user chat architecture - provider handles were being treated as people
ts: 2026-11-29
---

# Known-as claims are not identity

A provider binding can attach a workspace member to a stable provider subject,
but it never makes mutable presentation fields canonical. `subject`,
`username`, `display_name`, and `server_nick` answer different questions and
must remain separate claims.

The ruling: identity resolution is fail-closed. One active provider/subject
binding may resolve to at most one workspace member; ambiguity is an operator
corrective action, not a first-match guess. Link correction is likewise a new
fact — revocation or rebind — never a rewrite of the historical claim.

A portable identity envelope may collect several such bindings under one
`did:web` subject, but the rich workspace-scoped claims are not the public DID
document. The DID document stays minimal; private or workspace-scoped bindings
travel only where the workspace policy allows them.

Open question: which proofs are strong enough to mint the first binding for a
human in an existing single-user workspace without operator friction?
