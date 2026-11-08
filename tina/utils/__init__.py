"""tina.utils —— 底层原语 + 上游辅助

这里装了两类东西：

1. **底层原语**（核心自己也依赖）：``env_reader`` / ``output_parser`` / ``url`` /
   ``usage`` / ``type_mapper`` / ``doc_parser`` / ``multimodal_formatter``。
   放这里是为了开发者能 ``from tina.utils import build_multimodal_message`` 直接用，
   不必关心它其实属于核心。
2. **上游辅助**（反过来依赖 ``tina.agent`` / ``tina.context``）：``coding_tools`` /
   ``coding_context`` / ``agent_worker`` / ``session_store`` / ``deepseek`` /
   ``multi_agent`` / ``tui``。

**所以这里全部用惰性导入**（PEP 562 模块级 ``__getattr__``）。原因：

    核心 ``tina.context`` 需要 ``tina.utils.multimodal_formatter``
      → 触发 ``tina.utils.__init__``
      → eager import 了 ``coding_context``
      → 它又 ``from tina.context import MultimodalContextManager``  ← 回到起点，成环

以前靠「谁先被导入」侥幸不炸，换个入口就 ImportError。惰性加载之后，
``from tina.utils import X`` 的便利一点不少，但不会触发整包级联。
"""

from importlib import import_module

#: 名字 -> 所在子模块
_LAZY = {
    # 底层原语
    "build_multimodal_message": ".multimodal_formatter",
    "Usage": ".usage",
    "UsageTracker": ".usage",
    # 上游辅助
    "AgentWorker": ".agent_worker",
    "enable_deepseek_reasoning_tools": ".deepseek",
    "SessionMeta": ".session_store",
    "SessionStore": ".session_store",
    "ensure_session_dir": ".session_store",
    "CodingTools": ".coding_tools",
    "CodingContextManager": ".coding_context",
}

__all__ = list(_LAZY)


def __getattr__(name: str):
    module_path = _LAZY.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_path, __name__), name)
    # 缓存到模块命名空间，后续访问直接命中，不再走 __getattr__
    globals()[name] = value
    return value


def __dir__():
    return sorted(__all__)
