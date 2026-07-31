#!/bin/sh

set -eu

DATA_HOME=${XDG_DATA_HOME:-"$HOME/.local/share"}
CONFIG_HOME=${XDG_CONFIG_HOME:-"$HOME/.config"}
INSTALL_DIR="$DATA_HOME/gitlab-cli"
CONFIG_DIR="$CONFIG_HOME/gitlab-cli"
COMMAND_PATH="$HOME/.local/bin/gls"

removed=0

if [ -L "$COMMAND_PATH" ] || [ -f "$COMMAND_PATH" ]; then
    rm -f "$COMMAND_PATH"
    echo "已移除命令：$COMMAND_PATH"
    removed=1
fi

if [ -d "$INSTALL_DIR" ]; then
    rm -rf "$INSTALL_DIR"
    echo "已移除程序目录：$INSTALL_DIR"
    removed=1
fi

if [ -d "$CONFIG_DIR" ]; then
    printf "是否同时删除配置（含 token）%s？[y/N] " "$CONFIG_DIR"
    read -r answer || answer=""
    case "$answer" in
        y|Y|yes|YES)
            rm -rf "$CONFIG_DIR"
            echo "已移除配置目录：$CONFIG_DIR"
            ;;
        *)
            echo "保留配置目录：$CONFIG_DIR"
            ;;
    esac
fi

if [ "$removed" -eq 0 ]; then
    echo "未发现已安装的 GitLab CLI。"
else
    echo "卸载完成。"
fi
