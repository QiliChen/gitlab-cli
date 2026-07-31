"""gls 交互菜单 —— jms 同款 curses 白底菜单。

仓库列表支持输入过滤；所有写操作经过 master 只读保护闸。
"""

from __future__ import annotations

import curses
import os
import queue
import subprocess
import sys
import threading
from datetime import datetime
from typing import Any, Callable

from gitlab_client import (
    GitLab,
    GitLabError,
    branch_diff,
    create_branch,
    create_mr,
    create_tag,
    delete_tag,
    humanize_time,
    merge_mr,
    protected_branches,
)

# Esc 响应延迟从 curses 默认的 1000ms 降到 25ms
os.environ.setdefault("ESCDELAY", "25")


def configure_colors(screen: Any) -> dict[str, int]:
    fallback = {
        "title": curses.A_BOLD,
        "normal": curses.A_NORMAL,
        "subtitle": curses.A_BOLD,
        "selected": curses.A_REVERSE | curses.A_BOLD,
        "hint": curses.A_BOLD,
        "meta": curses.A_NORMAL,
        "divider": curses.A_BOLD,
    }
    if not curses.has_colors():
        return fallback
    try:
        curses.start_color()
        if curses.COLORS >= 256:
            foreground = 16
            background = 231
            title = 166
            selected_foreground = 231
            selected_background = 166
            green = 28
        else:
            foreground = curses.COLOR_BLACK
            background = curses.COLOR_WHITE
            title = curses.COLOR_RED
            selected_foreground = curses.COLOR_WHITE
            selected_background = curses.COLOR_RED
            green = curses.COLOR_GREEN
        curses.init_pair(1, title, background)
        curses.init_pair(2, foreground, background)
        curses.init_pair(3, selected_foreground, selected_background)
        curses.init_pair(4, green, background)
        styles = {
            "title": curses.color_pair(1) | curses.A_BOLD,
            "normal": curses.color_pair(2),
            "subtitle": curses.color_pair(2) | curses.A_BOLD,
            "selected": curses.color_pair(3) | curses.A_BOLD,
            "hint": curses.color_pair(4) | curses.A_BOLD,
            "meta": curses.color_pair(4),
            "divider": curses.color_pair(1),
        }
        screen.bkgd(" ", styles["normal"])
        return styles
    except curses.error:
        return fallback


