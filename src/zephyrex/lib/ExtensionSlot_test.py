# SPDX-License-Identifier: AGPL-3.0-or-later
"""ExtensionSlot answers its default without a provider and passes a
provider's refusal through; ExtensionSlots answers each provider in
registration order and skips one that fails."""

from typing import Any, List

import pytest

from zephyrex.lib.ExtensionSlot import ExtensionSlot, ExtensionSlots


def test_an_empty_slot_answers_the_default() -> None:
    slot: ExtensionSlot[[str], int] = ExtensionSlot("count")
    assert not slot
    assert slot.provider is None
    assert slot.call_or(7, "anything") == 7


def test_a_registered_provider_answers_and_a_later_one_replaces_it() -> None:
    slot: ExtensionSlot[[str], int] = ExtensionSlot("count")
    slot.register(len)
    assert slot and slot.call_or(0, "four") == 4
    slot.register(lambda text: -1)
    assert slot.call_or(0, "four") == -1
    slot.clear()
    assert slot.call_or(0, "four") == 0


def test_a_providers_refusal_is_the_answer() -> None:
    slot: ExtensionSlot[[], None] = ExtensionSlot("guard")

    def refuse() -> None:
        raise PermissionError("locked out")

    slot.register(refuse)
    with pytest.raises(PermissionError):
        slot.call_or(None)


def test_providers_answer_in_registration_order_and_a_failure_is_skipped() -> None:
    slots: ExtensionSlots[[int], Any] = ExtensionSlots("methods")
    slots.register("double", lambda n: n * 2)

    def broken(n: int) -> Any:
        raise RuntimeError("down")

    slots.register("broken", broken)
    slots.register("text", str)
    assert list(slots.each(3)) == [("double", 6), ("text", "3")]


def test_re_registering_a_name_keeps_its_place() -> None:
    slots: ExtensionSlots[[], str] = ExtensionSlots("order")
    slots.register("a", lambda: "a1")
    slots.register("b", lambda: "b")
    slots.register("a", lambda: "a2")
    assert slots.names() == ("a", "b")
    answers: List[Any] = list(slots.each())
    assert answers == [("a", "a2"), ("b", "b")]
    slots.unregister("a")
    assert len(slots) == 1
