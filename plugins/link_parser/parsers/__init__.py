"""导入各平台解析器，完成注册。"""

from plugins.link_parser.parsers import bilibili, kuaishou, wechat_channel, xhs

__all__ = ["bilibili", "kuaishou", "wechat_channel", "xhs"]
