# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether model output only repeats what it was given.

A model asked to write sometimes hands back its own instruction, or the
user's message, instead: a narration that came back as the prompt's line
about how to narrate. :func:`echo_ratio` measures it, without a model call,
as the share of the output's word trigrams that the source also has;
:func:`echoes` compares that with a threshold the caller chooses (no
default: how much repetition is too much is the caller's to say).

This is the canonical edition: the client's copy mirrors it, and both are
held to the cases in ``echo_cases.json`` beside this module. Words are
found the same way on both sides:

1. the text is put in Unicode NFC form (an ``é`` written as ``e`` and a
   combining mark is one letter), lower-cased with ``str.lower`` (as
   JavaScript's ``toLowerCase``, not ``casefold``), and ``’`` becomes ``'``;
2. each ``{{placeholder}}`` span becomes a space: what fills it is not the
   wording;
3. a word is a run of letters and digits, joined across an apostrophe
   between two of them (``don't`` is one word); everything else separates
   words, the underscore included (``snake_case`` is two words,
   ``_whispers_`` is ``whispers``).

Zephyrex RPG's VoiceGuard (``_trigrams``) differs in one way: it left out
any word holding an underscore, where this splits it, so a text with
``_emphasis_`` or ``snake_case`` scores differently here.
"""

from __future__ import annotations

import re
import unicodedata
from typing import FrozenSet, Iterable, List

_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
_PLACEHOLDER = re.compile(r"\{\{[^}]*\}\}")


def words(text: str) -> List[str]:
    """``text``'s words, as both editions of the echo guard find them."""
    normal = unicodedata.normalize("NFC", text).lower().replace("’", "'")
    return _WORD.findall(_PLACEHOLDER.sub(" ", normal))


def _trigrams(text: str) -> FrozenSet[str]:
    """The text's word trigrams: three words in a row, one space apart."""
    found = words(text)
    return frozenset(
        f"{found[index]} {found[index + 1]} {found[index + 2]}"
        for index in range(len(found) - 2)
    )


def _ratio(said: FrozenSet[str], source: str) -> float:
    told = _trigrams(source)
    if not said or not told:
        return 0.0
    return len(said & told) / len(said)


def echo_ratio(text: str, source: str) -> float:
    """The share of ``text``'s word trigrams that ``source`` also has, from
    0.0 (nothing repeated) to 1.0 (every three words in a row are the
    source's). Trigrams are a set: one repeated in ``text`` counts once.
    ``{{placeholder}}`` spans are left out.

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
