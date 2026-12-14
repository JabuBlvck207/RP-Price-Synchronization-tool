from types import SimpleNamespace

import pytest

from app.services.woocommerce import WooCommerceClient, WooCommerceSyncService


class StubWooCommerceClient:
    def __init__(self, product=None, products=None, variations=None):
        self.product = product
        self.products = products if products is not None else ([product] if product else [])
        self.variations = variations
        self.updated_prices = None
        self.updated_products = []
        self.updated_variation = None
        self.updated_variations = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def get_product_by_sku(self, sku):
        return self.product

    def get_products_by_sku(self, sku):
        return self.products

    def update_product_prices(self, product_id, **prices):
        self.updated_prices = (product_id, prices)
        self.updated_products.append((product_id, prices))

    def update_variation(self, parent_id, variation_id, data):
        self.updated_variation = (parent_id, variation_id, data)
        self.updated_variations.append((parent_id, variation_id, data))

    def get_variations(self, product_id):
        if self.variations is not None:
            return self.variations.get(product_id, [])
        return [{"id": 34, "sku": "VAR-1"}, {"id": 35, "sku": "VAR-2"}]


@pytest.mark.parametrize(
    ("product", "expected_update"),
    [
        ({"id": 12}, ("product", 12)),
        ({"id": 34, "parent_id": 12, "type": "variation"}, ("variation", 12, 34)),
    ],
)
def test_sync_clears_woocommerce_sale_price_when_supplier_has_none(
    product, expected_update
):
    client = StubWooCommerceClient(product)
    service = WooCommerceSyncService(config=None)
    match = SimpleNamespace(
        supplier_product=SimpleNamespace(
            sku="SKU-1",
            regular_price=19.95,
            sale_price=None,
        )
    )

    result = service._update_price(client, match)

    assert result.success is True
    if expected_update[0] == "product":
        assert client.updated_prices == (
            expected_update[1],
            {"regular_price": 19.95, "sale_price": ""},
        )
    else:
        assert client.updated_variation == (
            expected_update[1],
            expected_update[2],
            {"regular_price": "19.95", "sale_price": ""},
        )


def test_sync_automatically_updates_price_changed_matches(monkeypatch):
    client = StubWooCommerceClient({"id": 12})
    monkeypatch.setattr(
        "app.services.woocommerce.WooCommerceClient",
        lambda config: client,
    )
    match = SimpleNamespace(
        status="PRICE_CHANGED",
        requires_review=False,
        supplier_product=SimpleNamespace(
            sku="SKU-1",
            regular_price=19.95,
            sale_price=12.5,
        ),
    )
    service = WooCommerceSyncService(config=None)

    report = service.sync_from_reconciliation(
        job_id="SYNC-TEST",
        matches=[match],
        new_products=[],
        discontinued=[],
    )

    assert report.prices_updated == 1
    assert client.updated_prices == (
        12,
        {"regular_price": 19.95, "sale_price": 12.5},
    )


def test_sync_parent_product_updates_all_variations(monkeypatch):
    client = StubWooCommerceClient({"id": 12, "type": "variable"})
    monkeypatch.setattr(
        "app.services.woocommerce.WooCommerceClient",
        lambda config: client,
    )
    service = WooCommerceSyncService(config=None)
    match = SimpleNamespace(
        status="PRICE_CHANGED",
        requires_review=False,
        supplier_product=SimpleNamespace(
            sku="PARENT-1",
            regular_price=19.95,
            sale_price=None,
        )
    )

    report = service.sync_from_reconciliation(
        job_id="SYNC-PARENT",
        matches=[match],
        new_products=[],
        discontinued=[],
    )

    assert report.prices_updated == 2
    assert report.errors == 0
    assert client.updated_variations == [
        (12, 34, {"regular_price": "19.95", "sale_price": ""}),
        (12, 35, {"regular_price": "19.95", "sale_price": ""}),
    ]
    assert report.actions[0].detail["products_updated"] == 2


def test_sync_updates_duplicate_sku_products_and_suffix_variations(monkeypatch):
    client = StubWooCommerceClient(
        products=[
            {"id": 12, "sku": "55M-Y-7", "type": "variable"},
            {"id": 13, "sku": "55M-Y-7", "type": "simple"},
        ],
        variations={
            12: [
                {"id": 34, "sku": "55M-Y-7-7"},
                {"id": 35, "sku": "55M-Y-7-8"},
            ]
        },
    )
    monkeypatch.setattr(
        "app.services.woocommerce.WooCommerceClient",
        lambda config: client,
    )
    match = SimpleNamespace(
        status="PRICE_CHANGED",
        requires_review=False,
        supplier_product=SimpleNamespace(
            sku="55M-Y-7",
            regular_price=19.95,
            sale_price=None,
        ),
    )

    report = WooCommerceSyncService(config=None).sync_from_reconciliation(
        job_id="SYNC-DUPLICATE-SKU",
        matches=[match],
        new_products=[],
        discontinued=[],
    )

    assert report.prices_updated == 3
    assert report.errors == 0
    assert client.updated_variations == [
        (12, 34, {"regular_price": "19.95", "sale_price": ""}),
        (12, 35, {"regular_price": "19.95", "sale_price": ""}),
    ]
    assert client.updated_products == [
        (13, {"regular_price": 19.95, "sale_price": ""})
    ]


def test_duplicate_match_results_update_each_exact_sku_product_once(monkeypatch):
    client = StubWooCommerceClient(
        products=[
            {"id": 12, "sku": "SKU-1", "type": "simple"},
            {"id": 13, "sku": "SKU-1", "type": "simple"},
        ]
    )
    monkeypatch.setattr(
        "app.services.woocommerce.WooCommerceClient",
        lambda config: client,
    )
    supplier = SimpleNamespace(sku="SKU-1", regular_price=19.95, sale_price=None)
    matches = [
        SimpleNamespace(status="PRICE_CHANGED", requires_review=False, supplier_product=supplier),
        SimpleNamespace(status="PRICE_CHANGED", requires_review=False, supplier_product=supplier),
    ]

    report = WooCommerceSyncService(config=None).sync_from_reconciliation(
        job_id="SYNC-DUPLICATE-MATCHES",
        matches=matches,
        new_products=[],
        discontinued=[],
    )

    assert report.prices_updated == 2
    assert len(report.actions) == 1
    assert [product_id for product_id, _ in client.updated_products] == [12, 13]


def test_get_variations_reads_all_pages():
    class PagedClient:
        def __init__(self):
            self.pages = []

        def _request(self, method, path, *, params):
            self.pages.append(params["page"])
            if params["page"] == 1:
                return [{"id": item} for item in range(100)]
            return [{"id": 100}]

    client = PagedClient()
    variations = WooCommerceClient.get_variations(client, 12)

    assert len(variations) == 101
    assert client.pages == [1, 2]


def test_get_products_by_sku_reads_all_exact_matches_across_pages():
    class PagedClient:
        def __init__(self):
            self.pages = []

        def _request(self, method, path, *, params):
            self.pages.append(params["page"])
            if params["page"] == 1:
                return [
                    {"id": item, "sku": "55M-Y-7"}
                    for item in range(100)
                ] + [{"id": 101, "sku": "55M-Y-70"}]
            return [{"id": 102, "sku": "55m-y-7"}]

    client = PagedClient()

    products = WooCommerceClient.get_products_by_sku(client, "55M-Y-7")

    assert [product["id"] for product in products] == [*range(100), 102]
    assert client.pages == [1, 2]
