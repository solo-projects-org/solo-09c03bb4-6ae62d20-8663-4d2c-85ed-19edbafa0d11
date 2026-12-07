"""核心组合数学的穷举对照与不变量测试（不依赖 FastAPI）。"""

from __future__ import annotations

import itertools
import random
from fractions import Fraction

import pytest

from app.domain import (
    MAX_BOXES,
    SamplingError,
    build_probabilities,
    count_combinations_containing,
    count_no_adjacent,
    draw_positions,
    draw_sample,
    find_unsamplable,
    max_sample_size_containing,
    validate_k,
)


def all_legal_combinations(n: int, k: int) -> list[tuple[int, ...]]:
    out = []
    for combo in itertools.combinations(range(1, n + 1), k):
        if all(b - a >= 2 for a, b in zip(combo, combo[1:])):
            out.append(combo)
    return out


@pytest.mark.parametrize("n", range(1, 10))
@pytest.mark.parametrize("k", range(1, 10))
def test_count_matches_exhaustive_enumeration(n, k):
    expected = all_legal_combinations(n, k)
    assert count_no_adjacent(n, k) == len(expected)
    assert count_no_adjacent(n, k) == (
        __import__("math").comb(n - k + 1, k) if k <= (n + 1) // 2 else 0
    )


@pytest.mark.parametrize(
    "n,k",
    [(n, k) for n in range(1, 9) for k in range(1, (n + 1) // 2 + 1)],
)
def test_probabilities_match_enumeration(n, k):
    boxes = [f"B{i:02d}" for i in range(1, n + 1)]
    rows, total = build_probabilities(boxes, k)
    legal = all_legal_combinations(n, k)
    assert total == len(legal)
    assert len(rows) == n

    for pos, row in enumerate(rows, start=1):
        hits = sum(1 for combo in legal if pos in combo)
        assert row["containing_combinations"] == hits
        assert row["numerator"] == Fraction(hits, len(legal)).numerator
        assert row["denominator"] == Fraction(hits, len(legal)).denominator
        assert row["probability"] == pytest.approx(hits / len(legal))

    # 边际概率之和恒等于 k（每个组合恰好 k 个盒）
    assert sum(Fraction(r["numerator"], r["denominator"]) for r in rows) == k


def test_known_case_n4_k2():
    boxes = ["甲", "乙", "丙", "丁"]
    rows, total = build_probabilities(boxes, 2)
    assert total == 3  # {1,3},{1,4},{2,4}
    assert [r["inclusion_probability"] for r in rows] == [
        "2/3", "1/3", "1/3", "2/3"
    ]
    assert [r["box_no"] for r in rows] == boxes


def test_unsamplable_n3_k2_points_middle_box():
    boxes = ["盒A", "盒B", "盒C"]
    assert find_unsamplable(boxes, 2) == [
        {"position": 2, "box_no": "盒B", "max_sample_size": 1}
    ]
    with pytest.raises(SamplingError) as ei:
        draw_sample(boxes, 2, seed=1)
    assert ei.value.code == "UNSAMPLABLE_BOXES"
    assert ei.value.extra["unsamplable_boxes"] == ["盒B"]
    assert ei.value.extra["unsamplable_positions"] == [2]


def test_unsamplable_n5_k3_points_positions_2_and_4():
    boxes = ["A", "B", "C", "D", "E"]
    dead = find_unsamplable(boxes, 3)
    assert [d["position"] for d in dead] == [2, 4]
    assert [d["box_no"] for d in dead] == ["B", "D"]
    # 唯一合法组合是 {1,3,5}
    rows, total = build_probabilities(boxes, 3)
    assert total == 1
    assert [r["inclusion_probability"] for r in rows] == [
        "1", "0", "1", "0", "1"
    ]


def test_single_box():
    rows, total = build_probabilities(["唯一盒"], 1)
    assert total == 1
    assert rows[0]["inclusion_probability"] == "1"
    assert draw_sample(["唯一盒"], 1, seed=1)["sampled_boxes"] == ["唯一盒"]


def test_validate_k_bounds():
    assert validate_k(100, 50) == 50
    with pytest.raises(SamplingError) as ei:
        validate_k(3, 3)
    assert ei.value.code == "NO_VALID_COMBINATION"
    assert ei.value.extra["max_feasible_k"] == 2
    with pytest.raises(SamplingError):
        validate_k(4, 0)
    with pytest.raises(SamplingError):
        validate_k(4, "2")  # type: ignore[arg-type]


def test_draw_is_legal_and_seed_reproducible():
    n, k = 12, 4
    rng1 = random.Random(20261206)
    p1 = draw_positions(n, k, rng1)
    rng2 = random.Random(20261206)
    p2 = draw_positions(n, k, rng2)
    assert p1 == p2
    assert p1 == sorted(p1)
    assert all(b - a >= 2 for a, b in zip(p1, p1[1:]))
    assert all(1 <= p <= n for p in p1)


def test_draw_distribution_is_uniform_over_all_combos():
    n, k = 6, 3
    legal = set(all_legal_combinations(n, k))  # 4 组
    counts = {c: 0 for c in legal}
    rng = random.Random(424242)
    trials = 40000
    for _ in range(trials):
        combo = tuple(draw_positions(n, k, rng))
        assert combo in counts
        counts[combo] += 1
    expected = trials / len(legal)
    for combo, c in counts.items():
        # 蒙特卡洛容差：±5 个标准差左右
        assert abs(c - expected) < 4.5 * math_sqrt(expected)
    assert sum(counts.values()) == trials


def math_sqrt(x: float) -> float:
    import math

    return math.sqrt(x)


def test_large_n100_k50_exact_counts_and_draw():
    boxes = [f"X{i}" for i in range(1, MAX_BOXES + 1)]
    k = 50
    rows, total = build_probabilities(boxes, k)
    assert total == __import__("math").comb(51, 50) == 51  # C(n-k+1,k)=C(51,50)
    assert sum(Fraction(r["numerator"], r["denominator"]) for r in rows) == k
    sample = draw_sample(boxes, k, seed=99)
    assert len(sample["sampled_positions"]) == 50
    assert all(b - a >= 2 for a, b in zip(
        sample["sampled_positions"], sample["sampled_positions"][1:]
    ))
    assert not find_unsamplable(boxes, k)


def test_count_containing_identity():
    # 所有位置的 containing 计数之和 = k * T（每个组合贡献 k 个含盒关系）
    n, k = 8, 3
    _, total = build_probabilities(list(range(n)), k)
    assert sum(count_combinations_containing(n, k, p) for p in range(1, n + 1)) == k * total
    for p in range(1, n + 1):
        assert max_sample_size_containing(n, p) >= 1
