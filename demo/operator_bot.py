"""
A scripted stand-in for a human operator, driving the operator console's JSON
API — the same endpoints the HTML console posts to.

This is the deliberately mocked part of the human-in-the-loop story (see
REPORT.md §5). The console, the control token, the command queue and the live
session are real; only the person is simulated.
"""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Callable


class OperatorBot:
    def __init__(self, port: int = 8765, name: str = "j.okafor",
                 verbose: bool = True) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.name = name
        self.verbose = verbose
        self.intervention_id: str | None = None

    # -- transport ---------------------------------------------------------
    def _api(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode())

    def _say(self, message: str) -> None:
        if self.verbose:
            print(f"[operator] {message}", flush=True)

    # -- workflow ----------------------------------------------------------
    def wait_for_intervention(self, timeout: float = 120.0) -> dict | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            pending = [i for i in self._api("GET", "/api/interventions")
                       if i["state"] == "pending"]
            if pending:
                item = pending[0]
                self.intervention_id = item["id"]
                self._say(f"picked up {item['id']}")
                self._say(f"  reason     : {item['reason']}")
                self._say(f"  blocked on : {item['blocked_on']}")
                self._say(f"  suggested  : {item['suggested_action']}")
                self._say(f"  at step    : {item['step_id']}")
                return item
            time.sleep(0.2)
        self._say("no intervention appeared before the timeout")
        return None

    def claim(self) -> dict:
        return self._api("POST", f"/api/i/{self.intervention_id}/claim",
                         {"operator": self.name})

    def view(self) -> dict:
        return self._api("GET", f"/api/i/{self.intervention_id}")

    def find(self, *, role: str = "", name: str = "", frame: str = "") -> str | None:
        for element in self.view()["elements"]:
            if role and element["role"] != role:
                continue
            if name and name.lower() not in (element["name"] or "").lower():
                continue
            if frame and str(element.get("frame")) != frame:
                continue
            return element["ref"]
        return None

    def act(self, kind: str, **payload) -> dict:
        result = self._api("POST", f"/api/i/{self.intervention_id}/act",
                           {"kind": kind, **payload})
        shown = {k: v for k, v in payload.items() if k != "text"}
        if "text" in payload:
            shown["text"] = payload["text"]
        self._say(f"  · {kind:<18}{shown} -> "
                  f"{'ok' if result.get('ok') else 'FAILED'} "
                  f"{str(result.get('detail', ''))[:70]}")
        return result

    def resolve(self, note: str, abort: bool = False) -> dict:
        self._say("handing control back to the automation")
        return self._api("POST", f"/api/i/{self.intervention_id}/resolve",
                         {"note": note, "abort": abort})

    def run(self, handler: Callable[["OperatorBot", dict], str],
            timeout: float = 120.0) -> None:
        """Wait for one intervention, run `handler`, hand control back."""
        item = self.wait_for_intervention(timeout)
        if item is None:
            return
        self.claim()
        note = handler(self, item)
        self.resolve(note)