def _trim(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    if width <= 1:
        return value[:width]
    return f"{value[:width - 1]}…"


def choose(
    title: str,
    items: list[Any],
    render: Callable[[Any], str],
    *,
    subtitle: str = "",
    meta: str = "",
    filterable: bool = False,
    tick: Callable[[list[Any]], None] | None = None,
) -> Any | None:
    """tick 提供时每帧回调当前可见项，并周期性重绘（用于后台懒加载列数据）。"""
    if not items:
        return None

    def draw(screen: Any) -> Any | None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)
        if tick:
            screen.timeout(400)
        styles = configure_colors(screen)
        selected = 0
        top = 0
        query = ""
        while True:
            if query:
                lowered = query.lower()
                visible_items = [
                    item for item in items if lowered in render(item).lower()
                ]
            else:
                visible_items = items
            if visible_items:
                selected = min(selected, len(visible_items) - 1)
            else:
                selected = 0
            screen.erase()
            height, width = screen.getmaxyx()
            headers = [(title, styles["title"])]
            if subtitle:
                headers.append((subtitle, styles["subtitle"]))
            if meta:
                headers.append((meta, styles["meta"]))
            if filterable:
                shown = f"筛选: {query}▏" if query else "筛选: （直接输入关键字）"
                headers.append((shown, styles["subtitle"]))
            item_start = len(headers) + 2
            visible = max(1, height - item_start - 2)
            if selected < top:
                top = selected
            if selected >= top + visible:
                top = selected - visible + 1
            if tick:
                tick(visible_items[top:top + visible])
            try:
                for row, (text, style) in enumerate(headers):
                    screen.addnstr(row, 0, text, max(1, width - 1), style)
                divider_width = min(max(1, width - 1), 72)
                screen.addnstr(
                    len(headers), 0, "─" * divider_width,
                    divider_width, styles["divider"],
                )
                for row, index in enumerate(
                    range(top, min(len(visible_items), top + visible)),
                    start=item_start,
                ):
                    marker = "› " if index == selected else "  "
                    label = marker + _trim(
                        render(visible_items[index]), max(1, width - 3)
                    )
                    style = (
                        styles["selected"]
                        if index == selected
                        else styles["normal"]
                    )
                    screen.addnstr(row, 0, label, max(1, width - 1), style)
                if not visible_items:
                    screen.addnstr(
                        item_start, 0, "（无匹配项）",
                        max(1, width - 1), styles["meta"],
                    )
                hint = "↑/↓ 选择  Enter 确认  Esc 返回"
                if filterable:
                    hint += "  输入过滤  ⌫ 删除"
                elif items:
                    hint = "↑/↓ 选择  Enter 确认  q/Esc 返回"
                screen.addnstr(
                    height - 1, 0, hint, max(1, width - 1), styles["hint"]
                )
            except curses.error:
                pass
            screen.refresh()
            key = screen.getch()
            if key == -1:
                continue  # timeout 刷新：重绘以展示懒加载结果
            if key == curses.KEY_UP:
                if visible_items:
                    selected = (selected - 1) % len(visible_items)
            elif key == curses.KEY_DOWN:
                if visible_items:
                    selected = (selected + 1) % len(visible_items)
            elif key == curses.KEY_PPAGE:
                selected = max(0, selected - visible)
            elif key == curses.KEY_NPAGE:
                if visible_items:
                    selected = min(len(visible_items) - 1, selected + visible)
            elif key in (curses.KEY_ENTER, 10, 13):
                if visible_items:
                    return visible_items[selected]
            elif key == 27:
                return None
            elif filterable and key in (curses.KEY_BACKSPACE, 127, 8):
                query = query[:-1]
                top = 0
            elif filterable and 32 <= key <= 126:
                query += chr(key)
                top = 0
                selected = 0
            elif not filterable and key == ord("q"):
                return None

    try:
        return curses.wrapper(draw)
    except KeyboardInterrupt:
        return None


def pause() -> None:
    try:
        input("\n按 Enter 返回菜单...")
    except (EOFError, KeyboardInterrupt):
        pass


def prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{label}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        return ""
    return value or default


# ---------- 分支选择 ----------

class BranchDiffLoader:
    """后台懒加载分支相对基准的 (-落后/+领先)，只算可见行，结果常驻缓存。

    compare 接口单次可能耗时数秒（大分叉），分支数百的项目全量预算
    不现实，故由 choose() 的 tick 回调按可见区域按需提交。

    用守护线程而非 ThreadPoolExecutor：后者的工作线程会被解释器退出时
    atexit join，若正卡在慢请求上会让 gls 退出后假死十几秒。
    """

    def __init__(self, api: GitLab, project: dict[str, Any], base: str) -> None:
        self.api = api
        self.project = project
        self.base = base
        self.cache: dict[str, tuple[int, int] | None] = {}
        self.pending: set[str] = set()
        self.lock = threading.Lock()
        self.tasks: queue.Queue[str] = queue.Queue()
        self.stopped = False
        for _ in range(6):
            threading.Thread(target=self._worker, daemon=True).start()

    def label(self, name: str) -> str:
        if not self.base:
            return ""
        if name == self.base:
            return "基准"
        value = self.cache.get(name, ...)
        if value is ...:
            return "…"
        if value is None:
            return "?"
        behind, ahead = value
        return f"-{behind}/+{ahead}"

    def request(self, branches: list[dict[str, Any]]) -> None:
        if not self.base or self.stopped:
            return
        with self.lock:
            for branch in branches:
                name = branch["name"]
                if name == self.base or name in self.cache or name in self.pending:
                    continue
                self.pending.add(name)
                self.tasks.put(name)

    def _worker(self) -> None:
        while not self.stopped:
            try:
                name = self.tasks.get(timeout=0.5)
            except queue.Empty:
                continue
            if self.stopped:
                return
            try:
                self.cache[name] = branch_diff(
                    self.api, self.project, name, self.base
                )
            except Exception:
                self.cache[name] = None
            finally:
                self.pending.discard(name)

    def close(self) -> None:
        # 守护线程随进程退出，这里只需止住新任务
        self.stopped = True


