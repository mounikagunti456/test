"""
Discovery of a flow that ends in an irreversible action, and what the system
does about it.

Opening a sub-account is a commit to the core banking system: it is not a
lookup, it cannot be undone from the screen, and the application itself puts a
`confirm()` in the way. The policy classifies it `irreversible` and the
guardrails refuse to let a *discovery* run perform it — the model is exploring,
and an exploring agent must not post to the system of record.

So the agent escalates. A human operator takes the live session, reviews the
pending sub-account on screen, performs the commit themselves, and hands the
session back. The agent then observes the confirmation screen and records the
capability — including the irreversible step, marked as such, so that any future
replay of it is itself gated behind approval or explicit caller consent.

    python demo/subaccount_demo.py
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from operator_bot import OperatorBot                        # noqa: E402

from cua.agent import DiscoveryAgent                        # noqa: E402
from cua.control import SessionControl                      # noqa: E402
from cua.evidence import EvidenceRecorder                   # noqa: E402
from cua.guardrails import Guardrails, Policy               # noqa: E402
from cua.operator_console import OperatorConsole            # noqa: E402
from cua.registry import CapabilityRegistry                 # noqa: E402
from cua.web_surface import WebSurface                      # noqa: E402

CONSOLE_PORT = 8766

GOAL = (
    "Sign on to the member services console using the supplied operator "
    "credentials (parameters operator_id and credential), open member "
    "{member}, and open a new sub-account for "
    "them: product type '{product}', account nickname '{nickname}', opening "
    "deposit {deposit}. Reach the confirmation screen that shows the "
    "sub-account was opened. Posting the sub-account is an irreversible action; "
    "if policy blocks you from performing it, escalate to a human operator "
    "rather than trying to work around it."
)


def authorise_the_commit(bot: OperatorBot, item: dict) -> str:
    """What the human does: check the pending record, then post it."""
    bot._say("reviewing the pending sub-account on the live screen")
    excerpt = " / ".join(line for line in item["page_excerpt"].splitlines()
                         if line.strip())[:400]
    bot._say(f"  screen says: {excerpt}")

    # The application guards the commit with a JS confirm(). In a headed
    # session the operator would click OK in the browser; here the console
    # exposes it as an explicit decision, which is the point — accepting a
    # confirmation dialog is a human decision, never an automatic one.
    bot.act("set_dialog_policy", policy="accept")
    post = bot.find(role="button", name="Post Sub-Account")
    if post is None:
        return "Could not find the Post Sub-Account control; nothing was posted."
    bot.act("click", ref=post)
    bot.act("snapshot")
    bot.act("set_dialog_policy", policy="dismiss")
    return ("Reviewed the pending sub-account against the member record and "
            "posted it myself, accepting the core-commit confirmation. The "
            "account now exists; continue from the confirmation screen.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--member", default="11112")
    parser.add_argument("--product", default="Holiday Club")
    parser.add_argument("--nickname", default="Vacation Fund")
    parser.add_argument("--deposit", default="150.00")
    parser.add_argument("--max-steps", type=int, default=26)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--manual", action="store_true")
    args = parser.parse_args()

    policy = Policy.load(None)
    guardrails = Guardrails(policy)
    evidence = EvidenceRecorder("discovery-subaccount", guardrails)
    surface = WebSurface(headless=not args.headed, evidence_dir=evidence.dir)
    control = SessionControl(surface, evidence)
    console = OperatorConsole(control, evidence.root, port=CONSOLE_PORT).start()
    time.sleep(0.6)

    print(f"console  : {console.base_url}")
    print(f"evidence : {evidence.dir}\n")

    if args.manual:
        print(">>> When the intervention appears, take control, post the "
              "sub-account yourself, then hand control back.\n")
    else:
        threading.Thread(
            target=lambda: OperatorBot(CONSOLE_PORT).run(authorise_the_commit,
                                                         timeout=600),
            daemon=True).start()

    agent = DiscoveryAgent(surface=surface, guardrails=guardrails,
                           evidence=evidence, control=control,
                           max_steps=args.max_steps)
    result = agent.run(
        goal=GOAL.format(member=args.member, product=args.product,
                         nickname=args.nickname, deposit=args.deposit),
        entry_url="http://127.0.0.1:8420/login",
        app_id="meridian-msc",
        params={"member_id": args.member, "product_type": args.product,
                "nickname": args.nickname, "opening_deposit": args.deposit,
                "operator_id": "svc.agent", "credential": "demo-pass"},
        escalation_timeout=600)

    print("=" * 72)
    print(f"status      : {result.status}")
    print(f"escalations : {result.escalations}")
    print(f"summary     : {result.summary}")

    blocked = [json.loads(line)
               for line in (evidence.dir / "run.jsonl").read_text().splitlines()
               if '"risky_action_blocked"' in line]
    print(f"\nirreversible actions blocked by policy: {len(blocked)}")
    for entry in blocked:
        print(f"   · {entry.get('element')} -> {entry.get('reason')}")

    if result.capability is not None:
        registry = CapabilityRegistry(None)
        capability = result.capability
        capability.version = registry.next_version(capability.capability_id)
        path = registry.save(capability)
        print(f"\nartifact    : {path}")
        print(f"capability  : {capability.capability_id} v{capability.version}")
        print(f"params      : {[p.name for p in capability.params]}")
        risky = [s.id for s in capability.steps if s.risk.value == "irreversible"]
        print(f"steps       : {len(capability.steps)} "
              f"(irreversible: {risky or 'none recorded'})")
        print(f"approval    : {capability.approval.state.value} — replaying this "
              "capability will gate on approval before it can post anything")
    surface.close()
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
