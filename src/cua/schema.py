"""
The capability artifact schema.

An artifact is the durable output of a discovery run: a typed, versioned,
reviewable description of *how to do one thing* on one application surface.
It is deliberately NOT a model transcript and NOT a Playwright script.

Three audiences have to be able to read it:

  1. the replay engine, which executes it with no LLM in the loop,
  2. a calling AI agent, which needs a contract (params in, outputs out,
     outcomes it must be prepared to handle),
  3. a human reviewer, who has to be able to approve it for unattended use.

Design notes worth calling out:

  * Targets are described *semantically* (role + accessible name + anchoring
    context), with an explicit ordered ladder of fallbacks. There is no single
    "selector" field, because a single selector is exactly the thing that
    breaks. `css` is allowed but always last and always flagged.
  * Steps carry a risk class. Replay refuses to execute an `irreversible`
    step unless the artifact is approved or the caller passes explicit consent.
  * Outcomes are first-class. "No such member" is a declared business outcome
    with its own detector and result code, not an exception.
  * Values are `ValueRef`s, never raw strings, so the parameterisation of a
    recorded run is explicit and reviewable rather than implied by string
    matching over the transcript.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1.1.0"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Values and typed I/O contract
# ---------------------------------------------------------------------------


class ParamType(str, Enum):
    string = "string"
    integer = "integer"
    number = "number"
    boolean = "boolean"
    money = "money"


class LiteralValue(_Base):
    kind: Literal["literal"] = "literal"
    value: str


class ParamValue(_Base):
    kind: Literal["param"] = "param"
    param: str


ValueRef = Annotated[Union[LiteralValue, ParamValue], Field(discriminator="kind")]


class ParamSpec(_Base):
    """An input the calling agent supplies per invocation."""

    name: str
    type: ParamType = ParamType.string
    required: bool = True
    description: str = ""
    pattern: str | None = Field(
        default=None, description="Regex the value must match; validated before any UI action."
    )
    example: str | None = None
    sensitive: bool = Field(
        default=False,
        description="If true the value is never written to artifacts, logs, or evidence.",
    )


class OutputSpec(_Base):
    """A value the capability returns to its caller."""

    name: str
    type: ParamType = ParamType.string
    description: str = ""
    required: bool = True


# ---------------------------------------------------------------------------
# Element targeting
# ---------------------------------------------------------------------------


class LocatorStrategy(str, Enum):
    role_name = "role_name"       # accessible role + accessible name  (preferred)
    label = "label"               # form control associated with a label
    link_text = "link_text"       # anchor by its visible text
    placeholder = "placeholder"
    text = "text"                 # any element by visible text
    row_anchor = "row_anchor"     # control inside the table row containing X
    dom_order = "dom_order"       # nth control of a role within the frame
    css = "css"                   # structural; brittle, always last


class Locator(_Base):
    strategy: LocatorStrategy
    role: str | None = None
    name: str | None = None
    text: str | None = None
    anchor: str | None = Field(
        default=None, description="For row_anchor: text identifying the containing row."
    )
    nth: int = Field(default=0, description="Disambiguator when several candidates match.")
    css: str | None = None
    exact: bool = False
    note: str | None = None


class FrameRef(_Base):
    """Which frame of the surface the target lives in.

    Legacy consoles are framesets, so 'which frame' is part of addressing an
    element. `name` is preferred (frameset frames are named); `url_pattern` is
    the fallback; `index` is last resort.
    """

    name: str | None = None
    url_pattern: str | None = None
    index: int | None = None
    is_main: bool = False


class TargetDescriptor(_Base):
    """How to find one control, robustly.

    `primary` is tried first, then each entry of `fallbacks` in order. Replay
    records which rung of the ladder actually matched, which is the signal that
    tells you the UI is drifting before it breaks.
    """

    description: str = Field(description="Human-readable: what this control is.")
    frame: FrameRef = Field(default_factory=FrameRef)
    primary: Locator
    fallbacks: list[Locator] = Field(default_factory=list)
    robustness_note: str = Field(
        default="",
        description="Why this targeting was chosen and what would break it.",
    )


# ---------------------------------------------------------------------------
# Assertions / detectors
# ---------------------------------------------------------------------------


class DetectorKind(str, Enum):
    text_present = "text_present"
    text_absent = "text_absent"
    element_present = "element_present"
    url_matches = "url_matches"


class Detector(_Base):
    kind: DetectorKind
    text: str | None = None
    pattern: str | None = None
    target: TargetDescriptor | None = None
    frame: FrameRef | None = Field(
        default=None, description="Restrict the check to one frame; default is any frame."
    )
    description: str = ""


class Checkpoint(_Base):
    """A state assertion: proof we actually arrived where we intended."""

    description: str
    all_of: list[Detector] = Field(default_factory=list)
    timeout_ms: int = 10_000


# ---------------------------------------------------------------------------
# Outcome taxonomy
# ---------------------------------------------------------------------------


class OutcomeClass(str, Enum):
    """The three-way split the result contract is built on."""

    business = "business"          # a legitimate answer the caller must handle
    recoverable = "recoverable"    # transient/known interstitial; retry or recover
    hard_failure = "hard_failure"  # stop, surface a debuggable error


class RecoveryAction(str, Enum):
    retry_step = "retry_step"
    reload = "reload"
    wait = "wait"
    run_steps = "run_steps"
    escalate = "escalate"


class OutcomeRule(_Base):
    """Maps an observable condition to a classified result.

    Rules are evaluated after every step (global rules) or after a specific
    step (step-scoped rules). First match wins, in declaration order.
    """

    code: str = Field(description="Stable machine code, e.g. MEMBER_NOT_FOUND.")
    classify: OutcomeClass
    when: Detector
    message: str = ""
    capture: dict[str, str] = Field(
        default_factory=dict,
        description="output_name -> regex with one capture group, applied to page text.",
    )
    recovery: RecoveryAction | None = None
    recovery_steps: list["Step"] = Field(default_factory=list)
    max_recovery_attempts: int = 2
    source: Literal["model", "baseline", "merged"] = Field(
        default="model", description="Where this rule came from."
    )
    verified: bool = Field(
        default=False,
        description="True when the detector's text was actually observed on the "
                    "surface during a discovery run, rather than guessed.",
    )


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


class ActionType(str, Enum):
    navigate = "navigate"
    click = "click"
    fill = "fill"
    select = "select"
    press = "press"
    read = "read"
    wait_for = "wait_for"
    handle_dialog = "handle_dialog"


class RiskClass(str, Enum):
    safe = "safe"                  # read-only / reversible navigation
    caution = "caution"            # mutates client state, no server commit
    irreversible = "irreversible"  # commits to the system of record


class Step(_Base):
    id: str
    action: ActionType
    description: str
    target: TargetDescriptor | None = None
    value: ValueRef | None = None
    url: str | None = Field(default=None, description="For navigate steps.")
    key: str | None = Field(default=None, description="For press steps.")
    dialog_response: Literal["accept", "dismiss"] | None = None
    risk: RiskClass = RiskClass.safe
    checkpoint: Checkpoint | None = None
    outcome_rules: list[OutcomeRule] = Field(default_factory=list)
    extract: list["Extraction"] = Field(default_factory=list)
    timeout_ms: int = 15_000
    optional: bool = Field(
        default=False,
        description="If the target cannot be found, skip rather than fail.",
    )


class Extraction(_Base):
    """Pull a typed output out of the current screen."""

    output: str
    method: Literal["element_text", "page_regex", "row_cell"] = "element_text"
    target: TargetDescriptor | None = None
    pattern: str | None = Field(
        default=None, description="Regex with one capture group, for page_regex/row_cell."
    )
    row_anchor: str | None = None
    cell_index: int | None = None
    transform: Literal["none", "money", "int", "strip"] = "none"


# ---------------------------------------------------------------------------
# Provenance, approval, multi-tenant reuse
# ---------------------------------------------------------------------------


class Provenance(_Base):
    discovered_by: str = Field(description="Model id that drove the discovery run.")
    run_id: str
    discovered_at: datetime
    steps_taken: int = 0
    evidence_dir: str | None = None
    notes: str = ""


class ApprovalState(str, Enum):
    draft = "draft"
    approved = "approved"
    revoked = "revoked"


class Approval(_Base):
    state: ApprovalState = ApprovalState.draft
    approved_by: str | None = None
    approved_at: datetime | None = None
    replays_observed: int = 0
    replays_succeeded: int = 0

    @property
    def confidence(self) -> float:
        if self.replays_observed == 0:
            return 0.0
        return self.replays_succeeded / self.replays_observed


class TargetSurface(_Base):
    surface_type: Literal["web", "desktop"] = "web"
    app_id: str = Field(description="Vendor product identifier, e.g. meridian-msc.")
    app_version: str | None = None
    entry_url: str | None = None
    entry_hint: str | None = Field(
        default=None, description="For desktop surfaces: window title / app bundle."
    )


class VariantOverride(_Base):
    """Per-tenant / per-version specialisation of a base capability.

    The base artifact is authored once against a vendor product; a tenant that
    runs the same product with different branding or a slightly different screen
    supplies only the deltas here. See REPORT.md section 4.
    """

    variant_id: str
    description: str = ""
    entry_url: str | None = None
    step_target_overrides: dict[str, TargetDescriptor] = Field(default_factory=dict)
    step_value_overrides: dict[str, ValueRef] = Field(default_factory=dict)
    disabled_step_ids: list[str] = Field(default_factory=list)
    extra_outcome_rules: list[OutcomeRule] = Field(default_factory=list)


class Capability(_Base):
    """The artifact. One capability an AI agent can invoke by name."""

    schema_version: str = SCHEMA_VERSION
    capability_id: str = Field(description="Stable name, e.g. member.read_savings_balance.")
    version: int = 1
    name: str
    description: str = Field(description="What a calling agent gets by invoking this.")
    goal: str = Field(description="The natural-language goal this was discovered from.")
    target: TargetSurface
    params: list[ParamSpec] = Field(default_factory=list)
    outputs: list[OutputSpec] = Field(default_factory=list)
    steps: list[Step] = Field(default_factory=list)
    global_outcome_rules: list[OutcomeRule] = Field(
        default_factory=list,
        description="Evaluated after every step: session timeouts, 5xx pages, denials.",
    )
    success_checkpoint: Checkpoint | None = Field(
        default=None, description="The final condition that defines 'this worked'."
    )
    max_runtime_ms: int = 120_000
    provenance: Provenance
    approval: Approval = Field(default_factory=Approval)
    variants: list[VariantOverride] = Field(default_factory=list)

    def param(self, name: str) -> ParamSpec | None:
        return next((p for p in self.params if p.name == name), None)

    def apply_variant(self, variant_id: str | None) -> "Capability":
        """Return a copy specialised for one tenant variant."""
        if not variant_id:
            return self
        variant = next((v for v in self.variants if v.variant_id == variant_id), None)
        if variant is None:
            raise KeyError(f"capability {self.capability_id} has no variant {variant_id!r}")
        spec = self.model_copy(deep=True)
        if variant.entry_url:
            spec.target.entry_url = variant.entry_url
        kept: list[Step] = []
        for step in spec.steps:
            if step.id in variant.disabled_step_ids:
                continue
            if step.id in variant.step_target_overrides:
                step.target = variant.step_target_overrides[step.id]
            if step.id in variant.step_value_overrides:
                step.value = variant.step_value_overrides[step.id]
            kept.append(step)
        spec.steps = kept
        spec.global_outcome_rules = spec.global_outcome_rules + variant.extra_outcome_rules
        return spec


OutcomeRule.model_rebuild()
Step.model_rebuild()
Capability.model_rebuild()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