def fetch_branches(api: GitLab, project: dict[str, Any]) -> list[dict[str, Any]]:
    # 翻全量：大项目分支可能超 200 个，截断会让过滤查不到
    return api.get_every(f"/projects/{project['id']}/repository/branches")


def branch_label(
    branch: dict[str, Any],
    default: str,
    protected: set[str],
    *,
    writable_only: bool = False,
    as_base: bool = False,
    diff: str = "",
) -> str:
    name = branch["name"]
    marks = []
    if name in protected:
        if writable_only:
            marks.append("⛔只读")
        elif as_base:
            # 选基准场景（打 Tag/拉分支）：保护分支可作基准，别用“只读”吓人
            marks.append("✓可作基准")
        else:
            marks.append("只读")
    if name == default:
        marks.append("默认")
    if branch.get("merged"):
        marks.append("已合并")
    commit = branch.get("commit") or {}
    tag = f"（{'/'.join(marks)}）" if marks else ""
    row = f"{name:<36} {tag:<12}"
    if diff:
        row += f" {diff:>10} "
    return f"{row} {humanize_time(commit.get('committed_date'))}"


def choose_branch(
    api: GitLab,
    project: dict[str, Any],
    title: str,
    *,
    writable_only: bool = False,
    as_base: bool = False,
) -> str | None:
    """writable_only=True 时选中保护分支会被拒绝（用于 MR 目标等写场景）；
    as_base=True 时默认分支置顶且保护分支标注为可用（选基准场景）。"""
    protected = protected_branches()
    default = project.get("default_branch") or ""
    branches = fetch_branches(api, project)
    if as_base and default:
        # 默认分支（如 master）是最常用的基准，排到最前
        branches.sort(key=lambda item: item["name"] != default)
    loader = BranchDiffLoader(api, project, default)
    try:
        while True:
            selected = choose(
                title,
                branches,
                lambda item: branch_label(
                    item, default, protected,
                    writable_only=writable_only, as_base=as_base,
                    diff=loader.label(item["name"]),
                ),
                subtitle=project["path_with_namespace"],
                meta=(
                    f"只读保护分支：{'、'.join(sorted(protected))}（不可作为写入目标）"
                    if writable_only
                    else f"基准只是只读引用，不会修改分支；{'、'.join(sorted(protected))} 也可选"
                    if as_base else f"差异列 = 相对 {default}（-落后/+领先，后台逐行加载）"
                ),
                filterable=True,
                tick=loader.request,
            )
            if selected is None:
                return None
            if writable_only and selected["name"] in protected:
                print(f"\n⛔ {selected['name']} 是只读保护分支，不能作为写入目标。")
                pause()
                continue
            return selected["name"]
    finally:
        loader.close()


# ---------- MR 流程 ----------

def mr_label(mr: dict[str, Any]) -> str:
    return (
        f"!{mr['iid']:<5} [{mr['state']:<6}] "
        f"{mr['title'][:38]:<40} "
        f"{mr['source_branch']} → {mr['target_branch']}"
    )


def show_mr_detail(api: GitLab, project: dict[str, Any], iid: int) -> None:
    mr = api.get(f"/projects/{project['id']}/merge_requests/{iid}")
    print(f"\n!{mr['iid']} {mr['title']}")
    print("=" * 72)
    print(f"状态    {mr['state']}"
          + (f"（merge_status: {mr.get('merge_status')}）" if mr["state"] == "opened" else ""))
    print(f"分支    {mr['source_branch']} → {mr['target_branch']}")
    print(f"作者    {(mr.get('author') or {}).get('name', '-')}"
          f"  指派 {(mr.get('assignee') or {}).get('name', '-')}")
    print(f"更新    {humanize_time(mr.get('updated_at'))}")
    print(f"链接    {mr['web_url']}")
    if mr.get("description"):
        print("\n" + mr["description"])
    pause()


