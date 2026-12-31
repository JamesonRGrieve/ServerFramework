# SPDX-License-Identifier: AGPL-3.0-or-later
"""E-commerce: checks on amounts, limits and changes; the local mirror
(upserted by store and platform id, owned like the store, read-only over
the API); the sales report; the sync and report routes, which a user
reaches only for stores they can see; and Shopify's answers (as its API
documents them) read into the shared shapes."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ecommerce.BLL_ECommerce import (
    StoreOrderManager,
    mirror,
    sales_report,
)
from zephyrex.extensions.ecommerce.EXT_ECommerce import (
    EXT_ECommerce,
    checked_changes,
    checked_money,
    item,
    money,
    order,
)
from zephyrex.extensions.ecommerce.PRV_Shopify import (
    PRV_Shopify_ECommerce,
    gid,
    shopify_order,
    shopify_status,
)
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    RotationProviderInstanceManager,
)
from zephyrex.testing.AbilityProbes import assert_abilities_flat
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

PLACED = datetime.now(UTC) - timedelta(days=2)


def auth(user) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestChecks:
    @pytest.mark.parametrize(
        "value, text",
        [("19.90", "19.9"), (12, "12"), ("0.10", "0.1"), (None, None), ("x", None)],
    )
    def test_money(self, value, text):
        assert money(value) == text

    def test_checked_money_and_changes(self):
        assert checked_money("5.50", "price") == "5.5"
        with pytest.raises(InvalidInputExternalError):
            checked_money("-1", "price")
        assert checked_changes({"price": "10.00"}) == {"price": "10"}
        for bad in ({}, {"stock": 3}, {"price": "abc"}):
            with pytest.raises(InvalidInputExternalError):
                checked_changes(bad)

    def test_an_unknown_status_is_other(self):
        assert order("1", status="teleported")["status"] == "other"


class TestShopify:
    NODE = {
        "id": "gid://shopify/Order/5551234",
        "name": "#1001",
        "createdAt": "2026-10-01T09:30:00Z",
        "cancelledAt": None,
        "email": "ada@example.com",
        "displayFinancialStatus": "PAID",
        "displayFulfillmentStatus": "UNFULFILLED",
        "customer": {"displayName": "Ada Lovelace"},
        "totalPriceSet": {"shopMoney": {"amount": "42.50", "currencyCode": "CAD"}},
        "shippingAddress": {"city": "Toronto", "countryCodeV2": "CA"},
        "lineItems": {
            "nodes": [
                {
                    "sku": "MUG-1",
                    "title": "Mug",
                    "quantity": 2,
                    "originalUnitPriceSet": {"shopMoney": {"amount": "21.25"}},
                }
            ]
        },
    }

    def test_an_order(self):
        assert shopify_order(self.NODE) == {
            "platform_order_id": "5551234",
            "order_number": "#1001",
            "status": "processing",
            "customer_name": "Ada Lovelace",
            "customer_email": "ada@example.com",
            "total": "42.5",
            "currency": "CAD",
            "order_date": "2026-10-01T09:30:00Z",
            "shipping_address": {"city": "Toronto", "countryCodeV2": "CA"},
            "line_items": [item("MUG-1", "Mug", 2, "21.25")],
        }

    @pytest.mark.parametrize(
        "changes, status",
        [
            ({"cancelledAt": "2026-10-02T00:00:00Z"}, "cancelled"),
            ({"displayFinancialStatus": "REFUNDED"}, "refunded"),
            ({"displayFulfillmentStatus": "FULFILLED"}, "shipped"),
            ({"displayFinancialStatus": "PENDING"}, "pending"),
        ],
    )
    def test_statuses(self, changes, status):
        assert shopify_status({**self.NODE, **changes}) == status

    def test_ids(self):
        assert gid("Order", "123") == "gid://shopify/Order/123"
        assert gid("Order", "gid://shopify/Order/9") == "gid://shopify/Order/9"
        with pytest.raises(InvalidInputExternalError):
            gid("Order", "../admin")

    @pytest.mark.parametrize(
        "domain",
        ["evil.example.com", "shop.myshopify.com.evil.io", "a/b.myshopify.com"],
    )
    def test_only_a_myshopify_domain_is_called(self, provider_instance, domain):
        instance = provider_instance(
            PRV_Shopify_ECommerce, api_key="token", settings={"shop_domain": domain}
        )
        with pytest.raises(InvalidInputExternalError):
            PRV_Shopify_ECommerce._endpoint(instance)


class TestMirror(ExtensionServerMixin):
    extension_class = EXT_ECommerce

    @pytest.fixture
    def store(self, server, admin_a) -> Dict[str, Any]:
        return self._new_store(server, admin_a, f"shop-{uuid.uuid4().hex}")

    @staticmethod
    def _new_store(server, user, name: str) -> Dict[str, Any]:
        providers = server.get("/v1/provider", headers=auth(user)).json()["providers"]
        shopify = next(p for p in providers if p["name"] == "shopify")
        response = server.post(
            "/v1/provider/instance",
            json={
                "provider_instance": {
                    "name": name,
                    "provider_id": shopify["id"],
                }
            },
            headers=auth(user),
        )
        assert response.status_code == 201, response.text
        created: Dict[str, Any] = response.json()["provider_instance"]
        return created

    def _orders(self, total: str = "40", status: str = "processing"):
        return [
            order(
                "1001",
                status=status,
                total=total,
                currency="CAD",
                order_date=PLACED.isoformat(),
                line_items=[item("MUG-1", "Mug", 2, "20")],
            ),
            order(
                "1002",
                status="cancelled",
                total="99",
                currency="CAD",
                order_date=PLACED.isoformat(),
                line_items=[item("HAT-1", "Hat", 1, "99")],
            ),
        ]

    def test_records_are_upserted_and_owned_like_the_store(
        self, server, admin_a, admin_b, store
    ):
        registry = server.app.state.model_registry
        mirror(registry, store["id"], "order", self._orders())
        mirror(
            registry, store["id"], "order", self._orders(total="45", status="shipped")
        )

        mine = server.get("/v1/store_order", headers=auth(admin_a)).json()[
            "store_orders"
        ]
        ours = [row for row in mine if row["provider_instance_id"] == store["id"]]
        assert sorted(row["platform_order_id"] for row in ours) == ["1001", "1002"]
        first = next(row for row in ours if row["platform_order_id"] == "1001")
        assert first["total"] == "45" and first["status"] == "shipped"
        assert first["provider"] == "shopify"

        theirs = server.get("/v1/store_order", headers=auth(admin_b)).json()
        assert not [
            row
            for row in theirs["store_orders"]
            if row["provider_instance_id"] == store["id"]
        ]

    def test_the_report(self, server, admin_a, store):
        registry = server.app.state.model_registry
        mirror(registry, store["id"], "order", self._orders())
        response = server.get(
            "/v1/store_order/report",
            params={"days": 7, "provider_instance_id": store["id"]},
            headers=auth(admin_a),
        )
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["revenue"] == {"CAD": "40"}
        assert report["by_status"]["cancelled"] == 1
        assert report["top_skus"][0] == {"sku": "MUG-1", "quantity": 2}

    def test_the_report_reads_only_ones_own_stores(self, server, store):
        """A report adds up every order of the requester's, so it is asked
        by someone with none, while others' stores fill up."""
        registry = server.app.state.model_registry
        mirror(registry, store["id"], "order", self._orders())
        user = create_user(server)

        def probe(context: ProbeContext) -> Any:
            report = context.server.get(
                "/v1/store_order/report", params={"days": 7}, headers=context.headers
            )
            assert report.json()["orders"] == 0, report.text
            return report

        key = "StoreOrderManager.report_route"
        routes = [r for r in iter_custom_routes(server.app) if r.key == key]
        assert len(routes) == 1
        database = registry.database_manager
        assert_probes_flat(
            routes,
            {key: probe},
            ProbeContext(
                server=server, user=user, team=None, entity=None, headers=auth(user)
            ),
            database.engine,
            extension_tables(database.Base.metadata, "ecommerce"),
        )

    async def test_the_report_ability_reads_only_ones_own_stores(self, server, store):
        registry = server.app.state.model_registry
        mirror(registry, store["id"], "order", self._orders())
        nobody = create_user(server).id
        assert (await EXT_ECommerce.sales_report(nobody))["orders"] == 0
        database = registry.database_manager
        await assert_abilities_flat(
            {"ecommerce.sales_report": lambda: EXT_ECommerce.sales_report(nobody)},
            database.engine,
            extension_tables(database.Base.metadata, "ecommerce"),
        )

    @pytest.fixture
    def platform(self, monkeypatch) -> None:
        """Every Shopify store answers with the same two orders, and has no
        products or returns."""

        async def orders(instance: Any, since: datetime, limit: int) -> Any:
            return self._orders()

        async def none(instance: Any, *args: Any) -> Any:
            return []

        monkeypatch.setattr(PRV_Shopify_ECommerce, "orders", staticmethod(orders))
        monkeypatch.setattr(PRV_Shopify_ECommerce, "products", staticmethod(none))
        monkeypatch.setattr(PRV_Shopify_ECommerce, "returns", staticmethod(none))

    @staticmethod
    def _in_rotation(registry, store: Dict[str, Any]) -> None:
        """Link the store to the extension's rotation, as a boot's seed does."""
        rotation = EXT_ECommerce.root
        assert rotation is not None
        RotationProviderInstanceManager(
            model_registry=registry, requester_id=env("ROOT_ID")
        ).create(rotation_id=rotation.target_id, provider_instance_id=store["id"])

    @staticmethod
    def _sync(server, user, store: Dict[str, Any]) -> Any:
        synced = server.post(
            "/v1/store_order/sync",
            json={"provider_instance_id": store["id"], "days": 7},
            headers=auth(user),
        )
        assert synced.status_code == 200, synced.text
        assert synced.json()["synced"] == {"order": 2, "product": 0, "return": 0}
        return synced

    def test_a_sync_reads_only_its_own_store(self, server, admin_a, store, platform):
        """However many stores there are, and orders in them."""
        registry = server.app.state.model_registry
        self._in_rotation(registry, store)
        other = self._new_store(server, create_user(server), f"o-{uuid.uuid4().hex}")
        mirror(registry, other["id"], "order", self._orders())
        key = "StoreOrderManager.sync_route"
        routes = [r for r in iter_custom_routes(server.app) if r.key == key]
        assert len(routes) == 1
        database = registry.database_manager
        metadata = database.Base.metadata
        assert_probes_flat(
            routes,
            {key: lambda context: self._sync(server, admin_a, store)},
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=None,
                headers=auth(admin_a),
            ),
            database.engine,
            [
                metadata.tables["provider_instances"],
                *extension_tables(metadata, "ecommerce"),
            ],
        )

    def test_a_store_is_looked_up_by_id_then_by_name(
        self, server, admin_a, admin_b, platform
    ):
        """The other store is the older one: stores are listed oldest first."""
        registry = server.app.state.model_registry
        other = self._new_store(server, admin_b, f"shop-{uuid.uuid4().hex}")
        store = self._new_store(server, admin_a, f"shop-{uuid.uuid4().hex}")
        ProviderInstanceManager(
            model_registry=registry, requester_id=admin_b.id
        ).update(other["id"], name=store["id"])
        self._in_rotation(registry, store)
        self._sync(server, admin_a, store)
        assert set(self._store_orders(registry, admin_a, store)[0]) == {"1001", "1002"}
        assert self._store_orders(registry, admin_b, other) == ({}, 0)
        assert EXT_ECommerce.instance_id(store["id"]) == store["id"]
        assert EXT_ECommerce.instance_id(store["name"]) == store["id"]

    def test_a_store_that_is_not_there_is_refused(self, server):
        with pytest.raises(InvalidInputExternalError, match="no store"):
            EXT_ECommerce.instance_id(str(uuid.uuid4()))

    def test_another_user_cannot_sync_the_store(self, server, admin_b, store):
        response = server.post(
            "/v1/store_order/sync",
            json={"provider_instance_id": store["id"], "days": 7},
            headers=auth(admin_b),
        )
        assert response.status_code == 404, response.text

    def test_the_mirror_is_read_only_over_the_api(self, server, admin_a):
        paths = server.app.openapi()["paths"]
        writes = {
            (method, path)
            for path, operations in paths.items()
            if path.startswith("/v1/store_")
            for method in operations
            if method != "get"
        }
        assert writes == {
            ("post", "/v1/store_order/search"),
            ("post", "/v1/store_order/sync"),
            ("post", "/v1/store_product/search"),
            ("post", "/v1/store_return/search"),
        }

    def _store_orders(self, registry, user, store):
        rows = StoreOrderManager(model_registry=registry, requester_id=user.id).list(
            provider_instance_id=store["id"]
        )
        return {row.platform_order_id: row for row in rows}, len(rows)

    @staticmethod
    def _numbered(ids, total="10", status="processing"):
        return [
            order(
                platform_id,
                status=status,
                total=total,
                currency="CAD",
                order_date=PLACED.isoformat(),
            )
            for platform_id in ids
        ]

    @pytest.fixture
    def lookups(self, monkeypatch):
        """How many times the mirror reads the store's rows."""
        calls = []
        original = StoreOrderManager.list

        def counted(manager, *args, **kwargs):
            calls.append(kwargs)
            return original(manager, *args, **kwargs)

        monkeypatch.setattr(StoreOrderManager, "list", counted)
        return calls

    def test_a_batch_is_looked_up_in_one_read(self, server, admin_a, store, lookups):
        registry = server.app.state.model_registry
        ids = [f"20{n:02d}" for n in range(8)]
        mirror(registry, store["id"], "order", self._numbered(ids))
        assert len(lookups) == 1
        lookups.clear()
        mirror(registry, store["id"], "order", self._numbered(ids, total="11"))
        assert len(lookups) == 1
        rows, count = self._store_orders(registry, admin_a, store)
        assert count == len(ids)
        assert {str(row.total) for row in rows.values()} == {"11"}

    def test_a_batch_past_the_lookup_size_still_finds_every_row(
        self, server, admin_a, store, lookups, monkeypatch
    ):
        from zephyrex.extensions.ecommerce import BLL_ECommerce

        monkeypatch.setattr(BLL_ECommerce, "MIRROR_LOOKUP_BATCH", 2)
        registry = server.app.state.model_registry
        ids = [f"30{n:02d}" for n in range(5)]
        mirror(registry, store["id"], "order", self._numbered(ids))
        lookups.clear()
        mirror(registry, store["id"], "order", self._numbered(ids, status="shipped"))
        assert len(lookups) == 3
        rows, count = self._store_orders(registry, admin_a, store)
        assert count == len(ids)
        assert {row.status for row in rows.values()} == {"shipped"}

    def test_an_id_twice_in_one_batch_is_one_row_with_the_last_values(
        self, server, admin_a, store
    ):
        registry = server.app.state.model_registry
        batch = self._numbered(["4001"], total="1") + self._numbered(
            ["4001"], total="2", status="shipped"
        )
        assert mirror(registry, store["id"], "order", batch) == 2
        rows, count = self._store_orders(registry, admin_a, store)
        assert count == 1
        assert str(rows["4001"].total) == "2" and rows["4001"].status == "shipped"

    def test_an_empty_batch_writes_and_reads_nothing(self, server, store, lookups):
        registry = server.app.state.model_registry
        assert mirror(registry, store["id"], "order", []) == 0
        assert lookups == []

    def test_sales_report_counts_only_what_was_sold(self, server, admin_a, store):
        registry = server.app.state.model_registry
        mirror(registry, store["id"], "order", self._orders())
        manager = StoreOrderManager(model_registry=registry, requester_id=admin_a.id)
        report = sales_report(manager, PLACED - timedelta(days=1), store["id"])
        assert report["orders"] == 2 and report["revenue"] == {"CAD": "40"}

    def test_sales_report_reads_in_pages_and_adds_up_the_same(
        self, server, admin_a, store, monkeypatch
    ):
        """The report reads orders a page at a time (never every order at
        once) and its sums come out the same as one big read."""
        from zephyrex.extensions.ecommerce import BLL_ECommerce

        registry = server.app.state.model_registry
        batch = [
            order(
                f"P{uuid.uuid4().hex[:8]}",
                status="cancelled" if index == 3 else "processing",
                total=f"{index + 1}.25",
                currency="CAD" if index % 2 else "USD",
                order_date=PLACED.isoformat(),
                line_items=[item(f"SKU-{index % 3}", "Thing", index + 1, "1")],
            )
            for index in range(7)
        ]
        mirror(registry, store["id"], "order", batch)
        manager = StoreOrderManager(model_registry=registry, requester_id=admin_a.id)
        since = PLACED - timedelta(days=1)
        whole = sales_report(manager, since, store["id"])

        reads = []
        real = manager.search

        def paged(**kwargs):
            reads.append(kwargs.get("limit"))
            return real(**kwargs)

        monkeypatch.setattr(manager, "search", paged)
        monkeypatch.setattr(BLL_ECommerce, "SALES_REPORT_PAGE", 3)
        assert sales_report(manager, since, store["id"]) == whole
        assert reads and set(reads) == {3}
        assert len(reads) == whole["orders"] // 3 + 1
