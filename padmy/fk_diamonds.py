from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from padmy.db import FKConstraint

__all__ = ("FKDiamond", "find_fk_diamonds", "parse_ignore")


@dataclass(frozen=True)
class FKDiamond:
    """Two foreign-key paths that leave `table` and meet at `meets_at` without sharing a column."""

    table: str
    meets_at: str
    path_1: tuple[str, ...]
    path_2: tuple[str, ...]

    @property
    def key(self) -> str:
        return f"{self.table}>{self.meets_at}"


@dataclass(frozen=True)
class _Route:
    constraints: tuple[str, ...]
    tables: tuple[str, ...]  # tables passed through, the target excluded


def _routes(first: FKConstraint, edges: dict[str, list[FKConstraint]], max_depth: int) -> dict[str, _Route]:
    """Shortest route from `first` to every table it reaches, at most `max_depth` hops."""
    best = {first.foreign_full_name: _Route((first.constraint_name,), ())}
    frontier = [(first.foreign_full_name, best[first.foreign_full_name], {first.full_name, first.foreign_full_name})]
    for _ in range(max_depth - 1):
        nxt = []
        for table, route, seen in frontier:
            for fk in edges.get(table, []):
                target = fk.foreign_full_name
                if target in seen:
                    continue
                new_route = _Route((*route.constraints, fk.constraint_name), (*route.tables, table))
                best.setdefault(target, new_route)
                nxt.append((target, new_route, seen | {target}))
        frontier = nxt
    return best


def _tied(fk_a: FKConstraint, fk_b: FKConstraint, fks: Sequence[FKConstraint]) -> bool:
    """Whether a shared column, or one constraint into either first table holding a column of each, ties the two."""
    cols_a, cols_b = set(fk_a.column_names), set(fk_b.column_names)
    if cols_a & cols_b:
        return True
    targets = {fk_a.foreign_full_name, fk_b.foreign_full_name}
    return any(
        fk.foreign_full_name in targets and set(fk.column_names) & cols_a and set(fk.column_names) & cols_b
        for fk in fks
    )


def _copied_columns(first: FKConstraint, fks: Sequence[FKConstraint]) -> dict[str, set[str]]:
    """Other columns that constraints pinning the same row as `first` hold, each with the column they reference.

    A constraint pins the same row when it goes to the same table through a column of `first` landing on the
    same referenced column (`(invoice_id, order_id)` and `(invoice_id, is_paid)` both pin `invoices.id`).
    """
    first_refs = set(zip(first.column_names, first.foreign_column_names))
    out: dict[str, set[str]] = defaultdict(set)
    for fk in fks:
        refs = set(zip(fk.column_names, fk.foreign_column_names))
        if fk.foreign_full_name != first.foreign_full_name or not refs & first_refs:
            continue
        for col, ref in refs:
            if col not in first.column_names:
                out[col].add(ref)
    return out


def _tied_by_copy(
    route_a: _Route,
    route_b: _Route,
    copies_a: dict[str, set[str]],
    copies_b: dict[str, set[str]],
    by_name: dict[tuple[str, str], FKConstraint],
    starts: tuple[str, str],
) -> bool:
    """Whether a column copied into a constraint on each side pins both second hops to one row of the meeting table."""
    if len(route_a.constraints) != 2 or len(route_b.constraints) != 2:
        return False
    refs_a = dict(zip(*_columns(by_name[(starts[0], route_a.constraints[1])])))
    refs_b = dict(zip(*_columns(by_name[(starts[1], route_b.constraints[1])])))
    # the copy lands on a column each hop follows, both to the same key column of the meeting table
    return any(
        refs_a[on_a] == refs_b[on_b]
        for col in copies_a.keys() & copies_b.keys()
        for on_a in copies_a[col] & refs_a.keys()
        for on_b in copies_b[col] & refs_b.keys()
    )


def _columns(fk: FKConstraint) -> tuple[list[str], list[str]]:
    return fk.column_names, fk.foreign_column_names


def find_fk_diamonds(fks: Sequence[FKConstraint], max_depth: int = 4) -> list[FKDiamond]:
    """Pairs of FK paths from one table that first meet at another, their first constraints sharing no column.

    Such paths can point to two different rows of the table they meet at: nothing in the schema
    makes them agree unless a column (`tenant_id`…) is part of both first constraints, or a constraint into the
    first table of either path holds a column of each (`(line_id, order_id)` into `lines` ties `line_id` and
    `order_id`), or a column copied into a constraint on each side pins both second hops to the same row
    (`order_id` in `(invoice_id, order_id)` into `invoices` and in `(shipment_id, order_id)` into `shipments`, both
    reaching `orders.id` through their `order_id`). Any other tie through a chain of constraints is not followed: such pairs are still reported. Only the first meeting point is reported, one pair per
    (table, meets_at); self-references are skipped.
    """
    edges: dict[str, list[FKConstraint]] = defaultdict(list)
    by_name: dict[tuple[str, str], FKConstraint] = {}
    for fk in fks:
        by_name[(fk.full_name, fk.constraint_name)] = fk
        if fk.full_name != fk.foreign_full_name:
            edges[fk.full_name].append(fk)

    diamonds: list[FKDiamond] = []
    for table in sorted(edges):
        firsts = sorted(edges[table], key=lambda x: x.constraint_name)
        routes = [(fk, _routes(fk, edges, max_depth)) for fk in firsts]
        found: dict[str, FKDiamond] = {}
        for i, (fk_a, routes_a) in enumerate(routes):
            for fk_b, routes_b in routes[i + 1 :]:
                if _tied(fk_a, fk_b, firsts):
                    continue
                copies_a, copies_b = _copied_columns(fk_a, firsts), _copied_columns(fk_b, firsts)
                starts = (fk_a.foreign_full_name, fk_b.foreign_full_name)
                for meets_at in sorted(routes_a.keys() & routes_b.keys()):
                    a, b = routes_a[meets_at], routes_b[meets_at]
                    if set(a.tables) & set(b.tables):
                        continue  # they met earlier: that table is the diamond
                    if _tied_by_copy(a, b, copies_a, copies_b, by_name, starts):
                        continue
                    current = found.get(meets_at)
                    if current is None or len(a.constraints) + len(b.constraints) < len(current.path_1) + len(
                        current.path_2
                    ):
                        found[meets_at] = FKDiamond(table, meets_at, a.constraints, b.constraints)
        diamonds.extend(found[k] for k in sorted(found))
    return diamonds


def parse_ignore(values: Iterable[str]) -> set[str]:
    """Ignore entries as `schema.table>schema.meets_at`; blank lines and `#` comments are skipped."""
    out = set()
    for value in values:
        value = value.split("#", 1)[0].strip()
        if not value:
            continue
        if ">" not in value:
            raise ValueError(f"Invalid ignore entry {value!r}: expected 'schema.table>schema.meets_at'")
        out.add(value)
    return out
