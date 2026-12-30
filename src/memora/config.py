"""Memora 全局配置 — 本地单用户桌面工具（设计书审查报告 P0-1：模块化单体）。

只放非端点配置；LLM 端点解析一律走 core.providers。
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def _get_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path.cwd()


def _get_data_dir() -> Path:
    env_data = os.getenv("MEMORA_DATA_DIR", "")
    if env_data:
        p = Path(env_data)
        return p if p.is_absolute() else _get_root() / env_data
    if getattr(sys, "frozen", False):
        # 打包安装后：数据放用户目录（避免安装目录只读），与源码版 data/ 对应
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Memora"
    return _get_root() / "data"


def _env_int(name: str, default: int,
             lo: int | None = None, hi: int | None = None) -> int:
    """环境变量整数解析：值非法回退默认并告警（v0.17.5）。

    此前裸 int(os.getenv(...))：环境变量手误（如 MEMORA_PORT=abc）
    会让整个应用在 import 阶段崩溃，用户无从知晓原因。

    v0.17.6（B-L16）：lo/hi 提供范围钳制——越界值钳到边界并告警：
    格式防线只防手误不防语义非法（MEMORA_MEMORY_TOPK=-1 会让 SQL
    LIMIT 无限制、MEMORA_PORT=99999 会让启动崩溃），有界参数须同时
    防「合法但非法语义」的值。
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("环境变量 %s=%r 不是合法整数，回退默认值 %d",
                       name, raw, default)
        return default
    if lo is not None and value < lo:
        logger.warning("环境变量 %s=%r 低于下限 %d，钳制为 %d",
                       name, raw, lo, lo)
        return lo
    if hi is not None and value > hi:
        logger.warning("环境变量 %s=%r 高于上限 %d，钳制为 %d",
                       name, raw, hi, hi)
        return hi
    return value


