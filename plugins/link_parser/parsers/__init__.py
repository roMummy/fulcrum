"""导入各平台解析器，完成注册。"""

from plugins.link_parser.parsers import bilibili, kuaishou, xhs

__all__ = ["bilibili", "kuaishou", "xhs"]
