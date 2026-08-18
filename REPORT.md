# Design write-up

## 1. Architecture

The system is built around one asymmetry: **discovery is expensive, uncertain and
needs judgment; execution must be cheap, repeatable and boring.** Everything
else follows from keeping those two things apart.

```
                    ┌──────────────────────────────────────────┐
   goal + params ──▶│ DISCOVERY   agent.py                     │
                    │   LLM loop: observe → decide → act       │
                    │   recorder: turns accepted actions into  │
                    │             steps + locator ladders      │
                    └───────────────┬──────────────────────────┘
                                    │ compiles
                                    ▼
                        ┌───────────────────────┐
                        │ capability artifact   │   schema.py
                        │ typed · versioned     │   registry.py
                        │ reviewable · approved │
                        └───────────┬───────────┘
                                    │ invoked by an AI agent
                                    ▼
                    ┌──────────────────────────────────────────┐
   result contract ◀│ REPLAY      replay.py                    │
                    │   no model. resolve → act → assert →     │
                    │   classify → recover                     │
                    └───────────────┬──────────────────────────┘
                                    │ stuck / needs authority
                                    ▼
                    ┌──────────────────────────────────────────┐
                    │ ESCALATION  control.py + operator_console│
                    │   same live session, handed to a human   │
                    └──────────────────────────────────────────┘

   both paths run on:  Surface (surface.py) ── web_surface.py │ fake_surface.py
   both paths pass through: Guardrails (guardrails.py), Evidence (evidence.py)
```

**Key decisions and their trade-offs.**

*One process, one browser session, no queue.* Discovery, replay, the operator
console and the control token all live in a single process holding a single
browser context. The alternative — a service per concern — buys horizontal scale
and costs the thing that matters most here: an operator taking over a session
*mid-run* has to get the same cookies, the same half-filled form, the same frame
state. Distributing that means serialising and rehydrating live session state,
which is where co-browsing systems break. Section 5 covers how control transfer
works inside one process. Scaling out is a matter of running many of these
processes with a work queue in front; nothing in the artifact or the result
contract assumes co-location.

*The model never writes a selector.* The recorder owns mechanical facts, the
model owns semantics. When the model clicks `[e12]`, the recorder — not the
model — derives the locator ladder from the snapshot the model was looking at.
The model supplies *why* this control, which parameter a typed value came from,
what counts as success, and which observed conditions are business outcomes.
This split matters because it makes a whole class of failure impossible: the
model cannot invent a selector that never existed, and it cannot silently
hard-code a value that should have been a parameter. It also means a weaker or
cheaper model degrades the *quality of the annotations*, not the *correctness of
the recording*.

*Guardrails sit outside the model loop.* Every action the model requests is
checked against the policy before it reaches the surface, and the URL is
re-checked *after* navigation, on the resolved location. A confused or
manipulated model still cannot leave the allowlist or commit a transaction.

*Perception is an accessibility-style inventory, not a DOM.* See §4.

---

## 2. Artifact schema

The artifact (`src/cua/schema.py`) is the contract three different audiences
read: the replay engine executes it, a calling AI agent invokes it, and a human
reviewer approves it. It is deliberately **not** a model transcript and **not** a
Playwright script.

