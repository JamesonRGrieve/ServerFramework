# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every permission reference CostSummary declares leads somewhere.

A declared reference that resolves to no table grants nothing and only
makes every create look for a column that does not exist. A cost summary
is its tenant's: its access is CostSummaryManager's tenant filter on a
server-written, read-only model, so it inherits from no other row."""

from typing import Any, List

from zephyrex.database.StaticPermissions import referenced_class
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.billing.BLL_CostSummary import CostSummaryModel
from zephyrex.extensions.billing.EXT_Billing import EXT_Billing


def _declared(owner: Any) -> List[str]:
    return list(getattr(owner, "permission_references", None) or [])


class TestCostSummaryReferences(ExtensionServerMixin):
    extension_class = EXT_Billing

    def test_each_declared_reference_resolves_to_a_table(self, server: Any) -> None:
        registry = server.app.state.model_registry
        db = CostSummaryModel.DB(registry.DB.manager.Base)
        assert _declared(db) == _declared(CostSummaryModel)
        dangling = [
            name for name in _declared(db) if referenced_class(db, name) is None
        ]
        assert not dangling, (
            f"CostSummary declares permission references no table answers to: "
            f"{dangling}"
        )
