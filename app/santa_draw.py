"""The secret Santa draw: who gives a gift to whom.

Pure code, no database. `draw` returns a permutation of the ids where nobody draws themselves and
no forbidden pair (giver, receiver) is used. With `no_reciprocal`, it also tries to avoid direct
swaps (A gives to B and B gives to A); when that is impossible it drops the rule and says so with
`relaxed=True`, instead of failing.

How it works:
1. Feasibility first: a perfect bipartite matching (Kuhn's algorithm) between givers and receivers
   exists exactly when some valid draw exists. Without one the answer is `impossible`, naming a
   person with no option at all when there is one.
2. A randomized backtracking search with "most constrained giver first" and a step budget, a few
   restarts, first with the swap rule and then without it.
3. If the budget runs out on an odd instance, a randomized matching from step 1 is used. It is
   always valid, so a feasible group never fails to draw.

The randomness comes from `secrets.SystemRandom` unless a test injects its own `random.Random`.
Note on fairness: randomized backtracking does not pick uniformly among every valid draw. For a
gift exchange this is fine, and nobody, including the server, can steer the result.
"""

from __future__ import annotations

import random
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

MIN_PEOPLE = 3


@dataclass(frozen=True)
class DrawOk:
    pairs: tuple[tuple[str, str], ...]
    relaxed: bool


@dataclass(frozen=True)
class DrawError:
    reason: Literal["invalid", "impossible"]
    # Someone with no possible option, when there is such a person. `giver` means they cannot draw
    # anyone; `receiver` means nobody can draw them.
    blocked_id: str | None = None
    blocked_role: Literal["giver", "receiver"] | None = None


DrawResult = DrawOk | DrawError


def _perfect_matching(n: int, allowed: list[set[int]], rng: random.Random) -> list[int] | None:
    """A giver -> receiver matching that covers everyone, or None. Kuhn's algorithm, O(n^3)."""
    owner = [-1] * n
    options = [list(row) for row in allowed]
    for row in options:
        rng.shuffle(row)

    def augment(giver: int, seen: list[bool]) -> bool:
        for receiver in options[giver]:
            if seen[receiver]:
                continue
            seen[receiver] = True
            if owner[receiver] < 0 or augment(owner[receiver], seen):
                owner[receiver] = giver
                return True
        return False

    order = list(range(n))
    rng.shuffle(order)
    for giver in order:
        if not augment(giver, [False] * n):
            return None
    to = [-1] * n
    for receiver, giver in enumerate(owner):
        to[giver] = receiver
    return to


def _search(n: int, allowed: list[set[int]], reciprocal: bool, rng: random.Random) -> list[int] | None:
    for _restart in range(3):
        to = [-1] * n
        giver_of = [-1] * n
        free = set(range(n))
        budget = [30 * n]

        def candidates(giver: int) -> set[int]:
            found = allowed[giver] & free
            # The one person who already gives to `giver` would make a direct swap.
            if reciprocal and giver_of[giver] >= 0:
                found.discard(giver_of[giver])
            return found

        def solve(left: int) -> bool:
            if left == 0:
                return True
            budget[0] -= 1
            if budget[0] < 0:
                return False
            chosen = -1
            best: set[int] | None = None
            for giver in range(n):
                if to[giver] >= 0:
                    continue
                options = candidates(giver)
                if best is None or len(options) < len(best):
                    chosen, best = giver, options
                    if not options:
                        return False
            assert best is not None
            ordered = sorted(best)
            rng.shuffle(ordered)
            for receiver in ordered:
                to[chosen] = receiver
                giver_of[receiver] = chosen
                free.discard(receiver)
                if solve(left - 1):
                    return True
                to[chosen] = -1
                giver_of[receiver] = -1
                free.add(receiver)
            return False

        if solve(n):
            return to
    return None


def draw(
    ids: Sequence[str],
    forbidden: Iterable[tuple[str, str]] = (),
    no_reciprocal: bool = False,
    rng: random.Random | None = None,
) -> DrawResult:
    """Draw a giver -> receiver pair for every id. `forbidden` pairs are directional."""
    n = len(ids)
    if n < MIN_PEOPLE or len(set(ids)) != n:
        return DrawError("invalid")
    source = rng if rng is not None else secrets.SystemRandom()
    index = {person: position for position, person in enumerate(ids)}
    allowed = [set(range(n)) - {giver} for giver in range(n)]
    for giver, receiver in forbidden:
        g, r = index.get(giver), index.get(receiver)
        if g is not None and r is not None:
            allowed[g].discard(r)

    for giver in range(n):
        if not allowed[giver]:
            return DrawError("impossible", ids[giver], "giver")
    for receiver in range(n):
        if not any(receiver in row for row in allowed):
            return DrawError("impossible", ids[receiver], "receiver")
    matching = _perfect_matching(n, allowed, source)
    if matching is None:
        return DrawError("impossible")

    to = _search(n, allowed, True, source) if no_reciprocal else None
    if to is None:
        to = _search(n, allowed, False, source) or matching
    relaxed = no_reciprocal and any(to[to[giver]] == giver for giver in range(n))
    return DrawOk(tuple((ids[giver], ids[to[giver]]) for giver in range(n)), relaxed)