```jsonc
{
  "capability_id": "member.read_share_savings_balance", "version": 2,
  "description": "Return a member's current Share Savings balance.",
  "target": { "surface_type": "web", "app_id": "meridian-msc", "entry_url": "..." },

  "params":  [ { "name": "member_id", "type": "string", "pattern": "\\d{5}",
                 "example": "10001" },
               { "name": "credential", "sensitive": true } ],
  "outputs": [ { "name": "share_savings_balance", "type": "money" } ],

  "steps": [ {
    "id": "s07_click", "action": "click", "risk": "safe",
    "description": "Open the result row for the searched member",
    "target": {
      "frame":   { "name": "workarea" },
      "primary":   { "strategy": "role_name", "role": "link", "name": "Open" },
      "fallbacks": [ { "strategy": "row_anchor", "anchor": "10001" },
                     { "strategy": "dom_order", "nth": 0 },
                     { "strategy": "css", "note": "BRITTLE, last resort" } ],
      "robustness_note": "..." },
    "extract": [ { "output": "share_savings_balance", "method": "row_cell",
                   "row_anchor": "Share Savings", "cell_index": 2,
                   "transform": "money" } ],
    "checkpoint": { "all_of": [ { "kind": "text_present", "text": "Member Detail" } ] }
  } ],

  "global_outcome_rules": [ { "code": "MEMBER_NOT_FOUND", "classify": "business",
                              "when": { "text": "MSC-204: No member records match..." },
                              "verified": true, "source": "merged" } ],
  "success_checkpoint": { "...": "..." },
  "provenance": { "discovered_by": "claude-opus-5", "run_id": "...",
                  "evidence_dir": "evidence/discovery-..." },
  "approval": { "state": "approved", "approved_by": "...",
                "replays_observed": 9, "replays_succeeded": 9 },
  "variants": [ { "variant_id": "northshore", "step_target_overrides": { "...": "..." } } ]
}
```

**Why it is shaped this way.**

*There is no `selector` field.* A single selector is precisely the thing that
breaks. Every target is a **ladder** of strategies ordered from semantic to
structural (§4), plus a frame reference — in a frameset console, "which frame"
is part of addressing a control. Replay records *which rung matched*, so drift
is observable before it is fatal.

*Values are `ValueRef`s, never bare strings.* `{"kind":"param","param":"member_id"}`
vs `{"kind":"literal","value":"Holiday Club"}`. Parameterisation is explicit and
reviewable rather than inferred by string-matching a transcript. A reviewer can
see at a glance what varies per invocation and what was baked in.

*Outcomes are first-class, classified, and carry provenance.* `verified: true`
means the detector's text was actually observed on the surface; `false` means the
model predicted what the screen would say. That distinction turned out to matter
(§3).

*Extraction is anchored to labels, not to values.* The first version recorded
"the element whose text is `$13,566.46`" — which is the *answer*, not the
*question*, and only worked for the member it was recorded against. Extraction
now records "the 3rd cell of the row labelled *Share Savings*". Row labels are
stable across members and tenants; values are not.

*Risk is per step, and approval is on the artifact.* Together they gate
unattended execution (§6).

*Provenance and approval are in the artifact, not in a side table*, so a
capability is self-describing: which model discovered it, from which run, with
which evidence, approved by whom, and how reliably it has replayed since.

---

## 3. Determinism & error handling

### Determinism

Replay consults no model. Given the same artifact, the same parameters and the
same application state it takes the same path, because every decision it makes
is a lookup in the artifact:

* **Targeting** walks the ladder in declared order and takes the first rung that
  matches, with `nth` for genuine duplicates.
* **Waiting** is condition-based, never a sleep: resolution polls snapshots until
  the target appears or the step's timeout expires. It also **exits the wait early
  when a known condition appears** — waiting out a 15-second timeout on a page
  that is plainly a 503 interstitial is latency spent to learn nothing.
* **Arrival is asserted, not assumed.** Steps carry checkpoints, and the
  capability carries a final `success_checkpoint`. A run that completes every
  step but does not satisfy the checkpoint is a **failure**, not a success. This
  fired for real: an early version of the sub-account capability clicked the
  commit button with the confirmation dialog set to *dismiss*, so nothing posted
  — the checkpoint caught it instead of reporting a transaction that never
  happened.
* **Declared outputs must be captured.** Missing a declared output demotes a
  "successful" run to a failure rather than returning a half-empty result.

Three hazards found while building this, all now closed:

* A **positional fallback silently re-targeting**. The `dom_order` rung matched
  "the first textbox in this frame" on a screen where that textbox was a
  completely different control. Positional rungs now carry the recorded
  accessible name and refuse to match a control whose name differs — so
  positional matching only helps genuinely *unnamed* controls, which is the only
  case it was ever justified for.
