"""Text a feed garbled itself: UTF-8 read as Windows-1252 or Latin-1 before it was sent ("Iranâ€™s" for "Iran’s").

Only sequences that are not real writing in any language we collect are put right. "Ã" at the end of a word before a
closing quote, a dash or a space (Portuguese "AMANHÃ”") is left as it is, so a few garbled letters may stay.
"""

from __future__ import annotations

import re

_BYTE = {chr(b): b for b in range(0x80, 0x100)}
for _b in range(0x80, 0xA0):
    try:
        _BYTE[bytes([_b]).decode("cp1252")] = _b
    except UnicodeDecodeError:      # five bytes Windows-1252 has no character for
        pass
_TAIL = "[" + re.escape("".join(c for c, b in _BYTE.items() if b < 0xC0)) + "]"
_BAD = re.compile("â[€\x80]" + _TAIL                       # quotes, dashes, dots
                  + "|Ã[\u0192\u201a\u2026\u2020\u2021\u02c6\u2030\u0160\u0152\u017d\u2122\u0161\u0153\u017e\u0178"
                    "¡¢£¤¥¦§¨©ª¬®¯°±²³´µ¶·¸¹º¼½¾¿]"         # accented letters
                  + "|Â[¡¢£¤¥§©ª®°±²³´µ¶·¸¹º¼½¾¿]")        # signs


def _back(m: re.Match) -> str:
    try:
        return bytes(_BYTE[c] for c in m.group(0)).decode("utf-8")
    except (KeyError, UnicodeDecodeError):
        return m.group(0)


def mend(text: str | None) -> str | None:
    if not text or not ("â" in text or "Ã" in text or "Â" in text):
        return text
    return _BAD.sub(_back, text)
