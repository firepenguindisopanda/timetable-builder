"""
The matte palette, checked for contrast.

Every page and control shares one blue-grey (NEUMORPHISM-SPEC.md), so a text
colour that is too faint is too faint everywhere at once. The colours also look
fine to whoever picks them: the accent first proposed, #F2551F, is 2.8:1 on the
base. This reads the real tokens out of explore.css rather than a copy, so
changing one there is what fails.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CSS = Path(__file__).resolve().parent.parent / "assets" / "css"

#: WCAG 1.4.3 for text, 1.4.11 for the parts of a control.
TEXT = 4.5
GRAPHIC = 3.0

DECLARATION = re.compile(r"(--[\w-]+)\s*:\s*([^;]+);")
MIX = re.compile(r"color-mix\(in srgb, (.+?) ([\d.]+)%, (.+)\)$")


def _block(css: str, opening: str) -> dict[str, str]:
    """The custom properties of the first `:root` after `opening`."""
    start = css.index(":root {", css.index(opening))
    body = re.sub(r"/\*.*?\*/", "", css[start : css.index("\n", css.index("}", start))], flags=re.S)
    return {name: " ".join(value.split()) for name, value in DECLARATION.findall(body)}


def _tokens(theme: str) -> dict[str, str]:
    explore = (CSS / "explore.css").read_text(encoding="utf-8")
    calendar = (CSS / "calendar.css").read_text(encoding="utf-8")
    tokens = {**_block(explore, "/* Tokens */"), **_block(calendar, "categorical scale")}
    if theme == "dark":
        dark = "@media (prefers-color-scheme: dark)"
        tokens.update(_block(explore, dark))
        tokens.update(_block(calendar, dark))
    return tokens


def _rgb(value: str, tokens: dict[str, str]) -> tuple[float, ...]:
    """A colour expression as 0-255 channels: hex, var() or a two-part mix."""
    value = value.strip()
    if value.startswith("#"):
        return tuple(int(value[i : i + 2], 16) for i in (1, 3, 5))
    if value.startswith("var("):
        return _rgb(tokens[value[4:-1].strip()], tokens)
    mix = MIX.match(value)
    assert mix, f"cannot read the colour {value!r}"
    first, share, second = _rgb(mix[1], tokens), float(mix[2]) / 100, _rgb(mix[3], tokens)
    return tuple(a * share + b * (1 - share) for a, b in zip(first, second))


def _luminance(rgb: tuple[float, ...]) -> float:
    channels = [c / 255 for c in rgb]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    lighter, darker = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.fixture(params=["light", "dark"])
def tokens(request) -> dict[str, str]:
    return _tokens(request.param)


def _matte(tokens: dict[str, str]) -> list[tuple[float, ...]]:
    """The base, the flat inset shade, and both ends of the tilted fill."""
    ends = re.findall(r"#[0-9A-Fa-f]{6}", tokens["--fill"])
    assert len(ends) == 2, "the fill should be a two-stop gradient"
    return [_rgb(c, tokens) for c in ("var(--paper)", "var(--paper-sunk)", *ends)]


@pytest.mark.parametrize(
    "name",
    ["--ink", "--ink-2", "--ink-3", "--teal", "--coral", "--green", "--amber", "--gold-ink"],
)
def test_text_reads_on_every_matte_surface(tokens, name):
    worst = min(_contrast(_rgb(tokens[name], tokens), s) for s in _matte(tokens))

    assert worst >= TEXT, f"{name} is {worst:.2f}:1"


@pytest.mark.parametrize(
    ("ink", "wash"),
    [
        ("--gold-ink", "--gold-soft"),
        ("--teal", "--teal-soft"),
        ("--ink", "--coral-soft"),
        ("--ink-2", "--gold-soft"),
    ],
)
def test_text_reads_on_its_wash(tokens, ink, wash):
    ratio = _contrast(_rgb(tokens[ink], tokens), _rgb(tokens[wash], tokens))

    assert ratio >= TEXT, f"{ink} on {wash} is {ratio:.2f}:1"


@pytest.mark.parametrize("kind", ["lecture", "lab", "tutorial"])
def test_every_line_of_a_class_block_reads(tokens, kind):
    """The wash's depth is read from the rule: 24% was fine on white and not here."""
    css = (CSS / "calendar.css").read_text(encoding="utf-8")
    share = re.search(r"var\(--type-hue\) (\d+)%, var\(--bg-surface\)", css)
    assert share, "the block wash has moved"
    hue = f"var(--type-{kind})"
    wash = _rgb(f"color-mix(in srgb, {hue} {share[1]}%, var(--paper))", tokens)
    label = "var(--type-lab-ink)" if kind == "lab" else f"color-mix(in srgb, {hue} 78%, var(--ink))"

    for line in ("var(--ink)", "color-mix(in srgb, var(--ink-2) 70%, var(--ink))", label):
        ratio = _contrast(_rgb(line, tokens), wash)
        assert ratio >= TEXT, f"{line} on the {kind} wash is {ratio:.2f}:1"


def test_the_focus_ring_can_be_seen(tokens):
    assert "var(--teal)" in tokens["--focus-ring"]
    worst = min(_contrast(_rgb("var(--teal)", tokens), s) for s in _matte(tokens))

    assert worst >= GRAPHIC
