# SPDX-License-Identifier: AGPL-3.0-or-later
"""echo_ratio and echoes: model output that only repeats its instruction
or the user's message."""

import unicodedata

import pytest

from zephyrex.extensions.ai.Echo import echo_ratio, echoes

# Zephyrex RPG's run105e, the-tavern-start-corin (2026-12-08): the table's
# roll instruction came back word for word as the narration.
ROLL_TOLD = (
    "The table just rolled: «{{roll}}». Open your narration with exactly that"
    " outcome as it fell: a hit lands and wounds by its damage, a miss misses,"
    " a failed check fails and a held turn is a pause. Never change, soften,"
    " skip or re-roll it, and tell no other blow than that one."
)
LEAKED = (
    "The table just rolled: «Corin Ashvale's attempt matches nothing the VTT"
    " can resolve in this fight: no blow is struck.». Open your narration with"
    " exactly that outcome as it fell: a hit lands and wounds by its damage, a"
    " miss misses, a failed check fails and a held turn is a pause. Never"
    " change, soften, skip or re-roll it, and tell no other blow than that one."
)
NARRATION = (
    "The fire bolt sizzles past his shoulder and splashes against the wall"
    " beside him."
)


def test_a_verbatim_echo_is_one():
    assert echo_ratio(NARRATION, NARRATION) == 1.0


def test_an_unrelated_answer_is_nothing():
    assert echo_ratio(NARRATION, ROLL_TOLD) == 0.0


def test_rpgs_narration_that_came_back_as_its_instruction():
    # 48 of the reply's 66 trigrams are the instruction's: VoiceGuard's 0.73.
    assert echo_ratio(LEAKED, ROLL_TOLD) == pytest.approx(48 / 66)
    assert echoes(LEAKED, [ROLL_TOLD], 0.6)
    assert not echoes(LEAKED, [ROLL_TOLD], 0.8)
    assert not echoes(NARRATION, [ROLL_TOLD], 0.6)


def test_a_placeholder_is_not_the_instructions_wording():
    filled_in = "the story of the night"
    assert echo_ratio(filled_in, "Tell {{the story of the night}} now.") == 0.0
    assert echo_ratio(filled_in, "Tell the story of the night now.") == 1.0


def test_case_punctuation_and_unicode_forms_are_one_word():
    assert echo_ratio("Hello, world! How are you?", "hello world how are you") == 1.0
    assert echo_ratio("CAFÉ CRÈME AU LAIT", "café crème au lait") == 1.0
    decomposed = unicodedata.normalize("NFD", "café crème au lait")
    assert decomposed != "café crème au lait"
    assert echo_ratio(decomposed, "café crème au lait") == 1.0
    assert echo_ratio("ｆｕｌｌ ｗｉｄｔｈ ｗｏｒｄｓ", "full width words") == 1.0


def test_an_apostrophe_keeps_a_word_whole_and_italics_markers_are_not_words():
    assert echo_ratio("don't you dare", "do n't you dare") == 0.0
    assert echo_ratio("she _whispers_ the old words", "she the old words") == 1.0


@pytest.mark.parametrize(
    "text, source",
    [
        ("two words", "two words and more"),  # under three words: no trigram
        ("", NARRATION),
        (NARRATION, ""),  # an empty source
        (NARRATION, "{{only}} {{placeholders}} {{here}}"),
        (NARRATION, "too short"),
    ],
)
def test_nothing_to_compare_is_zero(text, source):
    assert echo_ratio(text, source) == 0.0
    assert not echoes(text, [source], 0.0)


def test_each_source_is_compared_on_its_own():
    first = "one two three four five six"
    second = "seven eight nine ten eleven twelve"
    text = f"{first} {second}"
    assert echo_ratio(text, first) < 0.6 and echo_ratio(text, second) < 0.6
    assert not echoes(text, [first, second], 0.6)
    assert echoes(text, [first, second, text], 0.6)
    assert not echoes(text, [], 0.0)