* A **success checkpoint that asserted on data instead of chrome**. The model
  declared the final state of the sub-account flow as "the screen shows
  `11112-03`" — the account number created for the member it was recorded
  against. That checkpoint passes exactly once and fails for every other caller,
  *after* the transaction has already been committed, which is the worst possible
  time to fail. Success markers are now validated against the run's parameter
  values and captured outputs, and any marker containing per-invocation data is
  rejected at compile time. What survives is chrome: "Sub-Account Opened",
  "MSC-000: Sub-account opened successfully."
* An **outcome detector that matched the happy path**. The model described
  "session expired" as the text `"Operator Sign-On"` — which is on the sign-on
  screen every run *starts* from. As a global rule it would fire on step one of
  every replay and drive the engine into a recovery loop. The artifact compiler
  now replays every declared detector against the corpus of screens the discovery
  run actually traversed and **rejects any detector that matches the happy path**.

### Error handling

The result contract splits four ways, and the split is the point:

| status | meaning | example |
|---|---|---|
| `success` | flow completed, checkpoint held, outputs captured | balance returned |
| `business_outcome` | a legitimate answer the caller must handle | `MEMBER_NOT_FOUND`, `ACCESS_DENIED` |
| `failure` | unclassifiable or unrecoverable; returned with debugging context | target vanished, checkpoint failed |
| `escalated` | stopped and asked a human; carries what they did | `AUTHORISATION_REQUIRED` |

**Business outcomes are not errors.** "No such member" is the answer to the
question. It returns `status: business_outcome` with a stable code and message,
and `error: null`. Conflating the two is the mistake the brief names, and it is
the one this design works hardest to avoid.

**Recoverable conditions never reach the caller.** A declared rule can `reload`,
`wait`, `retry_step`, `run_steps`, or `escalate`, bounded by
`max_recovery_attempts`. Two consecutive HTTP 503s are absorbed and the run still
succeeds — *and every recovery is recorded in the step report*, because a
capability that quietly retries three times on every run is a capability that is
about to break.

**Failures are debuggable.** They carry the step id, what was expected, the URL,
an excerpt of what was actually on screen, and the visible controls — plus a
screenshot. That is what a "no rung matched" failure looks like:

```json
{ "kind": "target_not_found", "step_id": "s07_click",
  "expected": "Open the result row for member 10001",
  "observed_url": "http://127.0.0.1:8420/console",
  "observed_controls": ["link \"Member Inquiry\"", "textbox \"Member No.\" value='77777'",
                        "button \"Search\""],
  "detail": "no rung of the locator ladder matched on this screen" }
```

**Detectors that were guessed get corrected by observation.** The first artifact
declared `MEMBER_NOT_FOUND` with the detector `"0 record(s) found"` — plausible,
and wrong; the application says `MSC-204`. It was recorded `verified: false`.
Replaying a non-existent member therefore produced the failure above — an honest
crash rather than a wrong answer. An **outcome-learning run** (`discover
--merge-outcomes-into`) then drove the surface into exactly that state, observed
the real text, and merged the corrected rule as **v2**, resetting approval to
draft for review. The same input now returns a clean `business_outcome`. Steps
from such a probe run are discarded; only the observed conditions are merged.

### UI drift (secondary)

Every step reports which rung of the ladder matched. Rung 0 means the semantic
locator worked. Anything else is emitted as a `drift` entry on the result. The
cross-tenant demo shows why this matters: the base artifact "succeeds" against
the second tenant — but 4 of 7 steps fall through to positional/structural rungs
and the drift report says so. **Silent success on fallbacks is the failure mode
to design against**, because it works right up until it doesn't.

---

## 4. Heterogeneity & multi-tenant

### Surface abstraction

`surface.py` defines the entire contract between "how we perceive and act" and
"the recorded flow": `Surface`, `UISnapshot`, `UIElement`. Nothing above that
line imports Playwright, mentions the DOM, or knows what CSS is.

Perception deliberately produces a **flat accessibility-style inventory**, not a
tree: role, accessible name, value, label, bounding box, and the text of the
containing row. That shape was chosen because it is what a *screen reader* has —
and therefore what a Windows UIAutomation or macOS AX implementation can produce,
and roughly what a vision model can produce from a screenshot. A DOM tree is not
available on a desktop app; an inventory of named controls is.

