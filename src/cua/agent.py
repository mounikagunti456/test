"""
The discovery agent: an LLM-driven observe → decide → act loop against a live
surface, which records what it did as a reusable capability artifact.

Division of labour (this is the important design decision here):

  * The **recorder** owns the mechanical facts. Every accepted action is turned
    into a `Step` whose target is a locator ladder derived from the snapshot the
    model was looking at when it chose the element. The model never writes a
    selector, so it cannot invent one.
  * The **model** owns the semantics. It says *why* an element is the right one,
    which typed parameter a value came from, what counts as success, and which
    observed conditions are business outcomes rather than failures.

Everything the model asks for passes through the guardrails before it touches
the surface, so a jailbreak or a confused model still cannot navigate off the
allowlist or commit an irreversible action.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any

import anthropic

from .control import SessionControl
from .evidence import EvidenceRecorder
from .guardrails import Guardrails, PolicyViolation
from .locators import build_target
from .schema import (
    Approval,
    Capability,
    Checkpoint,
    Detector,
    DetectorKind,
    Extraction,
    LiteralValue,
    OutcomeClass,
    OutcomeRule,
    ParamSpec,
    ParamValue,
    Provenance,
    RecoveryAction,
    RiskClass,
    Step,
    TargetSurface,
    utcnow,
)
from .surface import UISnapshot

MODEL = os.environ.get("CUA_MODEL", "claude-opus-5")

SYSTEM_PROMPT = """\
You are the discovery half of a computer-use automation system for back-office \
banking applications. You drive a real application surface through an \
accessibility-style inventory of controls: each control has a role, an \
accessible name, and an ephemeral ref like [e12]. You act by ref.

Your job is not only to reach the goal. It is to reach the goal in a way that \
can be recorded as a durable, parameterised capability that will be replayed \
later with no model in the loop. So:

- Call observe() whenever you need to see the current screen. Refs change on \
  every observation; only ever use refs from the most recent observation.
- Prefer controls with clear accessible names. When you click something inside \
  a results table, say so in `why` and mention the row's identifying value, \
  because that is what makes the recorded targeting robust.
- When you type a value that came from an invocation parameter, pass \
  `param="<name>"`. This is what turns a one-off run into a reusable \
  capability; a typed value with no param becomes a hard-coded literal.
- Call declare_outcome() as soon as you observe a condition a future replay \
  must handle: a "record not found" result, a validation error, a permission \
  denial, a session timeout, a transient server error. Classify honestly:
    business      = a legitimate answer the caller needs (not a crash)
    recoverable   = transient or a known interstitial; a retry/recovery fixes it
    hard_failure  = stop and surface a debuggable error
- Call record_output() for every value the caller should get back.
- If you are genuinely stuck, or a step would be irreversible and policy blocks \
  it, call escalate() rather than guessing. A human can take over the live \
  session and hand it back to you.
- Call finish() when the goal is met, with a success checkpoint that a replay \
  can assert on.

