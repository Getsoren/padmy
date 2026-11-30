from contextlib import AbstractContextManager, nullcontext

import pytest

from padmy.db import FKConstraint
from padmy.fk_diamonds import FKDiamond, find_fk_diamonds, parse_ignore


def _fk(name: str, table: str, cols: list[str], target: str, refs: list[str] | None = None) -> FKConstraint:
    return FKConstraint(
        column_names=cols,
        constraint_name=name,
        foreign_schema="s",
        foreign_table=target,
        foreign_column_names=refs or ["id"] * len(cols),
        table=table,
        schema="s",
    )


_BASE = [
    _fk("items_article_fkey", "items", ["article_id"], "articles"),
    _fk("lines_article_fkey", "lines", ["article_id"], "articles"),
    _fk("lines_grid_fkey", "lines", ["grid_id"], "grids"),
]


_ORDER_PATHS = [
    _fk("order_lines_invoice_fkey", "order_lines", ["invoice_id"], "invoices"),
    _fk("order_lines_shipment_fkey", "order_lines", ["shipment_id"], "shipments"),
    _fk("invoices_order_fkey", "invoices", ["order_id"], "orders"),
    _fk("shipments_order_fkey", "shipments", ["order_id"], "orders"),
]
_LINE_COPIES = [
    _fk("order_lines_invoice_order_fkey", "order_lines", ["invoice_id", "order_id"], "invoices", ["id", "order_id"]),
    _fk("order_lines_shipment_order_fkey", "order_lines", ["shipment_id", "order_id"], "shipments", ["id", "order_id"]),
]
_ORDER_PAIR = FKDiamond(
    "s.order_lines",
    "s.orders",
    ("order_lines_invoice_fkey", "invoices_order_fkey"),
    ("order_lines_shipment_fkey", "shipments_order_fkey"),
)


@pytest.mark.parametrize(
    "fks, expected",
    [
        pytest.param(
            [
                *_BASE,
                _fk("prices_item_fkey", "prices", ["item_id"], "items"),
                _fk("prices_line_fkey", "prices", ["line_id"], "lines"),
            ],
            [
                FKDiamond(
                    "s.prices",
                    "s.articles",
                    ("prices_item_fkey", "items_article_fkey"),
                    ("prices_line_fkey", "lines_article_fkey"),
                )
            ],
            id="stored price line can point to another article",
        ),
        pytest.param(
            [
                *_BASE,
                _fk("prices_item_fkey", "prices", ["item_id", "article_id"], "items"),
                _fk("prices_line_fkey", "prices", ["line_id", "article_id"], "lines"),
            ],
            [],
            id="shared column pins both paths",
        ),
        pytest.param(
            [
                *_BASE,
                _fk("prices_item_fkey", "prices", ["item_id"], "items"),
                _fk("prices_line_fkey", "prices", ["line_id"], "lines"),
                _fk("prices_line_item_fkey", "prices", ["line_id", "item_id"], "lines"),
            ],
            [],
            id="constraint into a first table holding a column of each pins both paths",
        ),
        pytest.param(
            [
                *_BASE,
                _fk("prices_item_fkey", "prices", ["item_id", "tenant_id"], "items"),
                _fk("prices_line_fkey", "prices", ["line_id"], "lines"),
                _fk("prices_line_tenant_fkey", "prices", ["line_id", "tenant_id"], "line_tenants"),
            ],
            [
                FKDiamond(
                    "s.prices",
                    "s.articles",
                    ("prices_item_fkey", "items_article_fkey"),
                    ("prices_line_fkey", "lines_article_fkey"),
                )
            ],
            id="a chain through tenant_id does not pin the paths",
        ),
        pytest.param(
            [
                *_BASE,
                _fk("prices_item_fkey", "prices", ["item_id"], "items"),
                _fk("prices_option_fkey", "prices", ["option_id"], "options"),
            ],
            [],
            id="paths that never meet",
        ),
        pytest.param(
            [_fk("a_parent_fkey", "a", ["parent_id"], "a"), _fk("a_b_fkey", "a", ["b_id"], "b")],
            [],
            id="self reference skipped",
        ),
        pytest.param(
            [
                _fk("order_lines_invoice_fkey", "order_lines", ["invoice_id"], "invoices"),
                _fk("order_lines_shipment_fkey", "order_lines", ["shipment_id"], "shipments"),
                _fk("invoices_order_fkey", "invoices", ["order_id"], "orders"),
                _fk("shipments_order_fkey", "shipments", ["order_id"], "orders"),
                _fk("orders_customer_fkey", "orders", ["customer_id"], "customers"),
            ],
            [
                FKDiamond(
                    "s.order_lines",
                    "s.orders",
                    ("order_lines_invoice_fkey", "invoices_order_fkey"),
                    ("order_lines_shipment_fkey", "shipments_order_fkey"),
                )
            ],
            id="only the first meeting point",
        ),
    ],
)
def test_find_fk_diamonds(fks: list[FKConstraint], expected: list[FKDiamond]) -> None:
    assert find_fk_diamonds(fks) == expected


