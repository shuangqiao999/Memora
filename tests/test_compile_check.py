"""编译冒烟测试：验证所有模块可导入（参照 StrategyForge tests 模式）。"""
from __future__ import annotations


def test_compile_check():
    import memora
    from memora import config, main  # noqa: F401
    from memora.api import routes  # noqa: F401
    from memora.core import crypto, llm_client, prompts, providers, rules  # noqa: F401
    from memora.services import (  # noqa: F401
        container,
        memory_service,
        orchestrator,
        persona_service,
        safety,
        session_service,
        worker,
    )
    from memora.storage import (  # noqa: F401
        audit_store,
        db,
        job_store,
        memory_store,
        persona_store,
        session_store,
        settings_store,
    )

    assert memora.__version__
