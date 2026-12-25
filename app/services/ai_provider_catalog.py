"""Built-in templates and public model metadata from the pinned OMP catalog."""

import json
import re
from pathlib import Path


GROUPS = ("国际", "国内", "聚合与网关", "其他", "自定义")
BLANK_TEMPLATES = (
    ("custom-openai", "OpenAI 兼容", "chat_completions"),
    ("custom-anthropic", "Anthropic 兼容", "anthropic_messages"),
    ("custom-gemini", "Gemini 兼容", "gemini_generate_content"),
)
TEMPLATES = {row["id"]: row for row in json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))}
TEMPLATES.update({key: {"id": key, "name": name, "group": "自定义", "protocol": protocol, "addresses": {},
                        "regions": {}, "keyless": False, "reason": "", "models": {}, "non_chat": []}
                  for key, name, protocol in BLANK_TEMPLATES})


def model_series(model_id: str, options: dict) -> str:
    return options.get("series") or re.split(r"[-_:\\.]", model_id.rsplit("/", 1)[-1], maxsplit=1)[0] or "其他"
