"""群聊与个人年终总结 / 月度总结报告生成引擎。

提供聊天记录与 AI 调用函数，即可产出单文件可翻页的独立 HTML 报告：
- stats：一次遍历算出全部确定性数字、特别时刻、关系和奖项。
- view：整理成前端渲染数据，以及交给模型的事实摘要。
- digest：超长材料自动分片与 8 合 1 逐级归并。
- writer：按段并行写回忆卡、逐字核对原话、写点睛文案并提供全字段兜底。
- page：将数据与 templates/ 中的样式脚本打包为单文件 HTML。
- runner：一步生成入口 generate_report 与命令行工具。
"""

from .digest import CHUNK_CHARS, ContextLengthError, LLMCallable, digest
from .page import report_page
from .runner import generate_report, make_openai_caller
from .stats import ReportStats
from .view import ReportMeta, build_view, facts
from .writer import DEFAULT_FOCUS, evidence_line, fallback_copy, report_copy

__all__ = [
    "CHUNK_CHARS",
    "ContextLengthError",
    "DEFAULT_FOCUS",
    "LLMCallable",
    "ReportMeta",
    "ReportStats",
    "build_view",
    "digest",
    "evidence_line",
    "facts",
    "fallback_copy",
    "generate_report",
    "make_openai_caller",
    "report_copy",
    "report_page",
]
