# SPDX-License-Identifier: AGPL-3.0-or-later
"""lib/OrderedSet keeps what the two registries took from ``ordered_set``
(2026-12-08): the order each member was first added in, through add,
membership, iteration, reversed, copy, discard and clear. The expected
values are ``ordered_set.OrderedSet``'s for the same operations."""

from zephyrex.lib.OrderedSet import OrderedSet


def test_iteration_follows_first_insertion():
    members = OrderedSet[str]()
    for name in ["auth", "database", "auth", "email", "database", "billing"]:
        members.add(name)
    assert list(members) == ["auth", "database", "email", "billing"]
    assert list(reversed(members)) == ["billing", "email", "database", "auth"]
    assert len(members) == 4


def test_membership_and_removal():
    members = OrderedSet(["a", "b", "c"])
    assert "b" in members and "z" not in members
    members.discard("b")
    members.discard("z")
    assert list(members) == ["a", "c"]
    members.add("b")
    assert list(members) == ["a", "c", "b"]
    members.clear()
    assert list(members) == [] and len(members) == 0


def test_a_copy_keeps_the_order_and_is_independent():
    members = OrderedSet([3, 1, 2])
    copied = members.copy()
    copied.add(0)
    assert list(copied) == [3, 1, 2, 0]
    assert list(members) == [3, 1, 2]
    assert type(copied) is OrderedSet


def test_set_comparisons_ignore_order():
    assert OrderedSet([1, 2]) == OrderedSet([2, 1])
    assert OrderedSet([1, 2]) == {1, 2}
    assert OrderedSet([1]) <= {1, 2}


def test_a_subclass_overriding_iteration_is_honoured():
    """registry_test counts iterations through a subclass's ``__iter__``;
    membership and add must not iterate."""
    seen = {"n": 0}

    class Counting(OrderedSet[int]):
        def __iter__(self):
            seen["n"] += 1
            return super().__iter__()

    members = Counting()
    for i in range(50):
        members.add(i)
        assert i in members
    assert seen["n"] == 0
    assert list(members)[:3] == [0, 1, 2] and seen["n"] == 1


def test_both_registries_hold_one():
    """ExtensionRegistry's is checked in AbstractExtensionProvider_test."""
    from zephyrex.pydantic2.registry import ModelRegistry

    assert isinstance(ModelRegistry().bound_models, OrderedSet)
