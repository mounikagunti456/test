"""
Control transfer: the automation parks, a human drives the same session, the
automation resumes with a record of what happened.
"""

from __future__ import annotations

import threading
import time

from cua.control import Holder, InterventionState, SessionControl
from fake_surface import FakeSurface, Screen

LOGIN = Screen(url="http://app/login", title="Sign On", text="Operator Sign-On",
               elements=[{"role": "textbox", "name": "Operator ID"},
                         {"role": "button", "name": "Sign On"}])
HOME = Screen(url="http://app/home", title="Home", text="Workspace", elements=[])


def _control() -> tuple[SessionControl, FakeSurface]:
    surface = FakeSurface({"login": LOGIN, "home": HOME},
                          transitions={("login", "click:Sign On"): "home"},
                          start="login")
    return SessionControl(surface), surface


def test_escalation_parks_the_run_and_transfers_the_token():
    control, surface = _control()
    handoff: dict = {}

    def automation():
        handoff["result"] = control.escalate(
            run_id="r", kind="replay", goal="g", reason="session expired",
            blocked_on="step s1", timeout_s=10)

    thread = threading.Thread(target=automation)
    thread.start()

    # The request appears and the human now owns the session.
    for _ in range(100):
        if control.list_interventions():
            break
        time.sleep(0.02)
    request = control.list_interventions()[0]
    assert request.state == InterventionState.pending
    assert control.holder == Holder.human
    assert request.url == "http://app/login"

    # The operator drives the *same* surface through the console API.
    control.claim(request.id, "j.okafor")
    assert control.get(request.id).claimed_by == "j.okafor"
    snapshot = control.submit("snapshot")["snapshot"]
    ref = next(e.ref for e in snapshot.elements if e.name == "Operator ID")
    assert control.operator_act(request.id, "fill",
                                {"ref": ref, "text": "svc.agent"})["ok"]
    button = next(e.ref for e in control.latest_snapshot().elements
                  if e.name == "Sign On")
    assert control.operator_act(request.id, "click", {"ref": button})["ok"]

    control.resolve(request.id, note="signed back on")
    thread.join(timeout=5)

    result = handoff["result"]
    assert result.resumed and result.note == "signed back on"
    assert [a.kind for a in result.actions] == ["fill", "click"]
    assert control.holder == Holder.automation
    # The operator's actions really hit the live session.
    assert surface.actions[-1] == "click:Sign On"
    assert surface.current_url() == "http://app/home"


def test_operator_must_claim_before_acting():
    control, _ = _control()
    threading.Thread(target=lambda: control.escalate(
        run_id="r", kind="replay", goal="g", reason="x", blocked_on="y",
        timeout_s=5), daemon=True).start()
    for _ in range(100):
        if control.list_interventions():
            break
        time.sleep(0.02)
    request = control.list_interventions()[0]
    result = control.operator_act(request.id, "click", {"ref": "e1"})
    assert not result["ok"] and "claim" in result["detail"]
    control.resolve(request.id, note="done")


def test_abort_is_distinguishable_from_resume():
    control, _ = _control()
    box: dict = {}
    thread = threading.Thread(target=lambda: box.update(
        r=control.escalate(run_id="r", kind="replay", goal="g", reason="x",
                           blocked_on="y", timeout_s=10)))
    thread.start()
    for _ in range(100):
        if control.list_interventions():
            break
        time.sleep(0.02)
    request = control.list_interventions()[0]
    control.claim(request.id, "op")
    control.resolve(request.id, note="unsafe to continue", abort=True)
    thread.join(timeout=5)
    assert not box["r"].resumed
    assert box["r"].state == InterventionState.aborted


def test_unanswered_escalation_expires_rather_than_hanging_forever():
    control, _ = _control()
    started = time.time()
    result = control.escalate(run_id="r", kind="replay", goal="g",
                              reason="x", blocked_on="y", timeout_s=0.5)
    assert result.state == InterventionState.expired
    assert not result.resumed
    assert time.time() - started < 5
    assert control.holder == Holder.automation


def test_intervention_packet_carries_enough_context_to_act():
    control, _ = _control()
    threading.Thread(target=lambda: control.escalate(
        run_id="run-7", kind="replay", goal="read the savings balance",
        capability_id="member.read_balance", step_id="s06",
        step_description="click Search", reason="session expired",
        blocked_on="SEC-408 on the sign-on screen",
        suggested_action="sign back on, then hand control back",
        params={"member_id": "10001", "credential": "«secret»"},
        timeout_s=5), daemon=True).start()
    for _ in range(100):
        if control.list_interventions():
            break
        time.sleep(0.02)
    packet = control.list_interventions()[0].to_dict()
    for field in ("goal", "capability_id", "step_id", "step_description",
                  "reason", "blocked_on", "suggested_action", "url",
                  "page_excerpt", "params"):
        assert packet[field], f"{field} must be populated for a human to act"
    assert packet["params"]["credential"] == "«secret»"
    control.resolve(packet["id"], note="")