@pytest.mark.parametrize(
    "fks, not_null, expected",
    [
        pytest.param(
            [*_ORDER_PATHS, *_LINE_COPIES],
            {"s.order_lines": {"order_id"}},
            [],
            id="a NOT NULL column copied into a constraint on each side pins both paths",
        ),
        pytest.param(
            [*_ORDER_PATHS, *_LINE_COPIES],
            {},
            [_ORDER_PAIR],
            id="a nullable copy pins nothing: a composite key holding a NULL is not checked",
        ),
        pytest.param(
            [
                *_ORDER_PATHS,
                *_LINE_COPIES,
                _fk(
                    "order_lines_invoice_paid_fkey",
                    "order_lines",
                    ["invoice_id", "is_paid"],
                    "invoices",
                    ["id", "is_paid"],
                ),
            ],
            {"s.order_lines": {"order_id", "is_paid"}},
            [],
            id="another constraint pinning the same row keeps the tie",
        ),
        pytest.param(
            [
                *_ORDER_PATHS,
                _fk(
                    "order_lines_invoice_tenant_fkey",
                    "order_lines",
                    ["invoice_id", "tenant_id"],
                    "invoices",
                    ["id", "tenant_id"],
                ),
                _fk(
                    "order_lines_shipment_tenant_fkey",
                    "order_lines",
                    ["shipment_id", "tenant_id"],
                    "shipments",
                    ["id", "tenant_id"],
                ),
            ],
            {"s.order_lines": {"tenant_id"}},
            [_ORDER_PAIR],
            id="a copied column the paths do not continue through pins nothing",
        ),
        pytest.param(
            [
                _fk("order_lines_invoice_fkey", "order_lines", ["invoice_id"], "invoices"),
                _fk("order_lines_shipment_fkey", "order_lines", ["shipment_id"], "shipments"),
                _fk(
                    "order_lines_invoice_tenant_fkey",
                    "order_lines",
                    ["invoice_id", "tenant_id"],
                    "invoices",
                    ["id", "tenant_id"],
                ),
                _fk(
                    "order_lines_shipment_tenant_fkey",
                    "order_lines",
                    ["shipment_id", "tenant_id"],
                    "shipments",
                    ["id", "tenant_id"],
                ),
                _fk("invoices_order_fkey", "invoices", ["order_id", "tenant_id"], "orders", ["id", "tenant_id"]),
                _fk("shipments_order_fkey", "shipments", ["order_id", "tenant_id"], "orders", ["id", "tenant_id"]),
            ],
            {"s.order_lines": {"tenant_id"}},
            [_ORDER_PAIR],
            id="the same tenant on a composite key is not the same row",
        ),
        pytest.param(
            [
                _fk("order_lines_invoice_fkey", "order_lines", ["invoice_id"], "invoices"),
                _fk("order_lines_shipment_fkey", "order_lines", ["shipment_id"], "shipments"),
                *_LINE_COPIES,
                _fk("invoices_batch_fkey", "invoices", ["batch_id"], "batches"),
                _fk("invoices_batch_order_fkey", "invoices", ["batch_id", "order_id"], "batches", ["id", "order_id"]),
                _fk("batches_order_fkey", "batches", ["order_id"], "orders"),
                _fk("shipments_order_fkey", "shipments", ["order_id"], "orders"),
            ],
            {"s.order_lines": {"order_id"}, "s.invoices": {"order_id"}},
            [],
            id="a copy carried over three hops pins both paths",
        ),
        pytest.param(
            [
                *_ORDER_PATHS,
                *_LINE_COPIES,
                _fk("invoices_customer_fkey", "invoices", ["customer_id"], "customers"),
                _fk("customers_last_order_fkey", "customers", ["last_order_id"], "orders"),
            ],
            {"s.order_lines": {"order_id"}},
            [
                FKDiamond(
                    "s.invoices",
                    "s.orders",
                    ("invoices_customer_fkey", "customers_last_order_fkey"),
                    ("invoices_order_fkey",),
                ),
                FKDiamond(
                    "s.order_lines",
                    "s.orders",
                    ("order_lines_invoice_fkey", "invoices_customer_fkey", "customers_last_order_fkey"),
                    ("order_lines_shipment_fkey", "shipments_order_fkey"),
                ),
            ],
            id="a tied route does not hide another route to a different row",
        ),
    ],
)
def test_find_fk_diamonds_copied_column(
    fks: list[FKConstraint], not_null: dict[str, set[str]], expected: list[FKDiamond]
) -> None:
    assert find_fk_diamonds(fks, not_null=not_null) == expected


def test_find_fk_diamonds_max_depth() -> None:
    fks = [
        _fk("a_b_fkey", "a", ["b_id"], "b"),
        _fk("b_c_fkey", "b", ["c_id"], "c"),
        _fk("a_c_fkey", "a", ["c_id"], "c"),
    ]
    assert [d.key for d in find_fk_diamonds(fks, max_depth=2)] == ["s.a>s.c"]
    assert find_fk_diamonds(fks, max_depth=1) == []


@pytest.mark.parametrize(
    "lines, expected",
    [
        pytest.param(
            ["s.a>s.c  # tenant pinned by code", "", "# comment"], nullcontext({"s.a>s.c"}), id="entries and comments"
        ),
        pytest.param(["s.a"], pytest.raises(ValueError, match="expected"), id="missing separator"),
    ],
)
def test_parse_ignore(lines: list[str], expected: AbstractContextManager) -> None:
    with expected as e:
        assert parse_ignore(lines) == e
