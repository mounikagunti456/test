#!/usr/bin/env bash
# The whole thread, end to end, in one script.
#
#   goal -> LLM discovery run -> capability artifact -> deterministic replay
#        -> business outcomes -> transient-fault recovery -> human handoff
#        -> irreversible-action gating -> cross-tenant reuse
#
# Requires: both target app instances running (see README), ANTHROPIC_API_KEY set.
# Steps marked [LLM] make real model calls; everything else is deterministic.

set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
export CUA_PW=demo-pass

rule() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
reset_app() { curl -s -X POST http://127.0.0.1:8420/_control/reset >/dev/null; }

CAP=member.read_share_savings_balance

rule "0. clean slate"
rm -rf artifacts evidence
mkdir -p evidence
reset_app

rule "1. [LLM] discovery: drive the real UI and record a capability"
$PY -m cua.cli discover \
  --goal "Sign on to the member services console using the supplied operator credentials (parameters operator_id and credential), look up member 10001, and read their current Share Savings balance." \
  --param member_id=10001 --param operator_id=svc.agent --param credential=demo-pass \
  --max-steps 18

rule "2. deterministic replay — same capability, a DIFFERENT member, no model"
$PY -m cua.cli replay $CAP \
  --param member_id=12223 --param operator_id=svc.agent --param-env credential=CUA_PW

rule "3. the not-found path, BEFORE the detector was verified (honest failure)"
$PY -m cua.cli replay $CAP \
  --param member_id=77777 --param operator_id=svc.agent --param-env credential=CUA_PW || true

rule "4. [LLM] outcome-learning run: observe how the app really reports not-found"
$PY -m cua.cli discover \
  --goal "Test-data probe against the local synthetic demo console: sign on using the supplied operator credentials (parameters operator_id and credential), open Member Inquiry, and search for member number 77777. This is a made-up number with no matching record in the demo dataset. Record exactly what the screen says when no record matches, and declare it as a business outcome with that precise text. Then finish with status unreachable, since there is no balance to read." \
  --param member_id=77777 --param operator_id=svc.agent --param credential=demo-pass \
  --merge-outcomes-into $CAP --max-steps 16

rule "5. the same input is now a BUSINESS OUTCOME, not a crash"
$PY -m cua.cli replay $CAP --capability-version 2 \
  --param member_id=77777 --param operator_id=svc.agent --param-env credential=CUA_PW

rule "6. entitlement denial — also a business outcome"
$PY -m cua.cli replay $CAP --capability-version 2 \
  --param member_id=99999 --param operator_id=svc.agent --param-env credential=CUA_PW

rule "7. transient host outage (2x HTTP 503) absorbed by recovery"
$PY -m cua.cli replay $CAP --capability-version 2 \
  --param member_id=12223 --param operator_id=svc.agent --param-env credential=CUA_PW \
  --fault maintenance --fault-count 2

rule "8. session expiry mid-replay -> human takes the live session -> resume"
reset_app
$PY demo/handoff_demo.py --after 6

rule "9. [LLM] discovery of an IRREVERSIBLE flow: policy blocks the commit,"
echo   "   a human authorises and performs it, the step is recorded as irreversible"
reset_app
$PY demo/subaccount_demo.py

rule "10. replaying the commit WITHOUT approval"
$PY -m cua.cli replay member.open_subaccount \
  --param member_id=12223 --param operator_id=svc.agent --param-env credential=CUA_PW \
  --param product_type="Money Market" --param nickname="Rainy Day" \
  --param opening_deposit=250.00 || true

rule "11. approve, then replay: the commit runs"
$PY -m cua.cli approve member.open_subaccount --by risk.review@meridiancu
$PY -m cua.cli replay member.open_subaccount \
  --param member_id=12223 --param operator_id=svc.agent --param-env credential=CUA_PW \
  --param product_type="Money Market" --param nickname="Rainy Day" \
  --param opening_deposit=250.00

rule "12. cross-tenant reuse: one artifact, two institutions"
$PY demo/tenant_variant_demo.py

rule "13. the catalogue, as a calling agent sees it"
$PY -m cua.cli catalog

echo
echo "Evidence written to ./evidence — one directory per run."
