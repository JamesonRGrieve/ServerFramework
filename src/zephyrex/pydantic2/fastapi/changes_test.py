# SPDX-License-Identifier: AGPL-3.0-or-later
"""changes.py on its own: which managers get a feed, and what of a live
record it gives. The route itself is tested in endpoints/Changes_http_test."""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from zephyrex.extensions.billing.BLL_CostSummary import CostSummaryManager
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.logic.AbstractLogicManager.hooks import wrap_method_with_hooks
from zephyrex.logic.BLL_Auth.user import UserManager
from zephyrex.pydantic2.fastapi.changes import serialize_live, serves_changes


class _Secretive(BaseModel):
    id: str
    name: str
    api_key: Optional[str] = Field(None, exclude=True)


class _Network:
    class ResponsePlural(BaseModel):
        secretives: List[Dict[str, Any]]


def test_a_write_only_field_never_reaches_the_feed() -> None:
    """Even when the response model would pass it (a plain dict item), the
    write-only field is dropped by name."""
    shown = serialize_live(
        [{"id": "1", "name": "a", "api_key": "sk-live"}],
        manager=object(),
        network_model=_Network,
        target_model=_Secretive,
        resource_name_plural="secretives",
    )
    assert shown == [{"id": "1", "name": "a"}]


def test_a_manager_scoping_its_own_list_gets_no_feed() -> None:
    assert serves_changes(ConversationManager)
    assert not serves_changes(CostSummaryManager)
    assert not serves_changes(UserManager)
    assert not serves_changes(None)


def test_a_manager_answering_changes_itself_gets_the_feed() -> None:
    class _OwnFeed(CostSummaryManager):
        def changes(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
            raise NotImplementedError

    assert serves_changes(_OwnFeed)


def test_a_hook_wrapper_is_seen_through() -> None:
    """Hooks wrap a manager's methods (``wrap_method_with_hooks``): a wrapped
    inherited ``list`` is still the generic one, a wrapped own one is not.
    (sf-http-50: an identity check let CostSummary through.)"""

    class _Hooked(ConversationManager):
        pass

    setattr(_Hooked, "list", wrap_method_with_hooks(_Hooked, "list"))
    assert serves_changes(_Hooked)

    class _Scoped(ConversationManager):
        def list(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
            raise NotImplementedError

    setattr(_Scoped, "list", wrap_method_with_hooks(_Scoped, "list"))
    assert not serves_changes(_Scoped)