def show_mr_diff(api: GitLab, project: dict[str, Any], iid: int) -> None:
    mr = api.get(f"/projects/{project['id']}/merge_requests/{iid}/changes")
    print()
    for change in mr.get("changes", []):
        header = change["new_path"]
        if change.get("new_file"):
            header += "（新增）"
        elif change.get("deleted_file"):
            header += "（删除）"
        elif change.get("renamed_file"):
            header = f"{change['old_path']} → {header}"
        print(f"\033[1;36m--- {header}\033[0m")
        for line in change.get("diff", "").splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                print(f"\033[32m{line}\033[0m")
            elif line.startswith("-") and not line.startswith("---"):
                print(f"\033[31m{line}\033[0m")
            elif line.startswith("@@"):
                print(f"\033[36m{line}\033[0m")
            else:
                print(line)
    pause()


def mr_actions(api: GitLab, project: dict[str, Any], mr: dict[str, Any]) -> None:
    protected = protected_branches()
    while True:
        entries = [("detail", "查看详情"), ("diff", "查看代码变更")]
        if mr["state"] == "opened":
            if mr["target_branch"] in protected:
                entries.append(("merge_blocked",
                                f"合并（⛔ 目标 {mr['target_branch']} 只读，已禁止）"))
            else:
                entries.append(("merge", f"合并到 {mr['target_branch']}"))
            entries.append(("close", "关闭 MR"))
        entries.append(("open", "浏览器打开"))
        entries.append(("back", "返回"))
        selected = choose(
            f"!{mr['iid']} {mr['title'][:48]}",
            entries,
            lambda item: item[1],
            subtitle=f"{mr['source_branch']} → {mr['target_branch']}  [{mr['state']}]",
        )
        action = selected[0] if selected else None
        if action in (None, "back"):
            return
        if action == "detail":
            show_mr_detail(api, project, mr["iid"])
        elif action == "diff":
            show_mr_diff(api, project, mr["iid"])
        elif action == "merge_blocked":
            print(f"\n⛔ {mr['target_branch']} 是只读保护分支，禁止合并写入。")
            pause()
        elif action == "merge":
            confirm = prompt(f"确认合并 !{mr['iid']} 到 {mr['target_branch']}？(y/N)")
            if confirm.lower() == "y":
                merged = merge_mr(api, project, mr["iid"])
                print(f"!{merged['iid']} 已合并：{merged['title']}")
                mr["state"] = "merged"
                pause()
        elif action == "close":
            confirm = prompt(f"确认关闭 !{mr['iid']}？(y/N)")
            if confirm.lower() == "y":
                api.put(
                    f"/projects/{project['id']}/merge_requests/{mr['iid']}",
                    state_event="close",
                )
                print(f"!{mr['iid']} 已关闭。")
                mr["state"] = "closed"
                pause()
        elif action == "open":
            subprocess.run(["open", mr["web_url"]])


def browse_mrs(api: GitLab, project: dict[str, Any], state: str) -> None:
    while True:
        mrs = api.get_all(
            f"/projects/{project['id']}/merge_requests",
            limit=50, state=state,
        )
        if not mrs:
            print(f"\n该项目没有 {state} 状态的 MR。")
            pause()
            return
        selected = choose(
            f"MR 列表（{state}）",
            mrs,
            mr_label,
            subtitle=project["path_with_namespace"],
            filterable=True,
        )
        if selected is None:
            return
        mr_actions(api, project, selected)


def create_mr_flow(api: GitLab, project: dict[str, Any]) -> None:
    source = choose_branch(api, project, "选择源分支（要合入的改动）")
    if not source:
        return
    target = choose_branch(
        api, project, "选择目标分支（合并写入到哪）", writable_only=True
    )
    if not target:
        return
    if source == target:
        print("\n源分支与目标分支相同。")
        pause()
        return
    title = prompt("MR 标题", f"Merge {source} into {target}")
    if not title:
        return
    mr = create_mr(api, project, source=source, target=target, title=title)
    print(f"已创建 !{mr['iid']} {mr['title']}")
    print(f"链接：{mr['web_url']}")
    pause()


