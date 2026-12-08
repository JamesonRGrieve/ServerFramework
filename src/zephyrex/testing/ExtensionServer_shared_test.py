# SPDX-License-Identifier: AGPL-3.0-or-later
"""Each class of a module kept its own extension test server, and so its own
app, alive until the module ended (EP_Conversations_test: four)."""

from typing import Any, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.meta_logging.EXT_Meta_Logging import EXT_Meta_Logging

# Each class below records its server; whichever runs second checks that
# both got the same one (any class order).
_servers: List[Any] = []


def _record(server: Any) -> None:
    _servers.append(server)
    if len(_servers) == 2:
        assert _servers[1] is _servers[0], "two classes of a module, two servers"


class TestFirstClassOfAModule(ExtensionServerMixin):
    extension_class = EXT_Meta_Logging

    def test_shares_its_server(self, server: Any) -> None:
        _record(server)


class TestSecondClassOfAModule(ExtensionServerMixin):
    extension_class = EXT_Meta_Logging

    def test_shares_its_server(self, server: Any) -> None:
        _record(server)
