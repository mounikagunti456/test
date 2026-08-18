"""
End-to-end human-in-the-loop demonstration.

A replay is started; partway through, the target application expires the
session. The engine detects SEC-408, classifies it as recoverable-by-escalation,
and parks — raising an intervention request and handing the *live browser
session* to a human operator.

The "human" here is a script driving the operator console's JSON API, which is
the same API the HTML console posts to. That is the only mocked part: a person
clicking buttons is replaced by a script clicking the same buttons. The
mechanism underneath — control token, command queue, the same page object, the
same cookies — is real. Run with `--manual` to do it yourself in a browser
instead.

    python demo/handoff_demo.py            # scripted operator
    python demo/handoff_demo.py --manual   # you drive the console
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cua.control import SessionControl                      # noqa: E402
from cua.evidence import EvidenceRecorder                    # noqa: E402
from cua.guardrails import Guardrails, Policy                # noqa: E402
from cua.operator_console import OperatorConsole             # noqa: E402
from cua.registry import CapabilityRegistry                  # noqa: E402
from cua.replay import ReplayEngine                          # noqa: E402
from cua.web_surface import WebSurface                       # noqa: E402

APP = "http://127.0.0.1:8420"
CONSOLE_PORT = 8765


def api(method: str, path: str, payload: dict | None = None) -> dict:
    url = f"http://127.0.0.1:{CONSOLE_PORT}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode())


def arm_session_timeout(after: int) -> None:
    urllib.request.urlopen(
        f"{APP}/_control/fault?mode=timeout&count=1&after={after}", timeout=5).read()


def scripted_operator(member_id: str, operator_id: str, password: str) -> None:
    """Stand in for a person: claim the session, repair it, hand it back."""
    print("\n[operator] watching for intervention requests…")
    intervention = None
    for _ in range(300):
        pending = [i for i in api("GET", "/api/interventions")
                   if i["state"] == "pending"]
        if pending:
            intervention = pending[0]
            break
        time.sleep(0.2)
    if intervention is None:
        print("[operator] nothing to do (no intervention was raised)")
        return

    print(f"[operator] picked up {intervention['id']}")
    print(f"           reason      : {intervention['reason']}")
    print(f"           blocked on  : {intervention['blocked_on']}")
    print(f"           at step     : {intervention['step_id']}")
    print(f"           screenshot  : {intervention['screenshot']}")
    iid = intervention["id"]
    api("POST", f"/api/i/{iid}/claim", {"operator": "j.okafor"})

    def act(kind: str, **payload) -> None:
        result = api("POST", f"/api/i/{iid}/act", {"kind": kind, **payload})
        print(f"           · {kind:<9} {payload} -> "
              f"{'ok' if result.get('ok') else 'FAILED'} {result.get('detail','')[:70]}")

    def refs(*, role: str = "", name: str = "") -> str | None:
        view = api("GET", f"/api/i/{iid}")
        for element in view["elements"]:
            if role and element["role"] != role:
                continue
            if name and name.lower() not in (element["name"] or "").lower():
                continue
            return element["ref"]
        return None

    # The session was expired. A human would sign back on and walk the flow
    # back to where the automation stopped. That is exactly what we do.
    print("[operator] re-authenticating and restoring the screen state…")
    act("snapshot")
    act("fill", ref=refs(role="textbox", name="Operator ID"), text=operator_id)
    act("fill", ref=refs(role="password"), text=password)
    act("click", ref=refs(role="button", name="Sign On"))
    act("click", ref=refs(role="link", name="Member Inquiry"))
    act("fill", ref=refs(role="textbox", name="Member No"), text=member_id)
    act("click", ref=refs(role="button", name="Search"))

    api("POST", f"/api/i/{iid}/resolve",
        {"note": "Session had expired (SEC-408). Signed back on as j.okafor, "
                 f"re-ran the member inquiry for {member_id}, and returned the "
                 "screen to the search results. Safe to continue."})
    print("[operator] control handed back to the automation\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capability", default="member.read_share_savings_balance")
    parser.add_argument("--member", default="13334")
    parser.add_argument("--operator-id", default="svc.agent")
    parser.add_argument("--password", default="demo-pass")
    parser.add_argument("--after", type=int, default=6,
                        help="requests to let through before expiring the session")
    parser.add_argument("--manual", action="store_true",
                        help="do not script the operator; drive the console yourself")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()

    policy = Policy.load(None)
    guardrails = Guardrails(policy)
    evidence = EvidenceRecorder("handoff", guardrails)
    surface = WebSurface(headless=not args.headed, evidence_dir=evidence.dir)
    control = SessionControl(surface, evidence)
    console = OperatorConsole(control, evidence.root, port=CONSOLE_PORT).start()
    time.sleep(0.6)

    registry = CapabilityRegistry(None)
    capability = registry.load(args.capability)
    print(f"capability : {capability.capability_id} v{capability.version}")
    print(f"console    : {console.base_url}")
    print(f"evidence   : {evidence.dir}")
    print(f"\nArming a session timeout after {args.after} requests…")
    arm_session_timeout(args.after)

    if args.manual:
        print("\n>>> Open the console URL above. When the intervention appears, "
              "take control, sign back on\n    (svc.agent / demo-pass), re-run the "
              "inquiry, then hand control back.\n")
    else:
        threading.Thread(target=scripted_operator,
                         args=(args.member, args.operator_id, args.password),
                         daemon=True).start()

    engine = ReplayEngine(surface=surface, guardrails=guardrails, evidence=evidence,
                          control=control, escalate_on_failure=True,
                          escalation_timeout=600 if args.manual else 120)
    result = engine.run(capability, {"member_id": args.member,
                                     "operator_id": args.operator_id,
                                     "credential": args.password})

    print("=" * 72)
    print(f"status  : {result.status}")
    print(f"outputs : {json.dumps(result.outputs)}")
    print(f"outcome : {json.dumps(result.outcome)}")
    print(f"error   : {json.dumps(result.error)}")
    print("steps   :")
    for step in result.steps:
        print(f"   {step.step_id:<14} {step.status:<10} {step.recoveries} "
              f"{step.detail[:70]}")
    interventions = control.list_interventions()
    print(f"\ninterventions raised: {len(interventions)}")
    for item in interventions:
        print(f"   {item.id} {item.state.value} by {item.claimed_by} — "
              f"{len(item.actions)} operator action(s)")
        for action in item.actions:
            print(f"      · {action.kind}: {action.detail} "
                  f"({'ok' if action.ok else 'failed'})")
        print(f"      note: {item.resolution_note}")
    print(f"\nevidence: {evidence.dir}")
    surface.close()
    return 0 if result.status in ("success", "business_outcome") else 1


if __name__ == "__main__":
    raise SystemExit(main())
