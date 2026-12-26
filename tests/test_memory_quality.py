"""记忆质量评估基线（v0.6.0）：检索质量离线 eval。

种子化合成语料（10 个主题 × 5 条记忆 + 3 条通用干扰项）与黄金查询集，
度量 recall@k 与 MRR（Mean Reciprocal Rank），并设阈值断言防止检索
质量回归（打分函数/阈值/排序的任何破坏性改动都会跌破基线）。

纯本地、零模型成本——字面路即默认检索配置（未配 Embedding 时混合
检索自动降级为字面路），评估的是用户开箱即得的质量。
"""
from __future__ import annotations

import pytest

from memora.services.container import Services

# 合成语料：每个主题 5 条记忆共享主题词，主题间词汇正交；
# 另有 3 条无主题词的通用干扰项（测跨主题抗干扰）
TOPICS: dict[str, list[str]] = {
    "奶茶": [
        "用户喜欢喝奶茶", "用户下班后常点奶茶", "奶茶是用户最爱的饮品",
        "用户说奶茶要三分糖", "用户最近想戒奶茶",
    ],
    "猫": [
        "用户养了一只叫咪咪的猫", "用户的猫咪咪最爱吃冻干",
        "用户每天陪猫咪咪玩耍", "猫咪咪喜欢趴在阳台晒太阳",
        "用户给咪咪买了新猫爬架",
    ],
    "跑步": [
        "用户每周二晚上去跑步", "用户跑步喜欢听播客",
        "用户刚完成一次十公里跑步", "用户打算报名下半年的跑步马拉松",
        "用户跑步时最怕下雨天",
    ],
    "咖啡": [
        "用户每天早上喝美式咖啡", "用户咖啡只喝浅烘的豆子",
        "用户同事总拉用户喝拿铁咖啡", "用户说咖啡喝多了心慌",
        "用户办公室放着一台咖啡机",
    ],
    "杭州": [
        "用户住在杭州西湖区", "用户周末常去杭州西湖边散步",
        "用户从杭州坐高铁出差", "用户觉得杭州的春天最美",
        "用户搬到杭州工作三年了",
    ],
    "吉他": [
        "用户周末弹吉他练歌", "用户新买了一把木吉他",
        "用户想学吉他弹晴天", "用户的吉他放在客厅角落",
        "用户吉他弦断了还没换",
    ],
    "加班": [
        "用户这周连续加班三天", "用户抱怨加班太多睡眠不足",
        "用户加班后靠看剧放松", "用户项目交期的前经常加班",
        "用户想换一份不加班的工作",
    ],
    "火锅": [
        "用户冬天特别爱吃火锅", "用户和室友每周吃一次火锅",
        "用户吃火锅必点毛肚", "用户觉得重庆火锅最正宗",
        "用户吃火锅绝不放香菜",
    ],
    "考研": [
        "用户准备明年考研", "用户考研考计算机专业",
        "用户考研数学复习到线性代数", "用户说考研压力很大",
        "用户考研目标是浙大",
    ],
    "烘焙": [
        "用户周末喜欢在家烘焙", "用户烤的曲奇被同事夸",
        "用户新买了烤箱做烘焙", "用户烘焙总是做不好马卡龙",
        "用户想开一家烘焙工作室",
    ],
}
DISTRACTORS = [
    "用户喜欢安静的夜晚", "用户最近心情不错", "用户每周和朋友聚餐",
]

# 黄金查询 → 主题（期望命中该主题全部 5 条记忆）
GOLDEN: dict[str, str] = {
    "用户喜欢喝什么奶茶": "奶茶",
    "用户的猫咪咪最近怎么样": "猫",
    "用户跑步坚持得怎么样": "跑步",
    "用户每天喝什么咖啡": "咖啡",
    "用户在杭州生活得怎么样": "杭州",
    "用户吉他练得怎么样了": "吉他",
    "用户加班多不多": "加班",
    "用户吃火锅有什么讲究": "火锅",
    "用户考研准备得怎么样": "考研",
    "用户烘焙做得怎么样": "烘焙",
}

K = 5  # recall@k 的 k


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "quality.db")
    yield s
    s.close()


def _seed(s: Services) -> dict[str, list[str]]:
    """种子化语料；返回 主题 → 记忆 ID 列表（黄金查询的期望集合）。"""
    expected: dict[str, list[str]] = {}
    n = 0
    for topic, contents in TOPICS.items():
        ids = []
        for c in contents:
            mid = f"m{n:03d}"
            n += 1
            s.memories.insert({"id": mid, "type": "fact", "content": c,
                               "confidence": 0.9, "status": "confirmed"})
            ids.append(mid)
        expected[topic] = ids
    for c in DISTRACTORS:
        s.memories.insert({"id": f"d{n:03d}", "type": "fact", "content": c,
                           "confidence": 0.9, "status": "confirmed"})
        n += 1
    return expected


def _metrics(s: Services, expected: dict[str, list[str]]):
    """对全部黄金查询计算平均 recall@K 与 MRR。"""
    recalls: list[float] = []
    mrrs: list[float] = []
    for query, topic in GOLDEN.items():
        ids = [m["id"] for m in s.memory_service.search(query, limit=K)]
        exp = set(expected[topic])
        recalls.append(len(exp & set(ids)) / len(exp))
        first = next((i for i, mid in enumerate(ids, 1) if mid in exp), None)
        mrrs.append(1.0 / first if first else 0.0)
    n = len(GOLDEN)
    return sum(recalls) / n, sum(mrrs) / n


def test_corpus_sanity(svc):
    """语料自检：主题数/记忆数/查询数符合设计（防手滑改坏基线）。"""
    expected = _seed(svc)
    assert len(expected) == len(TOPICS) == 10
    assert all(len(v) == 5 for v in expected.values())
    assert len(DISTRACTORS) == 3
    assert len(GOLDEN) == 10
    assert set(GOLDEN.values()) == set(TOPICS)


def test_retrieval_quality_meets_floor(svc):
    """检索质量基线：recall@5 与 MRR 不得低于阈值。

    阈值按实测值留边际标定；打分函数、相关性阈值或排序逻辑的破坏性
    改动会让指标跌破基线而在此报警（质量回归守卫）。
    """
    expected = _seed(svc)
    recall, mrr = _metrics(svc, expected)
    # 实测基线 recall@5=0.90 / MRR=1.00，留边际标定阈值
    assert recall >= 0.88, f"recall@{K} 跌破基线：{recall:.2f}"
    assert mrr >= 0.95, f"MRR 跌破基线：{mrr:.2f}"


def test_quality_eval_reports_per_query(svc, capsys):
    """逐查询指标可观测：pytest -s 时输出每条查询的命中情况（调参用）。"""
    expected = _seed(svc)
    lines = []
    for query, topic in GOLDEN.items():
        ids = [m["id"] for m in svc.memory_service.search(query, limit=K)]
        exp = set(expected[topic])
        hit = len(exp & set(ids))
        lines.append(f"{query} → 主题[{topic}] 命中 {hit}/{len(exp)}")
    recall, mrr = _metrics(svc, expected)
    lines.append(f"平均 recall@{K}={recall:.3f} MRR={mrr:.3f}")
    print("\n".join(lines))  # noqa: T201 — 评估报告即测试输出
    captured = capsys.readouterr().out
    assert "平均 recall" in captured
