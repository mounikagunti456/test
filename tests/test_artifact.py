"""The artifact contract: serialisation, variants, and the agent-facing view."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cua.registry import CapabilityRegistry
from cua.schema import (
    Approval, ApprovalState, Capability, FrameRef, LiteralValue, Locator,
    LocatorStrategy, OutcomeClass, OutcomeRule, Detector, DetectorKind,
    OutputSpec, ParamSpec, ParamType, ParamValue, Provenance, RiskClass, Step,
    TargetDescriptor, TargetSurface, VariantOverride, utcnow,
)


def _target(name: str, frame: str = "workarea") -> TargetDescriptor:
    return TargetDescriptor(
        description=name, frame=FrameRef(name=frame),
        primary=Locator(strategy=LocatorStrategy.role_name, role="button",
                        name=name),
        fallbacks=[Locator(strategy=LocatorStrategy.css, css="#x")])


def _capability() -> Capability:
    return Capability(
        capability_id="member.read_balance", name="Read balance",
        description="Return a member's savings balance.", goal="read balance",
        target=TargetSurface(app_id="msc", entry_url="http://a/login"),
        params=[ParamSpec(name="member_id", pattern=r"\d{5}", example="10001"),
                ParamSpec(name="credential", sensitive=True)],
        outputs=[OutputSpec(name="balance", type=ParamType.money)],
        steps=[
            Step(id="s1", action="fill", description="member",
                 target=_target("Member No."), value=ParamValue(param="member_id")),
            Step(id="s2", action="click", description="search",
                 target=_target("Search")),
            Step(id="s3", action="click", description="post",
                 target=_target("Post"), risk=RiskClass.irreversible),
        ],
        global_outcome_rules=[OutcomeRule(
            code="MEMBER_NOT_FOUND", classify=OutcomeClass.business,
            when=Detector(kind=DetectorKind.text_present, text="MSC-204"),
            message="no such member")],
        provenance=Provenance(discovered_by="claude-opus-5", run_id="r1",
                              discovered_at=utcnow()),
    )


def test_round_trips_through_json():
    original = _capability()
    restored = Capability.model_validate_json(original.model_dump_json())
    assert restored == original


def test_schema_rejects_unknown_fields():
    """An artifact is a contract; silently ignoring a typo'd key is not ok."""
    payload = _capability().model_dump(mode="json")
    payload["steps"][0]["targett"] = {}
    with pytest.raises(ValidationError):
        Capability.model_validate(payload)


def test_sensitive_parameters_carry_no_example_value():
    capability = _capability()
    credential = capability.param("credential")
    assert credential.sensitive and credential.example is None


class TestVariants:
    def test_override_replaces_only_the_named_steps(self):
        capability = _capability()
        capability.variants = [VariantOverride(
            variant_id="northshore", entry_url="http://b/login",
            step_target_overrides={"s2": _target("Find")})]
        specialised = capability.apply_variant("northshore")
        assert specialised.target.entry_url == "http://b/login"
        assert specialised.steps[1].target.primary.name == "Find"
        # everything else is shared verbatim
        assert specialised.steps[0].target.primary.name == "Member No."
        assert specialised.global_outcome_rules == capability.global_outcome_rules

    def test_variant_can_drop_a_step_and_add_a_rule(self):
        capability = _capability()
        extra = OutcomeRule(
            code="TENANT_MAINT", classify=OutcomeClass.recoverable,
            when=Detector(kind=DetectorKind.text_present, text="scheduled maintenance"),
            message="tenant maintenance window")
        capability.variants = [VariantOverride(
            variant_id="b", disabled_step_ids=["s3"], extra_outcome_rules=[extra])]
        specialised = capability.apply_variant("b")
        assert [s.id for s in specialised.steps] == ["s1", "s2"]
        assert specialised.global_outcome_rules[-1].code == "TENANT_MAINT"

    def test_applying_a_variant_does_not_mutate_the_base(self):
        capability = _capability()
        capability.variants = [VariantOverride(
            variant_id="b", step_target_overrides={"s2": _target("Find")})]
        capability.apply_variant("b")
        assert capability.steps[1].target.primary.name == "Search"

    def test_unknown_variant_is_an_error(self):
        with pytest.raises(KeyError):
            _capability().apply_variant("nope")

    def test_no_variant_returns_the_base_unchanged(self):
        capability = _capability()
        assert capability.apply_variant(None) is capability


class TestRegistry:
    def test_save_load_and_versioning(self, tmp_path):
        registry = CapabilityRegistry(tmp_path)
        capability = _capability()
        registry.save(capability)
        assert registry.next_version(capability.capability_id) == 2
        capability.version = 2
        registry.save(capability)
        assert registry.load(capability.capability_id).version == 2
        assert registry.load(capability.capability_id, 1).version == 1

    def test_tool_schema_is_what_a_calling_agent_sees(self, tmp_path):
        capability = _capability()
        schema = CapabilityRegistry.tool_schema(capability)
        assert schema["name"] == "member_read_balance"   # dots are illegal
        assert set(schema["input_schema"]["required"]) == {"member_id", "credential"}
        assert schema["input_schema"]["properties"]["member_id"]["pattern"] == r"\d{5}"
        # The description must warn the caller about declared business outcomes,
        # or the agent will treat "no such member" as a tool failure.
        assert "MEMBER_NOT_FOUND" in schema["description"]
        assert "balance (money)" in schema["description"]
        assert "draft" in schema["description"]

    def test_reliability_signal_tracks_replays(self, tmp_path):
        registry = CapabilityRegistry(tmp_path)
        capability = registry.save(_capability()) and _capability()
        registry.record_replay(capability, succeeded=True)
        registry.record_replay(capability, succeeded=False)
        assert capability.approval.replays_observed == 2
        assert capability.approval.confidence == 0.5

    def test_approval_records_who_and_when(self, tmp_path):
        registry = CapabilityRegistry(tmp_path)
        registry.save(_capability())
        approved = registry.approve("member.read_balance", by="risk.review")
        assert approved.approval.state == ApprovalState.approved
        assert approved.approval.approved_by == "risk.review"
        assert approved.approval.approved_at is not None


def test_literal_and_param_values_are_distinguishable():
    """Parameterisation must be explicit in the artifact, not inferred later."""
    literal = LiteralValue(value="Holiday Club")
    param = ParamValue(param="product_type")
    assert literal.kind == "literal" and param.kind == "param"
    step = Step(id="s", action="fill", description="d", value=param)
    restored = Step.model_validate_json(step.model_dump_json())
    assert restored.value.kind == "param" and restored.value.param == "product_type"


def test_catalog_lists_one_entry_per_capability(tmp_path):
    """Every version renders to the same tool name; a calling agent must not be
    handed three identically-named tools with different contracts."""
    registry = CapabilityRegistry(tmp_path)
    for version in (1, 2, 3):
        capability = _capability()
        capability.version = version
        registry.save(capability)
    listed = registry.list()
    assert len(listed) == 1 and listed[0].version == 3
    assert len(registry.list(all_versions=True)) == 3
    names = [t["name"] for t in registry.catalog()]
    assert len(names) == len(set(names)), "tool names must be unique"
