"""
Evidence: the structured record of what happened and why.

One directory per run under /evidence, containing:

    run.jsonl        append-only structured event log (redacted at write time)
    result.json      the machine-readable result contract for the run
    artifact.json    (discovery runs) the capability that was produced
    NNN_*.png        screenshots — always on failure and escalation, and at
                     each observation during discovery
    transcript.json  (discovery runs) the raw model exchange, redacted

Redaction happens in `event()`, not at read time, so nothing sensitive is ever
written to disk in the first place.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from .guardrails import Guardrails

EVIDENCE_ROOT = Path(__file__).resolve().parents[2] / "evidence"


class EvidenceRecorder:
    def __init__(self, kind: str, guardrails: Guardrails,
                 root: str | Path | None = None, run_id: str | None = None) -> None:
        self.kind = kind
        self.guardrails = guardrails
        self.run_id = run_id or f"{kind}-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
        self.root = Path(root) if root else EVIDENCE_ROOT
        self.dir = self.root / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self._log = self.dir / "run.jsonl"
        self._t0 = time.time()
        self.event("run_started", kind=kind, run_id=self.run_id)

    # -- logging -----------------------------------------------------------
    def event(self, event_type: str, **fields: Any) -> None:
        record = {
            "t": round(time.time() - self._t0, 3),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event_type,
            **self.guardrails.redact_obj(fields),
        }
        with self._log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")

    def write_json(self, name: str, payload: Any) -> Path:
        path = self.dir / name
        text = payload if isinstance(payload, str) else json.dumps(
            payload, indent=2, default=str)
        path.write_text(text, encoding="utf-8")
        return path

    def write_redacted_json(self, name: str, payload: Any) -> Path:
        return self.write_json(name, json.dumps(
            self.guardrails.redact_obj(payload), indent=2, default=str))

    def screenshot(self, surface, label: str) -> str | None:
        capture = getattr(surface, "capture_screenshot", None)
        if capture is None:
            return None
        path = capture(label)
        if path:
            self.event("screenshot", label=label, path=path)
        return path

    @property
    def relative_dir(self) -> str:
        try:
            return str(self.dir.relative_to(self.root.parent))
        except ValueError:
            return str(self.dir)

    def finish(self, status: str, **fields: Any) -> None:
        self.event("run_finished", status=status,
                   duration_s=round(time.time() - self._t0, 2), **fields)
