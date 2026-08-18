"""
Turning "the thing the model just clicked" into "a description that will still
find that thing next month", and back again.

This module is the whole determinism story, so it is worth being explicit about
the ordering principle. Strategies are ranked by how tightly they are coupled to
*meaning* versus *structure*:

    role_name    the control's role and its accessible name          (semantic)
    label        the label a human reads next to the field           (semantic)
    link_text    the words on the link                               (semantic)
    placeholder  in-field hint text                                  (semantic)
    row_anchor   "the control in the row that says 10001"            (relational)
    dom_order    "the 2nd textbox in this frame"                     (positional)
    css          a generated structural path                         (brittle)

Semantic rungs survive re-skinning, re-templating, and per-tenant branding —
which is exactly the drift we expect across hundreds of tenants running the same
vendor product. Positional and structural rungs exist only so a run does not die
on an unnamed control, and every use of them is recorded so drift is visible in
the replay report rather than discovered in production.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .schema import FrameRef, Locator, LocatorStrategy, TargetDescriptor
from .surface import UIElement, UISnapshot, match_frame


@dataclass
class Resolution:
    element: UIElement | None
    locator: Locator | None
    rung: int                 # 0 == primary; >0 means we fell back
    candidates: int = 0
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.element is not None


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def _frame_elements(snapshot: UISnapshot, frame: FrameRef) -> list[UIElement]:
    if not (frame.name or frame.url_pattern or frame.index is not None or frame.is_main):
        return list(snapshot.elements)
    info = match_frame(snapshot.frames, name=frame.name, url_pattern=frame.url_pattern,
                       index=frame.index, is_main=frame.is_main)
    if info is None:
        return []
    return [e for e in snapshot.elements if e.frame_index == info.index]


# ---------------------------------------------------------------------------
# Building descriptors (discovery time)
# ---------------------------------------------------------------------------


def frame_ref_for(element: UIElement, snapshot: UISnapshot) -> FrameRef:
    info = next((f for f in snapshot.frames if f.index == element.frame_index), None)
    if info is None:
        return FrameRef(index=element.frame_index)
    if info.is_main:
        return FrameRef(is_main=True)
    if info.name:
        return FrameRef(name=info.name)
    path = re.sub(r"^https?://[^/]+", "", info.url) or "/"
    return FrameRef(url_pattern=re.escape(path.split("?")[0]) + r"\b", index=info.index)


def build_target(element: UIElement, snapshot: UISnapshot,
                 description: str | None = None) -> TargetDescriptor:
    """Derive a locator ladder for one element from the snapshot it came from.

    Uniqueness is computed against the live snapshot, so `nth` is only ever
    emitted when the screen genuinely contains several identical controls.
    """
    frame = frame_ref_for(element, snapshot)
    peers = [e for e in snapshot.elements if e.frame_index == element.frame_index]
    rungs: list[Locator] = []

    def index_among(matches: list[UIElement]) -> int:
        try:
            return matches.index(element)
        except ValueError:
            return 0

    # 1. role + accessible name
    if element.name:
        same = [e for e in peers if e.role == element.role
                and _norm(e.name) == _norm(element.name)]
        rungs.append(Locator(
            strategy=LocatorStrategy.role_name, role=element.role, name=element.name,
            nth=index_among(same), exact=True,
            note="accessible role + name; stable across restyling"))

    # 2. label association (legacy table forms included)
    if element.label:
        same = [e for e in peers if _norm(e.label) == _norm(element.label)]
        rungs.append(Locator(
            strategy=LocatorStrategy.label, role=element.role, name=element.label,
            nth=index_among(same), note="form label text"))

    # 3. link text
    if element.role == "link" and element.name:
        same = [e for e in peers if e.role == "link"
                and _norm(e.name) == _norm(element.name)]
        rungs.append(Locator(
            strategy=LocatorStrategy.link_text, text=element.name,
            nth=index_among(same), note="anchor text"))

    # 4. placeholder
    if element.placeholder:
        rungs.append(Locator(
            strategy=LocatorStrategy.placeholder, role=element.role,
            text=element.placeholder, note="placeholder hint"))

    # 5. anchored to its table row — the reliable one for result grids, where
    #    every row's control has the identical name ("Open", "Select").
    anchor = _row_anchor(element)
    if anchor:
        same = [e for e in peers if e.role == element.role
                and _norm(e.name) == _norm(element.name)
                and anchor.lower() in _norm(e.container_text)]
        rungs.append(Locator(
            strategy=LocatorStrategy.row_anchor, role=element.role,
            name=element.name or None, anchor=anchor, nth=index_among(same),
            note="control within the row containing the anchor text"))

    # 6. positional within the frame. The recorded name rides along so that
    #    resolution can refuse a positional match that lands on a *different*
    #    control — position alone is not identity.
    same_role = [e for e in peers if e.role == element.role]
    rungs.append(Locator(
        strategy=LocatorStrategy.dom_order, role=element.role,
        name=element.name or None, nth=index_among(same_role),
        note="positional fallback: nth control of this role in the frame; "
             "only trusted for controls that have no accessible name"))

    # 7. structural path — explicitly brittle
    if element.dom_path:
        rungs.append(Locator(
            strategy=LocatorStrategy.css, css=element.dom_path,
            note="BRITTLE structural path; last resort, drift-sensitive"))

    primary, fallbacks = rungs[0], rungs[1:]
    return TargetDescriptor(
        description=description or (element.name or element.role),
        frame=frame,
        primary=primary,
        fallbacks=fallbacks,
        robustness_note=_robustness_note(primary, element),
    )


def _row_anchor(element: UIElement) -> str | None:
    """Pick a discriminating token from the element's row (an id, a code)."""
    text = element.container_text or ""
    if not text:
        return None
    for token in re.findall(r"\b[A-Z0-9][A-Z0-9\-]{3,}\b|\b\d{4,}\b", text):
        if token and _norm(token) != _norm(element.name):
            return token
    return None