def create_branch_flow(api: GitLab, project: dict[str, Any]) -> None:
    # 拉新分支允许以只读分支（如 master）为基准 —— 这是“用”而不是“动”
    ref = choose_branch(api, project, "选择基准分支（从哪拉出）", as_base=True)
    if not ref:
        return
    name = prompt("新分支名称")
    if not name:
        return
    branch = create_branch(api, project, name, ref)
    print(f"已从 {ref} 创建分支：{branch['name']}")
    pause()


# ---------- Tag 流程 ----------

def fetch_tags(api: GitLab, project: dict[str, Any]) -> list[dict[str, Any]]:
    # 翻全量：10.x 按 commit 日期排序，基于老 commit 新打的 tag 会排很后，
    # 截断会让刚打的 tag“消失”，配合菜单输入过滤使用
    return api.get_every(f"/projects/{project['id']}/repository/tags")


def tag_label(tag: dict[str, Any]) -> str:
    commit = tag.get("commit") or {}
    note = tag.get("message") or commit.get("title") or ""
    return (
        f"{tag['name']:<34} {(commit.get('id') or '')[:8]}  "
        f"{humanize_time(commit.get('committed_date')):<12} {note[:32]}"
    )


def default_tag_name(project: dict[str, Any]) -> str:
    # 常见发版命名：项目名_YYYYMMDDHHMM（如 myproject_202601011200）
    stamp = datetime.now().strftime("%Y%m%d%H%M")
    return f"{project['path'].replace('-', '_')}_{stamp}"


def create_tag_flow(api: GitLab, project: dict[str, Any]) -> None:
    # 打 Tag 可以基于任意分支（含 master）——只读引用，不修改分支
    ref = choose_branch(api, project, "选择打 Tag 的基准分支", as_base=True)
    if not ref:
        return
    name = prompt("Tag 名称", default_tag_name(project))
    if not name:
        return
    message = prompt("Tag 附注（可留空）")
    tag = create_tag(api, project, name, ref, message)
    commit = tag.get("commit") or {}
    print(f"已在 {ref} 打 Tag：{tag['name']}  ({(commit.get('id') or '')[:8]})")
    print(f"链接：{project['web_url']}/tags/{tag['name']}")
    committed = (commit.get("committed_date") or "")[:10]
    if committed:
        print(f"提示：tag 列表按 commit 日期（{committed}）排序而非打 tag 时间，"
              "在 Tag 列表里输入名称即可定位")
    pause()


def delete_tag_flow(api: GitLab, project: dict[str, Any]) -> None:
    tags = fetch_tags(api, project)
    if not tags:
        print("\n该项目没有 tag。")
        pause()
        return
    selected = choose(
        "选择要删除的 Tag",
        tags,
        tag_label,
        subtitle=project["path_with_namespace"],
        meta="⚠ 删除 Tag 不可恢复，确认前请确保没有发版依赖它",
        filterable=True,
    )
    if selected is None:
        return
    confirm = prompt(f"确认删除 Tag {selected['name']!r}？输入 tag 名确认")
    if confirm != selected["name"]:
        print("输入不匹配，已取消。")
        pause()
        return
    delete_tag(api, project, selected["name"])
    print(f"Tag 已删除：{selected['name']}")
    pause()


def show_pipelines(api: GitLab, project: dict[str, Any]) -> None:
    pipelines = api.get_all(
        f"/projects/{project['id']}/pipelines", limit=15
    )
    print()
    if not pipelines:
        print("没有 pipeline 记录（项目可能未启用 CI）。")
    for pipe in pipelines:
        print(f"#{pipe['id']:<8} {pipe['status']:<10} "
              f"{pipe.get('ref') or '-':<32} {(pipe.get('sha') or '')[:8]}")
    pause()


def clone_repo(project: dict[str, Any]) -> None:
    dest = prompt("克隆到目录", project["path"])
    if not dest:
        return
    url = project["ssh_url_to_repo"]
    print(f"git clone {url} {dest}")
    subprocess.run(["git", "clone", url, dest])
    pause()


