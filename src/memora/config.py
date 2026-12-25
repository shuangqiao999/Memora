"""Memora 全局配置 — 本地单用户桌面工具（设计书审查报告 P0-1：模块化单体）。

只放非端点配置；LLM 端点解析一律走 core.providers。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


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


class MemoraConfig:
    """非端点配置（检索、抽取、安全、LLM 容错参数）。"""

    def __init__(self) -> None:
        self.project_root = _get_root()
        self.data_dir = _get_data_dir()
        self.db_path = Path(os.getenv("MEMORA_DB", str(self.data_dir / "memora.db")))
        self.host = os.getenv("MEMORA_HOST", "127.0.0.1")
        self.port = int(os.getenv("MEMORA_PORT", "8700"))

        # ── 记忆检索与注入（设计书 §8.2：默认最多注入 5-8 条）──
        self.memory_top_k = int(os.getenv("MEMORA_MEMORY_TOPK", "6"))
        self.memory_min_confidence = float(os.getenv("MEMORA_MEMORY_MIN_CONF", "0.5"))
        # 记忆注入的最低相关性打分（0-1），低于此值不注入，避免上下文污染
        self.memory_min_score = float(os.getenv("MEMORA_MEMORY_MIN_SCORE", "0.08"))

        # ── 会话上下文与摘要（设计书 §5.2）──
        self.context_recent_messages = int(os.getenv("MEMORA_CONTEXT_MESSAGES", "20"))
        self.summary_interval = int(os.getenv("MEMORA_SUMMARY_INTERVAL", "20"))

        # ── 记忆抽取（设计书 §5.3：规则优先、模型抽取、置信度阈值）──
        self.extraction_enabled = os.getenv("MEMORA_EXTRACTION", "1") == "1"
        self.llm_extraction_enabled = os.getenv("MEMORA_LLM_EXTRACTION", "1") == "1"
        self.extraction_min_confidence = float(os.getenv("MEMORA_EXTRACT_MIN_CONF", "0.6"))
        self.extraction_transcript_limit = int(os.getenv("MEMORA_EXTRACT_TRANSCRIPT", "20"))

        # ── 人格服务（设计书 §5.4/§7.2）──
        # 摘要类低影响更新自动写入草稿版本；风格/关系类高影响更新只生成提议待确认
        self.persona_auto_summary = os.getenv("MEMORA_PERSONA_AUTO_SUMMARY", "1") == "1"
        self.persona_llm_suggest = os.getenv("MEMORA_PERSONA_LLM_SUGGEST", "1") == "1"

        # ── 安全与危机（设计书 §5.6）──
        self.safety_enabled = os.getenv("MEMORA_SAFETY", "1") == "1"
        self.safety_llm_check = os.getenv("MEMORA_SAFETY_LLM", "0") == "1"

        # ── LLM 容错（参照 StrategyForge core/config.py 模式）──
        self.llm_max_retries = int(os.getenv("MEMORA_LLM_MAX_RETRIES", "3"))
        self.llm_timeout = float(os.getenv("MEMORA_LLM_TIMEOUT", "120.0"))
        self.llm_connect_timeout = float(os.getenv("MEMORA_LLM_CONNECT_TIMEOUT", "15.0"))
        self.llm_max_concurrent = int(os.getenv("MEMORA_LLM_MAX_CONCURRENT", "3"))
        self.llm_generation_timeout = float(os.getenv("MEMORA_LLM_GENERATION_TIMEOUT", "300.0"))


config = MemoraConfig()
