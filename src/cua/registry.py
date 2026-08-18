"""
The capability catalogue — the agent-facing side of the system.

Saved artifacts are not just files on disk; they are the tool surface an AI
agent sees. `tool_schema()` renders a capability into exactly the shape the
Claude Messages API expects in `tools`, so an agent can discover a capability by
name, call it with typed arguments, and get a structured result back. That is
the whole point of the artifact: the model that discovered the flow is not in
the room when the flow is used.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .schema import Capability, ParamType

ARTIFACT_ROOT = Path(__file__).resolve().parents[2] / "artifacts"

_JSON_TYPE = {
    ParamType.string: "string",
    ParamType.integer: "integer",
    ParamType.number: "number",
    ParamType.money: "number",
    ParamType.boolean: "boolean",
}


class CapabilityRegistry:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root) if root else ARTIFACT_ROOT
        self.root.mkdir(parents=True, exist_ok=True)

    # -- storage -----------------------------------------------------------
    def path_for(self, capability: Capability) -> Path:
        return self.root / f"{capability.capability_id}.v{capability.version}.json"

    def save(self, capability: Capability) -> Path:
        path = self.path_for(capability)
        path.write_text(capability.model_dump_json(indent=2, exclude_none=True),
                        encoding="utf-8")
        return path

    def load_path(self, path: str | Path) -> Capability:
        return Capability.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def load(self, capability_id: str, version: int | None = None) -> Capability:
        candidates = sorted(self.root.glob(f"{capability_id}.v*.json"))
        if not candidates:
            direct = Path(capability_id)
            if direct.exists():
                return self.load_path(direct)
            raise FileNotFoundError(f"no artifact for capability {capability_id!r}")
        if version is not None:
            wanted = self.root / f"{capability_id}.v{version}.json"
            if not wanted.exists():
                raise FileNotFoundError(f"{capability_id} has no version {version}")
            return self.load_path(wanted)
        return self.load_path(candidates[-1])

    def list(self, *, all_versions: bool = False) -> list[Capability]:
        """Saved capabilities, latest version of each by default.

        The catalogue is the tool surface an agent sees, and every stored
        version of a capability renders to the *same* tool name — so listing
        all of them would hand the model three identically-named tools with
        different contracts. Versions stay addressable explicitly.
        """
        out: list[Capability] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                out.append(self.load_path(path))
            except Exception:
                continue
        if all_versions:
            return out
        latest: dict[str, Capability] = {}
        for capability in out:
            seen = latest.get(capability.capability_id)
            if seen is None or capability.version > seen.version:
                latest[capability.capability_id] = capability
        return [latest[key] for key in sorted(latest)]

    def next_version(self, capability_id: str) -> int:
        existing = list(self.root.glob(f"{capability_id}.v*.json"))
        if not existing:
            return 1
        versions = []
        for path in existing:
            try:
                versions.append(int(path.stem.rsplit(".v", 1)[1]))
            except (IndexError, ValueError):
                continue
        return max(versions, default=0) + 1

    # -- agent-facing view -------------------------------------------------
    @staticmethod
    def tool_schema(capability: Capability) -> dict[str, Any]:
        """Render a capability as a Claude tool definition."""
        properties: dict[str, Any] = {}
        required: list[str] = []
        for param in capability.params:
            entry: dict[str, Any] = {
                "type": _JSON_TYPE.get(param.type, "string"),
                "description": param.description or param.name,
            }
            if param.pattern:
                entry["pattern"] = param.pattern
            properties[param.name] = entry
            if param.required:
                required.append(param.name)

        returns = ", ".join(
            f"{o.name} ({o.type.value})" for o in capability.outputs) or "no outputs"
        outcomes = ", ".join(
            f"{r.code}" for r in capability.global_outcome_rules
            if r.classify.value == "business") or "none declared"

        description = (
            f"{capability.description}\n"
            f"Returns: {returns}.\n"
            f"May instead return a business outcome ({outcomes}); these are "
            f"legitimate answers, not errors.\n"
            f"Approval state: {capability.approval.state.value}; observed replay "
            f"reliability: {capability.approval.confidence:.0%} over "
            f"{capability.approval.replays_observed} run(s)."
        )
        return {
            "name": capability.capability_id.replace(".", "_"),
            "description": description,
            "input_schema": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        }

    def catalog(self, *, all_versions: bool = False) -> list[dict[str, Any]]:
        return [self.tool_schema(c) for c in self.list(all_versions=all_versions)]

    def record_replay(self, capability: Capability, *, succeeded: bool) -> Capability:
        """Update the reliability signal that gates unattended replay."""
        capability.approval.replays_observed += 1
        if succeeded:
            capability.approval.replays_succeeded += 1
        self.save(capability)
        return capability

    def approve(self, capability_id: str, *, by: str,
                version: int | None = None) -> Capability:
        from .schema import ApprovalState, utcnow

        capability = self.load(capability_id, version)
        capability.approval.state = ApprovalState.approved
        capability.approval.approved_by = by
        capability.approval.approved_at = utcnow()
        self.save(capability)
        return capability


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, default=str)
