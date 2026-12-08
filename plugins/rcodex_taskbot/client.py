"""rCodex TaskBots Hook HTTP 客户端，严格复用平台 PluginHttpClient。"""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import quote

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError, PluginHttpTimeoutError


VALID_BOT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
# 需求汇总请求可能携带数十 KB 上下文，跨国 Cloudflare 链路下 5 秒连接超时
# 偏紧，容易出现「连接 rCodex 超时」；总时限需覆盖网关排队与响应时间。
DEFAULT_CONNECT_TIMEOUT_SECONDS = 15.0
DEFAULT_TIMEOUT_SECONDS = 30.0
# rCodex 网关通常挂在 Cloudflare 后面，默认的 Python-urllib User-Agent 会被
# Cloudflare Error 1010（browser_signature_banned）直接拦截为 403。
DEFAULT_USER_AGENT = "Fulcrum-RCodexTaskBot/1.0"


class RCodexTaskBotError(RuntimeError):
    """调用 rCodex TaskBot Hook 接口失败时抛出的业务异常。"""

    def __init__(self, message: str, *, status_code: int | None = None, error_code: str = "rcodex_error"):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


def resolve_hook_token(raw_secret: Any, bot_id: str) -> str:
    """从加密配置中解析目标小助手对应的 Hook Token。

    支持两种写法：
    1. 直接填写单个令牌（如 `tbk_xxx`）；
    2. 多小助手映射，按行或逗号/分号分隔 `bot_id=tbk_xxx`（允许加 `default=tbk_xxx` 兜底）。
    """

    text = str(raw_secret or "").strip()
    if not text:
        return ""
    normalized_bot_id = str(bot_id or "").strip().lower()
    entries = [part.strip() for part in re.split(r"[\r\n,;]+", text) if part.strip()]
    if not entries:
        return ""
    if all("=" not in item for item in entries):
        return entries[0]

    mapping: dict[str, str] = {}
    for item in entries:
        key, sep, value = item.partition("=")
        if not sep:
            continue
        clean_key = key.strip().lower()
        clean_value = value.strip()
        if clean_key and clean_value:
            mapping[clean_key] = clean_value
    return mapping.get(normalized_bot_id) or mapping.get("default") or mapping.get("*") or ""


def normalize_base_url(raw_url: Any) -> str:
    """规范化 rCodex Gateway 根地址并校验协议合法性。"""

    value = str(raw_url or "").strip().rstrip("/")
    if not value:
        raise RCodexTaskBotError("尚未配置 rCodex Gateway 地址，请在机器人插件设置中填写。", error_code="missing_base_url")
    if not (value.startswith("http://") or value.startswith("https://")):
        raise RCodexTaskBotError("rCodex Gateway 地址必须以 http:// 或 https:// 开头。", error_code="invalid_base_url")
    return value


def normalize_bot_id(raw_bot_id: Any) -> str:
    """校验小助手标识格式，避免拼出非法 URL 路径。"""

    value = str(raw_bot_id or "").strip().lower()
    if not value:
        raise RCodexTaskBotError("尚未配置目标小助手 ID，请在插件或群设置中填写 bot_id。", error_code="missing_bot_id")
    if not VALID_BOT_ID_PATTERN.match(value):
        raise RCodexTaskBotError("小助手 ID 格式不正确，仅允许小写字母、数字、连字符和下划线。", error_code="invalid_bot_id")
    return value


