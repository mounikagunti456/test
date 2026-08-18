# Evidence

One directory per run. Each contains:

| file | what it is |
|---|---|
| `run.jsonl` | append-only structured event log, redacted at write time |
| `result.json` | the machine-readable result contract (replay runs) |
| `artifact.json` | the capability that was compiled (discovery runs) |
| `transcript.json` | the raw model exchange, redacted (discovery runs) |
| `NNN_*.png` | screenshots — every observation during discovery, and every failure or escalation |

Runs are named `<kind>-<timestamp>-<id>`. Regenerate everything with
`./demo/full_demo.sh`.

## Index of the recorded runs

| run | what it demonstrates | result |
|---|---|---|
| `discovery-…173813` | **the discovery run** — LLM drives the live UI, artifact compiled | `member.read_share_savings_balance` v1, 7 steps |
| `replay-…174128` | deterministic replay, *different* member, no model | `success`, 4 outputs, <1 s |
| `replay-…174132` | not-found while the detector was still an unverified guess | `failure` `target_not_found` — honest and debuggable |
| `discovery-…173907` | **outcome-learning run** — observes the real `MSC-204` text | merged as v2 |
| `replay-…174151` | same input after v2 | `business_outcome` `MEMBER_NOT_FOUND` |
| `replay-…174154` | restricted member | `business_outcome` `ACCESS_DENIED` |
| `replay-…174210` | two injected HTTP 503s absorbed by `reload` | `success` + recoveries in the step report |
| `replay-…174217` / `…174513` | replaying the commit **unapproved** | `escalated` `AUTHORISATION_REQUIRED` |
| `discovery-subaccount-…174336` | **irreversible action blocked, human authorises and posts** | `member.open_subaccount` v1, `s13_commit` marked irreversible |
| `replay-…174519` | replaying it **approved** | `success`, account `12223-03` created |
| `handoff-…174530` | **session expiry → human takes the live session → resume** | `success`, 1 intervention, 7 operator actions |
| `replay-tenant-…174541/43/45` | **cross-tenant reuse** — base artifact on tenant B (4 drift signals), tenant A, then tenant B with the variant (7/7 semantic) | all `success` |

## What each run shows

### `discovery-*` — the model driving the real UI

The first discovery run is the heart of the project: an LLM signs on to the
console, navigates the frameset, searches a member, opens the result row and
reads the balance, and the run is compiled into
`artifacts/member.read_share_savings_balance.v1.json`.

Worth grepping in `run.jsonl`:

```bash
jq -r 'select(.event=="tool_call") | "\(.tool) \(.args.why // .args.url // "")"' run.jsonl
jq -r 'select(.event=="outcome_declared")' run.jsonl
jq -r 'select(.event=="outcome_rule_rejected")' run.jsonl   # detector that would
                                                            # have matched the happy path
jq -r 'select(.event=="extraction_anchored")' run.jsonl     # value targeting -> row-label
                                                            # anchoring
```

The second discovery run is an **outcome-learning** run: it deliberately searches
a member that does not exist, observes the real `MSC-204` text, and merges the
corrected `MEMBER_NOT_FOUND` rule into the capability as **v2**. Its steps are
discarded; only the observed condition is kept.

### `replay-*` — deterministic execution, no model

In order, these show:

1. **success** on a *different* member than the one recorded — the parameterisation
   working, in about a second
2. **failure** on a non-existent member, while the not-found detector was still an
   unverified guess: an honest, debuggable `target_not_found` with the URL, the
   expected target and the controls actually on screen
3. **business outcome** on the same input after v2 — `MEMBER_NOT_FOUND`, `error: null`
4. **business outcome** `ACCESS_DENIED` on the restricted member
5. **recovery** — two injected HTTP 503s absorbed by `reload`, run still succeeds;
   see `recoveries` in the step report
6. **authorisation gate** — an unapproved irreversible capability stops one click
   short and returns `AUTHORISATION_REQUIRED`

### `handoff-*` — a human takes the live session

The application expires the session mid-replay. The engine detects `SEC-408`,
raises an intervention request, and parks. An operator claims it, signs back on,
re-runs the inquiry **in the same browser session**, and hands control back. The
engine then re-synchronises to the correct step and finishes.

```bash
jq -r 'select(.event|test("intervention|operator_action|control_returned|resynchronised"))' run.jsonl
```

### `discovery-subaccount-*` — an irreversible action

The agent stages a new sub-account, reaches the confirm screen, and is **blocked
by policy** from posting it (`risky_action_blocked`). It escalates; a human
reviews the pending record on the live screen, accepts the core-commit
confirmation dialog, posts it, and hands back. The agent observes the `MSC-000`
confirmation and records the commit as an **irreversible step**, so replaying it
is itself gated behind approval.

## A note on redaction

Nothing sensitive is written here in the first place. Credential values are never
recorded (not even redacted — a redacted credential still leaks its length);
regulated identifiers are scrubbed by pattern on the way to disk. Balances *are*
present: they are the requested business output. Treat this directory as
sensitive regardless.