The seam is not theoretical. `tests/fake_surface.py` is a complete `Surface`
whose "screens" are dataclasses with no browser behind them, and the entire
replay engine, guardrail stack, locator ladder and escalation machinery run
against it unmodified — that is what 54 tests execute. A desktop implementation
slots in at exactly that point. What would change: `dom_path` (the brittle
last-resort rung) has no desktop analogue and would simply be absent, and
coordinate-based clicking becomes the final fallback instead.

The locator ladder is ordered by coupling to *meaning* rather than *structure*,
which is what makes it portable:

| rung | strategy | survives restyle? | desktop analogue |
|---|---|---|---|
| 1 | `role_name` | yes | AX role + AX title |
| 2 | `label` | yes | associated static text |
| 3 | `link_text` / `placeholder` | yes | control text |
| 4 | `row_anchor` | mostly | row/list-item containment |
| 5 | `dom_order` | no | child index |
| 6 | `css` | no | *(none — web only)* |

### Multi-tenant reuse

Hundreds of tenants, ~20 apps each, many running the **same vendor product**
configured and branded differently. The design answer is a **base capability plus
per-tenant overlays**, not a recording per tenant:

```jsonc
"variants": [{
  "variant_id": "northshore",
  "entry_url": "http://.../login",
  "step_target_overrides": { "s04_click": {...}, "s06_click": {...} },
  "disabled_step_ids": [],
  "extra_outcome_rules": []
}]
```

`demo/tenant_variant_demo.py` runs this against two live instances of the same
product with different wording ("Member Inquiry"→"Members", "Search"→"Find",
"Open"→"View"). The overlay is 4 target overrides against a 7-step capability;
**every outcome rule, checkpoint, parameter and extraction is shared verbatim**,
and one artifact serves both tenants. The economics are the point: onboarding a
tenant costs the deltas, and the deltas are reviewable in isolation.

Drift detection and per-tenant specialisation are the same mechanism seen from
two angles. The recommended operational loop:

1. Replay the base artifact against a new tenant. It will often work, because
   semantic targeting is genuinely portable.
2. Read the drift report. Steps that fell back to positional or structural rungs
   are the exact set that needs an override — the system tells you which four
   steps to look at instead of asking you to re-record seven.
3. Author the overlay for those steps; everything else stays shared.
4. In production, a rising fallback rate on a tenant is the early warning that a
   vendor upgrade has landed, *before* a step fails outright.

