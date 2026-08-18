# Computer-Use Automation System

An LLM drives a legacy back-office banking UI once to work out how to do a job.
What it learned is recorded as a **typed, versioned capability artifact**. From
then on the job runs by **deterministic replay** — no model in the loop — with a
structured result contract, explicit handling of runtime errors, safety
guardrails, and a path to hand the live session to a human when it gets stuck.

```
goal ──▶ [ discovery: LLM + live UI ] ──▶ capability.json ──▶ [ replay: no LLM ] ──▶ result
                     │                                              │
                     └──────── escalate to a human operator ────────┘
                              (same live session, handed back)
```

The design write-up — architecture, schema rationale, error taxonomy, control
transfer model, multi-tenant story, and what was deliberately cut — is in
**[REPORT.md](REPORT.md)**. Recorded runs are in **[evidence/](evidence/)**.

---

## Setup

Requires Python 3.11+.

```bash
python3 -m venv .venv && . .venv/bin/activate      # or: uv venv
pip install -e .                                    # or: uv pip install -e .
python -m playwright install chromium

cp .env.example .env        # then put your key in it — .env is gitignored
```

`ANTHROPIC_API_KEY` is needed **only for discovery runs**. Replay, the operator
console, the tests and the target app never call a model, so the whole
production path runs with no key and no network.

### Start the target application

The target is a deliberately legacy stand-in for a credit-union back-office
console (framesets, table layouts, `<font>` tags, no test IDs, a `confirm()` on
the irreversible step, and injectable runtime faults). Two instances model two
tenants running the **same vendor product** with different branding:

```bash
python target_app/app.py                                        # Meridian CU   :8420
MSC_VARIANT=northshore MSC_PORT=8421 python target_app/app.py   # Northshore CU :8421
```

Sign-on for both: `svc.agent` / `demo-pass`. All member data is synthetic.

---

## Demo path

The whole thread in one command (steps marked `[LLM]` make real model calls;
everything else is deterministic):

```bash
./demo/full_demo.sh
```

Or the two commands that matter, on their own:

```bash
# 1. Discovery — the model drives the real UI and emits a capability artifact
python -m cua.cli discover \
  --goal "Sign on to the member services console using the supplied operator credentials (parameters operator_id and credential), look up member 10001, and read their current Share Savings balance." \
  --param member_id=10001 --param operator_id=svc.agent --param credential=demo-pass

# 2. Replay — same capability, a DIFFERENT member, no model involved
CUA_PW=demo-pass python -m cua.cli replay member.read_share_savings_balance \
  --param member_id=12223 --param operator_id=svc.agent --param-env credential=CUA_PW
```

Replay returns a structured result on stdout:

```json
{
  "status": "success",
  "outputs": {
    "share_savings_balance": 14808.58,
    "member_name": "Rangan, Priya",
    "share_savings_account": "12223-01",
    "member_status": "Active"
  },
  "outcome": null,
  "error": null,
  "steps": [{"step_id": "s05_fill", "status": "ok",
             "locator_strategy": "role_name", "locator_rung": 0, "...": "..."}],
  "drift": [],
  "duration_ms": 917
}
```

### The interesting paths

| What | Command |
|---|---|
| Business outcome — member does not exist | `... replay member.read_share_savings_balance --param member_id=77777 ...` |
| Business outcome — operator not entitled | `... --param member_id=99999 ...` |
| Recoverable — two HTTP 503s absorbed by retry | `... --fault maintenance --fault-count 2` |
| **Human handoff** — session expires mid-run, a person takes the live session and hands it back | `python demo/handoff_demo.py` |
| **Irreversible action** — policy blocks the commit during discovery; a human authorises it | `python demo/subaccount_demo.py` |
| Approval gate on replay | `python -m cua.cli replay member.open_subaccount ...` then `... approve ... --by you` |
| **Cross-tenant reuse** — one artifact, two institutions | `python demo/tenant_variant_demo.py` |
| Learning a real outcome detector | `... discover --merge-outcomes-into member.read_share_savings_balance ...` |

Both handoff demos take `--manual` to drive the operator console yourself in a
browser (add `--headed` to watch the automation's session too):

```bash
python demo/handoff_demo.py --manual --headed     # console on http://127.0.0.1:8765
```

### The agent-facing view

Saved artifacts are the tool surface an AI agent sees:

```bash
python -m cua.cli catalog                  # human-readable, latest version of each
python -m cua.cli catalog --json           # Claude tool definitions, ready for `tools`
python -m cua.cli catalog --all-versions   # every stored version
```

### Tests

55 tests, no browser and no API key required — the replay engine, guardrails,
locator ladder and control-transfer machinery all run against an in-memory fake
surface:

```bash
python -m pytest tests/ -q
```

---

## CLI reference

```
cua discover  --goal ... [--param k=v] [--param-env k=ENVVAR] [--entry URL]
              [--merge-outcomes-into CAPABILITY_ID] [--max-steps N]
cua replay    CAPABILITY_ID [--capability-version N] [--param k=v]
              [--param-env k=ENVVAR] [--variant ID] [--allow-irreversible]
              [--escalate-on-failure] [--dry-run] [--fault MODE]
cua catalog   [--json] [--all-versions]
cua approve   CAPABILITY_ID --by WHO
cua console                        # operator console, standalone

global: --headed --console --console-port N --policy PATH --artifacts DIR
        --escalation-timeout S --keep-open --slow-mo MS
```

Exit codes: `0` success or business outcome, `1` failure, `3` escalated.

Credentials should be passed with `--param-env NAME=ENVVAR` so they never land
in argv or shell history; parameters the artifact marks `sensitive` are never
written to artifacts, logs, or evidence.

---

## Layout

```
src/cua/
  schema.py           the capability artifact — the focal point of the design
  surface.py          Surface / UISnapshot / UIElement: the perception+action seam
  web_surface.py      Playwright implementation (accessibility-style inventory)
  locators.py         building and resolving the locator ladder
  agent.py            LLM discovery loop; compiles the artifact
  replay.py           deterministic execution + result contract + recovery
  guardrails.py       allowlist, risk classes, redaction
  control.py          control token, intervention requests, command pump
  operator_console.py minimal operator UI + JSON API
  registry.py         artifact storage, versioning, agent-facing tool schemas
  evidence.py         structured, redacted run logs
target_app/           the legacy target application (two tenant variants)
demo/                 runnable end-to-end demonstrations
config/policy.json    the safety policy
evidence/             one directory per recorded run
artifacts/            saved capabilities
```

## Running without live services

Everything except discovery runs offline. The test suite exercises the full
replay engine — business outcomes, recovery, checkpoints, approval gating,
handoff — against `tests/fake_surface.py`, an in-memory `Surface` with no
browser behind it. `--dry-run` resolves every target and reports what *would*
happen without acting.
