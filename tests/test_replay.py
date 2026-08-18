"""
Replay engine behaviour, driven entirely against the in-memory fake surface.

These are the load-bearing guarantees: the result contract distinguishes
business outcomes from failures, recoverable conditions are absorbed and
counted, checkpoints refuse to report success when the screen disagrees, and
irreversible steps do not run without authorisation.
"""

from __future__ import annotations

import pytest

from cua.locators import build_target
from cua.replay import ReplayEngine
from cua.schema import (
    Approval, ApprovalState, Capability, Checkpoint, Detector, DetectorKind,
    Extraction, OutcomeClass, OutcomeRule, ParamSpec, ParamType, ParamValue,
    Provenance, RecoveryAction, RiskClass, Step, TargetSurface, utcnow,
)
from fake_surface import FakeSurface, Screen


@pytest.fixture
def guardrails():
    """A policy scoped to the fake application.

    Overrides the shipped-policy fixture on purpose: the first run of these
    tests failed because `http://app` is not on the real allowlist, which is
    the guardrail doing its job. Tests of the engine get their own allowlist;
    tests of the allowlist itself use the shipped one.
    """
    from cua.guardrails import Guardrails, Policy

    shipped = Policy.load(None)
    return Guardrails(Policy(
        allowed_origins=["http://app"],
        allowed_path_prefixes=["/"],
        denied_path_patterns=["^/_control"],
        allowed_actions=shipped.allowed_actions,
        irreversible_markers=shipped.irreversible_markers,
        secret_field_patterns=shipped.secret_field_patterns,
        redaction_patterns=shipped.redaction_patterns,
        max_steps=shipped.max_steps, max_runtime_s=shipped.max_runtime_s))

SEARCH = Screen(url="http://app/find", title="Find", text="Member Inquiry",
                elements=[{"role": "textbox", "name": "Member No."},
                          {"role": "button", "name": "Search"}])
DETAIL = Screen(url="http://app/detail", title="Detail",
                text="Member Detail\nShare Savings",
                elements=[{"role": "text", "name": "$500.00",
                           "cell_index": 2, "dom_path": "#bal",
                           "row_cells": ["10001-01", "Share Savings", "$500.00", "Open"]}])
NOT_FOUND = Screen(url="http://app/find", title="Find",
                   text="MSC-204: No member records match that search.",
                   elements=[])
OUTAGE = Screen(url="http://app/find", title="Down",
                text="MSC-503: host is not responding", elements=[])


def _capability(steps, *, outcome_rules=(), success=None,
                approval_state=ApprovalState.draft, outputs=()) -> Capability:
    return Capability(
        capability_id="test.cap", name="test", description="d", goal="g",
        target=TargetSurface(app_id="fake", entry_url="http://app/find"),
        params=[ParamSpec(name="member_id", type=ParamType.string,
                          pattern=r"\d{5}")],
        outputs=list(outputs), steps=steps,
        global_outcome_rules=list(outcome_rules), success_checkpoint=success,
        provenance=Provenance(discovered_by="test", run_id="r",
                              discovered_at=utcnow()),
        approval=Approval(state=approval_state))


def _engine(surface, guardrails, evidence, **kwargs) -> ReplayEngine:
    return ReplayEngine(surface=surface, guardrails=guardrails,
                        evidence=evidence, **kwargs)


def _search_steps(surface) -> list[Step]:
    snapshot = surface.snapshot()
    box, button = snapshot.elements[0], snapshot.elements[1]
    return [
        Step(id="s1", action="fill", description="member number",
             target=build_target(box, snapshot),
             value=ParamValue(param="member_id"), risk=RiskClass.caution),
        Step(id="s2", action="click", description="search",
             target=build_target(button, snapshot), risk=RiskClass.caution),
    ]


def _surface(after_search: Screen) -> FakeSurface:
    return FakeSurface({"find": SEARCH, "next": after_search},
                       transitions={("find", "click:Search"): "next"},
                       start="find")


# --------------------------------------------------------------------------


def test_happy_path_extracts_a_row_anchored_output(guardrails, evidence):
    surface = _surface(DETAIL)
    steps = _search_steps(surface)
    steps[1].extract = [Extraction(output="balance", method="row_cell",
                                   row_anchor="Share Savings", cell_index=2,
                                   transform="money")]
    capability = _capability(
        steps, outputs=[], success=Checkpoint(
            description="on detail",
            all_of=[Detector(kind=DetectorKind.text_present, text="Member Detail")]))
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"})
    assert result.status == "success"
    assert result.outputs["balance"] == 500.0
    assert all(step.locator_rung == 0 for step in result.steps
               if step.locator_rung is not None)


def test_not_found_is_a_business_outcome_not_a_failure(guardrails, evidence):
    surface = _surface(NOT_FOUND)
    rule = OutcomeRule(code="MEMBER_NOT_FOUND", classify=OutcomeClass.business,
                       when=Detector(kind=DetectorKind.text_present,
                                     text="MSC-204"),
                       message="no such member")
    capability = _capability(_search_steps(surface), outcome_rules=[rule])
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "77777"})
    assert result.status == "business_outcome"
    assert result.outcome["code"] == "MEMBER_NOT_FOUND"
    assert result.error is None


