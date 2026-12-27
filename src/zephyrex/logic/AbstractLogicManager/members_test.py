# SPDX-License-Identifier: AGPL-3.0-or-later
"""Extensions add methods and properties to managers (SFO #21)."""

from typing import ClassVar

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    ExtensionRegistry,
)
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.logic.AbstractLogicManager.members import (
    ManagerMemberConflict,
    declared_members,
    extension_members,
    install_extension_members,
    manager_member,
    remove_extension_members,
)
from zephyrex.logic.BLL_Auth.user import UserManager


class Target:
    def __init__(self, value: int) -> None:
        self.value = value

    def own(self) -> str:
        return "own"


def _doubled(target: Target) -> int:
    return target.value * 2


def _is_big(target: Target) -> bool:
    return target.value > 10


def _three_times(target: Target) -> int:
    return target.value * 3


class Adds(AbstractStaticExtension):
    name: ClassVar[str] = "sfo21_adds"
    description: ClassVar[str] = "adds to Target"
    version: ClassVar[str] = "0.0.1"
    dependencies: ClassVar[Dependencies] = Dependencies([])

    doubled = manager_member(Target)(_doubled)
    is_big = manager_member(Target)(property(_is_big))
    three_times = manager_member(Target, name="tripled")(_three_times)


@pytest.fixture
def installed():
    install_extension_members(Adds.name, Adds)
    try:
        yield
    finally:
        remove_extension_members(Adds.name)


def test_the_declared_members_are_found_in_order():
    assert [m.name for m in declared_members(Adds)] == [
        "doubled",
        "is_big",
        "tripled",
    ]


def test_an_instance_reaches_an_added_method_and_property(installed):
    target = Target(7)
    assert target.doubled() == 14
    assert target.tripled() == 21
    assert target.is_big is False
    assert Target(11).is_big is True
    assert target.own() == "own"


def test_an_added_member_is_a_plain_class_attribute(installed):
    """No lookup hook: the member is reached as the class's own are."""
    assert "doubled" in vars(Target) and "is_big" in vars(Target)
    assert isinstance(vars(Target)["is_big"], property)
    assert extension_members(Target) == {
        "doubled": Adds.name,
        "is_big": Adds.name,
        "tripled": Adds.name,
    }


def test_installing_again_changes_nothing(installed):
    install_extension_members(Adds.name, Adds)
    assert Target(2).doubled() == 4


def test_removing_takes_the_members_off():
    install_extension_members(Adds.name, Adds)
    remove_extension_members(Adds.name)
    assert not hasattr(Target, "doubled") and not hasattr(Target, "is_big")
    assert extension_members(Target) == {}


def test_a_name_the_class_answers_is_refused_and_nothing_is_set():
    class Shadows(AbstractStaticExtension):
        name: ClassVar[str] = "sfo21_shadows"

        @manager_member(Target)
        def fresh(self) -> str:
            return "fresh"

        @manager_member(Target)
        def own(self) -> str:
            return "replaced"

    with pytest.raises(ManagerMemberConflict, match="the class itself"):
        install_extension_members(Shadows.name, Shadows)
    assert Target(1).own() == "own"
    assert not hasattr(Target, "fresh")


def test_a_name_another_extension_added_is_refused(installed):
    class Also(AbstractStaticExtension):
        name: ClassVar[str] = "sfo21_also"

        @manager_member(Target)
        def doubled(self) -> int:
            return 0

    with pytest.raises(ManagerMemberConflict, match="'sfo21_adds'"):
        install_extension_members(Also.name, Also)
    assert Target(3).doubled() == 6


def test_only_functions_and_properties_are_members():
    with pytest.raises(TypeError):
        manager_member(Target)(42)


def test_the_registry_adds_an_extensions_members_to_a_core_manager():
    """Integration: registering the extension is all it takes."""

    class Greets(AbstractStaticExtension):
        name: ClassVar[str] = "sfo21_greets"
        description: ClassVar[str] = "adds to UserManager"
        version: ClassVar[str] = "0.0.1"
        dependencies: ClassVar[Dependencies] = Dependencies([])

        @manager_member(UserManager)
        def sfo21_greeting(self) -> str:
            return f"hello {type(self).__name__}"

    registry = ExtensionRegistry("")
    try:
        registry.register_extension(Greets)
        assert "sfo21_greets" in registry.loaded_extensions
        manager = UserManager.__new__(UserManager)
        assert manager.sfo21_greeting() == "hello UserManager"
    finally:
        remove_extension_members(Greets.name)
    assert not hasattr(UserManager, "sfo21_greeting")


def test_a_conflict_leaves_the_extension_unregistered():
    class Clashes(AbstractStaticExtension):
        name: ClassVar[str] = "sfo21_clashes"
        description: ClassVar[str] = "clashes with UserManager.create"
        version: ClassVar[str] = "0.0.1"
        dependencies: ClassVar[Dependencies] = Dependencies([])

        @manager_member(UserManager)
        def create(self) -> None:
            return None

    registry = ExtensionRegistry("")
    with pytest.raises(ManagerMemberConflict):
        registry.register_extension(Clashes)
    assert "sfo21_clashes" not in registry.loaded_extensions
