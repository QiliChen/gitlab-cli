#!/usr/bin/env python3
"""gls —— 面向老版本 GitLab 的轻量命令行客户端。

针对 GitLab 10.x (REST API v4) 开发，零第三方依赖；新版本亦可使用。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener

CLI_VERSION = "0.5.1"
SCHEMA_VERSION = 1
CONFIG_DIR = Path(os.getenv("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "gitlab-cli"
CONFIG_PATH = CONFIG_DIR / ".env"
DEFAULT_BASE_URL = "https://gitlab.example.com"
DEFAULT_PROTECTED_BRANCHES = "master"

STATE_COLOR = {
    "opened": "32",
    "merged": "35",
    "closed": "31",
    "success": "32",
    "failed": "31",
    "running": "36",
    "pending": "33",
    "canceled": "90",
    "skipped": "90",
    "active": "32",
}


class GitLabError(RuntimeError):
    pass


# ---------- 基础工具 ----------

def use_color() -> bool:
    return sys.stdout.isatty() and os.getenv("NO_COLOR") is None


def paint(text: str, code: str) -> str:
    if not use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def state_tag(state: str) -> str:
    return paint(state, STATE_COLOR.get(state, "0"))


def want_compact(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "compact", False))


def want_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False) or getattr(args, "compact", False))


def emit_json(
    data: Any,
    *,
    ok: bool = True,
    compact: bool = False,
    stream: Any = None,
) -> None:
    target = sys.stdout if stream is None else stream
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
    }
    if ok:
        payload["data"] = data
    else:
        payload["error"] = data
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":") if compact else None,
            indent=None if compact else 2,
        ),
        file=target,
    )


def humanize_time(iso: str | None) -> str:
    if not iso:
        return "-"
    try:
        stamp = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    delta = datetime.now(timezone.utc) - stamp
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}秒前"
    if seconds < 3600:
        return f"{seconds // 60}分钟前"
    if seconds < 86400:
        return f"{seconds // 3600}小时前"
    if seconds < 86400 * 30:
        return f"{seconds // 86400}天前"
    return stamp.astimezone().strftime("%Y-%m-%d")


def parallel_map(func: Any, items: list[str], workers: int = 8) -> dict[str, Any]:
    """守护线程并发 map：Ctrl+C 可立即退出，不会被 atexit join 卡住。"""
    results: dict[str, Any] = {}
    tasks: queue.Queue[str] = queue.Queue()
    for item in items:
        tasks.put(item)

    def worker() -> None:
        while True:
            try:
                item = tasks.get_nowait()
            except queue.Empty:
                return
            results[item] = func(item)

    threads = [
        threading.Thread(target=worker, daemon=True)
        for _ in range(max(1, min(workers, len(items))))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()  # 主线程可被 KeyboardInterrupt 打断，守护线程随进程结束
    return results


def print_diff_changes(changes: list[dict[str, Any]]) -> None:
    """彩色打印 diff 列表（MR changes 与 compare diffs 结构相同）。"""
    for change in changes:
        header = change["new_path"]
        if change.get("new_file"):
            header += "（新增）"
        elif change.get("deleted_file"):
            header += "（删除）"
        elif change.get("renamed_file"):
            header = f"{change['old_path']} → {header}"
        print(paint(f"--- {header}", "1;36"))
        for line in change.get("diff", "").splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                print(paint(line, "32"))
            elif line.startswith("-") and not line.startswith("---"):
                print(paint(line, "31"))
            elif line.startswith("@@"):
                print(paint(line, "36"))
            else:
                print(line)


def print_table(rows: list[list[str]]) -> None:
    if not rows:
        return
    plain = re.compile(r"\033\[[0-9;]*m")
    widths = [
        max(len(plain.sub("", row[col])) for row in rows)
        for col in range(len(rows[0]))
    ]
    for row in rows:
        cells = []
        for col, cell in enumerate(row):
            pad = widths[col] - len(plain.sub("", cell))
            cells.append(cell + " " * pad)
        print("  ".join(cells).rstrip())


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if name:
            values[name] = value
    return values


def setting(env: dict[str, str], name: str, default: str = "") -> str:
    return os.getenv(name, env.get(name, default)).strip()


# ---------- API 客户端 ----------

class GitLab:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        # 内网地址不走系统代理
        self.opener = build_opener(ProxyHandler({}))

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> tuple[Any, dict[str, str]]:
        url = f"{self.base_url}/api/v4{path}"
        if params:
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
        body = json.dumps(data).encode() if data is not None else None
        req = Request(url, data=body, method=method)
        req.add_header("PRIVATE-TOKEN", self.token)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, timeout=15) as resp:
                headers = {k.lower(): v for k, v in resp.headers.items()}
                raw = resp.read()
        except HTTPError as exc:
            detail = ""
            try:
                payload = json.loads(exc.read().decode())
                detail = payload.get("message") or payload.get("error") or ""
                if isinstance(detail, (dict, list)):
                    detail = json.dumps(detail, ensure_ascii=False)
            except Exception:
                pass
            raise GitLabError(f"HTTP {exc.code} {method} {path} {detail}".strip()) from exc
        except URLError as exc:
            raise GitLabError(f"无法连接 {self.base_url}：{exc.reason}") from exc
        if not raw:
            return None, headers
        return json.loads(raw.decode()), headers

    def get(self, path: str, **params: Any) -> Any:
        payload, _ = self.request("GET", path, params=params)
        return payload

    def get_all(self, path: str, limit: int = 100, **params: Any) -> list[Any]:
        items: list[Any] = []
        page = 1
        while len(items) < limit:
            per_page = min(100, limit - len(items))
            payload, headers = self.request(
                "GET", path, params={**params, "page": page, "per_page": per_page}
            )
            items.extend(payload)
            next_page = headers.get("x-next-page", "")
            if not next_page:
                break
            page = int(next_page)
        return items

    def get_every(self, path: str, **params: Any) -> list[Any]:
        """翻全部分页（用于需要完整结果集的客户端过滤）。"""
        items: list[Any] = []
        page = 1
        while True:
            payload, headers = self.request(
                "GET", path, params={**params, "page": page, "per_page": 100}
            )
            items.extend(payload)
            next_page = headers.get("x-next-page", "")
            if not next_page:
                break
            page = int(next_page)
        return items

    def post(self, path: str, **data: Any) -> Any:
        payload, _ = self.request("POST", path, data=data)
        return payload

    def put(self, path: str, **data: Any) -> Any:
        payload, _ = self.request("PUT", path, data=data)
        return payload


# ---------- 项目定位 ----------

def project_path_from_git(base_url: str) -> str | None:
    """从当前目录 git remote 推断项目路径（group/name）。"""
    git = shutil.which("git")
    if not git:
        return None
    try:
        out = subprocess.run(
            [git, "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    remote = out.stdout.strip()
    host = urlparse(base_url).netloc
    match = re.match(rf"git@{re.escape(host)}:(.+?)(?:\.git)?$", remote)
    if match:
        return match.group(1)
    parsed = urlparse(remote)
    if parsed.netloc == host:
        path = parsed.path.strip("/")
        return path[:-4] if path.endswith(".git") else path
    return None


def resolve_project(api: GitLab, ref: str | None) -> dict[str, Any]:
    """ref 可为 project id、完整路径或 None（取当前目录 git remote）。"""
    if not ref:
        ref = project_path_from_git(api.base_url)
        if not ref:
            raise GitLabError("当前目录不是该 GitLab 实例的仓库，请用 -p 指定项目（如 -p group/name）")
    if ref.isdigit():
        return api.get(f"/projects/{ref}")
    return api.get(f"/projects/{quote(ref, safe='')}")


# ---------- master 只读保护 ----------

def protected_branches() -> set[str]:
    env = load_env(CONFIG_PATH)
    raw = setting(env, "GITLAB_PROTECTED_BRANCHES", DEFAULT_PROTECTED_BRANCHES)
    return {name.strip() for name in raw.split(",") if name.strip()}


def guard_branch_write(branch: str, action: str) -> None:
    """受保护分支只读：可作为源/基准使用，禁止任何写入。"""
    if branch in protected_branches():
        raise GitLabError(
            f"⛔ {branch} 是只读保护分支，禁止{action}。"
            f"（允许：以 {branch} 为基准拉新分支、作为 MR 源分支、查看内容）"
        )


# ---------- 可复用操作（CLI 与菜单共用） ----------

def check_local_branch_synced(
    api: GitLab,
    project: dict[str, Any],
    ref: str,
) -> None:
    """Abort tag creation when the matching local branch diverges from origin/ref."""
    local_path = project_path_from_git(api.base_url)
    project_path = str(project.get("path_with_namespace") or "")
    if not local_path or not project_path or local_path.lower() != project_path.lower():
        return
    git = shutil.which("git")
    if not git:
        return
    try:
        local_res = subprocess.run(
            [git, "rev-parse", "--verify", "--quiet", f"refs/heads/{ref}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return
    if local_res.returncode != 0:
        return
    local_sha = local_res.stdout.strip()
    if not local_sha:
        return
    try:
        remote_branch = api.get(
            f"/projects/{project['id']}/repository/branches/{quote(ref, safe='')}"
        )
    except GitLabError:
        return
    remote_sha = str(((remote_branch or {}).get("commit") or {}).get("id") or "").strip()
    if remote_sha and local_sha != remote_sha:
        raise GitLabError(
            f"本地分支 {ref} ({local_sha[:8]}) 与远端 {ref} ({remote_sha[:8]}) 不一致，"
            "可能存在未推送提交或本地落后；请先 git push 再打 Tag（或传入 --allow-unpushed 跳过校验）"
        )


def create_mr(
    api: GitLab,
    project: dict[str, Any],
    *,
    source: str,
    target: str,
    title: str,
    description: str = "",
    assignee: str = "",
    rm_source: bool = False,
) -> dict[str, Any]:
    guard_branch_write(target, "作为 MR 目标分支（合并会修改它）")
    if rm_source:
        guard_branch_write(source, "删除（--rm-source 命中保护分支）")
    payload: dict[str, Any] = {
        "source_branch": source,
        "target_branch": target,
        "title": title,
        "remove_source_branch": bool(rm_source),
    }
    if description:
        payload["description"] = description
    if assignee:
        users = api.get_all("/users", limit=2, username=assignee)
        if not users:
            raise GitLabError(f"找不到用户 {assignee!r}")
        payload["assignee_id"] = users[0]["id"]
    return api.post(f"/projects/{project['id']}/merge_requests", **payload)


def merge_mr(
    api: GitLab,
    project: dict[str, Any],
    iid: int,
    *,
    rm_source: bool = False,
) -> dict[str, Any]:
    pid = project["id"]
    mr = api.get(f"/projects/{pid}/merge_requests/{iid}")
    guard_branch_write(mr["target_branch"], f"合并 !{iid} 到该分支")
    payload: dict[str, Any] = {}
    if rm_source:
        guard_branch_write(mr["source_branch"], "删除（--rm-source 命中保护分支）")
        payload["should_remove_source_branch"] = True
    return api.put(f"/projects/{pid}/merge_requests/{iid}/merge", **payload)


def create_branch(
    api: GitLab,
    project: dict[str, Any],
    name: str,
    ref: str,
) -> dict[str, Any]:
    guard_branch_write(name, "覆盖/创建同名分支")
    return api.post(
        f"/projects/{project['id']}/repository/branches",
        branch=name, ref=ref,
    )


def create_tag(
    api: GitLab,
    project: dict[str, Any],
    name: str,
    ref: str,
    message: str = "",
) -> dict[str, Any]:
    payload: dict[str, Any] = {"tag_name": name, "ref": ref}
    if message:
        payload["message"] = message
    return api.post(f"/projects/{project['id']}/repository/tags", **payload)


def branch_diff(
    api: GitLab,
    project: dict[str, Any],
    branch: str,
    base: str,
) -> tuple[int, int]:
    """返回 (behind, ahead)：相对 base 落后/领先的 commit 数。

    10.x 分支接口不带此数据，靠 compare 接口两次比对得出；
    大分叉分支单次可能耗时数秒，调用方应并发/懒加载。
    """
    pid = project["id"]
    ahead = api.get(
        f"/projects/{pid}/repository/compare", **{"from": base, "to": branch}
    )
    behind = api.get(
        f"/projects/{pid}/repository/compare", **{"from": branch, "to": base}
    )
    return len(behind.get("commits") or []), len(ahead.get("commits") or [])


def delete_tag(api: GitLab, project: dict[str, Any], name: str) -> None:
    api.request(
        "DELETE",
        f"/projects/{project['id']}/repository/tags/{quote(name, safe='')}",
    )


# ---------- 子命令 ----------

def cmd_setup(_: argparse.Namespace) -> int:
    print("配置 GitLab CLI（写入 " + str(CONFIG_PATH) + "）")
    old = load_env(CONFIG_PATH)
    base = input(f"GitLab 地址 [{old.get('GITLAB_BASE_URL', DEFAULT_BASE_URL)}]: ").strip() \
        or old.get("GITLAB_BASE_URL", DEFAULT_BASE_URL)
    token = getpass.getpass("Personal Access Token（输入不回显）: ").strip() \
        or old.get("GITLAB_TOKEN", "")
    if not token:
        print("错误：token 不能为空", file=sys.stderr)
        return 1
    api = GitLab(base, token)
    user = api.get("/user")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.chmod(0o700)
    CONFIG_PATH.write_text(
        f"GITLAB_BASE_URL={base}\nGITLAB_TOKEN={token}\n", encoding="utf-8"
    )
    CONFIG_PATH.chmod(0o600)
    print(f"验证通过：{user['name']} (@{user['username']})，配置已保存。")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    api = require_api()
    user = api.get("/user")
    projects = api.get_all("/projects", limit=1, membership="true")
    if want_json(args):
        emit_json(
            {
                "base_url": api.base_url,
                "user": {
                    "id": user.get("id"),
                    "username": user.get("username"),
                    "name": user.get("name"),
                    "state": user.get("state"),
                },
                "membership_projects_sample": len(projects),
                "config_path": str(CONFIG_PATH),
            },
            compact=want_compact(args),
        )
        return 0
    print(f"地址      {api.base_url}")
    print(f"账号      {user['name']} (@{user['username']}) [{state_tag(user['state'])}]")
    print(f"API       正常（可见成员项目 ≥ {len(projects)} 个）")
    print(f"配置      {CONFIG_PATH}")
    return 0


def cmd_me(args: argparse.Namespace) -> int:
    api = require_api()
    user = api.get("/user")
    if want_json(args):
        emit_json(user, compact=want_compact(args))
        return 0
    print(json.dumps(user, ensure_ascii=False, indent=2))
    return 0


def _project_json_summary(project: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": project.get("id"),
        "path_with_namespace": project.get("path_with_namespace"),
        "default_branch": project.get("default_branch"),
        "last_activity_at": project.get("last_activity_at"),
        "web_url": project.get("web_url"),
        "ssh_url_to_repo": project.get("ssh_url_to_repo"),
        "http_url_to_repo": project.get("http_url_to_repo"),
    }


def project_rows(projects: list[dict[str, Any]]) -> list[list[str]]:
    return [
        [
            paint(p["path_with_namespace"], "1"),
            p.get("default_branch") or "-",
            humanize_time(p.get("last_activity_at")),
        ]
        for p in projects
    ]


def cmd_repo(args: argparse.Namespace) -> int:
    api = require_api()
    if args.repo_action == "list":
        projects = api.get_all(
            "/projects", limit=args.limit,
            membership="true", order_by="last_activity_at",
        )
        if want_json(args):
            emit_json([_project_json_summary(p) for p in projects], compact=want_compact(args))
            return 0
        print_table(project_rows(projects))
        return 0
    if args.repo_action == "search":
        projects = api.get_all(
            "/projects", limit=args.limit,
            search=args.keyword, order_by="last_activity_at",
        )
        if want_json(args):
            emit_json([_project_json_summary(p) for p in projects], compact=want_compact(args))
            return 0
        print_table(project_rows(projects))
        if not projects:
            print(f"没有找到与 {args.keyword!r} 匹配的项目")
        return 0
    if args.repo_action == "clone":
        project = resolve_project(api, args.project)
        url = project["http_url_to_repo"] if args.http else project["ssh_url_to_repo"]
        dest = args.dir or project["path"]
        print(f"git clone {url} {dest}")
        return subprocess.run(["git", "clone", url, dest]).returncode
    if args.repo_action == "open":
        project = resolve_project(api, args.project)
        subprocess.run(["open", project["web_url"]])
        print(project["web_url"])
        return 0
    raise GitLabError("未知 repo 子命令")


def _mr_json_summary(mr: dict[str, Any]) -> dict[str, Any]:
    return {
        "iid": mr.get("iid"),
        "title": mr.get("title"),
        "state": mr.get("state"),
        "merge_status": mr.get("merge_status"),
        "source_branch": mr.get("source_branch"),
        "target_branch": mr.get("target_branch"),
        "author": (mr.get("author") or {}).get("username"),
        "assignee": (mr.get("assignee") or {}).get("username"),
        "updated_at": mr.get("updated_at"),
        "web_url": mr.get("web_url"),
    }


def mr_row(mr: dict[str, Any]) -> list[str]:
    return [
        paint(f"!{mr['iid']}", "1;33"),
        state_tag(mr["state"]),
        mr["title"][:56],
        paint(f"{mr['source_branch']} → {mr['target_branch']}", "90"),
        (mr.get("author") or {}).get("username", "-"),
        humanize_time(mr.get("updated_at")),
    ]


def cmd_mr(args: argparse.Namespace) -> int:
    api = require_api()
    action = args.mr_action

    if action == "list":
        if args.mine or args.assigned:
            # 全局视角（10.x 老语法：scope 用中划线）
            scope = "assigned-to-me" if args.assigned else "created-by-me"
            mrs = api.get_all(
                "/merge_requests", limit=args.limit,
                scope=scope, state=args.state,
            )
        else:
            project = resolve_project(api, args.project)
            mrs = api.get_all(
                f"/projects/{project['id']}/merge_requests",
                limit=args.limit, state=args.state,
            )
        if want_json(args):
            emit_json([_mr_json_summary(m) for m in mrs], compact=want_compact(args))
            return 0
        print_table([mr_row(m) for m in mrs])
        if not mrs:
            print(f"没有 {args.state} 状态的 MR")
        return 0

    project = resolve_project(api, args.project)
    pid = project["id"]

    if action == "view":
        mr = api.get(f"/projects/{pid}/merge_requests/{args.iid}")
        if want_json(args):
            emit_json(
                {**_mr_json_summary(mr), "description": mr.get("description") or ""},
                compact=want_compact(args),
            )
            return 0
        print(paint(f"!{mr['iid']} {mr['title']}", "1"))
        print(f"状态    {state_tag(mr['state'])}"
              + (f"（merge_status: {mr.get('merge_status')}）" if mr["state"] == "opened" else ""))
        print(f"分支    {mr['source_branch']} → {mr['target_branch']}")
        print(f"作者    {(mr.get('author') or {}).get('name', '-')}"
              f"  指派 {(mr.get('assignee') or {}).get('name', '-')}")
        print(f"更新    {humanize_time(mr.get('updated_at'))}")
        print(f"链接    {mr['web_url']}")
        if mr.get("description"):
            print("\n" + mr["description"])
        return 0

    if action == "diff":
        mr = api.get(f"/projects/{pid}/merge_requests/{args.iid}/changes")
        if want_json(args):
            emit_json(
                {"iid": args.iid, "changes": mr.get("changes", [])},
                compact=want_compact(args),
            )
            return 0
        print_diff_changes(mr.get("changes", []))
        return 0

    if action == "create":
        source = args.source
        if not source:
            out = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True,
            )
            source = out.stdout.strip()
            if out.returncode != 0 or not source or source == "HEAD":
                raise GitLabError("无法确定当前分支，请用 --source 指定")
        target = args.target or project.get("default_branch") or "master"
        title = args.title
        if not title:
            out = subprocess.run(
                ["git", "log", "-1", "--pretty=%s", source],
                capture_output=True, text=True,
            )
            title = out.stdout.strip() or f"Merge {source} into {target}"
        mr = create_mr(
            api, project,
            source=source, target=target, title=title,
            description=args.description or "",
            assignee=args.assignee or "",
            rm_source=bool(args.rm_source),
        )
        if want_json(args):
            emit_json(_mr_json_summary(mr), compact=want_compact(args))
            return 0
        print(f"已创建 {paint('!' + str(mr['iid']), '1;33')} {mr['title']}")
        print(f"链接    {mr['web_url']}")
        return 0

    if action == "merge":
        mr = merge_mr(api, project, args.iid, rm_source=bool(args.rm_source))
        if want_json(args):
            emit_json(_mr_json_summary(mr), compact=want_compact(args))
            return 0
        print(f"!{mr['iid']} 已合并：{mr['title']}")
        return 0

    if action == "close":
        mr = api.put(
            f"/projects/{pid}/merge_requests/{args.iid}", state_event="close"
        )
        if want_json(args):
            emit_json(_mr_json_summary(mr), compact=want_compact(args))
            return 0
        print(f"!{mr['iid']} 已关闭：{mr['title']}")
        return 0

    raise GitLabError("未知 mr 子命令")


def cmd_br(args: argparse.Namespace) -> int:
    api = require_api()
    project = resolve_project(api, args.project)
    if args.br_new:
        ref = args.ref or project.get("default_branch") or "master"
        branch = create_branch(api, project, args.br_new, ref)
        if want_json(args):
            commit = branch.get("commit") or {}
            emit_json(
                {
                    "name": branch["name"],
                    "ref": ref,
                    "project": project.get("path_with_namespace"),
                    "commit": {
                        "id": commit.get("id"),
                        "short_id": (commit.get("id") or "")[:8],
                        "title": commit.get("title"),
                        "committed_date": commit.get("committed_date"),
                    },
                },
                compact=want_compact(args),
            )
            return 0
        print(f"已从 {ref} 创建分支：{branch['name']}")
        return 0
    if args.keyword:
        # 关键字查找：翻全量后客户端过滤（10.x 不支持 search 参数）
        branches = api.get_every(f"/projects/{project['id']}/repository/branches")
        lowered = args.keyword.lower()
        branches = [b for b in branches if lowered in b["name"].lower()][: args.limit]
    else:
        branches = api.get_all(
            f"/projects/{project['id']}/repository/branches", limit=args.limit,
        )
    default = project.get("default_branch")
    raw_diffs: dict[str, dict[str, int] | None] = {}
    if args.diff and default:
        def load_diff(name: str) -> dict[str, int] | None:
            if name == default:
                return {"behind": 0, "ahead": 0}
            try:
                behind, ahead = branch_diff(api, project, name, default)
                return {"behind": behind, "ahead": ahead}
            except GitLabError:
                return None

        if not want_json(args):
            print(f"正在计算 {len(branches)} 个分支相对 {default} 的差异…", file=sys.stderr)
        raw_diffs = parallel_map(load_diff, [b["name"] for b in branches])
    if want_json(args):
        payload = []
        for br in branches:
            commit = br.get("commit") or {}
            entry: dict[str, Any] = {
                "name": br["name"],
                "default": br["name"] == default,
                "merged": bool(br.get("merged")),
                "commit": {
                    "id": commit.get("id"),
                    "short_id": (commit.get("id") or "")[:8],
                    "title": commit.get("title"),
                    "committed_date": commit.get("committed_date"),
                },
            }
            if args.diff:
                entry["diff"] = raw_diffs.get(br["name"])
            payload.append(entry)
        emit_json(payload, compact=want_compact(args))
        return 0
    diffs: dict[str, str] = {}
    for name, diff_info in raw_diffs.items():
        if name == default:
            diffs[name] = paint("基准", "35")
        elif diff_info is None:
            diffs[name] = "?"
        else:
            behind = diff_info["behind"]
            ahead = diff_info["ahead"]
            diffs[name] = paint(f"-{behind}/+{ahead}", "32" if behind == 0 else "33")
    rows = []
    for br in branches:
        marks = []
        if br["name"] == default:
            marks.append(paint("默认", "35"))
        if br.get("merged"):
            marks.append(paint("已合并", "90"))
        commit = br.get("commit") or {}
        row = [
            paint(br["name"], "1"),
            " ".join(marks),
            humanize_time(commit.get("committed_date")),
            (commit.get("title") or "")[:48],
        ]
        if diffs:
            row.insert(2, diffs.get(br["name"], ""))
        rows.append(row)
    print_table(rows)
    if diffs:
        print(paint(f"差异列 = 相对 {default}（-落后/+领先）", "90"))
    return 0


def cmd_tag(args: argparse.Namespace) -> int:
    api = require_api()
    project = resolve_project(api, args.project)
    if args.tag_new:
        ref = args.ref or project.get("default_branch") or "master"
        if not getattr(args, "allow_unpushed", False):
            check_local_branch_synced(api, project, ref)
        tag = create_tag(api, project, args.tag_new, ref, args.message or "")
        commit = tag.get("commit") or {}
        tag_url = f"{project['web_url']}/tags/{quote(tag['name'], safe='')}"
        if want_json(args):
            emit_json(
                {
                    "name": tag["name"],
                    "ref": ref,
                    "project": project.get("path_with_namespace"),
                    "commit_id": commit.get("id"),
                    "short_id": (commit.get("id") or "")[:8],
                    "committed_date": commit.get("committed_date"),
                    "message": tag.get("message") or args.message or "",
                    "url": tag_url,
                },
                compact=want_compact(args),
            )
            return 0
        print(f"已在 {ref} 打 Tag：{tag['name']}  ({(commit.get('id') or '')[:8]})")
        print(f"链接    {tag_url}")
        committed = (commit.get("committed_date") or "")[:10]
        if committed:
            print(f"提示    tag 列表按 commit 日期（{committed}）排序而非打 tag 时间，"
                  f"若基准分支久未提交会排在后面，可用 gls tag {tag['name'][:12]} 精确查找")
        return 0
    if args.tag_rm:
        if not args.yes:
            try:
                confirm = input(f"确认删除 Tag {args.tag_rm!r}？(y/N) ").strip()
            except (EOFError, KeyboardInterrupt):
                confirm = ""
            if confirm.lower() != "y":
                if want_json(args):
                    raise GitLabError("已取消删除 Tag（非交互模式下请传入 -y/--yes）")
                print("已取消")
                return 1
        delete_tag(api, project, args.tag_rm)
        if want_json(args):
            emit_json(
                {
                    "deleted": args.tag_rm,
                    "project": project.get("path_with_namespace"),
                },
                compact=want_compact(args),
            )
            return 0
        print(f"Tag 已删除：{args.tag_rm}")
        return 0
    if args.keyword:
        # 关键字查找：翻全量后客户端过滤（10.x 不支持 search 参数，
        # 且列表按 commit 日期排序，新 tag 可能排很后，截断会漏）
        tags = api.get_every(f"/projects/{project['id']}/repository/tags")
        lowered = args.keyword.lower()
        tags = [t for t in tags if lowered in t["name"].lower()][: args.limit]
    else:
        tags = api.get_all(
            f"/projects/{project['id']}/repository/tags", limit=args.limit,
        )
    if want_json(args):
        emit_json(
            [
                {
                    "name": tag["name"],
                    "commit_id": (tag.get("commit") or {}).get("id"),
                    "short_id": ((tag.get("commit") or {}).get("id") or "")[:8],
                    "committed_date": (tag.get("commit") or {}).get("committed_date"),
                    "message": tag.get("message"),
                    "title": (tag.get("commit") or {}).get("title"),
                }
                for tag in tags
            ],
            compact=want_compact(args),
        )
        return 0
    rows = []
    for tag in tags:
        commit = tag.get("commit") or {}
        rows.append([
            paint(tag["name"], "1;33"),
            (commit.get("id") or "")[:8],
            humanize_time(commit.get("committed_date")),
            (tag.get("message") or commit.get("title") or "")[:48],
        ])
    print_table(rows)
    if not rows:
        print("没有 tag" + (f"匹配 {args.keyword!r}" if args.keyword else ""))
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    api = require_api()
    project = resolve_project(api, args.project)
    pid = project["id"]
    branch = args.branch
    if not branch:
        out = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True,
        )
        branch = out.stdout.strip()
        if out.returncode != 0 or not branch or branch == "HEAD":
            raise GitLabError("无法确定当前分支，请显式指定：gls diff <分支>")
    base = args.base or project.get("default_branch") or "master"
    if branch == base:
        raise GitLabError(f"两个分支相同（{branch}），没有可比的")
    ahead_data = api.get(
        f"/projects/{pid}/repository/compare",
        **{"from": base, "to": branch},
    )
    behind_data = api.get(
        f"/projects/{pid}/repository/compare",
        **{"from": branch, "to": base},
    )
    ahead_commits = ahead_data.get("commits") or []
    behind_count = len(behind_data.get("commits") or [])
    summary = f"-{behind_count}/+{len(ahead_commits)}"
    print(f"{paint(branch, '1')} 相对 {paint(base, '1')}："
          f"{paint(summary, '33')}（落后 {behind_count}，领先 {len(ahead_commits)}）")
    if ahead_commits:
        print()
        rows = []
        for commit in ahead_commits[-args.limit:][::-1]:  # 新的在前
            rows.append([
                paint((commit.get("id") or "")[:8], "1;33"),
                (commit.get("created_at") or "")[:10],
                commit.get("author_name") or "-",
                (commit.get("title") or "")[:56],
            ])
        print_table(rows)
        if len(ahead_commits) > args.limit:
            print(paint(f"…共领先 {len(ahead_commits)} 个 commit，已显示最新 {args.limit} 个（-n 可调）", "90"))
    diffs = ahead_data.get("diffs") or []
    if args.files and diffs:
        print()
        for change in diffs:
            if change.get("new_file"):
                mark, color = "A", "32"
            elif change.get("deleted_file"):
                mark, color = "D", "31"
            elif change.get("renamed_file"):
                mark, color = "R", "36"
            else:
                mark, color = "M", "33"
            print(f"{paint(mark, color)}  {change['new_path']}")
        print(paint(f"共 {len(diffs)} 个文件变更", "90"))
    if args.patch:
        print()
        print_diff_changes(diffs)
    if not ahead_commits and not behind_count:
        print("两个分支内容一致。")
    return 0


def cmd_ci(args: argparse.Namespace) -> int:
    api = require_api()
    project = resolve_project(api, args.project)
    pipelines = api.get_all(
        f"/projects/{project['id']}/pipelines", limit=args.limit, ref=args.ref or None,
    )
    rows = [
        [
            paint(f"#{p['id']}", "1"),
            state_tag(p["status"]),
            p.get("ref") or "-",
            (p.get("sha") or "")[:8],
        ]
        for p in pipelines
    ]
    print_table(rows)
    if not rows:
        print("没有 pipeline 记录（项目可能未启用 CI）")
    return 0


def cmd_todo(args: argparse.Namespace) -> int:
    api = require_api()
    if args.done:
        if args.done == "all":
            api.request("POST", "/todos/mark_as_done")
            print("全部待办已标记完成")
        else:
            api.post(f"/todos/{args.done}/mark_as_done")
            print(f"待办 {args.done} 已标记完成")
        return 0
    todos = api.get_all("/todos", limit=args.limit)
    rows = []
    for todo in todos:
        target = todo.get("target") or {}
        rows.append([
            paint(str(todo["id"]), "1"),
            todo.get("action_name", "-"),
            (todo.get("project") or {}).get("path_with_namespace", "-"),
            (target.get("title") or "")[:48],
            humanize_time(todo.get("created_at")),
        ])
    print_table(rows)
    if not rows:
        print("没有待办事项 🎉")
    return 0


# ---------- 入口 ----------

def require_api() -> GitLab:
    env = load_env(CONFIG_PATH)
    base = setting(env, "GITLAB_BASE_URL", DEFAULT_BASE_URL)
    token = setting(env, "GITLAB_TOKEN")
    if not token:
        raise GitLabError("尚未配置，请先运行：gls setup")
    return GitLab(base, token)


def build_parser() -> argparse.ArgumentParser:
    output_parent = argparse.ArgumentParser(add_help=False)
    output_parent.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="以结构化 JSON 输出",
    )
    output_parent.add_argument(
        "--compact",
        action="store_true",
        default=argparse.SUPPRESS,
        help="输出单行紧凑 JSON（隐含 --json）",
    )

    parser = argparse.ArgumentParser(
        prog="gls", description="轻量级 GitLab 命令行客户端"
    )
    parser.add_argument("--version", action="version", version=f"gls {CLI_VERSION}")
    parser.add_argument("--json", action="store_true", help="以结构化 JSON 输出")
    parser.add_argument("--compact", action="store_true", help="输出单行紧凑 JSON（隐含 --json）")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("setup", help="交互式配置地址与 token").set_defaults(func=cmd_setup)
    sub.add_parser("doctor", parents=[output_parent], help="检查连通性与账号").set_defaults(func=cmd_doctor)
    sub.add_parser("me", parents=[output_parent], help="显示当前账号信息").set_defaults(func=cmd_me)

    repo = sub.add_parser("repo", parents=[output_parent], help="项目：list/search/clone/open")
    repo.set_defaults(func=cmd_repo)
    repo_sub = repo.add_subparsers(dest="repo_action", required=True)
    r_list = repo_sub.add_parser("list", parents=[output_parent], help="我参与的项目")
    r_list.add_argument("-n", "--limit", type=int, default=30)
    r_search = repo_sub.add_parser("search", parents=[output_parent], help="按关键字搜索项目")
    r_search.add_argument("keyword")
    r_search.add_argument("-n", "--limit", type=int, default=30)
    r_clone = repo_sub.add_parser("clone", help="克隆项目")
    r_clone.add_argument("project", help="项目路径，如 group/name")
    r_clone.add_argument("dir", nargs="?", help="目标目录（默认取项目名）")
    r_clone.add_argument("--http", action="store_true", help="用 HTTP 而非 SSH 克隆")
    r_open = repo_sub.add_parser("open", help="浏览器打开项目主页")
    r_open.add_argument("project", nargs="?", help="项目路径（默认取当前目录）")

    mr = sub.add_parser("mr", parents=[output_parent], help="MR：list/view/diff/create/merge/close")
    mr.set_defaults(func=cmd_mr)
    mr_sub = mr.add_subparsers(dest="mr_action", required=True)
    m_list = mr_sub.add_parser("list", parents=[output_parent], help="MR 列表（默认当前项目 opened）")
    m_list.add_argument("-p", "--project")
    m_list.add_argument("-s", "--state", default="opened",
                        choices=["opened", "merged", "closed", "all"])
    m_list.add_argument("--mine", action="store_true", help="全局：我创建的")
    m_list.add_argument("--assigned", action="store_true", help="全局：指派给我的")
    m_list.add_argument("-n", "--limit", type=int, default=20)
    m_view = mr_sub.add_parser("view", parents=[output_parent], help="查看 MR 详情")
    m_view.add_argument("iid", type=int)
    m_view.add_argument("-p", "--project")
    m_diff = mr_sub.add_parser("diff", parents=[output_parent], help="查看 MR 代码变更")
    m_diff.add_argument("iid", type=int)
    m_diff.add_argument("-p", "--project")
    m_create = mr_sub.add_parser("create", parents=[output_parent], help="创建 MR（默认当前分支 → 默认分支）")
    m_create.add_argument("-p", "--project")
    m_create.add_argument("--source", help="源分支（默认当前分支）")
    m_create.add_argument("-t", "--target", help="目标分支（默认项目默认分支）")
    m_create.add_argument("--title", help="标题（默认取源分支最近一次提交）")
    m_create.add_argument("-d", "--description")
    m_create.add_argument("-a", "--assignee", help="指派人 username")
    m_create.add_argument("--rm-source", action="store_true", help="合并后删除源分支")
    m_merge = mr_sub.add_parser("merge", parents=[output_parent], help="合并 MR")
    m_merge.add_argument("iid", type=int)
    m_merge.add_argument("-p", "--project")
    m_merge.add_argument("--rm-source", action="store_true")
    m_close = mr_sub.add_parser("close", parents=[output_parent], help="关闭 MR")
    m_close.add_argument("iid", type=int)
    m_close.add_argument("-p", "--project")

    br = sub.add_parser("br", parents=[output_parent], help="分支列表 / 新建分支")
    br.set_defaults(func=cmd_br)
    br.add_argument("keyword", nargs="?", help="按关键字过滤")
    br.add_argument("-p", "--project")
    br.add_argument("-n", "--limit", type=int, default=30)
    br.add_argument("--new", dest="br_new", metavar="NAME", help="新建分支")
    br.add_argument("--ref", help="新建分支的基准（默认默认分支）")
    br.add_argument("--diff", action="store_true",
                    help="显示相对默认分支的差异（-落后/+领先，逐分支比对较慢）")

    tag = sub.add_parser("tag", parents=[output_parent], help="Tag 列表 / 打 Tag / 删 Tag")
    tag.set_defaults(func=cmd_tag)
    tag.add_argument("keyword", nargs="?", help="按关键字过滤")
    tag.add_argument("-p", "--project")
    tag.add_argument("-n", "--limit", type=int, default=30)
    tag.add_argument("--new", dest="tag_new", metavar="NAME", help="打新 Tag")
    tag.add_argument("--ref", help="打 Tag 的基准分支/commit（默认默认分支）")
    tag.add_argument("-m", "--message", help="Tag 附注（可选）")
    tag.add_argument("--rm", dest="tag_rm", metavar="NAME", help="删除 Tag（需确认）")
    tag.add_argument("-y", "--yes", action="store_true", help="删除时跳过确认")
    tag.add_argument(
        "--allow-unpushed",
        action="store_true",
        help="允许本地分支与远端不一致时仍从远端分支创建 Tag",
    )

    diff = sub.add_parser(
        "diff", parents=[output_parent], help="分支比对：落后/领先 + commit 清单（默认比默认分支）"
    )
    diff.set_defaults(func=cmd_diff)
    diff.add_argument("branch", nargs="?", help="要比的分支（默认当前 git 分支）")
    diff.add_argument("base", nargs="?", help="基准分支（默认项目默认分支）")
    diff.add_argument("-p", "--project")
    diff.add_argument("-n", "--limit", type=int, default=20, help="commit 清单条数")
    diff.add_argument("-f", "--files", action="store_true", help="列出变更文件")
    diff.add_argument("--patch", action="store_true", help="输出完整代码 diff")

    ci = sub.add_parser("ci", parents=[output_parent], help="Pipeline 列表")
    ci.set_defaults(func=cmd_ci)
    ci.add_argument("-p", "--project")
    ci.add_argument("-r", "--ref", help="按分支过滤")
    ci.add_argument("-n", "--limit", type=int, default=15)

    todo = sub.add_parser("todo", parents=[output_parent], help="待办列表 / 标记完成")
    todo.set_defaults(func=cmd_todo)
    todo.add_argument("--done", metavar="ID|all", help="标记完成（all 为全部）")
    todo.add_argument("-n", "--limit", type=int, default=20)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not getattr(args, "func", None):
        # 无子命令：进交互菜单（同 jms 风格）
        try:
            from gitlab_menu import run_menu
            return run_menu(require_api())
        except GitLabError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
    try:
        return args.func(args)
    except GitLabError as exc:
        if want_json(args):
            emit_json(
                {"code": "gitlab_error", "message": str(exc)},
                ok=False,
                compact=want_compact(args),
                stream=sys.stderr,
            )
            return 1
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
