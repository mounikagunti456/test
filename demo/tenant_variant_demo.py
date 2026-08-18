"""
Cross-tenant reuse: one recorded capability, two institutions running the same
vendor product.

Tenant A (Meridian, :8420) is where the capability was discovered. Tenant B
(Northshore, :8421) runs the identical MSC v4.2 product with the identical flow
and error codes, but three controls are worded differently — "Member Inquiry" is
"Members", "Search" is "Find", "Open" is "View". That is the realistic shape of
per-tenant drift: not a different application, a different skin.

This demo shows three things in order:

  1. the base artifact replayed against tenant B, and exactly how it fails
  2. a `VariantOverride` authored for tenant B — three target overrides and an
     entry URL, roughly 20 lines, against a 7-step capability that is otherwise
     shared verbatim
  3. the same artifact, same version, replayed successfully against both
     tenants by passing `--variant`

The point is the ratio. Onboarding a tenant costs the deltas, not a re-recording,
and the deltas are reviewable in isolation.

    python demo/tenant_variant_demo.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cua.control import SessionControl                       # noqa: E402
from cua.evidence import EvidenceRecorder                    # noqa: E402
from cua.guardrails import Guardrails, Policy                # noqa: E402
from cua.registry import CapabilityRegistry                  # noqa: E402
from cua.replay import ReplayEngine                          # noqa: E402
from cua.schema import (                                     # noqa: E402
    FrameRef, Locator, LocatorStrategy, TargetDescriptor, VariantOverride,
)
from cua.web_surface import WebSurface                       # noqa: E402

CAPABILITY = "member.read_share_savings_balance"
TENANT_B = "http://127.0.0.1:8421/login"


def _target(description: str, role: str, name: str, frame: FrameRef,
            *, fallback_text: str | None = None) -> TargetDescriptor:
    fallbacks = []
    if fallback_text:
        fallbacks.append(Locator(strategy=LocatorStrategy.link_text,
                                 text=fallback_text))
    return TargetDescriptor(
        description=description, frame=frame,
        primary=Locator(strategy=LocatorStrategy.role_name, role=role,
                        name=name, exact=True),
        fallbacks=fallbacks,
        robustness_note="per-tenant wording override; flow and codes are shared")


def northshore_variant() -> VariantOverride:
    """The entire cost of onboarding tenant B."""
    workarea = FrameRef(name="workarea")
    return VariantOverride(
        variant_id="northshore",
        description="Northshore Community CU — same MSC v4.2 product, "
                    "different labels on three controls.",
        entry_url=TENANT_B,
        step_target_overrides={
            "s04_click": _target("Members nav link", "link", "Members",
                                 FrameRef(name="navmenu")),
            "s05_fill": _target("Member number search field", "textbox",
                                "Member Number", workarea),
            "s06_click": _target("Find button", "button", "Find", workarea),
            "s07_click": _target("View link in the results row", "link", "View",
                                 workarea, fallback_text="View"),
        },
    )


def replay(capability, params, variant=None, label=""):
    policy = Policy.load(None)
    guardrails = Guardrails(policy)
    evidence = EvidenceRecorder("replay-tenant", guardrails)
    surface = WebSurface(headless=True, evidence_dir=evidence.dir)
    control = SessionControl(surface, evidence)
    engine = ReplayEngine(surface=surface, guardrails=guardrails,
                          evidence=evidence, control=control)
    try:
        result = engine.run(capability, params, variant=variant)
    finally:
        surface.close()
    print(f"\n--- {label}")
    print(f"    status : {result.status}")
    if result.outputs:
        print(f"    outputs: {json.dumps(result.outputs)}")
    used = [(s.step_id, s.locator_strategy, s.locator_rung)
            for s in result.steps if s.locator_rung is not None]
    semantic = sum(1 for _, _, rung in used if rung == 0)
    print(f"    targeting: {semantic}/{len(used)} steps matched their PRIMARY "
          f"(semantic) locator")
    for step_id, strategy, rung in used:
        if rung:
            print(f"      ! {step_id} fell back to {strategy} (rung {rung})")
    if result.drift:
        print(f"    drift  : {len(result.drift)} signal(s) — "
              "the screen no longer matches the recording")
    if result.error:
        print(f"    error  : {result.error.get('kind')} at "
              f"{result.error.get('step_id')} — expected "
              f"{json.dumps(result.error.get('expected'))[:90]}")
        controls = result.error.get("observed_controls") or []
        if controls:
            print(f"    saw    : {', '.join(controls[:4])}")
    return result


def main() -> int:
    registry = CapabilityRegistry(None)
    capability = registry.load(CAPABILITY)
    params = {"member_id": "12223", "operator_id": "svc.agent",
              "credential": "demo-pass"}

    print(f"capability: {capability.capability_id} v{capability.version} "
          f"({len(capability.steps)} steps)")

    # 1. Tenant B, no variant: point the recorded flow at the other institution.
    spec = capability.model_copy(deep=True)
    spec.target.entry_url = TENANT_B
    replay(spec, params, label="tenant B (Northshore) with the BASE artifact")

    # 2. Author the variant and persist it as a new version of the same
    #    capability — one artifact, N tenant overlays.
    variant = northshore_variant()
    capability.variants = [v for v in capability.variants
                           if v.variant_id != variant.variant_id] + [variant]
    capability.version = registry.next_version(CAPABILITY)
    path = registry.save(capability)
    overridden = sorted(variant.step_target_overrides)
    print(f"\nauthored variant '{variant.variant_id}' -> {path.name}")
    print(f"  overrides {len(overridden)} of {len(capability.steps)} steps: "
          f"{', '.join(overridden)}")
    print(f"  shares verbatim: the other steps, every outcome rule, every "
          f"checkpoint, both extractions")

    # 3. Same artifact, both tenants.
    replay(capability, params, label="tenant A (Meridian) — no variant")
    replay(capability, params, variant="northshore",
           label="tenant B (Northshore) — variant='northshore'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