def _robustness_note(primary: Locator, element: UIElement) -> str:
    if primary.strategy == LocatorStrategy.role_name:
        return (f"Primary targeting is semantic ({element.role} named "
                f"{element.name!r}); it survives restyling and template changes. "
                "Breaks only if the visible wording changes, which the fallback "
                "rungs and drift reporting are there to catch.")
    if primary.strategy == LocatorStrategy.label:
        return "Targeted by its form label; resilient to markup changes."
    return ("No accessible name available — targeting falls back to position or "
            "structure, which is drift-sensitive. Flagged for review.")


# ---------------------------------------------------------------------------
# Resolving descriptors (replay time)
# ---------------------------------------------------------------------------


def _apply(locator: Locator, pool: list[UIElement]) -> list[UIElement]:
    s = locator.strategy
    if s == LocatorStrategy.role_name:
        return [e for e in pool
                if (not locator.role or e.role == locator.role)
                and _norm(e.name) == _norm(locator.name)]
    if s == LocatorStrategy.label:
        return [e for e in pool if _norm(e.label) == _norm(locator.name)]
    if s == LocatorStrategy.link_text:
        return [e for e in pool if e.role == "link"
                and _norm(e.name) == _norm(locator.text)]
    if s == LocatorStrategy.placeholder:
        return [e for e in pool if _norm(e.placeholder) == _norm(locator.text)]
    if s == LocatorStrategy.text:
        needle = _norm(locator.text)
        if locator.exact:
            return [e for e in pool if _norm(e.name) == needle]
        return [e for e in pool if needle and needle in _norm(e.name)]
    if s == LocatorStrategy.row_anchor:
        anchor = _norm(locator.anchor)
        hits = [e for e in pool if anchor and anchor in _norm(e.container_text)]
        if locator.role:
            hits = [e for e in hits if e.role == locator.role]
        if locator.name:
            hits = [e for e in hits if _norm(e.name) == _norm(locator.name)]
        return hits
    if s == LocatorStrategy.dom_order:
        same_role = [e for e in pool if e.role == locator.role]
        if not locator.name:
            return same_role          # unnamed control: position is all we have
        # A named control that has moved is still findable by name (an earlier
        # rung would have caught it). If we are down here, the control at that
        # position has a different name — which means it is a different control.
        # Returning it would click the wrong thing, silently.
        if locator.nth < len(same_role):
            candidate = same_role[locator.nth]
            if _norm(candidate.name) == _norm(locator.name):
                return [candidate]
        return []
    if s == LocatorStrategy.css:
        return [e for e in pool if e.dom_path == locator.css]
    return []


SEMANTIC_STRATEGIES = {
    LocatorStrategy.role_name, LocatorStrategy.label, LocatorStrategy.link_text,
    LocatorStrategy.placeholder, LocatorStrategy.row_anchor, LocatorStrategy.text,
}


def resolve(target: TargetDescriptor, snapshot: UISnapshot,
            *, semantic_only: bool = False) -> Resolution:
    """Walk the ladder. Returns which rung matched so drift is observable.

    `semantic_only` restricts matching to rungs that identify a control by what
    it *means* (role, name, label, anchor) rather than where it sits. Callers
    that are asking "am I on the screen I think I am?" — resynchronisation after
    a human handoff — must use it: a positional or structural rung can match on
    almost any screen, so allowing it turns a location check into a coin toss.
    """
    pool = _frame_elements(snapshot, target.frame)
    if not pool:
        if semantic_only:
            return Resolution(None, None, -1, 0, "target frame is not present")
        # The frame itself is missing — try the whole surface before giving up.
        pool = list(snapshot.elements)
    ladder = [target.primary, *target.fallbacks]
    if semantic_only:
        ladder = [l for l in ladder if l.strategy in SEMANTIC_STRATEGIES]
    for rung, locator in enumerate(ladder):
        matches = _apply(locator, pool)
        if not matches:
            continue
        pick = locator.nth if locator.nth < len(matches) else 0
        return Resolution(element=matches[pick], locator=locator, rung=rung,
                          candidates=len(matches),
                          detail=f"matched via {locator.strategy.value}"
                                 f"{' (fallback)' if rung else ''}")
    return Resolution(element=None, locator=None, rung=-1, candidates=0,
                      detail=f"no rung of the ladder matched for {target.description!r}")
