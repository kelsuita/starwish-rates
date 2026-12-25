#!/usr/bin/env python3
"""把 rates.json 同步到 Gitee 仓库（仅用 Python 标准库，走 Gitee OpenAPI v5）。

需要的环境变量：
- GITEE_TOKEN   必填，Gitee 私人令牌（在 Gitee「设置 → 安全设置 → 私人令牌」生成）；
- GITEE_REPO    必填，格式 `owner/repo`，例如 `kelsuita/starwish-rates`；
- GITEE_BRANCH  可选，默认 `master`；
- GITEE_PATH    可选，Gitee 仓库内的目标路径，默认 `rates.json`。

未配置 GITEE_TOKEN 或仍是占位仓库名时，只打印提示并正常退出（不阻塞工作流）。
Gitee 侧内容与本地一致时不产生提交；只有内容不同才新建/更新文件。
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

GITEE_API = "https://gitee.com/api/v5"
RATES_PATH = Path(__file__).resolve().parents[2] / "rates.json"
TIMEOUT = 30
PLACEHOLDER_REPO = "your-gitee-name/starwish-rates"
USER_AGENT = "starwish-rates-sync/1.0 (+GitHub Actions)"


def log(msg: str) -> None:
    print(f"[gitee] {msg}")


def api_request(
    method: str,
    url: str,
    token: str,
    form: dict[str, str] | None = None,
) -> tuple[int, str]:
    """发送请求，返回 (status_code, body_text)；HTTP 错误不抛异常。"""
    data = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError) as exc:
        return 0, f"网络错误: {exc}"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    token = os.environ.get("GITEE_TOKEN", "").strip()
    repo = os.environ.get("GITEE_REPO", "").strip()
    branch = os.environ.get("GITEE_BRANCH", "").strip() or "master"
    path = os.environ.get("GITEE_PATH", "").strip() or "rates.json"

    if not token:
        log("未配置 GITEE_TOKEN，跳过 Gitee 同步。")
        return 0
    if not repo or repo == PLACEHOLDER_REPO or repo.count("/") != 1:
        log(f"GITEE_REPO 未正确配置（当前: {repo!r}），跳过 Gitee 同步。")
        return 0

    owner, repo_name = repo.split("/", 1)
    owner = owner.strip()
    repo_name = repo_name.strip()
    path = path.lstrip("/")
    if not owner or not repo_name or not path:
        log(f"Gitee 配置不完整（repo={repo!r}, path={path!r}），跳过 Gitee 同步。")
        return 0

    try:
        raw_content = RATES_PATH.read_bytes()
    except OSError as exc:
        log(f"读取 {RATES_PATH} 失败: {exc}")
        return 1
    # 统一成 LF，避免 Windows 工作区（CRLF）与仓库内容（LF）被误判为不一致
    normalized = raw_content.replace(b"\r\n", b"\n")
    content_b64 = base64.b64encode(normalized).decode("ascii")

    encoded_path = urllib.parse.quote(path, safe="/")
    file_api = f"{GITEE_API}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo_name, safe='')}/contents/{encoded_path}"
    meta_url = f"{file_api}?{urllib.parse.urlencode({'ref': branch})}"

    # 1) 查询目标文件是否已存在；已存在时拿到 sha，并比对内容是否已一致
    status, body = api_request("GET", meta_url, token)
    sha: str | None = None
    if status == 200:
        try:
            meta = json.loads(body)
        except json.JSONDecodeError:
            meta = None
        if isinstance(meta, dict) and isinstance(meta.get("sha"), str):
            sha = meta["sha"]
        else:
            log(f"Gitee 返回了意外的文件信息，跳过同步: {body[:200]}")
            return 1
        remote_b64 = meta.get("content")
        if isinstance(remote_b64, str):
            try:
                remote_content = base64.b64decode(remote_b64).replace(b"\r\n", b"\n")
                if remote_content == normalized:
                    log("Gitee 侧 rates.json 与本地一致，无需同步。")
                    return 0
            except (ValueError, binascii.Error):
                pass  # content 字段异常时忽略，继续走更新流程
    elif status == 404:
        sha = None  # 文件不存在，走新建
    else:
        log(f"查询 Gitee 文件失败: HTTP {status} {body[:300]}")
        return 1

    form: dict[str, str] = {
        "access_token": token,
        "content": content_b64,
        "message": "chore: sync rates.json from GitHub [skip ci]",
        "branch": branch,
    }

    def push(sha_value: str | None) -> tuple[int, str]:
        payload = dict(form)
        if sha_value:
            payload["sha"] = sha_value
            return api_request("PUT", file_api, token, form=payload)
        return api_request("POST", file_api, token, form=payload)

    # 2) 新建或更新；更新遇到 sha 过期时重新获取 sha 再试一次
    status, body = push(sha)
    if status in (200, 201):
        action = "更新" if sha else "新建"
        log(f"已同步 rates.json 到 https://gitee.com/{owner}/{repo_name}（分支 {branch}，{action}成功）")
        return 0

    if sha and status in (400, 409, 422):
        log(f"更新失败（HTTP {status}），重新获取 sha 后重试一次: {body[:200]}")
        get_status, get_body = api_request("GET", meta_url, token)
        if get_status == 200:
            try:
                new_sha = json.loads(get_body).get("sha")
            except (json.JSONDecodeError, AttributeError):
                new_sha = None
            if isinstance(new_sha, str) and new_sha:
                status, body = push(new_sha)
                if status in (200, 201):
                    log(f"已同步 rates.json 到 https://gitee.com/{owner}/{repo_name}（分支 {branch}，更新成功）")
                    return 0

    log(f"同步到 Gitee 失败: HTTP {status} {body[:300]}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