def _env_float(name: str, default: float,
               lo: float | None = None, hi: float | None = None) -> float:
    """环境变量浮点解析：值非法回退默认并告警（同 _env_int 理由）。

    lo/hi 范围钳制语义同 _env_int（v0.17.6 B-L16）。
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("环境变量 %s=%r 不是合法数值，回退默认值 %s",
                       name, raw, default)
        return default
    if lo is not None and value < lo:
        logger.warning("环境变量 %s=%r 低于下限 %s，钳制为 %s",
                       name, raw, lo, lo)
        return lo
    if hi is not None and value > hi:
        logger.warning("环境变量 %s=%r 高于上限 %s，钳制为 %s",
                       name, raw, hi, hi)
        return hi
    return value


class MemoraConfig:
    """非端点配置（检索、抽取、安全、LLM 容错参数）。"""

    def __init__(self) -> None:
        self.project_root = _get_root()
        self.data_dir = _get_data_dir()
        self.db_path = Path(os.getenv("MEMORA_DB", str(self.data_dir / "memora.db")))
        self.host = os.getenv("MEMORA_HOST", "127.0.0.1")
        # 端口越界（如 99999）会让 uvicorn 启动崩溃——钳到合法区间（B-L16）
        self.port = _env_int("MEMORA_PORT", 8700, lo=1, hi=65535)

        # ── 记忆检索与注入（设计书 §8.2：默认最多注入 5-8 条）──
        # top_k 进 SQL LIMIT：-1 = 无限制全量注入、0 = 恒空——钳 1..100
        self.memory_top_k = _env_int("MEMORA_MEMORY_TOPK", 6, lo=1, hi=100)
        # 置信度语义域 0..1：越界值会让过滤恒真/恒假（B-L16）
        self.memory_min_confidence = _env_float(
            "MEMORA_MEMORY_MIN_CONF", 0.5, lo=0.0, hi=1.0)
        # 记忆注入的最低相关性打分（0-1），低于此值不注入，避免上下文污染
        self.memory_min_score = _env_float(
            "MEMORA_MEMORY_MIN_SCORE", 0.08, lo=0.0, hi=1.0)

        # ── 语义检索（混合检索：sqlite-vec 向量索引 + RRF 融合）──
        # 向量 KNN 取回的候选数（再经有效性与距离阈值过滤后参与融合）；
        # 负值/0 会让 KNN 恒空、检索退化（B-L16）
        self.vector_top_k = _env_int("MEMORA_VECTOR_TOPK", 24, lo=1, hi=1000)
        # 余弦距离阈值（0-2）：超过视为语义不相关，直接排除；-1 之类
        # 越界值会让检索恒空（B-L16）
        self.vector_max_distance = _env_float(
            "MEMORA_VECTOR_MAX_DISTANCE", 0.62, lo=0.0, hi=2.0)
        # RRF（Reciprocal Rank Fusion）融合常数，学术标准值 60；负值参与
        # 1/(k+rank+1) 融合公式有除零/负分风险（B-L16）
        self.rrf_k = _env_int("MEMORA_RRF_K", 60, lo=0)
        # Embedding 调用超时（秒）与回填批大小
        self.embed_timeout = _env_float("MEMORA_EMBED_TIMEOUT", 10.0)
        self.embed_batch_size = _env_int("MEMORA_EMBED_BATCH", 16)

        # ── 记忆图谱（参照 openakita 关系图谱：相似度边 + LLM 关系边）──
        # 图谱节点上限（按时间取最近的已确认记忆，防止大规模渲染卡顿）
        self.graph_max_nodes = _env_int("MEMORA_GRAPH_MAX_NODES", 160)
        # 相似度边阈值（余弦距离 0-2）：小于等于此值连边；0.5 ≈ 相似度 0.5
        # （越界钳制同 vector_max_distance，B-L16）
        self.graph_edge_max_distance = _env_float(
            "MEMORA_GRAPH_EDGE_DISTANCE", 0.5, lo=0.0, hi=2.0)
        # 每个节点最多保留的最近邻边数（控制图密度，避免毛线球）
        self.graph_max_edges_per_node = _env_int(
            "MEMORA_GRAPH_EDGES_PER_NODE", 4)
        # LLM 关系抽取：单次喂给模型的候选记忆条数上限
        self.graph_relation_candidates = _env_int(
            "MEMORA_GRAPH_RELATION_CANDIDATES", 80)

        # ── 会话上下文与摘要（设计书 §5.2）──
        self.context_recent_messages = _env_int("MEMORA_CONTEXT_MESSAGES", 20)
        self.summary_interval = _env_int("MEMORA_SUMMARY_INTERVAL", 20)

        # ── 记忆抽取（设计书 §5.3：规则优先、模型抽取、置信度阈值）──
        self.extraction_enabled = os.getenv("MEMORA_EXTRACTION", "1") == "1"
        self.llm_extraction_enabled = os.getenv("MEMORA_LLM_EXTRACTION", "1") == "1"
        self.extraction_min_confidence = _env_float("MEMORA_EXTRACT_MIN_CONF", 0.6)
        self.extraction_transcript_limit = _env_int("MEMORA_EXTRACT_TRANSCRIPT", 20)

        # ── 人格服务（设计书 §5.4/§7.2）──
        # 摘要类低影响更新自动写入草稿版本；风格/关系类高影响更新只生成提议待确认
        self.persona_auto_summary = os.getenv("MEMORA_PERSONA_AUTO_SUMMARY", "1") == "1"
        self.persona_llm_suggest = os.getenv("MEMORA_PERSONA_LLM_SUGGEST", "1") == "1"

        # ── 安全与危机（设计书 §5.6）──
        self.safety_enabled = os.getenv("MEMORA_SAFETY", "1") == "1"
        # LLM 语义安检：部署级强制开关（用户开关在隐私设置 safety_llm_check，
        # 两者取或）；超时即放弃语义结果、回退关键词基线，绝不阻断聊天。
        self.safety_llm_check = os.getenv("MEMORA_SAFETY_LLM", "0") == "1"
        # 超时默认 20s（原 8s）：本地模型网关在重负载（如刚完成图片理解）后
        # 可能数十秒不响应，过短的超时会让探测被客户端取消——网关日志留下
        # 「错误请求」、消息白等一段才开讲。放宽后多数慢响应能正常完成；
        # 仍可用环境变量 MEMORA_SAFETY_LLM_TIMEOUT 覆盖。
        self.safety_llm_timeout = _env_float("MEMORA_SAFETY_LLM_TIMEOUT", 20.0)

        # ── LLM 容错（参照 StrategyForge core/config.py 模式）──
        self.llm_max_retries = _env_int("MEMORA_LLM_MAX_RETRIES", 3)
        self.llm_timeout = _env_float("MEMORA_LLM_TIMEOUT", 120.0)
        self.llm_connect_timeout = _env_float("MEMORA_LLM_CONNECT_TIMEOUT", 15.0)
        self.llm_max_concurrent = _env_int("MEMORA_LLM_MAX_CONCURRENT", 3)
        self.llm_generation_timeout = _env_float("MEMORA_LLM_GENERATION_TIMEOUT", 300.0)


config = MemoraConfig()
