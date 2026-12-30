"""画像来源记忆多样性代表选择（core.source_selection）测试。

覆盖：质量分（新近度/置信度/置顶/脏数据）→ 排序与预筛 → MMR 代表选择
（多样性覆盖、降级回退、边界与幂等）。全部纯函数、确定性、零网络。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from memora.core.source_selection import (
    POOL_FACTOR,
    plan_selection,
    quality_score,
    rank_by_quality,
    select_representatives,
)

NOW = datetime(2026, 12, 28, 12, 0, 0)


def mem(id: str, conf: float = 0.8, days_old: float = 0,
        locked: bool = False) -> dict:
    ts = (NOW - timedelta(days=days_old)).isoformat(timespec="seconds")
    return {"id": id, "confidence": conf, "updated_at": ts, "locked": locked}


# ── quality_score ──

def test_quality_fresh_beats_old():
    assert quality_score(mem("a", days_old=0), NOW) > \
        quality_score(mem("a", days_old=365), NOW)


def test_quality_high_conf_beats_low():
    assert quality_score(mem("a", conf=0.95), NOW) > \
        quality_score(mem("a", conf=0.3), NOW)


def test_quality_locked_boosted():
    assert quality_score(mem("a", locked=True), NOW) > \
        quality_score(mem("a", locked=False), NOW)


def test_quality_bad_date_treated_as_older_not_crash():
    fresh = quality_score(mem("a", days_old=0), NOW)
    bad = quality_score({"id": "a", "confidence": 0.8,
                         "updated_at": "not-a-date"}, NOW)
    assert 0.0 <= bad <= 1.0
    assert bad < fresh  # 脏时间按较旧处理


def test_quality_in_unit_range():
    cases = [mem("a", conf=0.0), mem("a", conf=1.0), mem("a", conf=1.5),
             mem("a", conf=-1), mem("a", conf=0.5, days_old=9999),
             mem("a", locked=True, conf=1.0)]
    for m in cases:
        s = quality_score(m, NOW)
        assert 0.0 <= s <= 1.0 + 1e-9


def test_quality_missing_conf_defaults():
    s = quality_score({"id": "a", "updated_at": NOW.isoformat()}, NOW)
    assert 0.0 <= s <= 1.0


# ── rank / plan ──

def test_rank_by_quality_desc():
    sources = [mem("old", days_old=300, conf=0.4),
               mem("new", days_old=1, conf=0.9)]
    ranked = rank_by_quality(sources, NOW)
    assert ranked[0]["id"] == "new"


def test_rank_tie_break_by_recency():
    same_conf = [mem("older", days_old=10, conf=0.8),
                 mem("newer", days_old=1, conf=0.8)]
    ranked = rank_by_quality(same_conf, NOW)
    assert ranked[0]["id"] == "newer"


def test_plan_pool_size_and_prefix():
    sources = [mem(f"m{i}") for i in range(200)]
    pool, ranked = plan_selection(sources, 40, NOW)
    assert len(ranked) == 200
    assert len(pool) == 40 * POOL_FACTOR  # 160
    assert [m["id"] for m in pool] == [m["id"] for m in ranked[:160]]


def test_plan_pool_smaller_than_limit_multiple():
    sources = [mem(f"m{i}") for i in range(10)]
    pool, ranked = plan_selection(sources, 40, NOW)
    assert len(pool) == 10  # min(10, 160)


# ── select_representatives ──

def test_select_below_limit_returns_all():
    sources = [mem(f"m{i}") for i in range(5)]
    pool, ranked = plan_selection(sources, 40, NOW)
    out = select_representatives(pool, {}, ranked, 40)
    assert len(out) == 5  # 池 ≤ limit → 全量


def test_select_fallback_without_vectors():
    sources = [mem(f"m{i}") for i in range(100)]
    pool, ranked = plan_selection(sources, 40, NOW)
    out = select_representatives(pool, {}, ranked, 40)
    assert len(out) == 40
    assert [m["id"] for m in out] == [m["id"] for m in ranked[:40]]


def test_select_partial_vectors_falls_back():
    sources = [mem(f"m{i}") for i in range(100)]
    pool, ranked = plan_selection(sources, 40, NOW)
    vectors = {m["id"]: [1.0, 0.0] for m in pool[:10]}  # 覆盖不全
    out = select_representatives(pool, vectors, ranked, 40)
    assert [m["id"] for m in out] == [m["id"] for m in ranked[:40]]


def test_select_diverse_covers_clusters():
    """池覆盖 3 个相距远的簇、limit=3 → 应各簇取一，而非挤在同一簇。"""
    centers = {"A": [1.0, 0.0, 0.0], "B": [0.0, 1.0, 0.0], "C": [0.0, 0.0, 1.0]}
    pool: list[dict] = []
    vectors: dict[str, list[float]] = {}
    for cname, cvec in centers.items():
        for j in range(5):
            mid = f"{cname}{j}"
            pool.append(mem(mid, conf=0.5))
            vectors[mid] = [cvec[0] + 0.01 * j, cvec[1] + 0.01 * j, cvec[2]]
    ranked = rank_by_quality(pool, NOW)
    out = select_representatives(pool, vectors, ranked, 3)
    assert len(out) == 3
    assert {m["id"][0] for m in out} == {"A", "B", "C"}


def test_select_prefers_diverse_over_redundant():
    """高质量但同质的两条 vs 稍低质量但异质的一条 → 不连选同质。"""
    pool = [
        mem("hi1", conf=0.95), mem("hi2", conf=0.94),  # 几乎相同向量
        mem("other", conf=0.6),
    ]
    vectors = {
        "hi1": [1.0, 0.0, 0.0],
        "hi2": [1.0, 0.01, 0.0],   # 与 hi1 极相似
        "other": [0.0, 1.0, 0.0],  # 与 hi1 正交
    }
    ranked = rank_by_quality(pool, NOW)
    out = select_representatives(pool, vectors, ranked, 2)
    ids = {m["id"] for m in out}
    # 第 2 条应避开与 hi1 同质的 hi2，选异质的 other
    assert ids == {"hi1", "other"}


def test_select_identical_vectors_no_crash_unique():
    sources = [mem(f"m{i}") for i in range(50)]
    vectors = {m["id"]: [1.0, 1.0, 0.0] for m in sources}
    pool, ranked = plan_selection(sources, 40, NOW)
    out = select_representatives(pool, vectors, ranked, 40)
    assert len(out) == 40
    assert len({m["id"] for m in out}) == 40  # 全不重复


def test_select_result_is_subset_and_unique():
    sources = [mem(f"m{i}") for i in range(100)]
    vectors = {f"m{i}": [float(i), float(i % 7), 0.5] for i in range(100)}
    pool, ranked = plan_selection(sources, 40, NOW)
    out = select_representatives(pool, vectors, ranked, 40)
    assert len(out) == 40
    ids = {m["id"] for m in out}
    assert len(ids) == 40
    assert ids <= {s["id"] for s in sources}


def test_select_zero_vector_safe():
    """全零向量（norm=0）不应崩溃。"""
    sources = [mem(f"m{i}") for i in range(50)]
    vectors = {m["id"]: [0.0, 0.0] for m in sources}
    pool, ranked = plan_selection(sources, 40, NOW)
    out = select_representatives(pool, vectors, ranked, 40)
    assert len(out) == 40


# ── v0.17.5 回归：时区感知时间戳 ──────────────────────────────

def test_tz_aware_timestamp_never_raises():
    """时区感知时间戳不得引发 TypeError（v0.17.5）。

    库内口径是 naive 本地时间；混入 aware 时间戳（如外部工具写入）时
    (now - ts) 会抛 "can't subtract offset-naive and offset-aware
    datetimes"，排序元组比较同样会炸——违反本模块「脏数据绝不抛异常」
    的承诺。修复：_parse_dt 统一归一化为本地 naive 时间。
    """
    aware = {"id": "tz", "confidence": 0.8,
             "updated_at": "2026-12-28T12:00:00+08:00"}
    score = quality_score(aware, NOW)  # 修复前：TypeError
    assert 0.0 <= score <= 1.0
    # 与 naive 时间戳混合排序同样不得抛异常
    ranked = rank_by_quality([aware, mem("naive", days_old=5)], NOW)
    assert len(ranked) == 2
