"""统一模型供应商注册表 — LLM 端点唯一来源（参照 StrategyForge core/providers.py）。

解析优先级：data/memora_config.json > MEMORA_LLM_* 环境变量 > 内置目录。
全部供应商走 OpenAI 兼容协议（Bearer + /chat/completions），避免绑定单一厂商
（设计书 §2-7「模型可替换」）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 降级链最多备用模型数（API 层稳健上限；设置页 UI 限 3 个）
MAX_FALLBACKS = 5


def _clean_fallbacks(raw: Any) -> list[dict]:
    """规范化备用模型列表（备份文件/请求体属不可信输入）。

    仅保留 model 非空的字典项；地址与 Key 可留空（运行时复用主模型
    配置）；截断到 MAX_FALLBACKS 条。
    """
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if len(out) >= MAX_FALLBACKS:
            break
        if not isinstance(item, dict):
            continue
        model = str(item.get("model") or "").strip()
        if not model:
            continue
        out.append({"base_url": str(item.get("base_url") or "").strip(),
                    "api_key": str(item.get("api_key") or "").strip(),
                    "model": model})
    return out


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
    # 模型降级链（v0.16.0）：[{base_url, api_key, model}, …]；
    # 地址/Key 留空表示复用主模型配置，model 必填
    fallbacks: list[dict] = field(default_factory=list)

    def is_configured(self) -> bool:
        base, _, _model = resolve(self)
        return bool(base and _model)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> LLMSettings:
        return cls(
            provider=str(data.get("provider", "")),
            base_url=str(data.get("base_url", "")),
            api_key=str(data.get("api_key", "")),
            model=str(data.get("model", "")),
            fallbacks=_clean_fallbacks(data.get("fallbacks")),
        )


_CONFIG_FILENAME = "memora_config.json"

# 配置落盘写锁（v0.17.1）：主循环（保存模型配置）与 QQ 机器人线程
# （remember_push_target）会并发写同一个 memora_config.json。锁串行化
# 「写临时文件 → 原子替换」，避免两个写者交错写同一临时文件。
_save_lock = threading.Lock()

# 配置读-改-写整体互斥（v0.17.2）：_save_lock 只串行化「写盘一刻」，但
# 「读快照 → 改一个键 → 整文件写回」跨主循环与 QQ 线程并发时，后写者会以
# 自己读到的旧快照覆盖先写者的更新（如换模型保存成功后又被 QQ 线程的旧
# 快照写回、配置静默回退）。此锁把整个读-改-写包成临界区。四个写者共用：
# save_llm_settings / save_embedding_settings（本模块）与 save_qq_settings /
# remember_push_target（qq_bot 导入本锁）。
_rmw_lock = threading.RLock()


def _config_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / _CONFIG_FILENAME


# v0.17.6（配置读盘缓存）：get_llm 等高频路径经 load_llm_settings /
# load_embedding_settings 反复读同一配置文件。按 (mtime_ns, size) 缓存解析
# 结果，文件未变即免重复磁盘读 + JSON 解析。_save_raw 走 os.replace 必然
# 改变 mtime，缓存自动失效（无需显式 invalidate，QQ 线程写入同样生效）。
# 命中返回浅副本——杜绝调用方（如 save_llm_settings 的读-改-写 raw.update）
# 污染缓存；配置变更低频且用户触发，极小竞态窗口内的读到旧值会在下轮
# stat-miss 时自愈。
_config_cache: dict[Path, tuple[int, int, dict]] = {}
_cache_lock = threading.Lock()


def _load_raw(data_dir: str | Path) -> dict:
    """读取配置 JSON 原文（损坏文件视为空，不阻塞启动）。带 mtime 缓存。"""
    path = _config_path(data_dir)
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        # 文件不存在：不缓存（探测本身已是一次 stat，开销可忽略），返回空配置
        return {}
    with _cache_lock:
        cached = _config_cache.get(path)
        if cached is not None and cached[0] == key[0] and cached[1] == key[1]:
            return dict(cached[2])  # 浅副本：防调用方污染缓存
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data = data if isinstance(data, dict) else {}
        except Exception:
            logger.warning("模型配置文件损坏，忽略：%s", path)
            data = {}
    else:
        data = {}
    with _cache_lock:
        _config_cache[path] = (key[0], key[1], data)
    return dict(data)


def _save_raw(data_dir: str | Path, data: dict) -> None:
    path = _config_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 原子写（v0.17.1）：写同目录临时文件后 os.replace 原子改名，并发读者
    # （主循环 get_llm / QQ 线程）要么见完整旧文件、要么见完整新文件，绝不
    # 是半截——此前裸 write_text 可能让读者读到截断文件，异常处理后按「空
    # 配置」处理（瞬时表现为「模型未配置」）。写锁防两写者交错写同一临时文件。
    with _save_lock:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)


def load_llm_settings(data_dir: str | Path) -> LLMSettings:
    return LLMSettings.from_dict(_load_raw(data_dir))


def save_llm_settings(data_dir: str | Path, settings: LLMSettings) -> None:
    # 合并写入：保留文件中 "embedding" 等其他键。整体持读-改-写锁（v0.17.2）：
    # 与 QQ 线程并发写同一配置文件时，不以旧快照覆盖对方的更新。
    with _rmw_lock:
        raw = _load_raw(data_dir)
        raw.update(settings.to_dict())
        _save_raw(data_dir, raw)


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


@dataclass
class EmbeddingSettings:
    """语义检索（embedding）配置 — 与 LLM 共用 memora_config.json 的 "embedding" 键。

    base_url / api_key 留空时复用聊天模型的端点与密钥（BYOK）；
    model 为启用语义检索的必填项；dim=0 表示从响应自动探测维度。
    """

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    dim: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> EmbeddingSettings:
        data = data if isinstance(data, dict) else {}
        try:
            dim = int(data.get("dim") or 0)
        except (TypeError, ValueError):
            dim = 0
        return cls(
            base_url=str(data.get("base_url", "")),
            api_key=str(data.get("api_key", "")),
            model=str(data.get("model", "")),
            dim=max(0, dim),
        )


def load_embedding_settings(data_dir: str | Path) -> EmbeddingSettings:
    return EmbeddingSettings.from_dict(_load_raw(data_dir).get("embedding"))


def save_embedding_settings(data_dir: str | Path,
                            emb: EmbeddingSettings) -> None:
    # 整体持读-改-写锁（v0.17.2）：与 save_llm_settings / QQ 线程并发时
    # 不以旧快照覆盖对方的更新。
    with _rmw_lock:
        raw = _load_raw(data_dir)
        raw["embedding"] = emb.to_dict()
        _save_raw(data_dir, raw)


def resolve_embeddings(embedding: EmbeddingSettings,
                       chat: LLMSettings) -> tuple[str, str, str]:
    """解析生效的 embedding 端点，返回 (base_url, api_key, model)。

    优先级：专用配置 > 复用聊天模型端点 > 环境变量兜底（MEMORA_EMBED_MODEL）。
    """
    chat_base, chat_key, _ = resolve(chat)
    base_url = embedding.base_url.strip() or chat_base
    api_key = embedding.api_key.strip() or chat_key
    model = embedding.model.strip() or os.getenv("MEMORA_EMBED_MODEL", "")
    return base_url.strip(), api_key.strip(), model.strip()


def list_providers() -> list[dict]:
    return [asdict(p) for p in PROVIDER_CATALOG.values()]
