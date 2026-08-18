"""
Playwright implementation of `Surface` for browser targets.

Perception deliberately does NOT hand the DOM to the caller. It walks every
frame and emits an accessibility-style inventory: role, accessible name, value,
label, bounding box, and the text of the containing row/fieldset. That is
information a screen reader (or a human, or an OS accessibility API) has — so
the layer above stays honest about what it is allowed to depend on.

The one concession is `dom_path`, recorded as a last-resort fallback locator and
always flagged as brittle in the artifact.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from playwright.sync_api import (
    Dialog,
    Error as PWError,
    Frame,
    Page,
    TimeoutError as PWTimeout,
    sync_playwright,
)

from .surface import ActionResult, FrameInfo, Rect, UIElement, UISnapshot

# JS run inside every frame. Returns an accessibility-flavoured element list.
_EXTRACT_JS = r"""
() => {
  const out = [];
  const seen = new Set();

  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') return false;
    return true;
  };

  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();

  const labelFor = (el) => {
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) return norm(l.innerText);
    }
    const wrap = el.closest('label');
    if (wrap) return norm(wrap.innerText);
    // Legacy table forms: the label is the previous cell in the same row.
    const cell = el.closest('td,th');
    if (cell) {
      const prev = cell.previousElementSibling;
      if (prev) {
        const t = norm(prev.innerText);
        if (t && t.length < 60) return t;
      }
    }
    return null;
  };

  const roleOf = (el) => {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return el.hasAttribute('href') ? 'link' : 'text';
    if (tag === 'button') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'submit' || t === 'button' || t === 'reset' || t === 'image') return 'button';
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'password') return 'password';
      return 'textbox';
    }
    if (/^h[1-6]$/.test(tag)) return 'heading';
    return 'text';
  };

  const accName = (el, role) => {
    const aria = el.getAttribute('aria-label');
    if (aria) return norm(aria);
    const tag = el.tagName.toLowerCase();
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'submit' || t === 'button' || t === 'reset') return norm(el.value);
      return norm(labelFor(el) || el.getAttribute('name') || el.getAttribute('placeholder') || '');
    }
    if (tag === 'select' || tag === 'textarea') {
      return norm(labelFor(el) || el.getAttribute('name') || '');
    }
    const txt = norm(el.innerText || el.textContent);
    if (txt) return txt.slice(0, 120);
    return norm(el.getAttribute('title') || el.getAttribute('alt') || '');
  };

  const cssPath = (el) => {
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && parts.length < 6) {
      let seg = node.tagName.toLowerCase();
      if (node.id) { seg += '#' + node.id; parts.unshift(seg); break; }
      const parent = node.parentElement;
      if (parent) {
        const sibs = Array.from(parent.children).filter(c => c.tagName === node.tagName);
        if (sibs.length > 1) seg += `:nth-of-type(${sibs.indexOf(node) + 1})`;
      }
      parts.unshift(seg);
      node = node.parentElement;
    }
    return parts.join(' > ');
  };

  const containerText = (el) => {
    const holder = el.closest('tr') || el.closest('fieldset') || el.closest('form');
    return holder ? norm(holder.innerText).slice(0, 200) : '';
  };

  // Row/cell geometry. This is what lets a recorded flow say "the balance is
  // the 3rd cell of the row labelled Share Savings" instead of "the cell that
  // currently reads $13,566.46" — the difference between a capability that
  // generalises across members and one that only works for the member it was
  // recorded against.
  const rowCells = (el) => {
    const row = el.closest('tr');
    if (!row) return null;
    return Array.from(row.children)
      .filter(c => /^(td|th)$/i.test(c.tagName))
      .map(c => norm(c.innerText).slice(0, 120));
  };
  const cellIndex = (el) => {
    const cell = el.closest('td,th');
    const row = cell && cell.closest('tr');
    if (!cell || !row) return null;
    const cells = Array.from(row.children).filter(c => /^(td|th)$/i.test(c.tagName));
    const idx = cells.indexOf(cell);
    return idx < 0 ? null : idx;
  };

  // Interactive controls first, then headings and standalone informative text.
  const interactive = document.querySelectorAll(
    'a[href], button, input, select, textarea, [role="button"], [role="link"], [onclick]'
  );
  for (const el of interactive) {
    if (seen.has(el) || !visible(el)) continue;
    seen.add(el);
    const role = roleOf(el);
    const r = el.getBoundingClientRect();
    out.push({
      role,
      name: accName(el, role),
      value: (el.value !== undefined && role !== 'button') ? String(el.value) : null,
      enabled: !el.disabled,
      focusable: true,
      label: labelFor(el),
      placeholder: el.getAttribute('placeholder'),
      options: el.tagName.toLowerCase() === 'select'
        ? Array.from(el.options).map(o => norm(o.text)).filter(Boolean) : [],
      tag: el.tagName.toLowerCase(),
      dom_path: cssPath(el),
      container_text: containerText(el),
      cell_index: cellIndex(el),
      row_cells: rowCells(el),
      bounds: {x: r.x, y: r.y, width: r.width, height: r.height},
    });
  }

  // Informative rows/cells that carry the data we may need to extract.
  const infoNodes = document.querySelectorAll('h1,h2,h3,h4,tr,td,th,b,strong');
  for (const el of infoNodes) {
    if (seen.has(el) || !visible(el)) continue;
    const txt = norm(el.innerText || el.textContent);
    if (!txt || txt.length > 220) continue;
    if (el.querySelector('a[href], button, input, select, textarea')) continue;
    seen.add(el);
    const r = el.getBoundingClientRect();
    const tag = el.tagName.toLowerCase();
    out.push({
      role: /^h[1-6]$/.test(tag) ? 'heading' : (tag === 'tr' ? 'row' : 'text'),
      name: txt,
      value: null, enabled: true, focusable: false,
      label: null, placeholder: null, options: [],
      tag, dom_path: cssPath(el),
      container_text: containerText(el),
      cell_index: cellIndex(el),
      row_cells: rowCells(el),
      bounds: {x: r.x, y: r.y, width: r.width, height: r.height},
    });
  }
  return out;
}
"""


class WebSurface:
    """A live browser session. One instance == one session that can be handed
    to a human operator and handed back (see control.py)."""

    def __init__(self, *, headless: bool = True, evidence_dir: str | Path | None = None,
                 slow_mo: int = 0, viewport: tuple[int, int] = (1280, 900)) -> None:
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=headless, slow_mo=slow_mo)
        self._context = self._browser.new_context(
            viewport={"width": viewport[0], "height": viewport[1]},
            ignore_https_errors=False,
        )
        self.page: Page = self._context.new_page()
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
        if self.evidence_dir:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self._shot_seq = 0
        self._dialog_policy = "dismiss"
        self.last_dialog_text: str | None = None
        self.page.on("dialog", self._on_dialog)

    # -- dialogs -----------------------------------------------------------
    def _on_dialog(self, dialog: Dialog) -> None:
        self.last_dialog_text = dialog.message
        try:
            if self._dialog_policy == "accept":
                dialog.accept()
            else:
                dialog.dismiss()
        except PWError:
            pass

    def set_dialog_policy(self, policy: str) -> None:
        """'accept' or 'dismiss'. Replay flips this deliberately per step so an
        unexpected confirm() can never be auto-accepted."""
        if policy not in ("accept", "dismiss"):
            raise ValueError(policy)
        self._dialog_policy = policy

    # -- navigation --------------------------------------------------------
    def open(self, url: str) -> ActionResult:
        try:
            self.page.goto(url, wait_until="load", timeout=20_000)
            return ActionResult(True, f"opened {url}")
        except PWTimeout:
            return ActionResult(False, f"timeout loading {url}")
        except PWError as exc:
            return ActionResult(False, f"navigation error: {exc}")

    def current_url(self) -> str:
        return self.page.url

    # -- perception --------------------------------------------------------
    def _frames(self) -> list[tuple[int, Frame]]:
        return list(enumerate(self.page.frames))

    def snapshot(self, screenshot: bool = True) -> UISnapshot:
        frames: list[FrameInfo] = []
        elements: list[UIElement] = []
        text_by_frame: dict[int, str] = {}
        counter = 0

        for index, frame in self._frames():
            try:
                url = frame.url
            except PWError:
                continue
            if url.startswith("about:") and index != 0:
                continue
            is_main = frame is self.page.main_frame
            frames.append(FrameInfo(index=index, name=frame.name or None,
                                    url=url, is_main=is_main))
            try:
                body_text = frame.evaluate(
                    "() => document.body ? document.body.innerText : ''") or ""
            except PWError:
                body_text = ""
            text_by_frame[index] = body_text
            try:
                raw = frame.evaluate(_EXTRACT_JS)
            except PWError:
                raw = []
            for item in raw:
                counter += 1
                bounds = item.get("bounds") or {}
                elements.append(UIElement(
                    ref=f"e{counter}",
                    role=item.get("role") or "text",
                    name=item.get("name") or "",
                    value=item.get("value"),
                    enabled=bool(item.get("enabled", True)),
                    focusable=bool(item.get("focusable", False)),
                    frame_index=index,
                    frame_name=frame.name or None,
                    bounds=Rect(bounds.get("x", 0), bounds.get("y", 0),
                                bounds.get("width", 0), bounds.get("height", 0)),
                    container_text=item.get("container_text") or "",
                    label=item.get("label"),
                    placeholder=item.get("placeholder"),
                    options=item.get("options") or [],
                    tag=item.get("tag"),
                    dom_path=item.get("dom_path"),
                    cell_index=item.get("cell_index"),
                    row_cells=item.get("row_cells") or [],
                ))

        shot_path = self.capture_screenshot() if screenshot else None
        try:
            title = self.page.title()
        except PWError:
            title = ""
        return UISnapshot(url=self.page.url, title=title, frames=frames,
                          elements=elements, text_by_frame=text_by_frame,
                          screenshot_path=shot_path, captured_at=time.time())

    def capture_screenshot(self, label: str = "state") -> str | None:
        if not self.evidence_dir:
            return None
        self._shot_seq += 1
        path = self.evidence_dir / f"{self._shot_seq:03d}_{label}.png"
        try:
            self.page.screenshot(path=str(path), full_page=False)
        except PWError:
            return None
        return os.path.relpath(path, start=self.evidence_dir.parent)

    # -- actions -----------------------------------------------------------
    def _handle(self, element: UIElement):
        """Re-resolve an element from a snapshot to a live handle.

        We resolve through the frame + dom_path recorded at snapshot time.
        Nothing above this layer sees the dom_path; it is an implementation
        detail of "the thing I just looked at".
        """
        try:
            frame = self.page.frames[element.frame_index]
        except IndexError:
            return None
        if not element.dom_path:
            return None
        try:
            return frame.query_selector(element.dom_path)
        except PWError:
            return None

    def click(self, element: UIElement) -> ActionResult:
        handle = self._handle(element)
        if handle is None:
            return ActionResult(False, f"could not resolve element {element.ref}")
        self.last_dialog_text = None
        try:
            handle.scroll_into_view_if_needed(timeout=3000)
        except PWError:
            pass
        try:
            handle.click(timeout=8000)
        except PWTimeout:
            return ActionResult(False, f"click timed out on {element.describe()}")
        except PWError as exc:
            return ActionResult(False, f"click failed: {exc}")
        self._settle()
        return ActionResult(True, f"clicked {element.describe()}",
                            dialog_text=self.last_dialog_text)

    def fill(self, element: UIElement, text: str) -> ActionResult:
        handle = self._handle(element)
        if handle is None:
            return ActionResult(False, f"could not resolve element {element.ref}")
        try:
            handle.fill(text, timeout=8000)
        except PWError as exc:
            return ActionResult(False, f"fill failed: {exc}")
        return ActionResult(True, f"filled {element.describe()}")

    def select(self, element: UIElement, option: str) -> ActionResult:
        handle = self._handle(element)
        if handle is None:
            return ActionResult(False, f"could not resolve element {element.ref}")
        try:
            handle.select_option(label=option, timeout=8000)
        except PWError:
            try:
                handle.select_option(value=option, timeout=8000)
            except PWError as exc:
                return ActionResult(False, f"select failed: {exc}")
        return ActionResult(True, f"selected {option!r} in {element.describe()}")

    def press(self, key: str) -> ActionResult:
        try:
            self.page.keyboard.press(key)
        except PWError as exc:
            return ActionResult(False, f"press failed: {exc}")
        self._settle()
        return ActionResult(True, f"pressed {key}")

    def read(self, element: UIElement) -> str:
        return element.value or element.name or element.container_text

    def _settle(self, timeout: int = 8000) -> None:
        try:
            self.page.wait_for_load_state("load", timeout=timeout)
        except PWError:
            pass

    def close(self) -> None:
        for closer in (self._context.close, self._browser.close, self._pw.stop):
            try:
                closer()
            except Exception:
                pass
