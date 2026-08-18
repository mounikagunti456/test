"""
Safety and policy guardrails.

Three separate concerns, deliberately not collapsed into one "is this allowed"
function, because they fail differently:

  1. **Scope** — where the agent may act at all (allowlisted origins + path
     prefixes, allowed action verbs). A scope violation is a hard stop; it is
     never something the model can talk its way past, because the check runs
     outside the model loop and is applied to the *resolved* URL after
     redirects, not the URL we intended to visit.

  2. **Risk** — how dangerous a permitted action is. Reads and navigation are
     `safe`. Form input is `caution`. Anything that commits to the system of
     record is `irreversible` and is gated: during discovery it needs explicit
     policy consent, and during replay it needs an approved artifact or an
     explicit `allow_irreversible` from the caller. The default is to stop and
     escalate to a human rather than to guess.

  3. **Data** — what may leave the process or hit disk. Credentials and
     regulated identifiers are redacted at the boundary: on the way into logs,
     evidence, and artifacts. Values for fields classified as secret are never
     recorded at all, not even redacted, because the redacted form still leaks
     length and position.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_POLICY_PATH = Path(__file__).resolve().parents[2] / "config" / "policy.json"


@dataclass
class Decision:
    allowed: bool
    reason: str = ""
    requires_confirmation: bool = False

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.allowed


class PolicyViolation(RuntimeError):
    """Raised when the agent or a replay tries to act outside the allowlist."""


@dataclass
class Policy:
    allowed_origins: list[str] = field(default_factory=list)
    allowed_path_prefixes: list[str] = field(default_factory=list)
    denied_path_patterns: list[str] = field(default_factory=list)
    allowed_actions: list[str] = field(default_factory=list)
    irreversible_markers: list[str] = field(default_factory=list)
    allow_irreversible_in_discovery: bool = False
    secret_field_patterns: list[str] = field(default_factory=list)
    redaction_patterns: dict[str, str] = field(default_factory=dict)
    max_steps: int = 40
    max_runtime_s: int = 300

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Policy":
        p = Path(path) if path else DEFAULT_POLICY_PATH
        data = json.loads(p.read_text())
        return cls(**data)


class Guardrails:
    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self._secret_re = [re.compile(p, re.I) for p in policy.secret_field_patterns]
        self._redactors = [(re.compile(p), repl)
                           for p, repl in policy.redaction_patterns.items()]
        self._denied = [re.compile(p, re.I) for p in policy.denied_path_patterns]
        self.violations: list[str] = []
        self._secret_values: set[str] = set()

    def register_secret(self, value: str | None) -> None:
        """Scrub this exact value from everything written from now on.

        Pattern-based redaction only catches secrets that *look* like secrets.
        A password is just a string: it appears in a tool-call argument as
        `{"text": "..."}`, and in a goal a user wrote as prose. Neither the key
        name nor the shape gives it away. So the moment we learn a value is a
        credential — because it was typed into a password field, or supplied for
        a parameter the artifact marks sensitive — we register it, and every
        subsequent write scrubs it by exact match wherever it appears.
        """
        if value and len(value) >= 4:
            self._secret_values.add(value)

    # -- scope -------------------------------------------------------------
    def check_url(self, url: str) -> Decision:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if parsed.scheme in ("about", "data", "blob", "chrome"):
            return Decision(False, f"scheme {parsed.scheme!r} is not permitted")
        if origin not in self.policy.allowed_origins:
            return Decision(False, f"origin {origin!r} is not in the allowlist")
        path = parsed.path or "/"
        for pattern in self._denied:
            if pattern.search(path):
                return Decision(False, f"path {path!r} matches a denied pattern")
        if self.policy.allowed_path_prefixes and not any(
            path.startswith(prefix) for prefix in self.policy.allowed_path_prefixes
        ):
            return Decision(False, f"path {path!r} is outside the allowed prefixes")
        return Decision(True, "in scope")

    def enforce_url(self, url: str, *, context: str = "") -> None:
        decision = self.check_url(url)
        if not decision.allowed:
            message = f"policy: {decision.reason}" + (f" ({context})" if context else "")
            self.violations.append(message)
            raise PolicyViolation(message)

    def check_action(self, action: str) -> Decision:
        if action not in self.policy.allowed_actions:
            return Decision(False, f"action {action!r} is not permitted by policy")
        return Decision(True, "permitted action")

    # -- risk --------------------------------------------------------------
    def classify_risk(self, *, action: str, element_name: str = "",
                      container_text: str = "") -> str:
        """Conservative: anything that looks like a commit is irreversible."""
        if action in ("navigate", "read", "wait_for"):
            return "safe"
        blob = f"{element_name} {container_text}".lower()
        for marker in self.policy.irreversible_markers:
            if marker.lower() in blob:
                return "irreversible"
        if action in ("fill", "select", "press"):
            return "caution"
        return "caution"

    def gate_risky_action(self, risk: str, *, phase: str,
                          artifact_approved: bool = False,
                          caller_consent: bool = False) -> Decision:
        if risk != "irreversible":
            return Decision(True, "not an irreversible action")
        if phase == "discovery":
            if self.policy.allow_irreversible_in_discovery:
                return Decision(True, "policy permits irreversible steps in discovery")
            return Decision(False, "irreversible action blocked during discovery",
                            requires_confirmation=True)
        if artifact_approved or caller_consent:
            return Decision(True, "irreversible action authorised for replay")
        return Decision(False,
                        "irreversible action requires an approved artifact or "
                        "explicit caller consent", requires_confirmation=True)

    # -- data --------------------------------------------------------------
    def is_secret_field(self, *, name: str = "", label: str = "",
                        role: str = "") -> bool:
        if role == "password":
            return True
        blob = f"{name} {label}"
        return any(pattern.search(blob) for pattern in self._secret_re)

    def redact(self, text: str | None) -> str:
        if not text:
            return ""
        out = text
        for secret in self._secret_values:
            out = out.replace(secret, "«secret»")
        for pattern, replacement in self._redactors:
            out = pattern.sub(replacement, out)
        return out

    def redact_obj(self, obj):
        """Redact recursively.

        Key-based masking applies only to *string* values: a key like
        `input_tokens` matches the "token" pattern but holds a count, and
        masking telemetry buys no privacy while destroying the debuggability
        the evidence log exists for.
        """
        if isinstance(obj, str):
            return self.redact(obj)
        if isinstance(obj, dict):
            out = {}
            for key, value in obj.items():
                if isinstance(value, str) and self.is_secret_field(name=str(key)):
                    out[key] = "«secret»"
                else:
                    out[key] = self.redact_obj(value)
            return out
        if isinstance(obj, list):
            return [self.redact_obj(v) for v in obj]
        return obj
