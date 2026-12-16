# Adversarial Code Review Rubric

This skill uses a two-pass **Generator → Critic** workflow so the final HTML report surfaces high-signal risks without flooding reviewers with speculative nitpicks.

## Pass 1: Generator (Comprehension & Discovery)

Before judging any single line, establish system context:

1. **Map the execution path**: Trace entry points, callers, state transitions, persistence, and external boundaries. Identify which nodes in that path are unchanged, modified, added, or removed.
2. **Group by change theme**: Cluster related files into logical themes (`change_groups`) such as "Auth middleware refactor" or "Short-link redirect handling" rather than reviewing alphabetically.
3. **Scan high-leverage failure classes**:
   - **Correctness & invariants**: off-by-one, null/empty inputs, partial failure cleanup, state divergence, wrong boolean polarity, broken defaults.
   - **Concurrency & ordering**: race conditions, non-atomic writes, stale cache/snapshot reuse, retry storms.
   - **Security & trust boundaries**: untrusted input interpolation, SSRF/redirect bypass, path traversal, secret leakage, privilege escalation, XSS.
   - **API & data compatibility**: schema/wire-format breaking changes, migration ordering, backward-incompatible CLI/config flags.
   - **Observability & test gaps**: silent error swallowing, missing negative-path tests for critical branches.

## Pass 2: Critic (Adversarial Verification)

Challenge every candidate finding from Pass 1 before admitting it into `findings`:

1. **Verify against real code**: Read surrounding callers, guards, type signatures, and tests. Do not assume a bug exists solely from a diff hunk in isolation.
2. **Require a concrete failure path**: State the exact input, state, or sequence of calls that triggers the defect and the observable consequence.
3. **Eliminate false positives**:
   - Drop findings already prevented by upstream validation, framework guarantees, or caller contracts.
   - Drop purely stylistic preferences when the codebase already uses that style consistently.
   - Record important "looks suspicious at first glance, verified safe" checks in `verified_safe` so human reviewers do not waste time re-checking them.
4. **Calibrate severity honestly**:
   - **P0 (Blocker)**: Data loss/corruption, security vulnerability, guaranteed crash/outage on normal paths, or severe contract regression.
   - **P1 (High)**: Concrete bug on realistic edge cases, broken error handling, significant performance/resource regression, or missing guard on a risky boundary.
   - **P2 (Medium)**: Maintainability hazard, brittle assumption, partial test gap on non-trivial logic, or minor UX/error-message defect.
   - **P3 (Note)**: Optional cleanup, clarity improvement, or follow-up suggestion that does not block merge.

## Verdict Mapping

Choose `verdict` strictly from confirmed findings:

- `request_changes`: Any confirmed `P0`, or unresolved `P1` bugs that compromise correctness/security.
- `approve_with_comments`: No `P0`; only `P2`/`P3` items or minor `P1` edge-case improvements with clear low-risk fixes.
- `approve`: No confirmed issues (`findings` may be empty); change is verified and ready.
- `needs_discussion`: Significant architectural trade-off or ambiguous product requirement that code alone cannot resolve.