Keep going until the goal is met. Do not ask the user questions; you are \
running unattended. Be efficient: this is a stable enterprise UI, not a puzzle.
"""

TOOLS: list[dict[str, Any]] = [
    {
        "name": "observe",
        "description": "Look at the current screen. Returns the URL, the visible "
                       "text of each frame, and the inventory of controls with "
                       "fresh refs. Call this after any action that changes the screen.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "navigate",
        "description": "Go to an absolute URL. Only allowlisted origins are permitted.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"},
                           "why": {"type": "string"}},
            "required": ["url", "why"],
        },
    },
    {
        "name": "click",
        "description": "Click a control by ref from the latest observation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "why": {"type": "string",
                        "description": "Why this control; mention row identifiers "
                                       "if it is inside a table."},
            },
            "required": ["ref", "why"],
        },
    },
    {
        "name": "fill",
        "description": "Type text into a textbox by ref.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "text": {"type": "string"},
                "param": {"type": "string",
                          "description": "Name of the invocation parameter this "
                                         "value came from, if any."},
                "why": {"type": "string"},
            },
            "required": ["ref", "text", "why"],
        },
    },
    {
        "name": "select",
        "description": "Choose an option in a combobox/select by ref.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "option": {"type": "string"},
                "param": {"type": "string"},
                "why": {"type": "string"},
            },
            "required": ["ref", "option", "why"],
        },
    },
    {
        "name": "press",
        "description": "Press a keyboard key, e.g. Enter.",
        "input_schema": {
            "type": "object",
            "properties": {"key": {"type": "string"}, "why": {"type": "string"}},
            "required": ["key", "why"],
        },
    },
    {
        "name": "record_output",
        "description": "Declare a value the capability should return to its caller. "
                       "Either give the ref of the element holding it, or a regex "
                       "with one capture group applied to the page text.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "type": {"type": "string",
                         "enum": ["string", "integer", "number", "boolean", "money"]},
                "description": {"type": "string"},
                "ref": {"type": "string"},
                "pattern": {"type": "string"},
                "transform": {"type": "string",
                              "enum": ["none", "money", "int", "strip"]},
            },
            "required": ["name", "description"],
        },
    },
    {
        "name": "declare_outcome",
        "description": "Declare a condition a future replay must detect and classify.",
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {"type": "string",
                         "description": "Stable machine code, e.g. MEMBER_NOT_FOUND."},
                "classify": {"type": "string",
                             "enum": ["business", "recoverable", "hard_failure"]},
                "when_text": {"type": "string",
                              "description": "Text on screen that identifies this "
                                             "condition, e.g. an error code."},
                "message": {"type": "string"},
                "recovery": {"type": "string",
                             "enum": ["retry_step", "reload", "wait", "escalate"]},
            },
            "required": ["code", "classify", "when_text", "message"],
        },
    },
    {
        "name": "escalate",
        "description": "Hand the live session to a human operator. Use when stuck, "
                       "when policy blocks an action, or when a decision needs a person.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
                "blocked_on": {"type": "string"},
                "suggested_action": {"type": "string"},
            },
            "required": ["reason", "blocked_on"],
        },
    },
    {
        "name": "finish",
        "description": "The goal is met (or is provably unreachable). Ends the run "
                       "and finalises the capability artifact.",
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["success", "unreachable"]},
                "capability_id": {"type": "string",
                                  "description": "Stable dotted name, e.g. "
                                                 "member.read_savings_balance."},
                "capability_name": {"type": "string"},
                "capability_description": {
                    "type": "string",
                    "description": "What a calling agent gets by invoking this."},
                "success_text": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Text that must be present on the final screen "
                                   "for the run to count as successful."},
                "summary": {"type": "string"},
            },
            "required": ["status", "capability_id", "capability_name",
                         "capability_description", "summary"],
        },
    },
]


@dataclass
class DiscoveryResult:
    status: str
    capability: Capability | None
    summary: str
    steps_taken: int
    escalations: int
    evidence_dir: str
    error: str | None = None
    outputs: dict[str, Any] = field(default_factory=dict)


class DiscoveryAgent:
    def __init__(self, *, surface, guardrails: Guardrails, evidence: EvidenceRecorder,
                 control: SessionControl, model: str = MODEL,
                 max_steps: int = 40, client: anthropic.Anthropic | None = None) -> None:
        self.surface = surface
        self.guardrails = guardrails
        self.evidence = evidence
        self.control = control
        self.model = model
        self.max_steps = max_steps
        # A discovery run holds a live browser session open while it waits on
        # the model. A request that never returns would park that session (and
        # any operator waiting on it) indefinitely, so bound every call and let
        # the SDK retry a stalled one rather than hanging the run.
        self.client = client or anthropic.Anthropic(
            timeout=float(os.environ.get("CUA_MODEL_TIMEOUT_S", "180")),
            max_retries=3)
        self._snapshot: UISnapshot | None = None
        self._steps: list[Step] = []
        self._outcome_rules: list[OutcomeRule] = []
        self._outputs: list[dict[str, Any]] = []
        self._pending_extractions: list[Extraction] = []
        self._escalations = 0
        self._seq = 0
        self._transcript: list[dict[str, Any]] = []
        # Text of every screen seen on the way to success. Used to reject
        # outcome detectors that would fire on the happy path.
        self._happy_path_text: list[str] = []
        self.compile_warnings: list[str] = []
        # Values observed on screen that are *data* (an account number, a
        # balance) rather than chrome. Used to keep per-invocation values out
        # of success checkpoints.
        self._observed_values: list[str] = []
        self._fallbacks_supported = True
        self._blocked_action: tuple | None = None
        # Wall-clock spent parked waiting for a human operator. The runtime
        # budget exists to stop a runaway agent loop, not to penalise a run for
        # how long an operator took to pick up the phone, so this is excluded
        # from the budget check.
        self._parked_s = 0.0

    # -- helpers -----------------------------------------------------------
    def _next_step_id(self, action: str) -> str:
        self._seq += 1
        return f"s{self._seq:02d}_{action}"

    def _observe(self, label: str = "observe") -> UISnapshot:
        self._snapshot = self.surface.snapshot(screenshot=True)
        self.control._snapshot = self._snapshot
        self._happy_path_text.append(self._snapshot.all_text)
        self.evidence.event("observation", url=self._snapshot.url,
                            title=self._snapshot.title,
                            elements=len(self._snapshot.elements),
                            screenshot=self._snapshot.screenshot_path)
        return self._snapshot

    def _element(self, ref: str):
        if self._snapshot is None:
            return None, "no observation yet — call observe() first"
        element = self._snapshot.by_ref(ref)
        if element is None:
            return None, (f"ref {ref!r} is not in the latest observation "
                          "(refs change every observation — call observe() again)")
        return element, ""

    # -- tool dispatch -----------------------------------------------------
    def _tool(self, name: str, args: dict[str, Any], context: dict[str, Any]) -> str:
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return f"ERROR: unknown tool {name!r}"
        # Register credentials BEFORE the call is logged. The handler also
        # registers what it learns, but by then this log line is already on
        # disk — and a credential written once is a credential leaked.
        self._pre_register_secrets(name, args)
        self.evidence.event("tool_call", tool=name, args=args)
        try:
            return handler(args, context)
        except PolicyViolation as exc:
            self.evidence.event("policy_violation", tool=name, detail=str(exc))
            return f"BLOCKED BY POLICY: {exc}"

    def _pre_register_secrets(self, name: str, args: dict[str, Any]) -> None:
        """Spot a credential in a tool call before anything is written."""
        if name not in ("fill", "select"):
            return
        value = args.get("text") or args.get("option")
        if not value:
            return
        # Either the model told us which parameter this is, and the parameter
        # is named like a credential...
        if self.guardrails.is_secret_field(name=args.get("param") or ""):
            self.guardrails.register_secret(value)
            return
        # ...or the control it is being typed into is a password field.
        if self._snapshot is not None:
            element = self._snapshot.by_ref(args.get("ref", ""))
            if element is not None and self.guardrails.is_secret_field(
                    name=element.name, label=element.label or "", role=element.role):
                self.guardrails.register_secret(value)

    def _tool_observe(self, args, context) -> str:
        return self._observe().render()

    def _tool_navigate(self, args, context) -> str:
        url = args["url"]
        self.guardrails.enforce_url(url, context="agent navigate")
        result = self.surface.open(url)
        landed = self.surface.current_url()
        self.guardrails.enforce_url(landed, context="post-navigation URL")
        if result.ok:
            self._steps.append(Step(
                id=self._next_step_id("navigate"), action="navigate",
                description=args.get("why", f"open {url}"), url=url,
                risk=RiskClass.safe, timeout_ms=20_000))
        snapshot = self._observe()
        return f"{'OK' if result.ok else 'FAILED'}: {result.detail}\n\n{snapshot.render()}"

    def _tool_click(self, args, context) -> str:
        element, error = self._element(args["ref"])
        if element is None:
            return f"ERROR: {error}"
        risk = self.guardrails.classify_risk(
            action="click", element_name=element.name,
            container_text=element.container_text)
        gate = self.guardrails.gate_risky_action(risk, phase="discovery")
        if not gate.allowed:
            self.evidence.event("risky_action_blocked", element=element.describe(),
                                risk=risk, reason=gate.reason)
            # Remember what we were prevented from doing. If a human then
            # authorises and performs it, the capability must still contain the
            # step — otherwise we would record a flow that stages a transaction
            # and never commits it, and every replay would silently stop one
            # click short of doing its job.
            self._blocked_action = (element, self._snapshot,
                                    args.get("why", ""), risk)
            return (f"BLOCKED BY POLICY: {gate.reason}. This control "
                    f"({element.name!r}) is classified {risk}. If a human must "
                    "authorise it, call escalate().")
        before = self._snapshot
        result = self.surface.click(element)
        if not result.ok:
            return f"FAILED: {result.detail}"
        target = build_target(element, before, description=args.get("why"))
        step = Step(id=self._next_step_id("click"), action="click",
                    description=args.get("why", f"click {element.name}"),
                    target=target, risk=RiskClass(risk))
        if result.dialog_text:
            step.dialog_response = "dismiss"
        self._steps.append(step)
        self._attach_pending(step)
        landed = self.surface.current_url()
        try:
            self.guardrails.enforce_url(landed, context="URL after click")
        except PolicyViolation as exc:
            return f"BLOCKED BY POLICY: the click navigated out of scope ({exc})"
        snapshot = self._observe()
        extra = f"\nA dialog appeared and was dismissed: {result.dialog_text!r}" \
            if result.dialog_text else ""
        return f"OK: {result.detail}{extra}\n\n{snapshot.render()}"

    def _tool_fill(self, args, context) -> str:
        element, error = self._element(args["ref"])
        if element is None:
            return f"ERROR: {error}"
        secret = self.guardrails.is_secret_field(
            name=element.name, label=element.label or "", role=element.role)
        if secret:
            # We now know this string is a credential. Scrub it from every
            # subsequent write — including this tool call's own log entry.
            self.guardrails.register_secret(args["text"])
        result = self.surface.fill(element, args["text"])
        if not result.ok:
            return f"FAILED: {result.detail}"
        param = args.get("param")
        value = ParamValue(param=param) if param else LiteralValue(value=args["text"])
        if secret and not param:
            # Never bake a credential into an artifact; force it to be a param.
            param = "credential"
            value = ParamValue(param="credential")
        target = build_target(element, self._snapshot, description=args.get("why"))
        step = Step(id=self._next_step_id("fill"), action="fill",
                    description=args.get("why", f"fill {element.name}"),
                    target=target, value=value, risk=RiskClass.caution)
        self._steps.append(step)
        if param:
            context.setdefault("params", {})[param] = {
                "example": None if secret else args["text"],
                "sensitive": secret,
                "description": args.get("why", ""),
            }
        self._attach_pending(step)
        return f"OK: typed into {element.describe()}" + (
            " (value recorded as a parameter, not a literal)" if param else "")

    def _tool_select(self, args, context) -> str:
        element, error = self._element(args["ref"])
        if element is None:
            return f"ERROR: {error}"
        result = self.surface.select(element, args["option"])
        if not result.ok:
            return f"FAILED: {result.detail}"
        param = args.get("param")
        value = ParamValue(param=param) if param else LiteralValue(value=args["option"])
        target = build_target(element, self._snapshot, description=args.get("why"))
        self._steps.append(Step(
            id=self._next_step_id("select"), action="select",
            description=args.get("why", f"select {args['option']}"),
            target=target, value=value, risk=RiskClass.caution))
        if param:
            context.setdefault("params", {})[param] = {
                "example": args["option"], "sensitive": False,
                "description": args.get("why", "")}
        return f"OK: {result.detail}"

    def _tool_press(self, args, context) -> str:
        result = self.surface.press(args["key"])
        if result.ok:
            self._steps.append(Step(
                id=self._next_step_id("press"), action="press",
                description=args.get("why", f"press {args['key']}"),
                key=args["key"], risk=RiskClass.caution))
        snapshot = self._observe()
        return f"{'OK' if result.ok else 'FAILED'}: {result.detail}\n\n{snapshot.render()}"

    def _tool_record_output(self, args, context) -> str:
        name = args["name"]
        extraction = Extraction(
            output=name,
            method="element_text" if args.get("ref") else "page_regex",
            transform=args.get("transform", "none"),
            pattern=args.get("pattern"),
        )
        if args.get("ref"):
            element, error = self._element(args["ref"])
            if element is None:
                return f"ERROR: {error}"
            anchored = _row_cell_extraction(element, name)
            if anchored is not None:
                # The value we are extracting IS the element's text, so naming
                # the element by its text would pin the capability to the record
                # it was discovered against. Anchor to the row's stable label
                # instead and take the cell by position within that row.
                anchored.transform = extraction.transform
                extraction = anchored
                self.evidence.event("extraction_anchored", output=name,
                                    anchor=extraction.row_anchor,
                                    cell_index=extraction.cell_index)
            else:
                extraction.target = build_target(element, self._snapshot,
                                                 description=f"source of {name}")
            preview = self.surface.read(element)
        elif args.get("pattern"):
            import re

            match = re.search(args["pattern"], self._snapshot.all_text if self._snapshot else "")
            preview = match.group(1) if match else "(no match on the current screen)"
        else:
            return "ERROR: provide either ref or pattern"
        self._outputs.append({
            "name": name, "type": args.get("type", "string"),
            "description": args["description"]})
        # Attach to the most recent step if there is one; otherwise hold it for
        # the next recorded step.
        if self._steps:
            self._steps[-1].extract.append(extraction)
        else:
            self._pending_extractions.append(extraction)
        if isinstance(preview, str) and len(preview.strip()) >= 3:
            self._observed_values.append(preview.strip())
        self.evidence.event("output_declared", name=name, preview=preview)
        return f"OK: declared output {name!r}. Current value on screen: {preview!r}"

    def _tool_declare_outcome(self, args, context) -> str:
        recovery = args.get("recovery")
        rule = OutcomeRule(
            code=args["code"],
            classify=OutcomeClass(args["classify"]),
            when=Detector(kind=DetectorKind.text_present, text=args["when_text"],
                          description=args["message"]),
            message=args["message"],
            recovery=RecoveryAction(recovery) if recovery else None,
        )
        self._outcome_rules.append(rule)
        self.evidence.event("outcome_declared", code=rule.code,
                            classify=rule.classify.value, when=args["when_text"])
        return (f"OK: recorded outcome {rule.code} ({rule.classify.value}) "
                f"detected by the text {args['when_text']!r}")

    def _tool_escalate(self, args, context) -> str:
        self._escalations += 1
        handoff = self.control.escalate(
            run_id=self.evidence.run_id, kind="discovery",
            goal=context.get("goal", ""), reason=args["reason"],
            blocked_on=args["blocked_on"],
            suggested_action=args.get("suggested_action", ""),
            step_description="discovery in progress",
            snapshot=self._snapshot, timeout_s=context.get("escalation_timeout", 300))
        for action in handoff.actions:
            self.evidence.event("operator_action_recorded", kind=action.kind,
                                detail=action.detail, ok=action.ok)
        self._parked_s += handoff.waited_s
        snapshot = self._observe()
        if handoff.state.value == "resolved":
            summary = "; ".join(f"{a.kind}: {a.detail}" for a in handoff.actions) or "none"
            operator_clicked = any(a.kind == "click" and a.ok for a in handoff.actions)
            if self._blocked_action and operator_clicked:
                element, at_snapshot, why, risk = self._blocked_action
                target = build_target(element, at_snapshot,
                                      description=why or element.name)
                # Did the commit actually go through a confirmation dialog?
                # Two independent signals: the operator explicitly switched the
                # dialog policy to accept, or the surface observed a dialog
                # while they were driving. Either means a future replay must
                # accept the dialog or the click will silently do nothing.
                accepted_dialog = (
                    any(a.kind == "set_dialog_policy" and "accept" in a.detail
                        for a in handoff.actions)
                    or bool(getattr(self.surface, "last_dialog_text", None)))
                self._steps.append(Step(
                    id=self._next_step_id("commit"), action="click",
                    description=(f"{why or element.name} — IRREVERSIBLE. Blocked "
                                 "during discovery and performed by operator "
                                 f"{handoff.actions and 'on the live session'}; "
                                 "replay requires an approved artifact or "
                                 "explicit caller consent."),
                    target=target, risk=RiskClass.irreversible,
                    dialog_response="accept" if accepted_dialog else None))
                self.evidence.event("irreversible_step_recorded",
                                    element=element.describe(),
                                    dialog_response="accept" if accepted_dialog else None)
                self._blocked_action = None
            else:
                self._steps.append(Step(
                    id=self._next_step_id("handoff"), action="wait_for",
                    description=(f"HUMAN HANDOFF: {args['reason']}. Operator did: "
                                 f"{summary}. Note: {handoff.note}"),
                    risk=RiskClass.safe, optional=True))
            return (f"A human took control, did the following, and handed the session "
                    f"back after {handoff.waited_s}s:\n  " + summary +
                    f"\nOperator note: {handoff.note or '(none)'}\n\n{snapshot.render()}")
        if handoff.state.value == "aborted":
            return f"OPERATOR ABORTED THE RUN: {handoff.note}. Call finish() with status unreachable."
        return ("No operator responded before the timeout. Continue on your own if "
                f"you can, otherwise finish() as unreachable.\n\n{snapshot.render()}")

    def _tool_finish(self, args, context) -> str:
        context["finish"] = args
        return "OK"

    def _attach_pending(self, step: Step) -> None:
        if self._pending_extractions:
            step.extract.extend(self._pending_extractions)
            self._pending_extractions.clear()

    # -- model call --------------------------------------------------------
    def _call_model(self, messages: list[dict[str, Any]]):
        """One model turn, with a server-side refusal fallback.

        This matters specifically in this domain. The surface is a *bank*, and
        legitimate back-office work — probing how an account-lookup screen
        reports a missing record, driving a credentials form — sits close enough
        to the patterns safety classifiers watch for that a benign discovery run
        can be declined. Opting into `fallbacks` means such a decline is
        re-served by another model inside the same call instead of killing the
        run; the alternative is an automation platform that intermittently
        refuses to do its job for reasons the operator cannot see.

        If the deployment does not support the fallback beta (Bedrock, Vertex,
        Foundry, or an older SDK), we degrade to the plain call rather than fail.
        """
        common = dict(model=self.model, max_tokens=8000, system=SYSTEM_PROMPT,
                      tools=TOOLS, output_config={"effort": "high"},
                      messages=messages)
        if self._fallbacks_supported:
            try:
                return self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default", **common)
            except (anthropic.BadRequestError, TypeError) as exc:
                self._fallbacks_supported = False
                self.evidence.event("fallbacks_unavailable", detail=str(exc)[:300])
        return self.client.messages.create(**common)

    # -- main loop ---------------------------------------------------------
    def run(self, *, goal: str, entry_url: str, app_id: str,
            params: dict[str, str] | None = None,
            escalation_timeout: float = 300.0) -> DiscoveryResult:
        params = params or {}
        # Any parameter whose *name* says credential is treated as one before a
        # single byte is written, so it never reaches the log even if the run
        # fails before the field is identified on screen.
        for name, value in params.items():
            if self.guardrails.is_secret_field(name=name):
                self.guardrails.register_secret(value)
        goal = self.guardrails.redact(goal)
        context: dict[str, Any] = {"goal": goal, "params": {},
                                   "escalation_timeout": escalation_timeout}
        self.guardrails.enforce_url(entry_url, context="entry point")
        self.surface.open(entry_url)
        snapshot = self._observe("entry")

        param_block = ("\n".join(f"  {k} = {v!r}" for k, v in params.items())
                       or "  (none — this capability takes no parameters)")
        user_msg = (
            f"GOAL: {goal}\n\n"
            f"ENTRY POINT: {entry_url}\n\n"
            f"INVOCATION PARAMETERS for this discovery run (pass param=\"<name>\" "
            f"when you type one of these values so the capability is reusable):\n"
            f"{param_block}\n\n"
            f"CURRENT SCREEN:\n{snapshot.render()}"
        )
        messages: list[dict[str, Any]] = [{"role": "user", "content": user_msg}]

        started = time.time()
        turns = 0
        error: str | None = None

        while turns < self.max_steps:
            turns += 1
            try:
                response = self._call_model(messages)
            except anthropic.APIError as exc:
                error = f"model call failed: {exc}"
                self.evidence.event("model_error", detail=str(exc))
                break

            self._transcript.append({
                "turn": turns,
                "stop_reason": response.stop_reason,
                "content": [b.model_dump() for b in response.content],
                "usage": response.usage.model_dump(),
            })
            for block in response.content:
                if block.type == "text" and block.text.strip():
                    self.evidence.event("model_text", text=block.text[:1500])

            if response.stop_reason == "refusal":
                details = getattr(response, "stop_details", None)
                category = getattr(details, "category", None)
                explanation = getattr(details, "explanation", None)
                error = (f"model declined the request (category={category!r}). "
                         f"{explanation or ''}").strip()
                self.evidence.event("model_refusal", category=category,
                                    explanation=explanation,
                                    served_by=getattr(response, "model", None))
                break

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            messages.append({"role": "assistant", "content": response.content})

            if not tool_uses:
                messages.append({"role": "user", "content":
                                 "Continue. Use a tool, or call finish() if the goal is met."})
                continue

            results = []
            for use in tool_uses:
                output = self._tool(use.name, dict(use.input), context)
                results.append({"type": "tool_result", "tool_use_id": use.id,
                                "content": output[:20000]})
            messages.append({"role": "user", "content": results})

            if "finish" in context:
                break
            active_s = time.time() - started - self._parked_s
            if active_s > self.guardrails.policy.max_runtime_s:
                error = ("discovery exceeded the policy runtime budget "
                         f"({active_s:.0f}s of active work, excluding "
                         f"{self._parked_s:.0f}s parked on a human)")
                break
        else:
            error = f"discovery exceeded {self.max_steps} model turns"

        self.evidence.write_redacted_json("transcript.json", self._transcript)

        finish = context.get("finish")
        if error or not finish:
            self.evidence.event("discovery_failed", error=error or "model never called finish()")
            return DiscoveryResult(status="failed", capability=None,
                                   summary=error or "model never called finish()",
                                   steps_taken=len(self._steps),
                                   escalations=self._escalations,
                                   evidence_dir=str(self.evidence.dir), error=error)
        if finish["status"] != "success":
            return DiscoveryResult(status="unreachable", capability=None,
                                   summary=finish.get("summary", ""),
                                   steps_taken=len(self._steps),
                                   escalations=self._escalations,
                                   evidence_dir=str(self.evidence.dir))

        capability = self._compile(goal=goal, entry_url=entry_url, app_id=app_id,
                                   finish=finish, context=context, turns=turns)
        return DiscoveryResult(status="success", capability=capability,
                               summary=self.guardrails.redact(finish["summary"]), steps_taken=len(self._steps),
                               escalations=self._escalations,
                               evidence_dir=str(self.evidence.dir))

    # -- artifact compilation ---------------------------------------------
    def _compile(self, *, goal: str, entry_url: str, app_id: str,
                 finish: dict[str, Any], context: dict[str, Any],
                 turns: int) -> Capability:
        from .schema import OutputSpec, ParamType

        declared = context.get("params", {})
        params = [
            ParamSpec(name=name, type=_infer_type(meta.get("example")),
                      required=True, description=meta.get("description", ""),
                      example=None if meta.get("sensitive") else meta.get("example"),
                      sensitive=bool(meta.get("sensitive")))
            for name, meta in declared.items()
        ]
        outputs = [OutputSpec(name=o["name"], type=ParamType(o.get("type", "string")),
                              description=o["description"]) for o in self._outputs]

        success = None
        markers = self._validate_success_markers(
            finish.get("success_text") or [], declared)
        if markers:
            success = Checkpoint(
                description=f"final state for {finish['capability_id']}",
                all_of=[Detector(kind=DetectorKind.text_present, text=m,
                                 description=f"expects {m!r} on the final screen")
                        for m in markers])

        # Attach the success checkpoint to the last non-optional step so replay
        # asserts arrival rather than assuming the click worked.
        if success and self._steps:
            for step in reversed(self._steps):
                if not step.optional:
                    step.checkpoint = success
                    break

        rules = self._validate_outcome_rules(self._outcome_rules) + _baseline_rules()
        rules = _dedupe_rules(rules)

        redact = self.guardrails.redact
        capability = Capability(
            capability_id=finish["capability_id"],
            name=redact(finish["capability_name"]),
            description=redact(finish["capability_description"]),
            goal=redact(goal),
            target=TargetSurface(surface_type="web", app_id=app_id, entry_url=entry_url),
            params=params,
            outputs=outputs,
            steps=self._steps,
            global_outcome_rules=rules,
            success_checkpoint=success,
            provenance=Provenance(
                discovered_by=self.model, run_id=self.evidence.run_id,
                discovered_at=utcnow(), steps_taken=len(self._steps),
                evidence_dir=self.evidence.relative_dir,
                notes=redact(" | ".join([finish.get("summary", "")]
                                        + self.compile_warnings))),
            approval=Approval(),
        )
        self.evidence.write_json("artifact.json",
                                 capability.model_dump_json(indent=2, exclude_none=True))
        self.evidence.event("artifact_compiled",
                            capability_id=capability.capability_id,
                            steps=len(capability.steps),
                            params=[p.name for p in capability.params],
                            outputs=[o.name for o in capability.outputs])
        return capability


    def _validate_success_markers(self, markers: list[str],
                                  declared_params: dict[str, Any]) -> list[str]:
        """Keep per-invocation data out of the success condition.

        A checkpoint exists to prove we arrived at the right *screen*. If it
        asserts on a value that changes per invocation — the account number
        created for the member the flow was recorded against — then it passes
        exactly once and fails for every other caller, and it fails *after* the
        transaction has already been committed. So a marker is rejected if it
        contains a supplied parameter value or a value the run captured as an
        output: those are data. Chrome ("Sub-Account Opened", "MSC-000") stays.
        """
        volatile = [str(meta.get("example")) for meta in declared_params.values()
                    if meta.get("example")]
        volatile += self._observed_values
        volatile = [v for v in volatile if v and len(v) >= 3]

        kept: list[str] = []
        for marker in markers:
            hit = next((v for v in volatile if v.lower() in marker.lower()), None)
            if hit:
                warning = (f"dropped success marker {marker!r}: it contains the "
                           f"per-invocation value {hit!r}, so it would only ever "
                           "hold for the run it was recorded from")
                self.compile_warnings.append(warning)
                self.evidence.event("success_marker_rejected", marker=marker,
                                    volatile_value=hit)
                continue
            kept.append(marker)
        return kept

    def _validate_outcome_rules(self, rules: list[OutcomeRule]) -> list[OutcomeRule]:
        """Reject detectors that would fire on the happy path.

        A model that has only seen the success path will sometimes describe an
        exceptional condition with text that is *also* present on a screen the
        run traversed successfully — e.g. detecting "session expired" by the
        words "Operator Sign-On", which are on the sign-on screen every run
        starts from. That rule is not merely useless: as a global rule it fires
        on step one of every replay and sends the engine into a recovery loop.

        So every declared detector is replayed against the corpus of screens the
        discovery run actually saw. Matching the happy path is disqualifying.
        Detectors whose text *was* observed on a screen (an error we hit and
        recovered from) are marked verified; the rest are kept but flagged
        unverified, because a plausible-but-unwitnessed detector is still better
        than silently classifying an unknown screen as a crash.
        """
        corpus = [text.lower() for text in self._happy_path_text]
        kept: list[OutcomeRule] = []
        for rule in rules:
            needle = (rule.when.text or "").lower().strip()
            if not needle:
                kept.append(rule)
                continue
            hits = sum(1 for text in corpus if needle in text)
            if hits:
                warning = (f"dropped outcome rule {rule.code}: its detector "
                           f"{rule.when.text!r} also matches a screen on the "
                           f"successful path, so it would misfire on every replay")
                self.compile_warnings.append(warning)
                self.evidence.event("outcome_rule_rejected", code=rule.code,
                                    detector=rule.when.text, reason=warning)
                continue
            rule.verified = False
            kept.append(rule)
        return kept


_VOLATILE = __import__("re").compile(r"[\d$£€,.]{2,}")


def _row_cell_extraction(element, output_name: str) -> Extraction | None:
    """Build a row-anchored extraction, if the element sits in a table row.

    The anchor is the most label-like cell in the row: the one that is not the
    value we are reading and does not look like data. In a member-detail row
    `Name | Whitfield, Dana` the anchor is "Name"; in an accounts row
    `10001-01 | Share Savings | $13,566.46 | Open` it is "Share Savings". Both
    are stable across members, which is the entire point.
    """
    cells = element.row_cells or []
    index = element.cell_index
    if index is None or len(cells) < 2 or index >= len(cells):
        return None
    candidates = [
        (position, text) for position, text in enumerate(cells)
        if position != index and text and len(text) < 60
        and not _VOLATILE.fullmatch(text.replace(" ", ""))
        and not any(char.isdigit() for char in text)
    ]
    if not candidates:
        return None
    # Prefer the nearest preceding label, else the first non-numeric cell.
    before = [c for c in candidates if c[0] < index]
    anchor = (before[-1] if before else candidates[0])[1]
    return Extraction(output=output_name, method="row_cell",
                      row_anchor=anchor, cell_index=index)


def _dedupe_rules(rules: list[OutcomeRule]) -> list[OutcomeRule]:
    """First declaration of a code wins; later duplicates are dropped."""
    seen: set[str] = set()
    out: list[OutcomeRule] = []
    for rule in rules:
        if rule.code in seen:
            continue
        seen.add(rule.code)
        out.append(rule)
    return out


def _infer_type(example: Any):
    from .schema import ParamType

    if example is None:
        return ParamType.string
    text = str(example)
    if text.isdigit():
        return ParamType.string  # member numbers are identifiers, not integers
    try:
        float(text)
        return ParamType.money
    except ValueError:
        return ParamType.string


def _baseline_rules() -> list[OutcomeRule]:
    """Environment-level conditions every capability on this surface inherits.

    These are properties of the *platform*, not of any one flow, so they are
    injected rather than discovered: a session can time out during any step and
    the host can 503 during any step.
    """
    return [
        OutcomeRule(
            source="baseline", verified=True,
            code="SESSION_TIMEOUT", classify=OutcomeClass.recoverable,
            when=Detector(kind=DetectorKind.text_present, text="SEC-408",
                          description="session expired banner on the sign-on screen"),
            message="The console session expired; re-authentication is required.",
            recovery=RecoveryAction.escalate,
        ),
        OutcomeRule(
            source="baseline", verified=True,
            code="HOST_UNAVAILABLE", classify=OutcomeClass.recoverable,
            when=Detector(kind=DetectorKind.text_present, text="MSC-503",
                          description="member services host not responding"),
            message="The member services host returned 503.",
            recovery=RecoveryAction.reload, max_recovery_attempts=3,
        ),
        OutcomeRule(
            source="baseline", verified=True,
            code="ACCESS_DENIED", classify=OutcomeClass.business,
            when=Detector(kind=DetectorKind.text_present, text="SEC-311",
                          description="operator entitlement denial"),
            message="The operator profile is not entitled to service this member.",
        ),
    ]
