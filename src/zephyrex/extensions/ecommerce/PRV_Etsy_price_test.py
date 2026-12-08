# SPDX-License-Identifier: AGPL-3.0-or-later
"""A price sent to Etsy is a valid amount in whole cents, checked as a
decimal before it becomes the number Etsy's inventory takes: nonsense, a
negative, a non-finite value or a fraction of a cent is refused before
anything is written, and the listing's other offerings keep their prices
exactly."""

from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from zephyrex.extensions.ecommerce.PRV_Etsy import PRV_Etsy_ECommerce
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

INVENTORY = {
    "products": [
        {
            "sku": "MUG",
            "property_values": [],
            "offerings": [{"price": {"amount": 1250, "divisor": 100}, "quantity": 3}],
        },
        {
            "sku": "CUP",
            "property_values": [],
            "offerings": [{"price": {"amount": 799, "divisor": 100}, "quantity": 9}],
        },
    ],
}


@pytest.fixture
def sent(monkeypatch) -> List[Dict[str, Any]]:
    """What the provider PUTs to Etsy (nothing reaches the network)."""
    puts: List[Dict[str, Any]] = []

    async def listing_with(cls: Any, instance: Any, sku: str) -> int:
        return 42

    async def call(cls: Any, instance: Any, method: str, path: str, **kw: Any) -> Any:
        if method == "GET":
            return INVENTORY
        puts.append(kw["json"])
        return {}

    monkeypatch.setattr(PRV_Etsy_ECommerce, "_listing_with", classmethod(listing_with))
    monkeypatch.setattr(PRV_Etsy_ECommerce, "_call", classmethod(call))
    return puts


def _instance() -> Any:
    return MagicMock(spec=ProviderInstanceModel)


def _prices(put: Dict[str, Any]) -> Dict[str, Any]:
    return {p["sku"]: p["offerings"][0]["price"] for p in put["products"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "price, expected", [("19.99", 19.99), ("20", 20.0), ("0.5", 0.5), ("0", 0.0)]
)
async def test_a_price_in_cents_is_sent_and_the_rest_kept(
    sent, price: str, expected: float
) -> None:
    await PRV_Etsy_ECommerce.update_product(_instance(), "MUG", {"price": price})
    assert _prices(sent[0]) == {"MUG": expected, "CUP": 7.99}
    assert repr(_prices(sent[0])["MUG"]) == repr(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "price", ["abc", "", "-1", "NaN", "Infinity", "1.005", "19.999", True, [1]]
)
async def test_a_price_that_is_no_amount_in_cents_is_refused(sent, price) -> None:
    with pytest.raises(InvalidInputExternalError):
        await PRV_Etsy_ECommerce.update_product(_instance(), "MUG", {"price": price})
    assert sent == []


@pytest.mark.asyncio
async def test_a_stock_change_keeps_every_price(sent) -> None:
    await PRV_Etsy_ECommerce.set_inventory(_instance(), "CUP", 4)
    assert _prices(sent[0]) == {"MUG": 12.5, "CUP": 7.99}
    quantities = {p["sku"]: p["offerings"][0]["quantity"] for p in sent[0]["products"]}
    assert quantities == {"MUG": 3, "CUP": 4}
