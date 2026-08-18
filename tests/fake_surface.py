"""
An in-memory `Surface` with no browser behind it.

This exists as a test fixture, but it is also the cheapest possible proof that
the surface abstraction is real: the replay engine, the guardrails, the locator
ladder and the escalation machinery all run unmodified against a surface whose
"screens" are dataclasses. Nothing above `surface.py` knows what a DOM is.

A desktop implementation backed by an OS accessibility API would slot in exactly
here.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cua.surface import ActionResult, FrameInfo, Rect, UIElement, UISnapshot


@dataclass
class Screen:
    """One state of the fake application."""

    url: str
    title: str
    text: str
    elements: list[dict] = field(default_factory=list)


class FakeSurface:
    """Screens are a dict; actions move between them via a transition table."""

    def __init__(self, screens: dict[str, Screen],
                 transitions: dict[tuple[str, str], str] | None = None,
                 start: str = "start") -> None:
        self.screens = screens
        self.transitions = transitions or {}
        self.current = start
        self.actions: list[str] = []
        self.dialog_policy = "dismiss"
        self.last_dialog_text: str | None = None
        self.typed: dict[str, str] = {}

    # -- Surface protocol --------------------------------------------------
    def open(self, url: str) -> ActionResult:
        for name, screen in self.screens.items():
            if screen.url == url:
                self.current = name
                self.actions.append(f"open:{name}")
                return ActionResult(True, f"opened {url}")
        self.actions.append(f"open:{url}(unknown)")
        return ActionResult(False, f"unknown url {url}")

    def snapshot(self, screenshot: bool = True) -> UISnapshot:
        screen = self.screens[self.current]
        elements = []
        for index, spec in enumerate(screen.elements, start=1):
            elements.append(UIElement(
                ref=f"e{index}",
                role=spec.get("role", "text"),
                name=spec.get("name", ""),
                value=self.typed.get(spec.get("name", ""), spec.get("value")),
                enabled=spec.get("enabled", True),
                focusable=spec.get("role") in ("button", "link", "textbox",
                                               "combobox", "password"),
                frame_index=spec.get("frame", 0),
                frame_name=spec.get("frame_name"),
                bounds=Rect(0, index * 20, 100, 18),
                container_text=spec.get("container_text", ""),
                label=spec.get("label"),
                options=spec.get("options", []),
                dom_path=spec.get("dom_path", f"#{spec.get('name', index)}"),
                cell_index=spec.get("cell_index"),
                row_cells=spec.get("row_cells", []),
            ))
        frames = [FrameInfo(index=0, name=None, url=screen.url, is_main=True)]
        for extra in {e.frame_index for e in elements if e.frame_index}:
            name = next((e.frame_name for e in elements
                         if e.frame_index == extra), None)
            frames.append(FrameInfo(index=extra, name=name,
                                    url=f"{screen.url}#f{extra}", is_main=False))
        return UISnapshot(url=screen.url, title=screen.title, frames=frames,
                          elements=elements,
                          text_by_frame={0: screen.text},
                          screenshot_path=None)

    def _move(self, verb: str, element: UIElement) -> None:
        key = (self.current, f"{verb}:{element.name}")
        if key in self.transitions:
            self.current = self.transitions[key]

    def click(self, element: UIElement) -> ActionResult:
        self.actions.append(f"click:{element.name}")
        self._move("click", element)
        return ActionResult(True, f"clicked {element.name}")

    def fill(self, element: UIElement, text: str) -> ActionResult:
        self.actions.append(f"fill:{element.name}={text}")
        self.typed[element.name] = text
        self._move("fill", element)
        return ActionResult(True, f"filled {element.name}")

    def select(self, element: UIElement, option: str) -> ActionResult:
        self.actions.append(f"select:{element.name}={option}")
        return ActionResult(True, f"selected {option}")

    def press(self, key: str) -> ActionResult:
        self.actions.append(f"press:{key}")
        return ActionResult(True, f"pressed {key}")

    def read(self, element: UIElement) -> str:
        return element.value or element.name

    def set_dialog_policy(self, policy: str) -> None:
        self.dialog_policy = policy

    def current_url(self) -> str:
        return self.screens[self.current].url

    def capture_screenshot(self, label: str = "state") -> str | None:
        return None

    def close(self) -> None:
        pass
