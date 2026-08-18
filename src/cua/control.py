"""
Control transfer: pausing automation, giving a human the *same* live session,
and taking it back.

The hard part of handoff is not the UI, it is the concurrency and the ownership
question. Two rules shape this design:

  1. **One owner at a time.** `SessionControl` holds an explicit `holder`
     (`automation` or `human`). Every actor asks before acting. There is no
     window in which both an operator and the replay engine can drive the
     screen, which is the failure that makes co-browsing systems corrupt state.

  2. **The automation thread never gives up the browser.** Playwright's sync
     API is bound to the thread that created it, and more importantly the
     session (cookies, frame state, the half-filled form) lives in that browser
     context. So control transfer is *not* "hand the page object to the web
     server thread". The automation thread parks itself in a pump loop and
     executes operator commands on the operator's behalf, in order, on the same
     page. The operator console is a thin remote control; the session never
     moves.

That is what makes resume trivially correct: when the human hands back, the
automation thread is exactly where it paused, holding the same session, and
simply continues its program from the next step.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from .surface import UISnapshot


class Holder(str, Enum):
    automation = "automation"
    human = "human"


class InterventionState(str, Enum):
    pending = "pending"       # raised, nobody has picked it up
    claimed = "claimed"       # a human holds the session
    resolved = "resolved"     # human finished, automation may continue
    aborted = "aborted"       # human says stop
    expired = "expired"       # nobody came; automation gave up


@dataclass
class OperatorAction:
    """One thing the human did while holding the session. Recorded as evidence."""

    kind: str                       # click | fill | select | navigate | press | note
    detail: str
    at: float = field(default_factory=time.time)
    ok: bool = True
    result: str = ""


@dataclass
class InterventionRequest:
    """The packet handed to a human. Must carry enough to act without context."""

    id: str
    run_id: str
    kind: str                       # discovery | replay
    capability_id: str | None
    goal: str
    step_id: str | None
    step_description: str
    reason: str
    blocked_on: str                 # what the automation could not do
    suggested_action: str
    url: str
    screenshot: str | None
    page_excerpt: str
    params: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    state: InterventionState = InterventionState.pending
    claimed_by: str | None = None
    actions: list[OperatorAction] = field(default_factory=list)
    resolution_note: str = ""
    resolved_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "run_id": self.run_id, "kind": self.kind,
            "capability_id": self.capability_id, "goal": self.goal,
            "step_id": self.step_id, "step_description": self.step_description,
            "reason": self.reason, "blocked_on": self.blocked_on,
            "suggested_action": self.suggested_action, "url": self.url,
            "screenshot": self.screenshot, "page_excerpt": self.page_excerpt,
            "params": self.params, "created_at": self.created_at,
            "state": self.state.value, "claimed_by": self.claimed_by,
            "actions": [a.__dict__ for a in self.actions],
            "resolution_note": self.resolution_note,
            "resolved_at": self.resolved_at,
            "age_s": round(time.time() - self.created_at, 1),
        }


@dataclass
class _Command:
    kind: str
    payload: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] = field(default_factory=dict)


@dataclass
class Handoff:
    """What the automation learns when it gets control back."""

    state: InterventionState
    note: str
    actions: list[OperatorAction]
    waited_s: float

    @property
    def resumed(self) -> bool:
        return self.state == InterventionState.resolved


class SessionControl:
    """Owns the control token, the intervention queue, and the command pump."""

    def __init__(self, surface, evidence=None) -> None:
        self.surface = surface
        self.evidence = evidence
        self.holder: Holder = Holder.automation
        self.interventions: dict[str, InterventionRequest] = {}
        self.order: list[str] = []
        self._commands: queue.Queue[_Command] = queue.Queue()
        self._lock = threading.Lock()
        self._snapshot: UISnapshot | None = None
        self.on_event: Callable[[str, dict], None] | None = None

    # -- introspection for the console ------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "holder": self.holder.value,
            "pending": [i.to_dict() for i in self.list_interventions()
                        if i.state in (InterventionState.pending, InterventionState.claimed)],
            "url": self._safe_url(),
        }

    def _safe_url(self) -> str:
        try:
            return self.surface.current_url()
        except Exception:
            return ""

    def list_interventions(self) -> list[InterventionRequest]:
        return [self.interventions[i] for i in self.order]

    def get(self, intervention_id: str) -> InterventionRequest | None:
        return self.interventions.get(intervention_id)

    def latest_snapshot(self) -> UISnapshot | None:
        return self._snapshot

    def _emit(self, event: str, **fields) -> None:
        if self.evidence:
            self.evidence.event(event, **fields)
        if self.on_event:
            self.on_event(event, fields)

    # -- automation side ---------------------------------------------------
    def escalate(self, *, run_id: str, kind: str, goal: str, reason: str,
                 blocked_on: str, suggested_action: str = "",
                 capability_id: str | None = None, step_id: str | None = None,
                 step_description: str = "", params: dict[str, Any] | None = None,
                 snapshot: UISnapshot | None = None,
                 timeout_s: float = 300.0, poll_s: float = 0.2) -> Handoff:
        """Raise an intervention request and park until a human resolves it.

        While parked, this thread executes operator commands against the live
        session. Control is transferred, not the session.
        """
        snapshot = snapshot or self.surface.snapshot(screenshot=True)
        self._snapshot = snapshot
        request = InterventionRequest(
            id=f"iv-{uuid.uuid4().hex[:8]}",
            run_id=run_id, kind=kind, capability_id=capability_id, goal=goal,
            step_id=step_id, step_description=step_description, reason=reason,
            blocked_on=blocked_on, suggested_action=suggested_action,
            url=snapshot.url, screenshot=snapshot.screenshot_path,
            page_excerpt=snapshot.all_text[:1800], params=params or {},
        )
        with self._lock:
            self.interventions[request.id] = request
            self.order.append(request.id)
            self.holder = Holder.human
        self._emit("intervention_raised", intervention_id=request.id, reason=reason,
                   blocked_on=blocked_on, step_id=step_id, url=request.url,
                   screenshot=request.screenshot)

        started = time.time()
        while True:
            if request.state in (InterventionState.resolved, InterventionState.aborted):
                break
            if time.time() - started > timeout_s:
                request.state = InterventionState.expired
                self._emit("intervention_expired", intervention_id=request.id,
                           waited_s=round(time.time() - started, 1))
                break
            self._pump(poll_s)

        with self._lock:
            self.holder = Holder.automation
        waited = round(time.time() - started, 1)
        if request.state != InterventionState.expired:
            self._emit("control_returned", intervention_id=request.id,
                       state=request.state.value, waited_s=waited,
                       operator_actions=len(request.actions),
                       note=request.resolution_note)
        return Handoff(state=request.state, note=request.resolution_note,
                       actions=list(request.actions), waited_s=waited)

    def _pump(self, timeout: float) -> None:
        """Execute one queued operator command, if any."""
        try:
            command = self._commands.get(timeout=timeout)
        except queue.Empty:
            return
        try:
            command.result = self._execute(command)
        except Exception as exc:  # operator input must never kill the run
            command.result = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        finally:
            command.done.set()

    def _execute(self, command: _Command) -> dict[str, Any]:
        kind, payload = command.kind, command.payload
        if kind == "snapshot":
            self._snapshot = self.surface.snapshot(screenshot=True)
            return {"ok": True, "snapshot": self._snapshot}
        if kind == "navigate":
            result = self.surface.open(payload["url"])
            self._snapshot = self.surface.snapshot(screenshot=True)
            return {"ok": result.ok, "detail": result.detail}
        if kind == "press":
            result = self.surface.press(payload["key"])
            self._snapshot = self.surface.snapshot(screenshot=True)
            return {"ok": result.ok, "detail": result.detail}
        if kind in ("click", "fill", "select"):
            snapshot = self._snapshot or self.surface.snapshot(screenshot=False)
            element = snapshot.by_ref(payload["ref"])
            if element is None:
                return {"ok": False, "detail": f"no element {payload['ref']!r} in current view"}
            if kind == "click":
                result = self.surface.click(element)
            elif kind == "fill":
                result = self.surface.fill(element, payload.get("text", ""))
            else:
                result = self.surface.select(element, payload.get("option", ""))
            self._snapshot = self.surface.snapshot(screenshot=True)
            return {"ok": result.ok, "detail": result.detail,
                    "element": element.describe()}
        if kind == "set_dialog_policy":
            self.surface.set_dialog_policy(payload["policy"])
            return {"ok": True, "detail": f"dialog policy = {payload['policy']}"}
        return {"ok": False, "detail": f"unknown command {kind!r}"}

    # -- operator side (called from the console thread) --------------------
    def submit(self, kind: str, payload: dict[str, Any] | None = None,
               timeout: float = 30.0) -> dict[str, Any]:
        """Queue a command for the automation thread and wait for its result."""
        command = _Command(kind=kind, payload=payload or {})
        self._commands.put(command)
        if not command.done.wait(timeout):
            return {"ok": False, "detail": "command timed out; is a run parked?"}
        return command.result

    def claim(self, intervention_id: str, operator: str) -> dict[str, Any]:
        request = self.interventions.get(intervention_id)
        if request is None:
            return {"ok": False, "detail": "unknown intervention"}
        if request.state not in (InterventionState.pending, InterventionState.claimed):
            return {"ok": False, "detail": f"intervention is {request.state.value}"}
        request.state = InterventionState.claimed
        request.claimed_by = operator
        self._emit("intervention_claimed", intervention_id=intervention_id,
                   operator=operator)
        return {"ok": True, "detail": f"{operator} now holds the session"}

    def operator_act(self, intervention_id: str, kind: str,
                     payload: dict[str, Any]) -> dict[str, Any]:
        request = self.interventions.get(intervention_id)
        if request is None:
            return {"ok": False, "detail": "unknown intervention"}
        if request.state != InterventionState.claimed:
            return {"ok": False, "detail": "claim the intervention before acting"}
        result = self.submit(kind, payload)
        detail = result.get("detail", "")
        action = OperatorAction(kind=kind,
                                detail=self._describe(kind, payload),
                                ok=bool(result.get("ok")), result=detail)
        request.actions.append(action)
        self._emit("operator_action", intervention_id=intervention_id,
                   kind=kind, detail=action.detail, ok=action.ok, result=detail)
        return {"ok": bool(result.get("ok")), "detail": detail}

    @staticmethod
    def _describe(kind: str, payload: dict[str, Any]) -> str:
        if kind == "fill":
            return f"fill {payload.get('ref')} = {payload.get('text')!r}"
        if kind == "select":
            return f"select {payload.get('option')!r} in {payload.get('ref')}"
        if kind == "click":
            return f"click {payload.get('ref')}"
        if kind == "navigate":
            return f"navigate {payload.get('url')}"
        if kind == "press":
            return f"press {payload.get('key')}"
        if kind == "set_dialog_policy":
            return f"set dialog policy = {payload.get('policy')}"
        return kind

    def resolve(self, intervention_id: str, note: str = "",
                abort: bool = False) -> dict[str, Any]:
        request = self.interventions.get(intervention_id)
        if request is None:
            return {"ok": False, "detail": "unknown intervention"}
        request.resolution_note = note
        request.resolved_at = time.time()
        request.state = InterventionState.aborted if abort else InterventionState.resolved
        return {"ok": True, "detail": f"control returned ({request.state.value})"}
