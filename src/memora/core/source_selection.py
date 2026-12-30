"""画像来源记忆的多样性代表选择（v0.11.1 远期方案：向量聚类选代表）。

背景：记忆量小（≤ 上限）时可全量喂给画像模型；但记忆涨到成百上千条后，
既不能全量塞进上下文，也不能按插入顺序取前 N 条（那等于永远取「最老的
N 条」，画像严重失真）。本模块做两级选择，从候选记忆中挑出「有代表性
且主题覆盖广」的一小组喂给模型：

1. 质量预筛（纯函数、零依赖）：按「置信度 × 新近度指数衰减」降序，取前
   ``limit × POOL_FACTOR`` 条进入候选池；用户置顶（locked）记忆加分。
2. 向量多样性代表选择（MMR，最大边际相关）：在带 embedding 的候选里迭代
   挑选「质量高、且与已选条目最不相似」的记忆——效果等同于在向量空间做
   聚类后取各簇代表，保证喂给模型的主题覆盖面，而非一簇同质条目刷屏。

降级策略（embedding 服务缺席 / 索引不完整时仍可用）：
候选池拿不全向量 → 退回质量排序取前 N（仍远优于旧的「最老 N 条」）。

纯计算模块：所有 I/O（读向量）由调用方在事件循环上完成，本模块只接收数据，
便于单元测试，也可安全丢进线程池运行（避免阻塞 worker 事件循环）。
"""
from __future__ import annotations

import math
from datetime import datetime

# 质量预筛池倍数：池大小 = limit × 该值（控制 MMR 计算量，保证挑选余地）
POOL_FACTOR = 4
# 新近度衰减时间常数（天）：age=90 天时 recency≈0.37，age=0 时为 1
RECENCY_SCALE_DAYS = 90.0
# MMR 质量/多样性权重：score = λ·quality + (1-λ)·diversity
MMR_LAMBDA = 0.6
# 置顶（用户锁定）记忆的质量加分（接近保证进入候选池）
LOCKED_BONUS = 0.5


def _parse_dt(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    # v0.17.5：时区感知时间戳归一化为本地 naive 时间——库内口径是 naive
    # 本地时间（datetime.now()）；不归一化则 aware/naive 混用会在
    # (now - ts) 减法与排序元组比较处抛 TypeError（违反本模块
    # 「脏数据绝不抛异常」的承诺）。
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def quality_score(memory: dict, now: datetime | None = None) -> float:
    """单条记忆的质量分 [0,1]：置信度 × 新近度衰减，置顶加分。

    新近度按 updated_at（缺失回退 created_at）做指数衰减；时间无法解析的
    脏数据按「较旧」处理（recency 取默认低值），不影响排序、绝不抛异常。
    """
    now = now or datetime.now()
    try:
        conf = float(memory.get("confidence") or 0.5)
    except (TypeError, ValueError):
        conf = 0.5
    conf = max(0.0, min(1.0, conf))

    # 时间缺失/损坏 → 按一个衰减常数龄处理（recency≈0.37），不奖不罚
    age_days = RECENCY_SCALE_DAYS
    ts = (_parse_dt(str(memory.get("updated_at") or ""))
          or _parse_dt(str(memory.get("created_at") or "")))
    if ts is not None:
        age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
    recency = math.exp(-age_days / RECENCY_SCALE_DAYS)

    score = conf * (0.4 + 0.6 * recency)
    if memory.get("locked"):
        score = min(1.0, score + LOCKED_BONUS)
    return score


def rank_by_quality(sources: list[dict],
                    now: datetime | None = None) -> list[dict]:
    """全部候选按质量降序（同分按 updated_at 新→旧，稳定可复现）。"""
    def key(m: dict) -> tuple[float, datetime]:
        ts = _parse_dt(str(m.get("updated_at") or "")) or datetime.min
        return (quality_score(m, now), ts)

    return sorted(sources, key=key, reverse=True)


def plan_selection(sources: list[dict], limit: int,
                   now: datetime | None = None) -> tuple[list[dict], list[dict]]:
    """质量预筛。返回 (pool, ranked)：pool 为候选池，ranked 为全量排序（降级回退用）。"""
    ranked = rank_by_quality(sources, now)
    pool_size = min(len(sources), limit * POOL_FACTOR)
    return ranked[:pool_size], ranked


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0:
        return [0.0] * len(vec)
    return [x / norm for x in vec]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


def select_representatives(pool: list[dict], vectors: dict[str, list[float]],
                           ranked: list[dict], limit: int,
                           lam: float = MMR_LAMBDA) -> list[dict]:
    """MMR 多样性代表选择（纯计算、无 I/O、可在任意线程运行）。

    参数：
    - pool：质量预筛后的候选池；
    - vectors：memory_id → 原始向量（调用方读好传入）；
    - ranked：全量质量排序（向量不足时降级回退用）；
    - limit：最终保留条数。

    行为：
    - 候选池 ≤ limit → 直接全量（无需挑选）；
    - 向量覆盖不全（服务缺席/索引未回填）→ 降级为质量排序取前 limit；
    - 否则迭代选取 score = λ·quality + (1-λ)·(1 - 与已选的最大相似度)，
      即优先「可靠重要」且「不与已选同质」的记忆，直至选满 limit。
    """
    if len(pool) <= limit:
        return ranked[:limit]
    # v0.17.6（B-L7）：覆盖检查须按 id 集合判断——此前只比数量，
    # 「数量相等但集合不等」（部分 id 缺失 + 恰好等量多余 id）时
    # nvec[best["id"]] 抛 KeyError，违反本模块「脏数据绝不抛异常」承诺。
    if not vectors or not all(m["id"] in vectors for m in pool):
        return ranked[:limit]  # 降级：embedding 不可用/覆盖不全 → 质量排序

    quals = {m["id"]: quality_score(m) for m in pool}
    nvec = {mid: _normalize(v) for mid, v in vectors.items()}

    remaining = list(pool)
    max_sim: dict[str, float] = {m["id"]: 0.0 for m in pool}
    selected: list[dict] = []
    while len(selected) < limit and remaining:
        best: dict | None = None
        best_score = -1.0
        for m in remaining:
            mid = m["id"]
            score = lam * quals[mid] + (1.0 - lam) * (1.0 - max_sim[mid])
            if score > best_score:
                best, best_score = m, score
        if best is None:  # 理论不可达，防御
            break
        selected.append(best)
        remaining.remove(best)
        bv = nvec[best["id"]]
        for m in remaining:
            s = _dot(bv, nvec[m["id"]])
            if s > max_sim[m["id"]]:
                max_sim[m["id"]] = s
    return selected
