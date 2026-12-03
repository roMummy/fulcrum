"""进程级应用元数据，供启动日志、FastAPI 实例和全站页脚共同读取。"""

from __future__ import annotations

import os
from pathlib import Path

from app.core.time import now_shanghai


APP_STARTED_AT = now_shanghai()
APP_ROOT = Path(__file__).resolve().parents[2]
APP_NAME = "Fulcrum"
APP_VERSION = os.getenv("FULCRUM_APP_VERSION", "").strip() or "1.0.0"
APP_REPOSITORY_URL = "https://github.com/liu-x-x-lab/fulcrum"
APP_REPOSITORY_SLUG = "liu-x-x-lab/fulcrum"
APP_LICENSE_NAME = "Apache-2.0"


def _detect_build_commit(root: Path = APP_ROOT) -> str:
    """在启动时解析短提交哈希：优先环境变量，其次只读读取 .git/HEAD（不启子进程）。"""

    env_commit = os.getenv("FULCRUM_BUILD_COMMIT", "").strip()
    if env_commit:
        return env_commit[:7]

    git_entry = root / ".git"
    try:
        git_dir = git_entry
        if git_entry.is_file():
            # 兼容 git worktree 指向独立 gitdir 的场景。
            pointer = git_entry.read_text(encoding="utf-8").strip()
            if pointer.startswith("gitdir:"):
                raw_dir = pointer.split(":", 1)[1].strip()
                git_dir = (root / raw_dir).resolve()
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        head = head_file.read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref_name = head.split(":", 1)[1].strip()
            ref_file = git_dir / ref_name
            if ref_file.is_file():
                commit = ref_file.read_text(encoding="utf-8").strip()
                return commit[:7]
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if not line or line.startswith(("#", "^")):
                        continue
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == ref_name:
                        return parts[0][:7]
            return ""
        return head[:7] if len(head) >= 7 else ""
    except OSError:
        return ""


APP_BUILD_COMMIT = _detect_build_commit()
APP_PROJECT_INFO = {
    "name": APP_NAME,
    "tagline": "开源多租户全渠道机器人运营平台",
    "open_source_notice": "遵循 Apache-2.0 协议开源，支持免费自托管、二次开发与商业使用。",
    "version": APP_VERSION,
    "commit": APP_BUILD_COMMIT,
    "version_label": f"v{APP_VERSION}" + (f" ({APP_BUILD_COMMIT})" if APP_BUILD_COMMIT else ""),
    "repository_url": APP_REPOSITORY_URL,
    "repository_slug": APP_REPOSITORY_SLUG,
    "license_name": APP_LICENSE_NAME,
    "license_url": f"{APP_REPOSITORY_URL}/blob/main/LICENSE",
    "releases_url": f"{APP_REPOSITORY_URL}/releases",
    "issues_url": f"{APP_REPOSITORY_URL}/issues",
}
