"""
Deterministic replay — the production execution path.

No model is consulted here. Given an artifact and a set of typed parameters,
this walks the recorded steps, resolves each target through its locator ladder,
asserts checkpoints, classifies whatever it observes, and returns a structured
result.

The contract this engine is built around is the three-way split:

    success            the flow completed and the declared checkpoint held
    business_outcome   a legitimate answer the caller must handle
                       ("no such member", "not entitled") — NOT an error
    failure            something we could not classify or recover from, returned
                       with enough context to debug: step, what was expected,
                       what was actually on screen
    escalated          we stopped and asked a human; carries what they did

Recoverable conditions never reach the caller: they are absorbed here (reload,
wait, retry the step) up to a declared attempt budget, and only if recovery is
exhausted do they become a failure. Every recovery is recorded, because a
capability that quietly retries three times on every run is a capability that is
about to break.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from .control import SessionControl
from .evidence import EvidenceRecorder
from .guardrails import Guardrails, PolicyViolation
from .locators import resolve
from .schema import (
    ActionType,
    Capability,
    Checkpoint,
    Detector,
    DetectorKind,
    Extraction,
    OutcomeClass,
    OutcomeRule,
    ParamType,
    RecoveryAction,
    RiskClass,
    Step,
)
from .surface import UISnapshot, match_frame


@dataclass
class StepReport:
    step_id: str
    action: str
    status: str                     # ok | skipped | recovered | failed | escalated
    detail: str = ""
    locator_strategy: str | None = None
    locator_rung: int | None = None
    candidates: int = 0
    duration_ms: int = 0
    recoveries: list[str] = field(default_factory=list)


@dataclass
class ReplayResult:
    status: str                      # success | business_outcome | failure | escalated
    capability_id: str
    version: int
    run_id: str
    outputs: dict[str, Any] = field(default_factory=dict)
    outcome: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    steps: list[StepReport] = field(default_factory=list)
    drift: list[dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0
    evidence_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["steps"] = [asdict(s) if not isinstance(s, dict) else s
                            for s in self.steps]
        return payload


class ParamError(ValueError):
    pass


class ReplayEngine:
    def __init__(self, *, surface, guardrails: Guardrails, evidence: EvidenceRecorder,
                 control: SessionControl | None = None,
                 escalate_on_failure: bool = False,
                 escalation_timeout: float = 180.0) -> None:
        self.surface = surface
        self.guardrails = guardrails
        self.evidence = evidence
        self.control = control
        self.escalate_on_failure = escalate_on_failure
        self.escalation_timeout = escalation_timeout
        self._snapshot: UISnapshot | None = None
        self._known_condition: list[OutcomeRule] = []
        self._pending_resync = False
        self._parked_s = 0.0   # time waiting on a human; excluded from the budget

    # -- parameters --------------------------------------------------------
    def _validate_params(self, capability: Capability,
                         supplied: dict[str, Any]) -> dict[str, str]:
        resolved: dict[str, str] = {}
        for spec in capability.params:
            if spec.name not in supplied:
                if spec.required:
                    raise ParamError(f"missing required parameter {spec.name!r}")
                continue
            value = str(supplied[spec.name])
            if spec.pattern and not re.fullmatch(spec.pattern, value):
                raise ParamError(
                    f"parameter {spec.name!r}={value!r} does not match {spec.pattern!r}")
            if spec.type in (ParamType.integer, ParamType.number, ParamType.money):
                try:
                    float(value)
                except ValueError:
                    raise ParamError(
                        f"parameter {spec.name!r} must be numeric, got {value!r}") from None
            if spec.sensitive:
                self.guardrails.register_secret(value)
            resolved[spec.name] = value
        unknown = set(supplied) - {p.name for p in capability.params}
        if unknown:
            raise ParamError(f"unknown parameter(s): {sorted(unknown)}")
        return resolved

    def _value(self, step: Step, params: dict[str, str]) -> str:
        if step.value is None:
            return ""
        if step.value.kind == "literal":
            return step.value.value
        name = step.value.param
        if name not in params:
            raise ParamError(f"step {step.id} needs parameter {name!r}")
        return params[name]

    # -- perception --------------------------------------------------------
    def _snap(self, label: str = "state", screenshot: bool = False) -> UISnapshot:
        self._snapshot = self.surface.snapshot(screenshot=screenshot)
        if self.control:
            self.control._snapshot = self._snapshot
        return self._snapshot

    # -- detectors ---------------------------------------------------------
    def _frame_text(self, snapshot: UISnapshot, detector: Detector) -> str:
        if detector.frame is None:
            return snapshot.all_text
        info = match_frame(snapshot.frames, name=detector.frame.name,
                           url_pattern=detector.frame.url_pattern,
                           index=detector.frame.index,
                           is_main=detector.frame.is_main)
        if info is None:
            return ""
        return snapshot.text_by_frame.get(info.index, "")

    def _check(self, detector: Detector, snapshot: UISnapshot) -> bool:
        kind = detector.kind
        if kind == DetectorKind.text_present:
            return (detector.text or "").lower() in self._frame_text(snapshot, detector).lower()
        if kind == DetectorKind.text_absent:
            return (detector.text or "").lower() not in self._frame_text(snapshot, detector).lower()
        if kind == DetectorKind.url_matches:
            return bool(re.search(detector.pattern or "", snapshot.url))
        if kind == DetectorKind.element_present:
            return detector.target is not None and resolve(detector.target, snapshot).ok
        return False

    def _checkpoint(self, checkpoint: Checkpoint) -> tuple[bool, list[str]]:
        """Poll until every detector holds or the checkpoint times out."""
        deadline = time.time() + checkpoint.timeout_ms / 1000
        unmet: list[str] = []
        while True:
            snapshot = self._snap("checkpoint")
            unmet = [d.description or f"{d.kind.value}:{d.text or d.pattern}"
                     for d in checkpoint.all_of if not self._check(d, snapshot)]
            if not unmet:
                return True, []
            if time.time() >= deadline:
                return False, unmet
            time.sleep(0.35)

    def _match_outcome(self, rules: list[OutcomeRule],
                       snapshot: UISnapshot) -> OutcomeRule | None:
        for rule in rules:
            if self._check(rule.when, snapshot):
                return rule
        return None

    # -- extraction --------------------------------------------------------
    def _extract(self, extraction: Extraction,
                 snapshot: UISnapshot) -> tuple[bool, Any, str]:
        """Returns (ok, value, how) — `how` feeds the drift report."""
        raw: str | None = None
        how = extraction.method

        if extraction.method == "row_cell" and extraction.row_anchor:
            anchor = extraction.row_anchor.strip().lower()
            index = extraction.cell_index or 0
            best: list[str] | None = None
            for element in snapshot.elements:
                cells = element.row_cells or []
                if len(cells) <= index:
                    continue
                if any(anchor == cell.strip().lower() for cell in cells):
                    best = cells
                    break
                if best is None and any(anchor in cell.strip().lower() for cell in cells):
                    best = cells
            if best is not None:
                raw = best[index]
                how = f"row_cell(anchor={extraction.row_anchor!r}, cell={index})"

        elif extraction.method == "element_text" and extraction.target:
            found = resolve(extraction.target, snapshot)
            if found.ok:
                raw = self.surface.read(found.element)
                how = (f"element_text via {found.locator.strategy.value}"
                       f"{' [fallback rung %d]' % found.rung if found.rung else ''}")

        if raw is None and extraction.pattern:
            match = re.search(extraction.pattern, snapshot.all_text)
            if match:
                raw = match.group(1)
                how = "page_regex"

        if raw is None:
            return False, None, how
        return True, _transform(raw, extraction.transform), how

    # -- main --------------------------------------------------------------
    def run(self, capability: Capability, params: dict[str, Any] | None = None, *,
            variant: str | None = None, allow_irreversible: bool = False,
            dry_run: bool = False) -> ReplayResult:
        started = time.time()
        spec = capability.apply_variant(variant)
        result = ReplayResult(status="failure", capability_id=spec.capability_id,
                              version=spec.version, run_id=self.evidence.run_id,
                              evidence_dir=self.evidence.relative_dir)
        self.evidence.event("replay_started", capability_id=spec.capability_id,
                            version=spec.version, variant=variant,
                            params=list((params or {}).keys()),
                            approval=spec.approval.state.value)
        try:
            resolved_params = self._validate_params(spec, params or {})
        except ParamError as exc:
            result.error = {"kind": "invalid_parameters", "detail": str(exc)}
            self.evidence.event("replay_rejected", detail=str(exc))
            self.evidence.finish("failure", reason=str(exc))
            return result

        approved = spec.approval.state.value == "approved"
        if spec.target.entry_url:
            try:
                self.guardrails.enforce_url(spec.target.entry_url, context="entry point")
            except PolicyViolation as exc:
                result.error = {"kind": "policy", "detail": str(exc)}
                self.evidence.finish("failure", reason=str(exc))
                return result
            self.surface.open(spec.target.entry_url)
        self._snap("entry", screenshot=True)

        deadline = started + spec.max_runtime_ms / 1000

        index = 0
        completed = False
        while index < len(spec.steps):
            step = spec.steps[index]
            if time.time() - self._parked_s > deadline:
                result.error = {
                    "kind": "timeout", "step_id": step.id,
                    "detail": "capability runtime budget exhausted "
                              f"(excluding {self._parked_s:.0f}s parked on a human)"}
                break

            report = StepReport(step_id=step.id, action=step.action.value, status="ok")
            step_started = time.time()
            try:
                terminal = self._run_step(step, spec, resolved_params, report, result,
                                          approved=approved,
                                          allow_irreversible=allow_irreversible,
                                          dry_run=dry_run)
            except PolicyViolation as exc:
                report.status = "failed"
                report.detail = str(exc)
                result.error = {"kind": "policy", "step_id": step.id, "detail": str(exc)}
                terminal = True
            report.duration_ms = int((time.time() - step_started) * 1000)
            result.steps.append(report)
            self.evidence.event("step", **asdict(report))
            if report.locator_rung is not None and report.locator_rung > 0:
                drift = {"step_id": step.id,
                         "used": report.locator_strategy,
                         "rung": report.locator_rung,
                         "note": "primary targeting missed; a fallback rung matched "
                                 "— the screen is drifting from the recording"}
                result.drift.append(drift)
                self.evidence.event("drift_detected", **drift)
            # Resynchronisation takes precedence over the step's own verdict:
            # if a human touched the session, what that step concluded about
            # where we are is stale by definition.
            if not self._pending_resync and terminal:
                break

            if self._pending_resync:
                # A human just drove the same session by hand. Our recorded
                # position is no longer trustworthy: they may have advanced the
                # flow, gone back, or repaired it in a way we did not model. So
                # we re-derive our position from the screen rather than assuming
                # the next recorded step is the right one.
                self._pending_resync = False
                target_index = self._resynchronise(spec, index, result)
                if target_index is None:
                    break
                self.evidence.event("resynchronised", from_step=spec.steps[index].id,
                                    to_step=spec.steps[target_index].id)
                index = target_index
                continue
            index += 1
        else:
            completed = True

        if completed:
            # Every step ran. Assert the capability-level success condition.
            if spec.success_checkpoint:
                ok, unmet = self._checkpoint(spec.success_checkpoint)
                if not ok:
                    self.evidence.screenshot(self.surface, "success_checkpoint_failed")
                    result.error = {
                        "kind": "checkpoint_failed",
                        "step_id": "success_checkpoint",
                        "expected": unmet,
                        "observed_url": self._snapshot.url if self._snapshot else "",
                        "observed_excerpt": (self._snapshot.all_text[:600]
                                             if self._snapshot else ""),
                        "detail": "the flow ran to completion but the final state "
                                  "assertion did not hold",
                    }
                else:
                    result.status = "success"
            else:
                result.status = "success"

        if result.status == "failure" and result.error is None:
            result.error = {"kind": "unknown", "detail": "replay ended without a result"}

        missing = [o.name for o in spec.outputs
                   if o.required and o.name not in result.outputs]
        if result.status == "success" and missing:
            result.status = "failure"
            result.error = {"kind": "missing_outputs", "detail":
                            f"declared outputs were not captured: {missing}"}

        result.duration_ms = int((time.time() - started) * 1000)
        self.evidence.write_json("result.json", result.to_dict())
        self.evidence.finish(result.status, outputs=result.outputs,
                             outcome=result.outcome, error=result.error)
        return result

    # -- one step ----------------------------------------------------------
    def _run_step(self, step: Step, spec: Capability, params: dict[str, str],
                  report: StepReport, result: ReplayResult, *, approved: bool,
                  allow_irreversible: bool, dry_run: bool) -> bool:
        """Returns True if this step terminates the run."""
        decision = self.guardrails.check_action(step.action.value)
        if not decision.allowed:
            raise PolicyViolation(decision.reason)

        gate = self.guardrails.gate_risky_action(
            step.risk.value, phase="replay", artifact_approved=approved,
            caller_consent=allow_irreversible)
        if not gate.allowed:
            self.evidence.event("risky_step_gated", step_id=step.id,
                                risk=step.risk.value, reason=gate.reason)
            handoff = self._escalate(spec, step, params, reason=gate.reason,
                                     blocked_on="irreversible step requires authorisation",
                                     suggested="Approve and post it yourself, or abort.")
            if handoff is None or not handoff.resumed:
                report.status = "escalated"
                report.detail = gate.reason
                result.status = "escalated"
                result.outcome = {"code": "AUTHORISATION_REQUIRED",
                                  "class": "business",
                                  "message": gate.reason,
                                  "operator_actions": [a.detail for a in
                                                       (handoff.actions if handoff else [])],
                                  "operator_note": handoff.note if handoff else ""}
                return True
            report.status = "escalated"
            report.detail = f"human authorised and performed: {handoff.note}"
            self._pending_resync = True
            return False

        attempts = 0
        max_attempts = 1 + max((r.max_recovery_attempts for r in
                                spec.global_outcome_rules + step.outcome_rules), default=1)
        self._known_condition = step.outcome_rules + spec.global_outcome_rules

        while True:
            attempts += 1
            performed = self._perform(step, params, report, dry_run=dry_run)
            if performed is False and not step.optional:
                # Could not even resolve the target. Before calling that a
                # failure, ask whether the screen is telling us why: a 503
                # interstitial or an expired-session redirect looks exactly like
                # "the button vanished", and those are recoverable, not broken.
                snapshot = self._snap("resolve_failed", screenshot=True)
                rule = self._match_outcome(
                    step.outcome_rules + spec.global_outcome_rules, snapshot)
                if rule is not None:
                    terminal = self._apply_outcome(rule, step, spec, params, report,
                                                   result, attempts, max_attempts)
                    if terminal:
                        return True
                    if (rule.classify == OutcomeClass.recoverable
                            and attempts < max_attempts):
                        continue
                    return False
                self.evidence.screenshot(self.surface, f"{step.id}_target_missing")
                report.status = "failed"
                report.detail = "target not found"
                result.error = {
                    "kind": "target_not_found", "step_id": step.id,
                    "expected": (step.target.description if step.target else step.action.value),
                    "observed_url": snapshot.url,
                    "observed_controls": [e.describe() for e in snapshot.elements
                                          if e.focusable][:25],
                    "detail": "no rung of the locator ladder matched on this screen",
                }
                escalated = self._maybe_escalate_failure(spec, step, params, result, report)
                return not escalated

            snapshot = self._snap(step.id, screenshot=False)
            rule = self._match_outcome(
                step.outcome_rules + spec.global_outcome_rules, snapshot)
            if rule is not None:
                terminal = self._apply_outcome(rule, step, spec, params, report,
                                               result, attempts, max_attempts)
                if terminal:
                    return True
                if rule.classify == OutcomeClass.recoverable and attempts < max_attempts:
                    continue
                return False

            if step.checkpoint:
                ok, unmet = self._checkpoint(step.checkpoint)
                if not ok:
                    snapshot = self._snapshot or self._snap()
                    rule = self._match_outcome(
                        step.outcome_rules + spec.global_outcome_rules, snapshot)
                    if rule is not None:
                        return self._apply_outcome(rule, step, spec, params, report,
                                                   result, attempts, max_attempts)
                    self.evidence.screenshot(self.surface, f"{step.id}_checkpoint_failed")
                    report.status = "failed"
                    report.detail = f"checkpoint failed: {unmet}"
                    result.error = {
                        "kind": "checkpoint_failed", "step_id": step.id,
                        "expected": unmet,
                        "observed_url": snapshot.url,
                        "observed_excerpt": snapshot.all_text[:600],
                        "detail": step.checkpoint.description,
                    }
                    escalated = self._maybe_escalate_failure(spec, step, params,
                                                             result, report)
                    return not escalated

            for extraction in step.extract:
                ok, value, how = self._extract(extraction,
                                               self._snapshot or self._snap())
                if ok:
                    result.outputs[extraction.output] = value
                    self.evidence.event("output_captured", name=extraction.output,
                                        via=how)
                    if "fallback rung" in how:
                        result.drift.append({
                            "step_id": step.id, "output": extraction.output,
                            "used": how,
                            "note": "output was captured through a fallback rung; "
                                    "the value may not be the intended field"})
                else:
                    self.evidence.event("output_missing", name=extraction.output,
                                        step_id=step.id, tried=how)
                    result.drift.append({
                        "step_id": step.id, "output": extraction.output,
                        "used": how, "note": "declared output could not be captured"})
            return False

    def _perform(self, step: Step, params: dict[str, str], report: StepReport,
                 *, dry_run: bool) -> bool | None:
        """Execute the step's action. False == the target could not be resolved."""
        if step.action == ActionType.navigate:
            url = step.url or ""
            self.guardrails.enforce_url(url, context=f"step {step.id}")
            if not dry_run:
                self.surface.open(url)
                self.guardrails.enforce_url(self.surface.current_url(),
                                            context=f"after {step.id}")
            report.detail = f"navigate {url}"
            return True

        if step.action == ActionType.press:
            if not dry_run:
                self.surface.press(step.key or "Enter")
            report.detail = f"press {step.key}"
            return True

        if step.action == ActionType.wait_for:
            report.status = "skipped"
            report.detail = step.description
            return True

        if step.action == ActionType.handle_dialog:
            self.surface.set_dialog_policy(step.dialog_response or "dismiss")
            report.detail = f"dialog policy = {step.dialog_response}"
            return True

        if step.target is None:
            report.detail = "no target"
            return True

        # Resolve with a bounded wait: the screen may still be loading. But
        # stop waiting the moment the screen says something we already know how
        # to classify — waiting out a 15s timeout on a page that is plainly a
        # 503 interstitial is latency spent to learn nothing.
        deadline = time.time() + step.timeout_ms / 1000
        found = None
        while True:
            snapshot = self._snap(f"{step.id}_resolve")
            found = resolve(step.target, snapshot)
            if found.ok or time.time() >= deadline:
                break
            if self._known_condition and self._match_outcome(self._known_condition,
                                                             snapshot):
                break
            time.sleep(0.3)

        if not found.ok:
            if step.optional:
                report.status = "skipped"
                report.detail = "optional target absent"
                return True
            return False

        report.locator_strategy = found.locator.strategy.value if found.locator else None
        report.locator_rung = found.rung
        report.candidates = found.candidates
        element = found.element

        if dry_run:
            report.detail = f"[dry-run] would {step.action.value} {element.describe()}"
            return True

        if step.action == ActionType.click:
            if step.dialog_response:
                self.surface.set_dialog_policy(step.dialog_response)
            outcome = self.surface.click(element)
            if step.dialog_response:
                self.surface.set_dialog_policy("dismiss")
            report.detail = outcome.detail
            if not outcome.ok:
                return False
            self.guardrails.enforce_url(self.surface.current_url(),
                                        context=f"after {step.id}")
        elif step.action == ActionType.fill:
            outcome = self.surface.fill(element, self._value(step, params))
            report.detail = f"filled {step.target.description}"
            if not outcome.ok:
                return False
        elif step.action == ActionType.select:
            outcome = self.surface.select(element, self._value(step, params))
            report.detail = outcome.detail
            if not outcome.ok:
                return False
        elif step.action == ActionType.read:
            report.detail = self.surface.read(element)
        return True

    # -- outcomes and recovery --------------------------------------------
    def _apply_outcome(self, rule: OutcomeRule, step: Step, spec: Capability,
                       params: dict[str, str], report: StepReport,
                       result: ReplayResult, attempts: int,
                       max_attempts: int) -> bool:
        snapshot = self._snapshot or self._snap()
        self.evidence.event("outcome_matched", step_id=step.id, code=rule.code,
                            classify=rule.classify.value, attempt=attempts)

        if rule.classify == OutcomeClass.business:
            for name, pattern in rule.capture.items():
                match = re.search(pattern, snapshot.all_text)
                if match:
                    result.outputs[name] = match.group(1)
            self.evidence.screenshot(self.surface, f"{step.id}_{rule.code.lower()}")
            report.status = "ok"
            report.detail = f"business outcome {rule.code}"
            result.status = "business_outcome"
            result.outcome = {"code": rule.code, "class": "business",
                              "message": rule.message, "at_step": step.id}
            return True

        if rule.classify == OutcomeClass.hard_failure:
            self.evidence.screenshot(self.surface, f"{step.id}_{rule.code.lower()}")
            report.status = "failed"
            report.detail = f"hard failure {rule.code}"
            result.status = "failure"
            result.error = {"kind": rule.code, "step_id": step.id,
                            "detail": rule.message,
                            "observed_url": snapshot.url,
                            "observed_excerpt": snapshot.all_text[:600]}
            escalated = self._maybe_escalate_failure(spec, step, params, result, report)
            return not escalated

        # recoverable
        if attempts > rule.max_recovery_attempts:
            self.evidence.screenshot(self.surface, f"{step.id}_recovery_exhausted")
            report.status = "failed"
            report.detail = f"recovery exhausted for {rule.code}"
            result.status = "failure"
            result.error = {"kind": "recovery_exhausted", "step_id": step.id,
                            "condition": rule.code, "detail": rule.message,
                            "attempts": attempts,
                            "observed_url": snapshot.url,
                            "observed_excerpt": snapshot.all_text[:600]}
            escalated = self._maybe_escalate_failure(spec, step, params, result, report)
            return not escalated

        action = rule.recovery or RecoveryAction.retry_step
        report.status = "recovered"
        report.recoveries.append(f"{rule.code}:{action.value}#{attempts}")
        self.evidence.event("recovery_attempt", step_id=step.id, code=rule.code,
                            action=action.value, attempt=attempts)

        if action == RecoveryAction.reload:
            time.sleep(1.0)
            self.surface.open(snapshot.url)
        elif action == RecoveryAction.wait:
            time.sleep(2.0)
        elif action == RecoveryAction.escalate:
            handoff = self._escalate(spec, step, params, reason=rule.message,
                                     blocked_on=f"recoverable condition {rule.code}",
                                     suggested="Restore the session, then hand control back.")
            if handoff is not None and handoff.resumed:
                for operator_action in handoff.actions:
                    self.evidence.event("operator_action_recorded",
                                        kind=operator_action.kind,
                                        detail=operator_action.detail,
                                        ok=operator_action.ok)
                report.status = "escalated"
                report.detail = f"human restored the session: {handoff.note}"
                self._pending_resync = True
                return True
            if handoff is None or not handoff.resumed:
                report.status = "escalated"
                result.status = "escalated"
                result.outcome = {
                    "code": rule.code, "class": "recoverable",
                    "message": rule.message,
                    "operator_note": handoff.note if handoff else "no operator responded",
                    "operator_actions": [a.detail for a in
                                         (handoff.actions if handoff else [])]}
                return True
        elif action == RecoveryAction.run_steps:
            for sub in rule.recovery_steps:
                self._perform(sub, params, StepReport(step_id=sub.id,
                                                      action=sub.action.value,
                                                      status="ok"), dry_run=False)
        return False

    # -- escalation --------------------------------------------------------
    def _escalate(self, spec: Capability, step: Step, params: dict[str, str], *,
                  reason: str, blocked_on: str, suggested: str = ""):
        if self.control is None:
            return None
        safe_params = {k: ("«secret»" if (p := spec.param(k)) and p.sensitive else v)
                       for k, v in params.items()}
        handoff = self.control.escalate(
            run_id=self.evidence.run_id, kind="replay", goal=spec.goal,
            capability_id=spec.capability_id, step_id=step.id,
            step_description=step.description, reason=reason,
            blocked_on=blocked_on, suggested_action=suggested,
            params=safe_params, snapshot=self._snapshot,
            timeout_s=self.escalation_timeout)
        self._parked_s += handoff.waited_s
        return handoff

    def _maybe_escalate_failure(self, spec: Capability, step: Step,
                                params: dict[str, str], result: ReplayResult,
                                report: StepReport) -> bool:
        """Give a human the chance to rescue a failed run. Returns True if the
        human resumed it (so replay continues)."""
        if not self.escalate_on_failure or self.control is None:
            return False
        handoff = self._escalate(
            spec, step, params,
            reason=(result.error or {}).get("detail", "step failed"),
            blocked_on=f"step {step.id} ({step.description})",
            suggested="Put the session into the expected state, then hand it back.")
        if handoff is None:
            return False
        for action in handoff.actions:
            self.evidence.event("operator_action_recorded", kind=action.kind,
                                detail=action.detail, ok=action.ok)
        if handoff.resumed:
            report.status = "escalated"
            report.detail = f"human intervened: {handoff.note}"
            result.error = None
            result.status = "failure"  # provisional; later steps decide the outcome
            self._pending_resync = True
            self.evidence.event("replay_resumed_after_handoff", step_id=step.id,
                                note=handoff.note)
            return True
        result.status = "escalated"
        result.outcome = {"code": "HUMAN_ESCALATION", "class": "escalated",
                          "message": handoff.note or "no operator responded",
                          "at_step": step.id,
                          "operator_actions": [a.detail for a in handoff.actions]}
        return False

    # -- resynchronisation after a human handoff ---------------------------
    def _resynchronise(self, spec: Capability, from_index: int,
                       result: ReplayResult) -> int | None:
        """Find where in the recorded flow the current screen actually is.

        Deliberately conservative. We scan forward from the step that failed and
        resume at the *first* step whose target resolves on the screen the human
        left us — never the furthest. Jumping to the furthest resolvable step
        would assume the operator completed everything in between; re-running a
        safe step costs a second, whereas skipping one that was not actually
        done corrupts the run.

        If the first resolvable step is irreversible, we stop and ask again
        rather than guess: we cannot tell from the screen whether the human
        already posted it, and posting twice is the one mistake that is not
        recoverable.
        """
        snapshot = self._snap("resync", screenshot=True)
        for index in range(from_index, len(spec.steps)):
            step = spec.steps[index]
            if step.target is None:
                continue
            if not resolve(step.target, snapshot, semantic_only=True).ok:
                continue
            if step.risk == RiskClass.irreversible:
                self.evidence.event("resync_blocked", step_id=step.id,
                                    reason="first resumable step is irreversible")
                result.status = "escalated"
                result.outcome = {
                    "code": "RESYNC_AMBIGUOUS", "class": "escalated",
                    "at_step": step.id,
                    "message": ("After the handoff the next resumable step is "
                                f"irreversible ({step.description!r}). The system "
                                "cannot tell from the screen whether the operator "
                                "already performed it, so it will not guess."),
                }
                return None
            return index

        self.evidence.event("resync_failed", from_step=spec.steps[from_index].id,
                            url=snapshot.url)
        result.status = "failure"
        result.error = {
            "kind": "resync_failed", "step_id": spec.steps[from_index].id,
            "observed_url": snapshot.url,
            "observed_excerpt": snapshot.all_text[:600],
            "detail": ("control was handed back, but no remaining step of the "
                       "capability matches the screen the operator left; the "
                       "session is in a state this capability does not model"),
        }
        return None


def _transform(raw: str, transform: str) -> Any:
    text = raw.strip()
    if transform == "money":
        match = re.search(r"-?[\d,]+\.?\d*", text.replace("$", ""))
        return float(match.group(0).replace(",", "")) if match else None
    if transform == "int":
        match = re.search(r"-?\d+", text)
        return int(match.group(0)) if match else None
    if transform == "strip":
        return re.sub(r"\s+", " ", text)
    return text
