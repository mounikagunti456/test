"""
The operator console — deliberately minimal, deliberately real.

Scope call (see REPORT.md §5): a production co-browsing console is out of scope.
What is *not* mocked is the mechanism: this console drives the same live browser
session the automation was using, through `SessionControl`'s command queue. A
human clicking "Sign On" here clicks it in the automation's own session, with the
automation's cookies and half-filled forms intact, and the run resumes from the
next step.

The screen is a list view + a detail view with the intervention packet
(screenshot, why we stopped, what we were trying to do), the live control
inventory, and act/resume controls. Every operator action is recorded into the
intervention and into the evidence log.

The JSON API under /api mirrors the HTML exactly, which is what lets the demo
drive a scripted operator without a browser in the loop.
"""

from __future__ import annotations

import threading
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template_string, request, send_from_directory

from .control import SessionControl

_LIST_HTML = """
<!doctype html><meta charset="utf-8"><title>Operator Console</title>
<style>
 body{font:14px/1.5 -apple-system,Segoe UI,sans-serif;margin:0;background:#f6f7f9;color:#1b1f24}
 header{background:#12233f;color:#fff;padding:12px 20px;font-weight:600}
 main{padding:20px;max-width:960px}
 .badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px}
 .automation{background:#dce9ff;color:#12233f}.human{background:#ffe1c4;color:#7a3d00}
 table{border-collapse:collapse;width:100%;background:#fff;margin-top:14px}
 td,th{border:1px solid #dde1e6;padding:8px 10px;text-align:left;vertical-align:top}
 th{background:#eef1f5}
 a.btn{background:#12233f;color:#fff;padding:5px 11px;border-radius:5px;text-decoration:none}
 .empty{color:#6a737d;margin-top:20px}
</style>
<header>Operator Console &middot; session control</header>
<main>
<p>Session holder: <span class="badge {{ s.holder }}">{{ s.holder }}</span>
   &nbsp; current URL: <code>{{ s.url }}</code></p>
<h3>Intervention requests</h3>
{% if items %}
<table><tr><th>ID</th><th>State</th><th>Why</th><th>Step</th><th>Age</th><th></th></tr>
{% for i in items %}
<tr><td><code>{{ i.id }}</code></td><td>{{ i.state }}</td><td>{{ i.reason }}</td>
<td>{{ i.step_id or '—' }}</td><td>{{ i.age_s }}s</td>
<td><a class="btn" href="/i/{{ i.id }}">Open</a></td></tr>
{% endfor %}</table>
{% else %}<p class="empty">No intervention requests. Automation is running unattended.</p>{% endif %}
</main>
"""

_DETAIL_HTML = """
<!doctype html><meta charset="utf-8"><title>Intervention {{ i.id }}</title>
<style>
 body{font:14px/1.5 -apple-system,Segoe UI,sans-serif;margin:0;background:#f6f7f9;color:#1b1f24}
 header{background:#12233f;color:#fff;padding:12px 20px;font-weight:600}
 main{padding:20px;display:grid;grid-template-columns:1fr 420px;gap:22px;align-items:start}
 .card{background:#fff;border:1px solid #dde1e6;border-radius:6px;padding:14px;margin-bottom:16px}
 .k{color:#6a737d;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
 img{max-width:100%;border:1px solid #ccd2d9}
 pre{background:#f2f4f7;padding:10px;overflow:auto;max-height:210px;font-size:12px}
 form{margin:0 0 10px}
 select,input[type=text]{padding:5px;width:100%;box-sizing:border-box;margin:3px 0}
 button{background:#12233f;color:#fff;border:0;padding:7px 13px;border-radius:5px;cursor:pointer}
 button.warn{background:#8a2b2b}
 ol{padding-left:18px}
 .banner{background:#fff4d6;border:1px solid #e3c877;padding:10px;border-radius:5px}
</style>
<header>Intervention {{ i.id }} &middot; {{ i.state }}</header>
<main>
<div>
  <div class="card">
    <div class="banner"><b>Automation stopped:</b> {{ i.reason }}<br>
      <b>Blocked on:</b> {{ i.blocked_on }}
      {% if i.suggested_action %}<br><b>Suggested:</b> {{ i.suggested_action }}{% endif %}</div>
    <p><span class="k">Goal</span><br>{{ i.goal }}</p>
    <p><span class="k">Step</span><br>{{ i.step_id or '—' }} — {{ i.step_description }}</p>
    <p><span class="k">URL</span><br><code>{{ i.url }}</code></p>
    {% if i.params %}<p><span class="k">Invocation params</span></p><pre>{{ i.params }}</pre>{% endif %}
  </div>
  <div class="card"><span class="k">Live screen</span><br>
    {% if shot %}<img src="/shot/{{ shot }}">{% else %}<p>No screenshot.</p>{% endif %}
    <form method="post" action="/i/{{ i.id }}/act"><input type="hidden" name="kind" value="snapshot">
      <button {{ '' if claimed else 'disabled' }}>Refresh view</button></form>
  </div>
  <div class="card"><span class="k">Page text</span><pre>{{ i.page_excerpt }}</pre></div>
</div>
<div>
  <div class="card">
    <span class="k">Control</span>
    {% if not claimed %}
      <form method="post" action="/i/{{ i.id }}/claim">
        <input type="text" name="operator" placeholder="your operator id" value="operator">
        <button>Take control of this session</button></form>
    {% else %}
      <p>You hold this session. The automation is parked at
         <code>{{ i.step_id or 'discovery' }}</code>.</p>
      <form method="post" action="/i/{{ i.id }}/resolve">
        <input type="text" name="note" placeholder="what you did / what to know">
        <button>Hand control back &amp; resume</button></form>
      <form method="post" action="/i/{{ i.id }}/resolve">
        <input type="hidden" name="abort" value="1">
        <input type="text" name="note" placeholder="reason to stop">
        <button class="warn">Abort the run</button></form>
    {% endif %}
  </div>
  {% if claimed %}
  <div class="card"><span class="k">Act on the live session</span>
    <form method="post" action="/i/{{ i.id }}/act">
      <input type="hidden" name="kind" value="click">
      <select name="ref">{% for e in elements %}
        <option value="{{ e.ref }}">{{ e.describe() }}</option>{% endfor %}</select>
      <button>Click</button></form>
    <form method="post" action="/i/{{ i.id }}/act">
      <input type="hidden" name="kind" value="fill">
      <select name="ref">{% for e in inputs %}
        <option value="{{ e.ref }}">{{ e.describe() }}</option>{% endfor %}</select>
      <input type="text" name="text" placeholder="text to type">
      <button>Fill</button></form>
    <form method="post" action="/i/{{ i.id }}/act">
      <input type="hidden" name="kind" value="navigate">
      <input type="text" name="url" placeholder="https://...">
      <button>Navigate</button></form>
  </div>
  {% endif %}
  <div class="card"><span class="k">Actions taken by the operator</span>
    <ol>{% for a in i.actions %}<li>{{ a.kind }}: {{ a.detail }}
      — {{ 'ok' if a.ok else 'FAILED' }} {{ a.result }}</li>{% else %}
      <li>none yet</li>{% endfor %}</ol>
  </div>
</div>
</main>
"""


