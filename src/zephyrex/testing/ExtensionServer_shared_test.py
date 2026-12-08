# SPDX-License-Identifier: AGPL-3.0-or-later
"""Each class of a module kept its own extension test server, and so its own
app, alive until the module ended (EP_Conversations_test: four)."""

from typing import Any, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.meta_logging.EXT_Meta_Logging import EXT_Meta_Logging

# Filled by the first class below and read by the second: both boot the same
# extensions in this module, so they get the same server.
_servers: List[Any] = []


class TestFirstClassOfAModule(ExtensionServerMixin):
    extension_class = EXT_Meta_Logging

    def test_boots_a_server(self, server: Any) -> None:
        _servers.append(server)


class TestSecondClassOfAModule(ExtensionServerMixin):
    extension_class = EXT_Meta_Logging

    def test_shares_the_first_classes_server(self, server: Any) -> None:
        assert len(_servers) == 1, "runs after the class above, in order"
        assert server is _servers[0]
