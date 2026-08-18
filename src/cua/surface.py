"""
The surface abstraction: the seam between "how we perceive and act on a screen"
and "the recorded flow".

Everything above this line (agent, replay, guardrails, escalation) is written
against `Surface`, `UISnapshot` and `UIElement` only. Nothing above this line
imports Playwright, mentions the DOM, or knows what a CSS selector is. That is
what makes a desktop/AX-API surface a drop-in rather than a rewrite: a Windows
UIAutomation or macOS AX implementation produces the same UIElement records
(role, name, value, bounds, container context), and the same locator ladder
resolves against them.

A snapshot is intentionally *flat*, not a tree. Flat lists of
(role, name, value, container-text, bounds) are what both an AX API and a
vision model can produce; a DOM tree is not.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.width / 2, self.y + self.height / 2


@dataclass
class FrameInfo:
    """One addressable region of the surface (a frameset frame, or a window)."""

    index: int
    name: str | None
    url: str
    is_main: bool


@dataclass
class UIElement:
    """One perceivable/actionable control.

    `ref` is ephemeral — valid only for the snapshot that produced it. It is
    never persisted into an artifact; artifacts persist `Locator`s instead.
    """

    ref: str
    role: str                       # button | link | textbox | combobox | text | heading | row ...
    name: str                       # accessible name
    value: str | None = None
    enabled: bool = True
    focusable: bool = False
    frame_index: int = 0
    frame_name: str | None = None
    bounds: Rect | None = None
    # Context used for anchored targeting and for extraction:
    container_text: str = ""        # text of the nearest table row / fieldset
    label: str | None = None        # associated form label
    placeholder: str | None = None
    options: list[str] = field(default_factory=list)
    tag: str | None = None          # implementation hint only; never a locator
    dom_path: str | None = None     # last-resort css, flagged as brittle
    cell_index: int | None = None   # position within its table row, if any
    row_cells: list[str] = field(default_factory=list)  # the row's cell texts

    def describe(self) -> str:
        bits = [f"[{self.ref}] {self.role}"]
        if self.name:
            bits.append(f'"{self.name}"')
        if self.value:
            bits.append(f"value={self.value!r}")
        if self.options:
            bits.append(f"options={self.options}")
        if not self.enabled:
            bits.append("(disabled)")
        return " ".join(bits)


@dataclass
class UISnapshot:
    url: str
    title: str
    frames: list[FrameInfo]
    elements: list[UIElement]
    text_by_frame: dict[int, str]
    screenshot_path: str | None = None
    captured_at: float = 0.0

    @property
    def all_text(self) -> str:
        return "\n".join(self.text_by_frame.values())

    def by_ref(self, ref: str) -> UIElement | None:
        return next((e for e in self.elements if e.ref == ref), None)

    def render(self, max_elements: int = 220) -> str:
        """Compact textual rendering — this is what the model reads."""
        lines = [f"URL: {self.url}", f"TITLE: {self.title}"]
        for frame in self.frames:
            fname = frame.name or ("main" if frame.is_main else f"frame{frame.index}")
            frame_elements = [e for e in self.elements if e.frame_index == frame.index]
            if not frame_elements and not self.text_by_frame.get(frame.index, "").strip():
                continue
            lines.append("")
            lines.append(f"=== FRAME {frame.index} name={fname!r} url={frame.url}")
            body = self.text_by_frame.get(frame.index, "").strip()
            if body:
                lines.append("--- visible text ---")
                lines.append(body[:2500])
            if frame_elements:
                lines.append("--- controls ---")
                for element in frame_elements[:max_elements]:
                    lines.append("  " + element.describe())
        return "\n".join(lines)


@dataclass
class ActionResult:
    ok: bool
    detail: str = ""
    dialog_text: str | None = None


@runtime_checkable
class Surface(Protocol):
    """What the agent and the replay engine are allowed to assume exists."""

    def open(self, url: str) -> ActionResult: ...
    def snapshot(self, screenshot: bool = True) -> UISnapshot: ...
    def click(self, element: UIElement) -> ActionResult: ...
    def fill(self, element: UIElement, text: str) -> ActionResult: ...
    def select(self, element: UIElement, option: str) -> ActionResult: ...
    def press(self, key: str) -> ActionResult: ...
    def read(self, element: UIElement) -> str: ...
    def set_dialog_policy(self, policy: str) -> None: ...
    def current_url(self) -> str: ...
    def close(self) -> None: ...


def match_frame(frames: list[FrameInfo], *, name: str | None = None,
                url_pattern: str | None = None, index: int | None = None,
                is_main: bool = False) -> FrameInfo | None:
    """Resolve a FrameRef-ish description to a live frame, most stable first."""
    import re

    if name:
        hit = next((f for f in frames if f.name == name), None)
        if hit:
            return hit
    if url_pattern:
        hit = next((f for f in frames if re.search(url_pattern, f.url)), None)
        if hit:
            return hit
    if is_main:
        hit = next((f for f in frames if f.is_main), None)
        if hit:
            return hit
    if index is not None:
        hit = next((f for f in frames if f.index == index), None)
        if hit:
            return hit
    return None


def summarise(obj: Any) -> str:
    return str(obj)
