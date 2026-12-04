import itertools
import random
import time

from app.santa_draw import DrawError, DrawOk, draw


def _ok(result) -> DrawOk:
    assert isinstance(result, DrawOk), result
    return result


def _check(ids, forbidden, result: DrawOk, *, no_reciprocal: bool) -> None:
    givers = [giver for giver, _ in result.pairs]
    receivers = [receiver for _, receiver in result.pairs]
    assert sorted(givers) == sorted(ids)
    assert sorted(receivers) == sorted(ids)
    assert all(giver != receiver for giver, receiver in result.pairs)
    banned = set(forbidden)
    assert not any(pair in banned for pair in result.pairs)
    to = dict(result.pairs)
    swaps = any(to[to[giver]] == giver for giver in ids)
    if no_reciprocal:
        assert result.relaxed == swaps
    else:
        assert result.relaxed is False


def _brute(ids, forbidden, *, no_reciprocal: bool) -> bool:
    banned = set(forbidden)
    for perm in itertools.permutations(ids):
        to = dict(zip(ids, perm, strict=True))
        if any(giver == receiver or (giver, receiver) in banned for giver, receiver in to.items()):
            continue
        if no_reciprocal and any(to[to[giver]] == giver for giver in ids):
            continue
        return True
    return False


def _random_case(rng: random.Random, n: int, density: float):
    ids = [f"p{index}" for index in range(n)]
    forbidden = [(a, b) for a in ids for b in ids if a != b and rng.random() < density]
    return ids, forbidden


def test_random_cases_keep_every_rule():
    for seed in range(500):
        rng = random.Random(seed)
        n = rng.randint(3, 30)
        ids, forbidden = _random_case(rng, n, rng.choice([0.0, 0.05, 0.2, 0.5]))
        no_reciprocal = rng.random() < 0.6
        result = draw(ids, forbidden, no_reciprocal, rng=random.Random(seed))
        if isinstance(result, DrawError):
            assert result.reason == "impossible"
            if n <= 7:
                assert not _brute(ids, forbidden, no_reciprocal=False)
            continue
        _check(ids, forbidden, result, no_reciprocal=no_reciprocal)


def test_small_cases_match_brute_force():
    for seed in range(300):
        rng = random.Random(seed)
        n = rng.randint(3, 7)
        ids, forbidden = _random_case(rng, n, rng.choice([0.1, 0.3, 0.5, 0.7]))
        result = draw(ids, forbidden, True, rng=random.Random(seed))
        feasible = _brute(ids, forbidden, no_reciprocal=False)
        assert isinstance(result, DrawOk) == feasible, (ids, forbidden)
        if isinstance(result, DrawOk):
            _check(ids, forbidden, result, no_reciprocal=True)
            # With room to spare, the swap rule is only dropped when it truly cannot hold.
            if _brute(ids, forbidden, no_reciprocal=True):
                assert result.relaxed is False, (ids, forbidden)


def _couples(count: int):
    ids, forbidden = [], []
    for index in range(count):
        a, b = f"a{index}", f"b{index}"
        ids += [a, b]
        forbidden += [(a, b), (b, a)]
    return ids, forbidden


def test_couples_never_draw_each_other():
    for count in (2, 3):
        ids, forbidden = _couples(count)
        for seed in range(50):
            result = _ok(draw(ids, forbidden, True, rng=random.Random(seed)))
            _check(ids, forbidden, result, no_reciprocal=True)
            assert result.relaxed is False


def test_three_people_never_need_to_relax():
    for seed in range(30):
        result = _ok(draw(["a", "b", "c"], (), True, rng=random.Random(seed)))
        assert result.relaxed is False


def test_swap_rule_is_relaxed_when_it_cannot_hold():
    # a can only give to b and b only to a: the only draw has a direct swap.
    ids = ["a", "b", "c", "d"]
    forbidden = [("a", "c"), ("a", "d"), ("b", "c"), ("b", "d")]
    result = _ok(draw(ids, forbidden, True, rng=random.Random(1)))
    _check(ids, forbidden, result, no_reciprocal=True)
    assert result.relaxed is True


def test_impossible_names_the_blocked_person():
    ids = ["ana", "bia", "caio"]
    forbidden = [("ana", "bia"), ("ana", "caio")]
    result = draw(ids, forbidden)
    assert result == DrawError("impossible", "ana", "giver")

    nobody_draws_caio = [("ana", "caio"), ("bia", "caio")]
    assert draw(ids, nobody_draws_caio) == DrawError("impossible", "caio", "receiver")


def test_impossible_without_a_single_blocked_person():
    # Everyone has an option, but a and b both can only give to c.
    ids = ["a", "b", "c", "d"]
    forbidden = [("a", "b"), ("a", "d"), ("b", "a"), ("b", "d")]
    assert draw(ids, forbidden) == DrawError("impossible")


def test_invalid_input():
    assert draw(["a", "b"]) == DrawError("invalid")
    assert draw(["a", "a", "b"]) == DrawError("invalid")
    assert draw([]) == DrawError("invalid")


def test_unknown_ids_in_forbidden_are_ignored():
    result = _ok(draw(["a", "b", "c"], [("x", "a"), ("a", "y")], rng=random.Random(3)))
    _check(["a", "b", "c"], [], result, no_reciprocal=False)


def test_same_seed_same_draw():
    ids, forbidden = _random_case(random.Random(9), 20, 0.1)
    first = draw(ids, forbidden, True, rng=random.Random(42))
    second = draw(ids, forbidden, True, rng=random.Random(42))
    assert first == second


def test_default_rng_draws():
    ids = [f"p{index}" for index in range(10)]
    _check(ids, [], _ok(draw(ids, (), True)), no_reciprocal=True)


def test_hundred_people_is_fast():
    ids, forbidden = _random_case(random.Random(7), 100, 0.05)
    started = time.perf_counter()
    result = _ok(draw(ids, forbidden, True, rng=random.Random(7)))
    elapsed = time.perf_counter() - started
    _check(ids, forbidden, result, no_reciprocal=True)
    assert elapsed < 0.3, elapsed