What I would build next here: **auto-deriving the overlay**. Step 3 is currently
hand-authored, and it is the obvious next thing to automate — a bounded, single-
screen LLM pass ("this step expected a control named *Search*; here is the
current screen; which control is it?") whose output is a proposed override that a
human approves. That is a much smaller and safer use of a model than re-running
discovery, and it fits the approval workflow that already exists.

Version and configuration drift beyond wording (a genuinely different screen
sequence) is where an overlay stops being appropriate; that is a new discovery
run producing a sibling capability, with the shared `app_id` linking them.

---

## 5. Escalation & handoff

**Detecting "stuck".** Four distinct triggers, deliberately not collapsed into
one heuristic:

1. A declared outcome rule whose recovery is `escalate` (e.g. `SESSION_TIMEOUT` —
   a re-authentication is not something automation should do unattended).
2. Recovery exhausted on a recoverable condition.
3. A step classified `irreversible` without authorisation (§6).
4. A hard failure, when the caller opted into `--escalate-on-failure`.

During discovery the model can also call `escalate()` itself when it judges it
is stuck or blocked.

**The control-transfer model.** The hard part is not the UI, it is ownership and
concurrency. Two rules:

*One owner at a time.* `SessionControl` holds an explicit token — `automation` or
`human`. There is no window in which both can drive the screen, which is the
failure that corrupts state in co-browsing systems.

*The session never moves; control does.* Playwright's sync API is bound to the
thread that created it, and more importantly the live session — cookies, frame
state, that half-filled form — lives in that browser context. So handoff is
**not** "pass the page object to the web server thread". The automation thread
parks itself in a command pump and executes the operator's commands, in order, on
the same page. The operator console is a thin remote control. This is why resume
is trivially correct: when the human hands back, the automation thread is exactly
where it paused, holding exactly the session it paused with.

**The intervention packet** carries what a person needs to act without context:
why we stopped, what we were blocked on, the capability and step, a suggested
action, the URL, a screenshot, a page excerpt, and the invocation parameters with
sensitive values already masked.

**Resume is not "continue at the next step".** This was the sharpest lesson from
building it. The first working version resumed at step *n+1* after the human
finished — and immediately failed, because the operator had signed back on and
walked the flow forward to the search results, so "type the password" no longer
made sense. **A human who touches the session invalidates the engine's belief
about where it is.** Replay now **re-synchronises**: it re-snapshots and scans
forward for the first remaining step whose target resolves on the screen the
operator left, using **semantic rungs only** — a positional rung would match on
almost any screen and turn a location check into a coin toss.

The resynchronisation policy is deliberately conservative:

* Resume at the **first** matching step, never the furthest. Re-running a safe
  step costs a second; skipping one that was not actually done corrupts the run.
* If the first resumable step is **irreversible**, stop and escalate again rather
  than guess — the screen cannot tell us whether the operator already posted it,
  and posting twice is the one mistake that cannot be undone.
* If nothing matches, fail with `resync_failed` and the observed state, rather
  than flailing.

One consequence of parking that only showed up in practice: **time spent waiting
on a human must not count against the automation's runtime budget.** The
sub-account discovery run failed its 900-second budget not because the agent
looped, but because an operator took twenty minutes to respond — the budget
exists to stop a runaway agent, not to penalise a run for how long a person took
to pick up the phone. Both the discovery loop and the replay engine now track
parked time and exclude it from the budget check.

Everything the operator did is recorded — each action, the resolution note, who
claimed it — into the intervention and the evidence log. In the sub-account
flow the human's authorisation is also **written back into the artifact** as an
irreversible step, so the capability that gets reviewed is the complete flow
including the commit, rather than one that silently stops one click short.

**What is mocked, and what is not.** The operator *console* is minimal by design
(the brief scopes a full co-browsing console out): a list view, a detail view
with the packet and a screenshot, a control inventory, act/resume buttons, and a
JSON API that mirrors the HTML exactly. The scripted operator in the demos posts
to that same JSON API — **only the person is simulated**. The control token, the
command queue, the live session, the recording and the resume path are real. Both
demos take `--manual` to drive it yourself in a browser.

---

## 6. Safety

**Allowlist.** Origins, path prefixes and denied patterns, plus the set of
permitted action verbs, all from `config/policy.json`. Enforcement is outside the
model loop and applied to the **resolved** URL after redirects — checking the URL
you *intended* to visit is not a control. The fault-injection endpoint is
explicitly denied even though it shares the allowed origin: it is part of the
harness, not the modelled surface.

**Risk classes and the irreversible line.** Actions are `safe`, `caution`, or
`irreversible`. Classification is conservative and looks at both the control and
its surrounding text — a button labelled *Continue* on a screen that says *this
cannot be undone* is irreversible. Then:

* **Discovery never commits.** An exploring agent must not post to the system of
  record. The block is what triggers escalation.
* **Replay requires authority**: an approved artifact, or explicit
  `--allow-irreversible` from the caller. Unapproved and unattended, replay stops
  one click short and returns `AUTHORISATION_REQUIRED` **immediately** rather than
  blocking on an operator who is not there.
* The dialog policy defaults to **dismiss**. An unexpected `confirm()` can never
  be auto-accepted; accepting one is a decision recorded in the artifact for a
  specific step.

**Data handling.** Redaction happens at the boundary — in the evidence writer —
so nothing sensitive reaches disk in the first place. Credential fields are
detected by role and by name; their values are **never recorded, even redacted**
(a redacted credential still leaks length and position), and the recorder forces
such a value to become a parameter rather than a literal baked into an artifact.
SSNs, card numbers, bearer tokens and `password:`-style patterns are scrubbed from
all logged text. `--param-env` keeps credentials out of argv and shell history.

Two refinements worth naming, both found by auditing the output rather than by
reasoning about the code. First, pattern-based redaction only catches secrets
that *look* like secrets — a password is just a string, and it appeared in a
tool-call argument as `{"text": "..."}` and in a goal a user had written as
prose, where neither the key name nor the shape gave it away. So the moment the
system learns a value is a credential — typed into a password field, or supplied
for a parameter marked sensitive — it is **registered** and scrubbed by exact
match from everything written afterwards, including the goal text stored in the
artifact. Registration happens *before* the tool call is logged, because a
credential written once is a credential leaked. Second, key-based masking
applies only to *string* values.
An early version masked `input_tokens` because the key matches `/token/`,
destroying the telemetry the evidence log exists for while protecting nothing.

**Limits.** The allowlist is host/path level, not semantic — it cannot express
"read this member but not that one"; entitlement enforcement stays with the
application (the `ACCESS_DENIED` outcome shows the system handling it as a first-
class result). Irreversibility is inferred from wording, which is a heuristic:
it needs a per-app review of which controls are commits, and the conservative
default is deliberate. Redaction is pattern-based and would need extending per
institution. Balances *are* returned to the caller and stored in `result.json` —
that is the requested business output, and the deliberate line is between
regulated identifiers/credentials (always scrubbed) and the answer the caller
asked for (returned, with the evidence directory treated as sensitive).

One safety behaviour worth reporting because it was not designed in: an early
outcome-learning goal included "try signing on with a wrong password to capture
the failure text", and the model **declined** — correctly, since that reads as
credential guessing against a bank. The prompt was wrong, not the refusal. This
domain sits close enough to what safety classifiers watch for that discovery runs
now opt into server-side refusal fallbacks, so a false positive on legitimate
back-office work degrades to another model rather than killing the run.

---

## 7. Cuts

**Deliberately not built.**

* **A real operator console.** Minimal HTML plus a JSON API. The mechanism
  underneath is real (§5); the polish is not. Next: live screen streaming rather
  than screenshot refresh, queueing/assignment across many concurrent
  interventions, and authentication on the console itself — today it binds to
  localhost with no auth, which is fine for a single-process demo and not fine
  anywhere else.
* **Desktop surface.** Designed for (§4), not implemented. The abstraction is
  exercised by a second non-browser `Surface` in the tests, which is the cheapest
  honest proof that the seam holds.
* **Multi-tenant infrastructure.** No queue, no scheduler, no tenant registry.
  The artifact schema carries variants and the replay engine applies them; the
  plumbing to run this at thousands of app instances is deliberately absent, per
  the brief's warning against premature scaling infrastructure.
* **Auto-derived tenant overlays.** The highest-value next feature (§4).
* **Vision-based perception.** The surface exposes screenshots and bounding
  boxes, and the agent captures screenshots as evidence, but targeting is
  accessibility-based. A screenshot+coordinates fallback is the natural extension
  for surfaces with no accessibility layer at all.
* **Assisted replay recovery.** When replay fails, a bounded single-step LLM
  recovery ("the control named X is gone; which of these is it?") gated by policy
  and recorded as evidence is a natural fit — the same bounded-LLM idea as
  overlay derivation. I deliberately kept the replay path model-free so that
  "deterministic" means what it says; assisted recovery belongs behind an
  explicit opt-in.
* **Concurrency.** One run per process. Nothing in the artifact or result
  contract prevents many processes; the shared state (control token, command
  queue) is per-session by construction.

**Known rough edges.** Recovery from a session timeout re-runs safe steps rather
than restoring the exact prior state, which is correct but not minimal. The
`row_anchor` extraction picks the first row whose cells contain the anchor, which
is unambiguous on the screens tested but would need a stricter rule (anchor +
column header) on a screen with repeated labels. Approval is a boolean plus a
success ratio; a real system would gate on N consecutive clean replays and
re-review on drift. And the runtime budget is wall-clock, which — as the demo
runs found — a suspended host will trip.

**With more time, in priority order:** auto-derived tenant overlays; a real
multi-run stability score gating unattended approval; assisted single-step
recovery behind policy; screenshot+coordinate targeting as a final rung; and a
desktop `Surface` to prove the abstraction against an AX API rather than against
a test double.
