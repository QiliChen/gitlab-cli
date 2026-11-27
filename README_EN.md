# GitLab CLI

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux-555555)
![Dependencies](https://img.shields.io/badge/Python%20Dependencies-None-2ea44f)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

[简体中文](./README.md) | [English](./README_EN.md)

A lightweight GitLab CLI powered by a Personal Access Token, with both an interactive menu and plain commands. It covers project browsing, the full merge request lifecycle, branches, tags, branch comparison, pipelines, and todos. A read-only protected-branch guard helps prevent accidental writes to your trunk.

> Developed against older GitLab (10.x, REST API v4) and also compatible with newer versions. The official `glab` relies on the GraphQL API, which is unavailable on old instances; this tool depends only on REST v4, making it a drop-in alternative for such environments.

## Features

- Interactive light-themed terminal menu with arrow-key selection and type-to-filter
- `repo`: search/list projects, clone, open in browser
- `mr`: list, view, code diff, create, merge, close merge requests
- `br`: list branches, create a branch, show behind/ahead against the default branch
- `tag`: list tags, create tags, delete tags (handy for releases)
- `diff`: compare any two branches — behind/ahead count, commit list, changed files, full diff
- `ci`: pipeline status
- `todo`: list todos and mark them done
- **Read-only protected branches**: `master` is protected by default — merges and overwrites are blocked, while using it as a MR source or a base for tags/branches is allowed
- Auto-detects the current project inside a repo directory (via the git remote)
- Zero third-party dependencies (standard library only); intranet requests bypass the system proxy

## Requirements

- Python 3.11+
- macOS or Linux
- A valid GitLab account and Personal Access Token (with the `api` scope)
- Optional: `git` (for `repo clone` and project auto-detection inside a repo)

The Python side uses the standard library only; no third-party packages are required.

## Quick Start

```bash
git clone https://github.com/QiliChen/gitlab-cli.git
cd gitlab-cli
./install.sh
```

The installer checks Python, installs the `gls` command, and launches the setup wizard on first install.

```bash
gls doctor
gls
```

If your shell cannot find `gls`, add this line to `~/.zshrc` or `~/.bashrc`:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

## Configuration

The first install runs `gls setup`, which asks for the GitLab URL and token:

```dotenv
GITLAB_BASE_URL=https://gitlab.example.com
GITLAB_TOKEN=your-personal-access-token
```

Create the token under GitLab **Settings → Access Tokens** with the `api` scope. On old versions the path is usually `<base_url>/profile/personal_access_tokens`.

The personal config is saved at:

```text
~/.config/gitlab-cli/.env
```

Its permission is set to `600` automatically. To reconfigure:

```bash
gls setup
```

Optional variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `GITLAB_BASE_URL` | — | GitLab base URL (scheme + host only) |
| `GITLAB_TOKEN` | — | Personal Access Token |
| `GITLAB_PROTECTED_BRANCHES` | `master` | Read-only protected branches, comma-separated |

Environment variables take precedence over `.env`.

## Usage

### Interactive menu

```bash
gls
```

Pick a repository, then pick an action. Repository, branch, tag, and MR lists all support type-to-filter.

### Commands

```bash
gls repo list                     # projects you belong to
gls repo search keyword           # search projects
gls repo clone group/name         # clone (SSH by default, --http optional)

# Inside a repo directory, these auto-detect the current project:
gls mr list                       # open MRs of the current project
gls mr list --assigned            # MRs assigned to me (global)
gls mr view 5                     # view MR details
gls mr diff 5                     # view MR code changes
gls mr create -t main             # create MR: current branch -> main
gls mr merge 5 --rm-source        # merge and delete source branch

gls br                            # branch list
gls br --diff                     # branch list with behind/ahead column
gls br --new feat_x --ref main    # create a branch based on main

gls tag                           # tag list
gls tag --new v1.2.0 --ref main   # create a tag from main (verifies local branch matches remote)
gls tag --new v1.2.0 --ref main --compact  # emit single-line JSON envelope
gls tag --rm v1.2.0               # delete a tag (confirm, -y to skip)

gls diff feat_x                   # feat_x vs default branch + commit list
gls diff feat_x main -f           # feat_x vs main, list changed files
gls diff feat_x --patch           # output full code diff

gls ci                            # pipeline status
gls todo                          # todos
gls todo --done all               # mark all todos done

# Outside a repo directory, use -p to specify the project:
gls mr list -p group/name

# Pass --json or --compact for structured JSON envelopes in scripts / AI agents:
gls doctor --compact
gls br --compact
```

## Read-only protected branches

To prevent accidental writes to the trunk, `master` is protected by default. Write operations targeting a protected branch are rejected (both in commands and the interactive menu):

| Operation | Result |
| --- | --- |
| Merge an MR into a protected branch | ⛔ rejected |
| Create an MR targeting a protected branch | ⛔ rejected |
| Overwrite/create a branch with a protected name | ⛔ rejected |
| Use a protected branch as a base for a branch / MR source / tag / diff | ✅ allowed |

Customize the protected set via `GITLAB_PROTECTED_BRANCHES`:

```dotenv
GITLAB_PROTECTED_BRANCHES=master,main,release
```

## Health check

```bash
gls doctor
```

Checks the GitLab URL, token authentication, account status, and API availability.

## Upgrade & uninstall

Upgrade:

```bash
git pull
./install.sh
```

Reinstalling never overwrites your personal config.

Uninstall (interactively asks whether to keep the config):

```bash
./uninstall.sh
```

## Compatibility notes

- Global MR listing uses the legacy scope syntax on GitLab 10.x (`created-by-me` / `assigned-to-me`); newer versions may need the underscore form
- The branch/tag list endpoints on GitLab 10.x ignore the `search` parameter, so this tool fetches all pages and filters client-side
- On GitLab 10.x the tag list is ordered by commit date, not tag creation time; a tag created from an old commit appears deep in the list — use keyword search to locate it
- Branches carry no ahead/behind data, so `diff` and `--diff` compute it via the compare API; large divergences are slow, hence the concurrency and lazy loading

## Security

- Never commit `.env` or a real token
- Never expose tokens in issues, logs, or screenshots
- Each user should use their own token to preserve correct authorization and audit trails
- If a token is leaked, revoke and regenerate it in GitLab immediately

## Contributing

Issues and pull requests are welcome. Before submitting, make sure your changes contain no internal domains, project names, IPs, accounts, or secrets.

This repository is an independent third-party tool and is not affiliated with GitLab.

## License

[MIT License](./LICENSE)
