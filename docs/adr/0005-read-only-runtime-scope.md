# ADR 0005: Read-only runtime scope and deferred authority

## Status

Accepted for the experimental application.

## Context

Phase 3 had to prove the read half of the central loop — understand, resolve,
retrieve, verify — without acquiring any authority. The risk in this phase is not
that a read fails; it is that model output quietly becomes Evidence, that an
unbounded fan-out of reads appears, or that a response implies an action ran.

Phase 2 already seals a durable `TurnSnapshot`. Driving the read runtime from that
snapshot would have forced revision-fence and supersede semantics into the same
change, so the two paths were kept separate on purpose and are joined in Phase 4.

## Decision

- GPT is called for structured understanding only. It returns a strict schema and is
  treated as inference; it never produces Evidence, authorization, or execution.
- The two-call model budget is spent on the understanding call plus at most one
  bounded retry. It is not a second composition call.
- Response composition is fully deterministic. Templates cover `en`, `pl`, `de`, and
  `ru`, and an unrecognized language falls back to `en` rather than to a model call.
- The resolver selects one exactly pinned, Active and Published scenario and verifies
  tenant scope, version, and dependency lock. It selects; it does not route across
  competing scenario assignments.
- Reads are planned before they run. Duplicate reads coalesce by signature, execution
  proceeds in waves bounded by `max_parallel_read_tools`, and budget is reserved in
  MongoDB before it is spent so a crashed run cannot overspend.
- Every stage re-checks the run deadline. An expired deadline fails closed rather than
  returning a partial answer.
- The read runtime is reached only through the admin simulator, which builds its own
  isolated synthetic run context. The simulator is refused outright in the production
  environment because it bypasses durable ingress.
- A simulation id is single-use. A replay is rejected with a conflict instead of being
  served from a stored result, because durable run persistence does not exist yet.

## Consequences

- The revision fence and supersede rules are not exercised end to end. The simulator
  pins `conversation_revision` to a constant, so a run cannot yet be superseded by a
  later fragment. This is the main correctness gap Phase 4 must close.
- The acceptance criterion of three independent scenario packs is not demonstrable
  while a single published scenario answers every intent.
- A user writing outside the four template languages receives an English response. The
  platform is multilingual only to the extent the templates are.
- The recent-history tool is registered and granted but no scenario binding consumes
  it, so conversation context does not currently reach understanding.
- There is no frozen evaluation set. The eval-first gate is therefore not satisfied,
  and prompt or model changes cannot yet be judged by anything except unit tests. This
  must land before understanding prompts are tuned against real traffic.
- Observability is stdlib logging only. There is no distributed trace tying a run to
  its model call, reads, and verification decision.
- The Angular console has no dependency lockfile, so frontend builds are not
  reproducible and a transitive update can change behaviour without a code change.

## Production migration gate

Before this runtime drives anything other than a simulator, join it to the sealed turn
so runs carry the real conversation revision, implement supersede at the revision fence,
freeze an evaluation set with the critical invariants asserted at 100%, add trace
propagation across understanding and reads, commit a frontend lockfile, and replace
single-use simulation ids with durable run records that can be replayed for audit.
