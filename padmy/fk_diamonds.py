from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence, Set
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


def _routes(first: FKConstraint, edges: dict[str, list[FKConstraint]], max_depth: int) -> dict[str, list[_Route]]:
    """Every route from `first` to every table it reaches without passing a table twice, shortest first."""
    out = {first.foreign_full_name: [_Route((first.constraint_name,), ())]}
    frontier = [(first.foreign_full_name, out[first.foreign_full_name][0], {first.full_name, first.foreign_full_name})]
    for _ in range(max_depth - 1):
        nxt = []
        for table, route, seen in frontier:
            for fk in edges.get(table, []):
                target = fk.foreign_full_name
                if target in seen:
                    continue
                new_route = _Route((*route.constraints, fk.constraint_name), (*route.tables, table))
                out.setdefault(target, []).append(new_route)
                nxt.append((target, new_route, seen | {target}))
        frontier = nxt
    return out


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


def _same_row(
    fk: FKConstraint, fks: Sequence[FKConstraint], not_null: Set[str], keys: Set[frozenset[str]]
) -> list[FKConstraint]:
    """`fk` and the constraints from its table that always point to the same row as it.

    The columns they share with `fk` reference a whole key of the target (`keys`: the column lists foreign keys
    reference, as Postgres only accepts a foreign key to a unique key). Their other columns are NOT NULL, since a
    composite foreign key holding a NULL is not checked (`MATCH SIMPLE`).
    """
    pairs = set(zip(fk.column_names, fk.foreign_column_names))
    out = [fk]
    for other in fks:
        if other is fk or other.foreign_full_name != fk.foreign_full_name:
            continue
        shared = pairs & set(zip(other.column_names, other.foreign_column_names))
        refs = {ref for _, ref in shared}
        if not any(refs >= key for key in keys):
            continue
        if set(other.column_names) - set(fk.column_names) <= not_null:
            out.append(other)
    return out


_Symbols = dict[str, set[str]]  # column of the row reached -> source columns it always equals


def _walk(
    route: _Route,
    source: str,
    by_name: dict[tuple[str, str], FKConstraint],
    edges: dict[str, list[FKConstraint]],
    not_null: Mapping[str, Set[str]],
    keys: Mapping[str, Set[frozenset[str]]],
) -> _Symbols:
    """Columns of the row a route reaches that always equal a column of the source row."""
    table, known = source, None
    for name in route.constraints:
        fk = by_name[(table, name)]
        nxt: _Symbols = defaultdict(set)
        for pinned in _same_row(fk, edges[table], not_null.get(table, set()), keys[fk.foreign_full_name]):
            for col, ref in zip(pinned.column_names, pinned.foreign_column_names):
                nxt[ref] |= {col} if known is None else known.get(col, set())
        table, known = fk.foreign_full_name, nxt
    return known or {}


def _tied_at(known_a: _Symbols, known_b: _Symbols, keys: Set[frozenset[str]]) -> bool:
    """Whether both routes land the same source columns on every column of one key of the table they meet at."""
    return any(all(known_a.get(col, set()) & known_b.get(col, set()) for col in key) for key in keys)


def find_fk_diamonds(
    fks: Sequence[FKConstraint], max_depth: int = 4, not_null: Mapping[str, Set[str]] | None = None
) -> list[FKDiamond]:
    """Pairs of FK paths from one table that first meet at another without being tied to the same row there.

    Two paths are tied when a column is part of both first constraints (`tenant_id`…), when a constraint into the
    first table of either path holds a column of each (`(line_id, order_id)` into `lines`), or when following
    every route both land the same source columns on a whole key of the meeting table. The walk carries a source
    column through the foreign keys of the path and through the constraints pinning the same row as them
    (`order_id` in `(invoice_id, order_id)` into `invoices` and in `(shipment_id, order_id)` into `shipments`, both
    reaching `orders.id`). Such a constraint only counts when its extra columns are NOT NULL: `not_null` maps a
    table to them, and without it the walk only follows the path's own constraints. A tie through a constraint off
    both paths is not followed: such pairs are still reported. Only the first meeting point is reported, one pair
    per (table, meets_at); self-references are skipped.
    """
    not_null = not_null or {}
    edges: dict[str, list[FKConstraint]] = defaultdict(list)
    by_name: dict[tuple[str, str], FKConstraint] = {}
    keys: dict[str, set[frozenset[str]]] = defaultdict(set)  # column lists foreign keys reference: unique keys
    for fk in fks:
        by_name[(fk.full_name, fk.constraint_name)] = fk
        keys[fk.foreign_full_name].add(frozenset(fk.foreign_column_names))
        if fk.full_name != fk.foreign_full_name:
            edges[fk.full_name].append(fk)

    diamonds: list[FKDiamond] = []
    for table in sorted(edges):
        firsts = sorted(edges[table], key=lambda x: x.constraint_name)
        routes = [(fk, _routes(fk, edges, max_depth)) for fk in firsts]
        walks: dict[_Route, _Symbols] = {}

        def walked(route: _Route) -> _Symbols:
            if route not in walks:
                walks[route] = _walk(route, table, by_name, edges, not_null, keys)
            return walks[route]

        found: dict[str, FKDiamond] = {}
        for i, (fk_a, routes_a) in enumerate(routes):
            for fk_b, routes_b in routes[i + 1 :]:
                if _tied(fk_a, fk_b, firsts):
                    continue
                for meets_at in sorted(routes_a.keys() & routes_b.keys()):
                    for a, b in sorted(
                        ((a, b) for a in routes_a[meets_at] for b in routes_b[meets_at]),
                        key=lambda pair: len(pair[0].constraints) + len(pair[1].constraints),
                    ):
                        if set(a.tables) & set(b.tables):
                            continue  # they met earlier: that table is the diamond
                        if _tied_at(walked(a), walked(b), keys[meets_at]):
                            continue
                        current = found.get(meets_at)
                        if current is None or len(a.constraints) + len(b.constraints) < len(current.path_1) + len(
                            current.path_2
                        ):
                            found[meets_at] = FKDiamond(table, meets_at, a.constraints, b.constraints)
                        break  # the shortest untied pair of these two first constraints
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
