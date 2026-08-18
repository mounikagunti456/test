"""Locator ladder: what it builds, and what it refuses to match."""

from __future__ import annotations

from cua.locators import build_target, resolve
from cua.schema import LocatorStrategy
from fake_surface import FakeSurface, Screen


def _surface(elements):
    return FakeSurface({"start": Screen(url="http://x/1", title="t",
                                        text="body", elements=elements)})


def test_named_control_targets_semantically_first():
    surface = _surface([{"role": "button", "name": "Search"}])
    snapshot = surface.snapshot()
    target = build_target(snapshot.elements[0], snapshot)
    assert target.primary.strategy == LocatorStrategy.role_name
    assert target.primary.name == "Search"
    # A structural rung must exist, but it must be last.
    assert target.fallbacks[-1].strategy == LocatorStrategy.css


def test_resolves_across_a_fresh_snapshot():
    surface = _surface([{"role": "button", "name": "Search"}])
    target = build_target(surface.snapshot().elements[0], surface.snapshot())
    found = resolve(target, surface.snapshot())
    assert found.ok and found.rung == 0


def test_row_anchor_disambiguates_identical_controls():
    """Every row's link says 'Open'; only the row anchor tells them apart."""
    elements = [
        {"role": "link", "name": "Open", "container_text": "10001 Whitfield Open",
         "dom_path": "#r1"},
        {"role": "link", "name": "Open", "container_text": "12223 Rangan Open",
         "dom_path": "#r2"},
    ]
    surface = _surface(elements)
    snapshot = surface.snapshot()
    target = build_target(snapshot.elements[1], snapshot)
    anchored = [f for f in [target.primary, *target.fallbacks]
                if f.strategy == LocatorStrategy.row_anchor]
    assert anchored, "a control inside a table row should get a row anchor rung"
    assert anchored[0].anchor == "12223"
    # Resolving the anchored rung alone must pick the second row.
    target.primary = anchored[0]
    target.fallbacks = []
    found = resolve(target, surface.snapshot())
    assert found.ok and found.element.dom_path == "#r2"


def test_positional_fallback_refuses_a_differently_named_control():
    """The bug this guards: a positional rung silently clicking the wrong thing.

    Recorded against a textbox called "Operator ID"; replayed on a screen whose
    only textbox is "Member Number". Position matches, identity does not.
    """
    recorded = _surface([{"role": "textbox", "name": "Operator ID"}])
    target = build_target(recorded.snapshot().elements[0], recorded.snapshot())
    dom_order = [f for f in [target.primary, *target.fallbacks]
                 if f.strategy == LocatorStrategy.dom_order][0]
    target.primary, target.fallbacks = dom_order, []

    other = _surface([{"role": "textbox", "name": "Member Number"}])
    assert not resolve(target, other.snapshot()).ok

    same = _surface([{"role": "textbox", "name": "Operator ID"}])
    assert resolve(target, same.snapshot()).ok


def test_unnamed_control_may_still_match_positionally():
    recorded = _surface([{"role": "textbox", "name": ""}])
    target = build_target(recorded.snapshot().elements[0], recorded.snapshot())
    assert target.primary.strategy == LocatorStrategy.dom_order
    assert resolve(target, _surface([{"role": "textbox", "name": ""}]).snapshot()).ok


def test_semantic_only_ignores_structural_rungs():
    """Resynchronisation must not accept 'something is at that position'."""
    recorded = _surface([{"role": "button", "name": "Post", "dom_path": "#same"}])
    target = build_target(recorded.snapshot().elements[0], recorded.snapshot())
    elsewhere = _surface([{"role": "button", "name": "Cancel", "dom_path": "#same"}])
    assert resolve(target, elsewhere.snapshot()).ok            # css rung matches
    assert not resolve(target, elsewhere.snapshot(), semantic_only=True).ok