# ---------- 仓库菜单 ----------

def repo_menu(api: GitLab, project: dict[str, Any]) -> None:
    protected = protected_branches()
    guard_note = f"只读保护：{'、'.join(sorted(protected))}"
    entries = [
        ("mr_open", "[ MR  ]  打开中的 MR"),
        ("mr_all", "[ MR  ]  全部 MR（含已合并/关闭）"),
        ("mr_new", "[ MR+ ]  创建 MR"),
        ("tags", "[ TAG ]  Tag 列表"),
        ("tag_new", "[ TAG+]  打 Tag（可基于 master）"),
        ("tag_rm", "[ TAG-]  删 Tag（需输入全名确认）"),
        ("branches", "[ BR  ]  分支列表"),
        ("br_new", "[ BR+ ]  新建分支（可从 master 拉出）"),
        ("ci", "[ CI  ]  Pipeline 状态"),
        ("clone", "[ GIT ]  克隆到本地"),
        ("web", "[ WEB ]  浏览器打开"),
        ("back", "[  ←  ]  返回仓库列表"),
    ]
    while True:
        selected = choose(
            project["path_with_namespace"],
            entries,
            lambda item: item[1],
            subtitle=f"默认分支：{project.get('default_branch') or '-'}",
            meta=guard_note,
        )
        action = selected[0] if selected else None
        if action in (None, "back"):
            return
        try:
            if action == "mr_open":
                browse_mrs(api, project, "opened")
            elif action == "mr_all":
                browse_mrs(api, project, "all")
            elif action == "mr_new":
                create_mr_flow(api, project)
            elif action == "tags":
                choose(
                    "Tag 列表（只读浏览）",
                    fetch_tags(api, project),
                    tag_label,
                    subtitle=project["path_with_namespace"],
                    filterable=True,
                )
            elif action == "tag_new":
                create_tag_flow(api, project)
            elif action == "tag_rm":
                delete_tag_flow(api, project)
            elif action == "branches":
                default = project.get("default_branch") or ""
                loader = BranchDiffLoader(api, project, default)
                try:
                    choose(
                        "分支列表（只读浏览）",
                        fetch_branches(api, project),
                        lambda item: branch_label(
                            item, default, protected,
                            diff=loader.label(item["name"]),
                        ),
                        subtitle=project["path_with_namespace"],
                        meta=f"差异列 = 相对 {default}（-落后/+领先，后台逐行加载）",
                        filterable=True,
                        tick=loader.request,
                    )
                finally:
                    loader.close()
            elif action == "br_new":
                create_branch_flow(api, project)
            elif action == "ci":
                show_pipelines(api, project)
            elif action == "clone":
                clone_repo(project)
            elif action == "web":
                subprocess.run(["open", project["web_url"]])
        except GitLabError as exc:
            print(f"\n错误：{exc}", file=sys.stderr)
            pause()


def run_menu(api: GitLab) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("交互菜单需要在真实终端中运行；"
              "非终端环境请使用子命令（gls --help）。", file=sys.stderr)
        return 1
    try:
        user = api.get("/user")
        projects = api.get_all(
            "/projects", limit=300,
            membership="true", order_by="last_activity_at",
        )
    except KeyboardInterrupt:
        return 130
    if not projects:
        print("没有可见的项目。", file=sys.stderr)
        return 1
    guard_note = f"只读保护：{'、'.join(sorted(protected_branches()))}"
    while True:
        project = choose(
            "GitLab 控制台 · 选择仓库",
            projects,
            lambda item: (
                f"{item['path_with_namespace']:<52} "
                f"{humanize_time(item.get('last_activity_at'))}"
            ),
            subtitle=f"欢迎，{user['name']}  @{user['username']}",
            meta=f"{api.base_url}  ·  {len(projects)} 个仓库  ·  {guard_note}",
            filterable=True,
        )
        if project is None:
            return 0
        try:
            repo_menu(api, project)
        except KeyboardInterrupt:
            return 130
        except (GitLabError, OSError) as exc:
            print(f"\n错误：{exc}", file=sys.stderr)
            pause()
