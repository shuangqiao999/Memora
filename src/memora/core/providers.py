"""统一模型供应商注册表 — LLM 端点唯一来源（参照 StrategyForge core/providers.py）。

解析优先级：data/memora_config.json > MEMORA_LLM_* 环境变量 > 内置目录。
全部供应商走 OpenAI 兼容协议（Bearer + /chat/completions），避免绑定单一厂商
（设计书 §2-7「模型可替换」）。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class ProviderDef:
    slug: str
    name: str
    base_url: str = ""
    note: str = ""
    is_local: bool = False
    needs_key: bool = True


PROVIDER_CATALOG: dict[str, ProviderDef] = {
    "deepseek": ProviderDef("deepseek", "DeepSeek 深度求索", "https://api.deepseek.com/v1"),
    "kimi": ProviderDef("kimi", "Kimi 月之暗面", "https://api.moonshot.cn/v1"),
    "zhipu": ProviderDef("zhipu", "智谱AI GLM", "https://open.bigmodel.cn/api/paas/v4"),
    "dashscope": ProviderDef(
        "dashscope", "阿里云百炼 DashScope",
        "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "siliconflow": ProviderDef(
        "siliconflow", "硅基流动 SiliconFlow", "https://api.siliconflow.cn/v1"),
    "volcengine": ProviderDef(
        "volcengine", "火山引擎·豆包", "https://ark.cn-beijing.volces.com/api/v3"),
    "qianfan": ProviderDef("qianfan", "百度千帆", "https://qianfan.baidubce.com/v2"),
    "hunyuan": ProviderDef("hunyuan", "腾讯混元", "https://hunyuan.cloud.tencent.com/v1"),
    "openai": ProviderDef("openai", "OpenAI", "https://api.openai.com/v1"),
    "ollama": ProviderDef(
        "ollama", "Ollama（本地）", "http://localhost:11434/v1",
        is_local=True, needs_key=False, note="本地运行，无需 API Key"),
    "lmstudio": ProviderDef(
        "lmstudio", "LM Studio（本地）", "http://127.0.0.1:1234/v1",
        is_local=True, needs_key=False, note="本地运行，无需 API Key"),
    "custom": ProviderDef(
        "custom", "自定义 OpenAI 兼容", "",
        needs_key=False, note="填写任意 OpenAI 兼容服务地址"),
}


@dataclass
class LLMSettings:
    """用户持久化的模型配置（data/memora_config.json）。"""

    provider: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""

    def is_configured(self) -> bool:
        base, _, _model = resolve(self)
        return bool(base and _model)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "LLMSettings":
        return cls(
            provider=str(data.get("provider", "")),
            base_url=str(data.get("base_url", "")),
            api_key=str(data.get("api_key", "")),
            model=str(data.get("model", "")),
        )


_CONFIG_FILENAME = "memora_config.json"


def _config_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / _CONFIG_FILENAME


def load_llm_settings(data_dir: str | Path) -> LLMSettings:
    path = _config_path(data_dir)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return LLMSettings.from_dict(data if isinstance(data, dict) else {})
        except Exception:
            logger.warning("模型配置文件损坏，忽略：%s", path)
    return LLMSettings()


def save_llm_settings(data_dir: str | Path, settings: LLMSettings) -> None:
    path = _config_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(settings.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def resolve(settings: LLMSettings) -> tuple[str, str, str]:
    """解析生效端点，返回 (base_url, api_key, model)。

    优先级：持久化配置 > 环境变量 > 供应商目录默认地址。
    """
    base_url = settings.base_url.strip()
    api_key = settings.api_key.strip()
    model = settings.model.strip()

    # 选了目录供应商但未填地址 → 用目录默认地址
    if not base_url and settings.provider in PROVIDER_CATALOG:
        base_url = PROVIDER_CATALOG[settings.provider].base_url

    # 环境变量兜底（开发调试用）
    base_url = base_url or os.getenv("MEMORA_LLM_BASE", "")
    api_key = api_key or os.getenv("MEMORA_LLM_KEY", "")
    model = model or os.getenv("MEMORA_LLM_MODEL", "")
    return base_url.strip(), api_key.strip(), model.strip()


def list_providers() -> list[dict]:
    return [asdict(p) for p in PROVIDER_CATALOG.values()]