class OperatorConsole:
    """Runs the console in a daemon thread alongside a live automation run."""

    def __init__(self, control: SessionControl, evidence_root: Path,
                 host: str = "127.0.0.1", port: int = 8765) -> None:
        self.control = control
        self.evidence_root = Path(evidence_root)
        self.host, self.port = host, port
        self.app = Flask(__name__)
        self._thread: threading.Thread | None = None
        self._register()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _register(self) -> None:
        app, control = self.app, self.control

        def _elements():
            snapshot = control.latest_snapshot()
            return snapshot.elements if snapshot else []

        @app.get("/")
        def index():
            return render_template_string(
                _LIST_HTML, s=control.status(),
                items=[i.to_dict() for i in control.list_interventions()])

        @app.get("/shot/<path:name>")
        def shot(name):
            return send_from_directory(self.evidence_root, name)

        @app.get("/i/<iid>")
        def detail(iid):
            request_obj = control.get(iid)
            if request_obj is None:
                return "unknown intervention", 404
            snapshot = control.latest_snapshot()
            elements = [e for e in _elements() if e.focusable]
            inputs = [e for e in elements if e.role in ("textbox", "password", "combobox")]
            shot_name = (snapshot.screenshot_path if snapshot and snapshot.screenshot_path
                         else request_obj.screenshot)
            return render_template_string(
                _DETAIL_HTML, i=request_obj.to_dict(), elements=elements,
                inputs=inputs, shot=shot_name,
                claimed=request_obj.state.value == "claimed")

        @app.post("/i/<iid>/claim")
        def claim(iid):
            control.claim(iid, request.form.get("operator") or "operator")
            return redirect(f"/i/{iid}")

        @app.post("/i/<iid>/act")
        def act(iid):
            kind = request.form.get("kind", "snapshot")
            payload = {k: v for k, v in request.form.items() if k != "kind"}
            control.operator_act(iid, kind, payload)
            return redirect(f"/i/{iid}")

        @app.post("/i/<iid>/resolve")
        def resolve(iid):
            control.resolve(iid, note=request.form.get("note", ""),
                            abort=bool(request.form.get("abort")))
            return redirect("/")

        # ---- JSON API (mirrors the HTML; used by the scripted operator) ----
        @app.get("/api/status")
        def api_status():
            return jsonify(control.status())

        @app.get("/api/interventions")
        def api_list():
            return jsonify([i.to_dict() for i in control.list_interventions()])

        @app.get("/api/i/<iid>")
        def api_detail(iid):
            request_obj = control.get(iid)
            if request_obj is None:
                return jsonify({"error": "unknown"}), 404
            payload = request_obj.to_dict()
            payload["elements"] = [
                {"ref": e.ref, "role": e.role, "name": e.name, "value": e.value,
                 "label": e.label, "options": e.options,
                 "frame": e.frame_name or e.frame_index}
                for e in _elements()]
            return jsonify(payload)

        @app.post("/api/i/<iid>/claim")
        def api_claim(iid):
            body = request.get_json(silent=True) or {}
            return jsonify(control.claim(iid, body.get("operator", "operator")))

        @app.post("/api/i/<iid>/act")
        def api_act(iid):
            body = request.get_json(silent=True) or {}
            kind = body.pop("kind", "snapshot")
            return jsonify(control.operator_act(iid, kind, body))

        @app.post("/api/i/<iid>/resolve")
        def api_resolve(iid):
            body = request.get_json(silent=True) or {}
            return jsonify(control.resolve(iid, note=body.get("note", ""),
                                           abort=bool(body.get("abort"))))

    def start(self) -> "OperatorConsole":
        if self._thread:
            return self
        import logging

        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        self._thread = threading.Thread(
            target=lambda: self.app.run(host=self.host, port=self.port,
                                        threaded=True, use_reloader=False),
            daemon=True, name="operator-console")
        self._thread.start()
        return self
