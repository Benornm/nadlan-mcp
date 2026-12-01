"""Small Hebrew text-normalisation helpers.

Used for tolerant street-name filtering: geresh variants (ג׳ vs ג'), final
letters (ם/מ), niqqud and quote styles should not break a substring match.
"""

from __future__ import annotations

import re

_NIQQUD = re.compile(r"[\u0591-\u05c7]")
_FINALS = str.maketrans({"ך": "כ", "ם": "מ", "ן": "נ", "ף": "פ", "ץ": "צ"})
_QUOTES = str.maketrans(
    {
        "\u05f3": "'",  # ׳ geresh -> apostrophe
        "\u05f4": '"',  # ״ gershayim -> quote
        "\u2019": "'",
        "\u2018": "'",
        "\u201d": '"',
        "\u201c": '"',
        "`": "'",
    }
)


def normalize_hebrew(text: object) -> str:
    """Normalise Hebrew text for comparison (not for display)."""
    if text is None:
        return ""
    s = str(text).translate(_QUOTES)
    s = _NIQQUD.sub("", s)
    s = s.translate(_FINALS)
    s = s.replace("-", " ").replace("_", " ")
    return " ".join(s.split()).strip().lower()
