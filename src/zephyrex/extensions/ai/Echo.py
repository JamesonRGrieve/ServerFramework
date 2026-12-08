# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether model output only repeats what it was given.

A model asked to write sometimes hands back its own instruction, or the
user's message, instead: a narration that came back as the prompt's line
about how to narrate. :func:`echo_ratio` measures it, without a model call,
as the share of the output's word trigrams that the source also has;
:func:`echoes` compares that with a threshold the caller chooses (no
default: how much repetition is too much is the caller's to say).

Words are what Zephyrex RPG's VoiceGuard counts (``_trigrams``), so its
scores carry over unchanged: the text is lower-cased and split into runs of
letters, digits and apostrophes (``don't`` is one word, punctuation
between words is dropped), and a word holding an underscore is left out
(markdown's ``_italics_`` markers, never prose). A source's ``{{placeholder}}``
spans are removed first: what fills them is not the instruction's wording.
One addition: text is put in Unicode NFKC form before it is split, so an
accented letter written as a letter and a combining mark, or a full-width
or ligature form, counts as the plain letter. For text already in that form,
which is most text, the scores are exactly VoiceGuard's.
"""

from __future__ import annotations

import re
import unicodedata
from typing import FrozenSet, Iterable

_WORD = re.compile(r"[\w']+")
_PLACEHOLDER = re.compile(r"\{\{[^}]*\}\}")


def _trigrams(text: str) -> FrozenSet[str]:
    """The text's word trigrams: three words in a row, one space apart."""
    normal = unicodedata.normalize("NFKC", text).lower()
    words = [word for word in _WORD.findall(normal) if "_" not in word]
    return frozenset(
        f"{words[index]} {words[index + 1]} {words[index + 2]}"
        for index in range(len(words) - 2)
    )


def _ratio(said: FrozenSet[str], source: str) -> float:
    told = _trigrams(_PLACEHOLDER.sub(" ", source))
    if not said or not told:
        return 0.0
    return len(said & told) / len(said)


def echo_ratio(text: str, source: str) -> float:
    """The share of ``text``'s word trigrams that ``source`` also has, from
    0.0 (nothing repeated) to 1.0 (every three words in a row are the
    source's). ``source``'s ``{{placeholder}}`` spans are left out.

    0.0 when there is nothing to compare: ``text`` with fewer than three
    words (no trigram to repeat), or a ``source`` with none (empty, or
    fewer than three words once its placeholders are out)."""
    return _ratio(_trigrams(text), source)


def echoes(text: str, sources: Iterable[str], overlap: float) -> bool:
    """Whether ``text`` repeats any one of ``sources``: its
    :func:`echo_ratio` against a single source is ``overlap`` or more, and
    above 0.0 (an echo repeats something, so nothing to compare is never
    one, whatever ``overlap``). Sources are compared one at a time, never
    pooled, as an echo is of one thing."""
    said = _trigrams(text)
    if not said:
        return False
    for source in sources:
        ratio = _ratio(said, source)
        if ratio > 0.0 and ratio >= overlap:
            return True
    return False
