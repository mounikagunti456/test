"""Command line entry point: discover, replay, catalog, approve, console."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .agent import DiscoveryAgent
from .control import SessionControl
from .evidence import EvidenceRecorder
from .guardrails import Guardrails, Policy
from .operator_console import OperatorConsole
from .registry import CapabilityRegistry
from .replay import ReplayEngine
from .web_surface import WebSurface

DEFAULT_ENTRY = "http://127.0.0.1:8420/login"


def _kv(pairs: list[str] | None, from_env: list[str] | None = None) -> dict[str, str]:
    """Collect invocation parameters.

    `--param-env name=ENVVAR` exists so credentials never appear in argv or in
    shell history; the value is read from the environment at call time and, for
    params the artifact marks sensitive, never written to evidence.
    """
    import os

    out: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise SystemExit(f"--param expects key=value, got {item!r}")
        key, value = item.split("=", 1)
        out[key] = value
    for item in from_env or []:
        if "=" not in item:
            raise SystemExit(f"--param-env expects name=ENVVAR, got {item!r}")
        key, var = item.split("=", 1)
        if var not in os.environ:
            raise SystemExit(f"--param-env {key}: environment variable {var} is not set")
        out[key] = os.environ[var]
    return out


def _bootstrap(kind: str, args) -> tuple[WebSurface, Guardrails, EvidenceRecorder,
                                         SessionControl, OperatorConsole | None]:
    policy = Policy.load(args.policy)
    guardrails = Guardrails(policy)
    evidence = EvidenceRecorder(kind, guardrails)
    surface = WebSurface(headless=not args.headed, evidence_dir=evidence.dir,
                         slow_mo=args.slow_mo)
    control = SessionControl(surface, evidence)
    console = None
    if args.console:
        console = OperatorConsole(control, evidence.root, port=args.console_port).start()
        print(f"[operator console] {console.base_url}", file=sys.stderr)
    return surface, guardrails, evidence, control, console


# ---------------------------------------------------------------------------


def cmd_discover(args) -> int:
    surface, guardrails, evidence, control, _ = _bootstrap("discovery", args)
    registry = CapabilityRegistry(args.artifacts)
    try:
        agent = DiscoveryAgent(surface=surface, guardrails=guardrails,
                               evidence=evidence, control=control,
                               model=args.model, max_steps=args.max_steps)
        result = agent.run(goal=args.goal, entry_url=args.entry, app_id=args.app_id,
                           params=_kv(args.param, args.param_env),
                           escalation_timeout=args.escalation_timeout)
    finally:
        if not args.keep_open:
            surface.close()

    print(f"\nstatus       : {result.status}")
    print(f"steps recorded: {result.steps_taken}")
    print(f"escalations  : {result.escalations}")
    print(f"evidence     : {result.evidence_dir}")
    print(f"summary      : {result.summary}")
    if args.merge_outcomes_into:
        return _merge_outcomes(registry, args.merge_outcomes_into, agent, result)

    if result.capability is None:
        return 1
    capability = result.capability
    capability.version = registry.next_version(capability.capability_id)
    path = registry.save(capability)
    print(f"\nartifact     : {path}")
    print(f"capability   : {capability.capability_id} v{capability.version}")
    print(f"params       : {[p.name for p in capability.params]}")
    print(f"outputs      : {[o.name for o in capability.outputs]}")
    print(f"outcomes     : {[r.code for r in capability.global_outcome_rules]}")
    return 0


def _merge_outcomes(registry: CapabilityRegistry, capability_id: str,
                    agent: DiscoveryAgent, result) -> int:
    """Fold newly observed outcome rules into an existing capability.

    An "outcome learning" run deliberately drives the surface into a state the
    original discovery never saw (a member that does not exist, a denied
    account). Its *steps* are worthless — it stops early by design — but the
    conditions it observed are exactly what the existing capability is missing.
    Merging them bumps the version, so the improved contract goes through
    review rather than mutating a capability agents are already calling.
    """
    from .schema import OutcomeClass

    base = registry.load(capability_id)
    verified_codes = {r.code for r in base.global_outcome_rules if r.verified}
    learned = [r for r in agent._outcome_rules if r.code not in verified_codes]
    for rule in learned:
        rule.source = "merged"
        rule.verified = True     # its detector text was observed live in this run
    if not learned:
        print(f"\nNo new outcome rules to merge into {capability_id}.")
        return 0

    # A learned rule supersedes an unverified rule with the same code: the
    # original was the model's guess at what the screen would say, this one is
    # what the screen actually said.
    learned_codes = {r.code for r in learned}
    replaced = [r.code for r in base.global_outcome_rules
                if r.code in learned_codes and not r.verified]
    surviving = [r for r in base.global_outcome_rules if r.code not in learned_codes]

    # Business/hard rules must be evaluated before the inherited baseline ones.
    business = [r for r in learned if r.classify != OutcomeClass.recoverable]
    other = [r for r in learned if r.classify == OutcomeClass.recoverable]
    merged = base.model_copy(deep=True)
    merged.global_outcome_rules = business + surviving + other
    merged.version = registry.next_version(capability_id)
    merged.approval.state = merged.approval.state.__class__("draft")
    merged.approval.approved_by = None
    merged.provenance.notes += (
        f" | outcome-learning run {agent.evidence.run_id} added: "
        + ", ".join(f"{r.code}({r.classify.value})" for r in learned))
    path = registry.save(merged)
    print(f"\nmerged into : {path}")
    print(f"new version : v{merged.version} (approval reset to draft for review)")
    for rule in learned:
        marker = "~" if rule.code in replaced else "+"
        print(f"  {marker} {rule.code:<22} {rule.classify.value:<12} "
              f"detector={rule.when.text!r}"
              f"{'   (replaces an unverified guess)' if rule.code in replaced else ''}")
    return 0


def cmd_replay(args) -> int:
    surface, guardrails, evidence, control, _ = _bootstrap("replay", args)
    registry = CapabilityRegistry(args.artifacts)
    try:
        capability = registry.load(args.capability, args.capability_version)
    except FileNotFoundError as exc:
        surface.close()
        raise SystemExit(str(exc)) from None

    if args.fault:
        _arm_fault(args.fault, args.fault_count)

    # Only attach the control plane when a human could actually answer. An
    # unattended caller must get "this needs authorisation" back immediately,
    # not block for five minutes waiting for an operator who is not there.
    attended = bool(args.console or args.escalate_on_failure)
    engine = ReplayEngine(surface=surface, guardrails=guardrails, evidence=evidence,
                          control=control if attended else None,
                          escalate_on_failure=args.escalate_on_failure,
                          escalation_timeout=args.escalation_timeout)
    try:
        result = engine.run(capability, _kv(args.param, args.param_env),
                            variant=args.variant,
                            allow_irreversible=args.allow_irreversible,
                            dry_run=args.dry_run)
    finally:
        if not args.keep_open:
            surface.close()

    if not args.dry_run:
        registry.record_replay(capability, succeeded=result.status == "success")

    print(json.dumps(result.to_dict(), indent=2, default=str))
    return {"success": 0, "business_outcome": 0, "escalated": 3}.get(result.status, 1)


def cmd_catalog(args) -> int:
    registry = CapabilityRegistry(args.artifacts)
    capabilities = registry.list(all_versions=args.all_versions)
    if args.json:
        print(json.dumps(registry.catalog(all_versions=args.all_versions), indent=2))
        return 0
    if not capabilities:
        print("No capabilities recorded yet. Run `discover` first.")
        return 0
    for capability in capabilities:
        approval = capability.approval
        print(f"\n{capability.capability_id}  v{capability.version}  "
              f"[{approval.state.value}]")
        print(f"  {capability.description}")
        print(f"  params : " + (", ".join(
            f"{p.name}:{p.type.value}{'*' if p.required else ''}"
            for p in capability.params) or "none"))
        print(f"  returns: " + (", ".join(
            f"{o.name}:{o.type.value}" for o in capability.outputs) or "none"))
        print(f"  outcomes: " + (", ".join(
            f"{r.code}({r.classify.value})" for r in capability.global_outcome_rules)
            or "none"))
        print(f"  steps  : {len(capability.steps)}  "
              f"reliability: {approval.confidence:.0%} of "
              f"{approval.replays_observed} replay(s)")
    return 0


def cmd_approve(args) -> int:
    registry = CapabilityRegistry(args.artifacts)
    capability = registry.approve(args.capability, by=args.by,
                                  version=args.capability_version)
    print(f"{capability.capability_id} v{capability.version} approved by {args.by}. "
          "Irreversible steps may now run unattended.")
    return 0


def cmd_console(args) -> int:
    """Run the operator console standalone (no live run attached)."""
    policy = Policy.load(args.policy)
    guardrails = Guardrails(policy)
    evidence = EvidenceRecorder("console", guardrails)
    surface = WebSurface(headless=not args.headed, evidence_dir=evidence.dir)
    control = SessionControl(surface, evidence)
    console = OperatorConsole(control, evidence.root, port=args.console_port).start()
    print(f"operator console on {console.base_url} — Ctrl-C to stop")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        surface.close()
    return 0


def _arm_fault(mode: str, count: int) -> None:
    import urllib.request

    url = f"http://127.0.0.1:8420/_control/fault?mode={mode}&count={count}"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            print(f"[fault injected] {response.read().decode()}", file=sys.stderr)
    except Exception as exc:  # pragma: no cover - demo convenience
        print(f"[fault injection failed] {exc}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cua", description="Computer-use automation: discover once, replay forever.")
    parser.add_argument("--policy", default=None, help="path to policy.json")
    parser.add_argument("--artifacts", default=None, help="artifact directory")
    parser.add_argument("--headed", action="store_true",
                        help="show the browser (needed for hands-on operator handoff)")
    parser.add_argument("--slow-mo", type=int, default=0)
    parser.add_argument("--console", action="store_true",
                        help="start the operator console alongside the run")
    parser.add_argument("--console-port", type=int, default=8765)
    parser.add_argument("--escalation-timeout", type=float, default=300.0)
    parser.add_argument("--keep-open", action="store_true",
                        help="leave the browser open after the run")
    sub = parser.add_subparsers(dest="command", required=True)

    d = sub.add_parser("discover", help="LLM-driven discovery run; emits an artifact")
    d.add_argument("--goal", required=True)
    d.add_argument("--entry", default=DEFAULT_ENTRY)
    d.add_argument("--app-id", default="meridian-msc")
    d.add_argument("--param", action="append", help="key=value, repeatable")
    d.add_argument("--param-env", action="append", metavar="NAME=ENVVAR",
                   help="read a parameter value from an environment variable "
                        "(use this for credentials)")
    d.add_argument("--model", default=None)
    d.add_argument("--max-steps", type=int, default=40)
    d.add_argument("--merge-outcomes-into", default=None, metavar="CAPABILITY_ID",
                   help="treat this as an outcome-learning run: discard the steps "
                        "and merge any newly observed outcome rules into an "
                        "existing capability as a new version")
    d.set_defaults(func=cmd_discover)

    r = sub.add_parser("replay", help="deterministic replay of a saved capability")
    r.add_argument("capability")
    r.add_argument("--capability-version", type=int, default=None)
    r.add_argument("--param", action="append")
    r.add_argument("--param-env", action="append", metavar="NAME=ENVVAR",
                   help="read a parameter value from an environment variable")
    r.add_argument("--variant", default=None)
    r.add_argument("--allow-irreversible", action="store_true")
    r.add_argument("--escalate-on-failure", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--fault", default=None,
                   choices=["slow", "maintenance", "timeout", "none"],
                   help="inject a runtime fault into the target app before replay")
    r.add_argument("--fault-count", type=int, default=1)
    r.set_defaults(func=cmd_replay)

    c = sub.add_parser("catalog", help="list capabilities as an agent sees them")
    c.add_argument("--json", action="store_true",
                   help="emit Claude tool definitions")
    c.add_argument("--all-versions", action="store_true",
                   help="list every stored version, not just the latest")
    c.set_defaults(func=cmd_catalog)

    a = sub.add_parser("approve", help="approve a capability for unattended replay")
    a.add_argument("capability")
    a.add_argument("--capability-version", type=int, default=None)
    a.add_argument("--by", required=True)
    a.set_defaults(func=cmd_approve)

    s = sub.add_parser("console", help="run the operator console standalone")
    s.set_defaults(func=cmd_console)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "model", None) is None and args.command == "discover":
        import os

        args.model = os.environ.get("CUA_MODEL", "claude-opus-5")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
