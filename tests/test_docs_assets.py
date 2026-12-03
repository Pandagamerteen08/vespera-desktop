"""Guards for the generated documentation assets.

`tools/render_docs_assets.py` draws the README's figures from repository data.
These tests fail when a committed figure drifts from its generator, when a figure
is not well-formed SVG, when drawing leaves its own frame, or when a Markdown link
points at a file that does not exist.
"""

from __future__ import annotations

import importlib.util
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"
SVG_NS = "{http://www.w3.org/2000/svg}"

#: Glyph advance estimate for the stacked fallback font. Deliberately generous:
#: it is used to prove text *cannot* leave the frame, not to measure it.
ADVANCE = 0.62


def _generator():
    path = ROOT / "tools" / "render_docs_assets.py"
    spec = importlib.util.spec_from_file_location("render_docs_assets", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GENERATOR = _generator()
FIGURES = sorted(GENERATOR.FIGURES)


def _root(name: str) -> ET.Element:
    return ET.fromstring((ASSETS / name).read_text(encoding="utf-8"))


def _frame(root: ET.Element) -> tuple[float, float]:
    viewbox = root.get("viewBox") or ""
    _, _, width, height = (float(part) for part in viewbox.split())
    return width, height


def _markdown_files() -> list[Path]:
    return [
        ROOT / "README.md",
        ROOT / "ARCHITECTURE.md",
        ROOT / "STATE_MACHINE.md",
        ROOT / "CHANGELOG.md",
        ROOT / "DESKTOP_ACTIONS_CATALOG.md",
        *(sorted((ROOT / "docs").glob("*.md"))),
        ROOT / "avatar_3d" / "host" / "README.md",
        ROOT / "installer" / "README.md",
    ]


@pytest.mark.parametrize("name", FIGURES)
def test_figure_matches_its_generator(name: str) -> None:
    committed = (ASSETS / name).read_text(encoding="utf-8")
    assert committed == GENERATOR.FIGURES[name](), (
        f"{name} is stale; run: python -m tools.render_docs_assets"
    )


@pytest.mark.parametrize("name", FIGURES)
def test_figure_is_well_formed_svg(name: str) -> None:
    root = _root(name)
    assert _frame(root)[0] > 600
    assert root.find(f"{SVG_NS}title") is not None, "a figure needs an accessible title"
    assert root.find(f"{SVG_NS}rect") is not None


@pytest.mark.parametrize("name", FIGURES)
def test_content_stays_inside_the_frame(name: str) -> None:
    root = _root(name)
    width, height = _frame(root)
    problems: list[str] = []

    for element in root.iter():
        if element.tag == f"{SVG_NS}rect":
            x = float(element.get("x", 0))
            y = float(element.get("y", 0))
            w = float(element.get("width", 0))
            h = float(element.get("height", 0))
            if x < -0.5 or y < -0.5 or x + w > width + 0.5 or y + h > height + 0.5:
                problems.append(f"rect at {x:g},{y:g} {w:g}x{h:g}")
        elif element.tag == f"{SVG_NS}text":
            size = float(element.get("font-size", 14))
            anchor = element.get("text-anchor", "start")
            body = element.text or ""
            estimate = len(body) * size * ADVANCE
            x = float(element.get("x", 0))
            y = float(element.get("y", 0))
            if anchor == "end":
                left, right = x - estimate, x
            elif anchor == "middle":
                left, right = x - estimate / 2, x + estimate / 2
            else:
                left, right = x, x + estimate
            if left < -0.5 or right > width + 0.5 or y > height + 0.5:
                problems.append(f'text "{body[:38]}" spans {left:.0f}..{right:.0f}')

    assert not problems, "\n".join([f"{name}:", *problems])


@pytest.mark.parametrize("path", _markdown_files(), ids=lambda path: path.name)
def test_relative_links_resolve(path: Path) -> None:
    pattern = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
    missing: list[str] = []
    for target in pattern.findall(path.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        local = unquote(target.split("#", 1)[0])
        if local and not (path.parent / local).resolve().exists():
            missing.append(target)
    assert not missing, f"{path.name} links to missing files: {missing}"


def test_every_figure_is_used() -> None:
    prose = "\n".join((ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "docs/POCKET.md"))
    unused = [name for name in FIGURES if f"assets/{name}" not in prose]
    assert not unused, f"figures never referenced by a document: {unused}"


def test_reference_matches_the_code() -> None:
    committed = (ROOT / "docs" / GENERATOR.REFERENCE_NAME).read_text(encoding="utf-8")
    assert committed == GENERATOR.reference_text(), (
        "docs/REFERENCE.md is stale; run: python -m tools.render_docs_assets"
    )


def test_reference_lists_every_module() -> None:
    reference = (ROOT / "docs" / GENERATOR.REFERENCE_NAME).read_text(encoding="utf-8")
    missing = []
    for package, _purpose in GENERATOR.PACKAGES:
        for path in sorted((ROOT / package).glob("*.py")):
            if path.name == "__init__.py":
                continue
            if f"`{package}/{path.name}`" not in reference:
                missing.append(f"{package}/{path.name}")
    assert not missing, f"modules missing from the reference: {missing}"


def test_memory_figure_names_real_tables() -> None:
    source = (ROOT / "brain" / "memory.py").read_text(encoding="utf-8")
    figure = (ASSETS / "data-model.svg").read_text(encoding="utf-8")
    for table in ("episodes", "facts", "summaries", "vectors", "meta"):
        assert table in figure
        assert table in source, f"{table} is drawn but does not exist in brain/memory.py"