def test_recoverable_condition_is_absorbed_and_counted(guardrails, evidence):
    """The outage clears after the first reload; the caller never sees it."""
    surface = _surface(OUTAGE)
    reloads = {"n": 0}
    original_open = surface.open

    def open_with_recovery(url):
        reloads["n"] += 1
        if reloads["n"] > 1:
            surface.screens["next"] = DETAIL
        return original_open(url)

    surface.open = open_with_recovery
    rule = OutcomeRule(code="HOST_UNAVAILABLE", classify=OutcomeClass.recoverable,
                       when=Detector(kind=DetectorKind.text_present, text="MSC-503"),
                       message="503", recovery=RecoveryAction.reload,
                       max_recovery_attempts=2)
    capability = _capability(_search_steps(surface), outcome_rules=[rule])
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"})
    assert result.status == "success"
    assert any(step.recoveries for step in result.steps)


def test_recovery_exhaustion_becomes_a_debuggable_failure(guardrails, evidence):
    surface = _surface(OUTAGE)
    rule = OutcomeRule(code="HOST_UNAVAILABLE", classify=OutcomeClass.recoverable,
                       when=Detector(kind=DetectorKind.text_present, text="MSC-503"),
                       message="503", recovery=RecoveryAction.wait,
                       max_recovery_attempts=1)
    capability = _capability(_search_steps(surface), outcome_rules=[rule])
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"})
    assert result.status == "failure"
    assert result.error["kind"] == "recovery_exhausted"
    assert result.error["condition"] == "HOST_UNAVAILABLE"
    assert "MSC-503" in result.error["observed_excerpt"]


def test_checkpoint_failure_reports_expected_and_observed(guardrails, evidence):
    surface = _surface(NOT_FOUND)          # never reaches the detail screen
    capability = _capability(
        _search_steps(surface),
        success=Checkpoint(description="on detail", timeout_ms=200,
                           all_of=[Detector(kind=DetectorKind.text_present,
                                            text="Member Detail",
                                            description="expects the detail screen")]))
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"})
    assert result.status == "failure"
    assert result.error["kind"] == "checkpoint_failed"
    assert result.error["expected"] == ["expects the detail screen"]
    assert "MSC-204" in result.error["observed_excerpt"]


def test_missing_declared_output_is_not_reported_as_success(guardrails, evidence):
    from cua.schema import OutputSpec

    surface = _surface(DETAIL)
    steps = _search_steps(surface)
    steps[1].extract = [Extraction(output="balance", method="row_cell",
                                   row_anchor="Certificate", cell_index=2)]
    capability = _capability(steps, outputs=[OutputSpec(name="balance",
                                                        type=ParamType.money)])
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"})
    assert result.status == "failure"
    assert result.error["kind"] == "missing_outputs"
    assert any(d.get("output") == "balance" for d in result.drift)


# -- parameters ------------------------------------------------------------


@pytest.mark.parametrize("params,expected", [
    ({}, "missing required parameter"),
    ({"member_id": "abc"}, "does not match"),
    ({"member_id": "10001", "nope": "1"}, "unknown parameter"),
])
def test_parameter_contract_is_enforced_before_any_action(
        guardrails, evidence, params, expected):
    surface = _surface(DETAIL)
    capability = _capability(_search_steps(surface))
    result = _engine(surface, guardrails, evidence).run(capability, params)
    assert result.status == "failure"
    assert expected in result.error["detail"]
    assert surface.actions == [], "no UI action may run on invalid parameters"


# -- risk ------------------------------------------------------------------


def _commit_capability(surface, approval_state) -> Capability:
    snapshot = surface.snapshot()
    steps = [Step(id="s1", action="click", description="post it",
                  target=build_target(snapshot.elements[0], snapshot),
                  risk=RiskClass.irreversible)]
    return _capability(steps, approval_state=approval_state)


def test_irreversible_step_is_blocked_without_approval(guardrails, evidence):
    surface = FakeSurface({"start": Screen(
        url="http://app/find", title="c", text="confirm",
        elements=[{"role": "button", "name": "Post Sub-Account"}])})
    capability = _commit_capability(surface, ApprovalState.draft)
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"})
    assert result.status == "escalated"
    assert result.outcome["code"] == "AUTHORISATION_REQUIRED"
    assert not any(a.startswith("click") for a in surface.actions), \
        "the commit must not have been clicked"


def test_irreversible_step_runs_when_the_artifact_is_approved(guardrails, evidence):
    surface = FakeSurface({"start": Screen(
        url="http://app/find", title="c", text="confirm",
        elements=[{"role": "button", "name": "Post Sub-Account"}])})
    capability = _commit_capability(surface, ApprovalState.approved)
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"})
    assert result.status == "success"
    assert "click:Post Sub-Account" in surface.actions


def test_caller_consent_also_authorises_the_commit(guardrails, evidence):
    surface = FakeSurface({"start": Screen(
        url="http://app/find", title="c", text="confirm",
        elements=[{"role": "button", "name": "Post Sub-Account"}])})
    capability = _commit_capability(surface, ApprovalState.draft)
    result = _engine(surface, guardrails, evidence).run(
        capability, {"member_id": "10001"}, allow_irreversible=True)
    assert result.status == "success"
