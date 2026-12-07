"""Short text renderings shared by the layers: token counts and one-line previews."""

from __future__ import annotations

import unicodedata

# The Unicode categories of characters that are invisible or control a terminal: controls
# (C0, DEL, C1), format characters (zero-width, bidi controls, tags), private use,
# unassigned code points, lone surrogates, and the line and paragraph separators.
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp"})
# Invisible characters of other categories (marks, letters, symbols): variation selectors,
# the combining grapheme joiner, the Khmer inherent vowels, the Hangul fillers, the blank
# Braille pattern, the Mongolian vowel separator, the zero-width no-break space and the
# invisible operators (U+2060-206F).
HIDDEN_CHARS = frozenset(
    chr(n)
    for n in (
        *range(0xFE00, 0xFE10),
        *range(0xE0100, 0xE01F0),
        *range(0x2060, 0x2070),
        0x034F, 0x17B4, 0x17B5, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800, 0x180E, 0xFEFF,
    )
)  # fmt: skip


def hidden(char: str) -> bool:
    """Whether a character is a control or invisible one (HIDDEN_CATEGORIES, HIDDEN_CHARS)."""
    return char in HIDDEN_CHARS or unicodedata.category(char) in HIDDEN_CATEGORIES


def visible(text: str, keep: str = "") -> str:
    """`text` without its control and invisible characters, but those in `keep`."""
    return "".join(c for c in text if c in keep or not hidden(c))


def escaped(text: str, keep: str = "") -> str:
    """`text` with each control or invisible character (but those in `keep`) written out
    as ⟨U+XXXX⟩, so that it is seen rather than dropped."""
    return "".join(c if c in keep or not hidden(c) else f"⟨U+{ord(c):04X}⟩" for c in text)


def flatten(text: str) -> str:
    """`text` on one line: whitespace as single spaces, control and invisible characters
    dropped."""
    text = " ".join(text.split())
    # After the split, the hidden categories are exactly what is not printable.
    if text.isprintable() and HIDDEN_CHARS.isdisjoint(text):
        return text
    return " ".join(visible(text).split())


def code_point(char: str) -> str:
    """A character as `U+200B (ZERO WIDTH SPACE)`, its name when it has one."""
    name = unicodedata.name(char, "")
    return f"U+{ord(char):04X}" + (f" ({name})" if name else "")


# Drops control and invisible characters and flattens whitespace to single spaces; longer
# text is cut at `limit` characters and gets an ellipsis appended (the result may be
# `limit + 1` characters long).
def one_line(text: str, limit: int = 200) -> str:
    text = flatten(text)
    return text if len(text) <= limit else text[:limit] + "…"


# Like one_line, but the result, ellipsis included, is at most `limit` characters long.
def fit_line(text: str, limit: int = 80) -> str:
    text = flatten(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def kilo(tokens: int | None) -> str:
    if tokens is None:
        return "?"
    return f"{tokens / 1000:.0f}k" if tokens >= 1000 else str(tokens)
