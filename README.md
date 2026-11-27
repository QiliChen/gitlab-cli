# GitLab CLI

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux-555555)
![Dependencies](https://img.shields.io/badge/Python%20Dependencies-None-2ea44f)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

[简体中文](./README.md) | [English](./README_EN.md)

基于 Personal Access Token 的轻量级 GitLab 命令行客户端，支持交互式菜单和命令行两种用法，覆盖项目浏览、Merge Request 全流程、分支、Tag、分支差异比对、Pipeline 与待办管理。内置只读保护分支机制，避免误操作主干。

> 针对较老的 GitLab（10.x，REST API v4）开发，也兼容新版本。官方 `glab` 依赖 GraphQL API，在不提供 GraphQL 的老实例上无法使用，本工具只依赖 REST v4，是这类环境的替代方案。

## 功能

- 交互式白色终端菜单，上下键选择、直接输入关键字过滤
- `repo`：搜索/列出项目、克隆、浏览器打开
- `mr`：Merge Request 列表、详情、代码 diff、创建、合并、关闭
- `br`：分支列表、新建分支、相对默认分支的落后/领先差异列
- `tag`：Tag 列表、打 Tag、删 Tag（发版常用）
- `diff`：任意两分支比对，输出落后/领先、commit 清单、变更文件、完整 diff
- `ci`：Pipeline 状态
- `todo`：待办列表与标记完成
- **只读保护分支**：默认保护 `master`，禁止合并写入、覆盖，但允许作为 MR 源、打 Tag 与拉分支的基准
- 在仓库目录内自动识别当前项目（读取 git remote），无需指定项目
- 零第三方依赖，仅用 Python 标准库；内网请求自动绕过系统代理

## 要求

- Python 3.11+
- macOS 或 Linux
- 有效的 GitLab 账号与 Personal Access Token（scope 勾选 `api`）
- 可选：`git`（用于 `repo clone` 和在仓库目录内自动识别项目）

Python 部分仅使用标准库，不需要安装第三方包。

## 快速开始

```bash
git clone https://github.com/QiliChen/gitlab-cli.git
cd gitlab-cli
./install.sh
```

安装程序会检查 Python、安装 `gls` 命令，并在首次安装时启动配置向导。

```bash
gls doctor
gls
```

如果终端提示找不到 `gls`，请将下面一行加入 `~/.zshrc` 或 `~/.bashrc`：

```sh
export PATH="$HOME/.local/bin:$PATH"
```

## 配置

首次安装会执行 `gls setup`，需要填写 GitLab 地址与 Token：

```dotenv
GITLAB_BASE_URL=https://gitlab.example.com
GITLAB_TOKEN=your-personal-access-token
```

Token 在 GitLab 个人设置 → **Access Tokens** 中创建，scope 勾选 `api`。老版本路径通常是 `<base_url>/profile/personal_access_tokens`。

个人配置默认保存在：

```text
~/.config/gitlab-cli/.env
```

文件权限自动设置为 `600`。重新配置：

```bash
gls setup
```

可选变量：

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `GITLAB_BASE_URL` | — | GitLab 根地址（只填协议和域名） |
| `GITLAB_TOKEN` | — | Personal Access Token |
| `GITLAB_PROTECTED_BRANCHES` | `master` | 只读保护分支，逗号分隔 |

环境变量优先于 `.env`。

## 使用

### 交互菜单

```bash
gls
```

选择仓库 → 选择操作。仓库、分支、Tag、MR 列表都支持直接输入关键字过滤。

### 命令行

```bash
gls repo list                     # 我参与的项目
gls repo search keyword           # 搜索项目
gls repo clone group/name         # 克隆（默认 SSH，--http 可选）

# 在仓库目录内，以下命令自动识别当前项目：
gls mr list                       # 当前项目打开中的 MR
gls mr list --assigned            # 指派给我的 MR（全局）
gls mr view 5                     # 查看 MR 详情
gls mr diff 5                     # 查看 MR 代码变更
gls mr create -t main             # 当前分支 → main 创建 MR
gls mr merge 5 --rm-source        # 合并并删除源分支

gls br                            # 分支列表
gls br --diff                     # 分支列表带差异列（-落后/+领先）
gls br --new feat_x --ref main    # 以 main 为基准拉新分支

gls tag                           # Tag 列表
gls tag --new v1.2.0 --ref main   # 基于 main 打 Tag（默认校验本地与远端分支一致）
gls tag --new v1.2.0 --ref main --compact  # 输出单行 JSON 信封（同 jks/jms）
gls tag --rm v1.2.0               # 删 Tag（需确认，-y 跳过）

gls diff feat_x                   # feat_x 相对默认分支的差异 + commit 清单
gls diff feat_x main -f           # feat_x vs main，并列出变更文件
gls diff feat_x --patch           # 输出完整代码 diff

gls ci                            # Pipeline 状态
gls todo                          # 待办
gls todo --done all               # 全部标记完成

# 不在仓库目录时用 -p 指定项目：
gls mr list -p group/name

# 脚本或 AI Agent 调用可加 --json / --compact 输出结构化 JSON 信封：
gls doctor --compact
gls br --compact
```

## 只读保护分支

为避免误操作主干，默认保护 `master`。命中保护分支的写操作会被拒绝（命令行与交互菜单同时生效）：

| 操作 | 结果 |
| --- | --- |
| 合并 MR 到保护分支 | ⛔ 拒绝 |
| 创建目标为保护分支的 MR | ⛔ 拒绝 |
| 覆盖/新建同名保护分支 | ⛔ 拒绝 |
| 以保护分支为基准拉新分支 / 作 MR 源 / 打 Tag / 查看 diff | ✅ 允许 |

通过 `GITLAB_PROTECTED_BRANCHES` 自定义保护范围：

```dotenv
GITLAB_PROTECTED_BRANCHES=master,main,release
```

## 环境检查

```bash
gls doctor
```

检查 GitLab 地址、Token 认证、账号状态与 API 可用性。

## 升级与卸载

升级：

```bash
git pull
./install.sh
```

重复安装不会覆盖个人配置。

卸载（交互式询问是否保留配置）：

```bash
./uninstall.sh
```

## 兼容性说明

- 全局 MR 列表在 GitLab 10.x 使用老版 scope 语法（`created-by-me` / `assigned-to-me`），新版本可能需要下划线语法
- GitLab 10.x 的分支/Tag 列表接口不支持 `search` 参数，本工具在客户端翻全量后过滤
- GitLab 10.x 的 Tag 列表按 commit 提交日期排序而非打 Tag 时间，基于老 commit 新打的 Tag 会排在列表深处，用关键字查找即可定位
- 分支不带 ahead/behind 数据，`diff` 与 `--diff` 靠 compare 接口计算，大分叉分支较慢，故做了并发与懒加载

## 安全

- 不要提交 `.env` 或真实 Token
- 不要在 Issue、日志或截图中公开 Token
- 每位用户应使用自己的 Token，以保留正确的授权与审计记录
- 如果 Token 已经泄露，请立即在 GitLab 中撤销并重新生成

## 贡献

欢迎提交 Issue 和 Pull Request。提交前请确保不包含内部域名、项目名称、IP、账号或密钥。

本仓库是独立的第三方工具，与 GitLab 官方无关。

## 许可证

[MIT License](./LICENSE)
