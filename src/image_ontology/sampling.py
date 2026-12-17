"""Sample draws: even across categories, reproducible with a seed."""
from __future__ import annotations

import random
from collections import defaultdict


def draw_even(products, *, per_category: int, seed: int) -> list:
    """Up to ``per_category`` products per large category, round-robin across its middle categories.

    ``products`` are mappings with ``id``, ``large`` and ``middle``. Returns ids in draw order.
    """
    rng = random.Random(seed)
    tree: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for product in sorted(products, key=lambda p: str(p["id"])):
        tree[str(product["large"])][str(product["middle"])].append(product["id"])
    chosen: list = []
    for large in sorted(tree):
        middles = {m: rng.sample(ids, len(ids)) for m, ids in sorted(tree[large].items())}
        order = list(middles)
        rng.shuffle(order)
        picked = 0
        while picked < per_category and any(middles[m] for m in order):
            for middle in order:
                if picked >= per_category:
                    break
                if middles[middle]:
                    chosen.append(middles[middle].pop())
                    picked += 1
    return chosen


def draw_supplement(ids, *, size: int, seed: int, exclude=()) -> list:
    pool = sorted(set(ids) - set(exclude), key=str)
    return random.Random(seed).sample(pool, min(size, len(pool)))