class RCodexTaskBotClient:
    """通过 Scoped Bot Token 调用 rCodex Gateway 的开放 Hook 接口。"""

    def __init__(
        self,
        *,
        base_url: str,
        hook_token: str,
        http_client: PluginHttpClient | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self.base_url = normalize_base_url(base_url)
        self.hook_token = str(hook_token or "").strip()
        if not self.hook_token:
            raise RCodexTaskBotError("尚未配置对应小助手的 Hook Token。", error_code="missing_hook_token")
        self.http_client = http_client or PluginHttpClient()
        self.timeout_seconds = timeout_seconds

    def submit_task(
        self,
        *,
        bot_id: str,
        prompt: str,
        context: str = "",
        title: str = "",
        mode: str = "",
        idempotency_key: str = "",
        callback_url: str = "",
        source: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """向指定小助手异步提交新任务，立即返回任务单记录。"""

        body: dict[str, Any] = {"prompt": prompt}
        if context.strip():
            body["context"] = context
        if title.strip():
            body["title"] = title.strip()
        if mode.strip():
            body["mode"] = mode.strip()
        if idempotency_key.strip():
            body["idempotencyKey"] = idempotency_key.strip()
        if callback_url.strip():
            body["callbackUrl"] = callback_url.strip()
        if source:
            body["source"] = dict(source)
        extra_headers = {"Idempotency-Key": idempotency_key.strip()} if idempotency_key.strip() else None
        return self._call(
            "POST",
            f"/hooks/taskbots/{quote(normalize_bot_id(bot_id), safe='')}/tasks",
            json_body=body,
            extra_headers=extra_headers,
        )

    def get_task(self, *, bot_id: str, task_id: str) -> dict[str, Any]:
        """查询任务单最新状态、分析方案（planMarkdown）与交付结果（resultMarkdown）。"""

        return self._call(
            "GET",
            f"/hooks/taskbots/{quote(normalize_bot_id(bot_id), safe='')}/tasks/{quote(task_id.strip(), safe='')}",
        )

    def confirm_task(self, *, bot_id: str, task_id: str, note: str = "", operator: str = "") -> dict[str, Any]:
        """管理员确认方案并触发 Stage 2 正式研发执行。"""

        return self._call(
            "POST",
            f"/hooks/taskbots/{quote(normalize_bot_id(bot_id), safe='')}/tasks/{quote(task_id.strip(), safe='')}/confirm",
            json_body={"note": note, "operator": operator},
        )

    def revise_task(self, *, bot_id: str, task_id: str, note: str, operator: str = "") -> dict[str, Any]:
        """管理员提交修改意见并要求小助手重新分析出方案。"""

        return self._call(
            "POST",
            f"/hooks/taskbots/{quote(normalize_bot_id(bot_id), safe='')}/tasks/{quote(task_id.strip(), safe='')}/revise",
            json_body={"note": note, "operator": operator},
        )

    def cancel_task(self, *, bot_id: str, task_id: str, note: str = "", operator: str = "") -> dict[str, Any]:
        """取消等待确认、排队或执行中的任务单。"""

        return self._call(
            "POST",
            f"/hooks/taskbots/{quote(normalize_bot_id(bot_id), safe='')}/tasks/{quote(task_id.strip(), safe='')}/cancel",
            json_body={"note": note, "operator": operator},
        )

    def resolve_approval(
        self,
        *,
        bot_id: str,
        task_id: str,
        approval_id: str,
        decision: str,
        note: str = "",
    ) -> dict[str, Any]:
        """远程批准或拒绝执行过程中触发的高危操作审批。"""

        return self._call(
            "POST",
            f"/hooks/taskbots/{quote(normalize_bot_id(bot_id), safe='')}/tasks/{quote(task_id.strip(), safe='')}/approvals/{quote(approval_id.strip(), safe='')}",
            json_body={"decision": decision, "note": note},
        )

    def _call(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.hook_token}",
            "Accept": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        if extra_headers:
            headers.update(extra_headers)
        url = f"{self.base_url}{path}"
        try:
            response = self.http_client.request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                connect_timeout_seconds=DEFAULT_CONNECT_TIMEOUT_SECONDS,
                total_timeout_seconds=self.timeout_seconds,
                retry_count=1 if method == "GET" else 0,
            )
        except PluginHttpTimeoutError as exc:
            raise RCodexTaskBotError("连接 rCodex 超时，请稍后重试。", error_code="rcodex_timeout") from exc
        except PluginHttpError as exc:
            raise RCodexTaskBotError("无法连接到 rCodex 服务，请检查地址与网络连通性。", error_code="rcodex_network_error") from exc

        try:
            payload = response.json() if response.body else {}
        except ValueError:
            payload = {}

        if response.status_code >= 400:
            detail = ""
            error_code = f"http_{response.status_code}"
            if isinstance(payload, dict):
                detail = str(payload.get("message") or "").strip()
                error_code = str(payload.get("error") or error_code)
            if response.status_code == 401:
                detail = detail or "Hook Token 无效或与当前小助手不匹配。"
            elif response.status_code == 429:
                detail = detail or "调用频率过高，请稍后再试。"
            elif not detail:
                detail = f"rCodex 返回异常状态（HTTP {response.status_code}）。"
            raise RCodexTaskBotError(detail, status_code=response.status_code, error_code=error_code)

        if not isinstance(payload, dict):
            raise RCodexTaskBotError("rCodex 返回了无法识别的响应格式。", error_code="invalid_response")
        return payload
