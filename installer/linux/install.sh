#!/usr/bin/env bash
set -euo pipefail

APP_NAME="GPU 共享管理器"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/gpu-share-manager"
BIN_DIR="$HOME/.local/bin"
USE_SYSTEMD=1
USE_DESKTOP=1
AUTO_START=1
MODIFY_PATH=1
INSTALL_DEPS=1
INSTALL_EASYTIER=1
WITH_HOST_DEPS=0
FORCE_STOP=0

usage() {
    cat <<'EOF'
GPU 共享管理器 · Linux 便携安装脚本（普通用户运行，自动补齐缺失依赖，升级自动保留 data/）

用法:
  ./install.sh [选项]

选项:
  --dir <路径>       指定安装目录（默认 ~/.local/share/gpu-share-manager）
  --bin-dir <路径>   指定命令链接目录（默认 ~/.local/bin）
  --no-deps          不自动安装缺失的系统依赖（python3 / ssh / bubblewrap / openssh-server）
  --no-easytier      安装时不预下载 EasyTier 跨网组件（首次使用 EasyTier 时仍会自动下载）
  --with-host-deps   即使未检测到 nvidia-smi 也补齐 GPU 宿主机依赖（bubblewrap / openssh-server）
  --no-path          不自动写入 ~/.bashrc / ~/.zshrc 的 PATH 环境变量
  --no-systemd       不注册 systemd --user 后台服务
  --no-desktop       不创建桌面应用菜单图标
  --no-start         安装后不自动启动后台服务
  --force            如存在生效中授权仍强制重启后台服务升级
  -h, --help         显示帮助
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dir) INSTALL_DIR="$2"; shift 2 ;;
        --bin-dir) BIN_DIR="$2"; shift 2 ;;
        --no-deps) INSTALL_DEPS=0; shift ;;
        --no-easytier) INSTALL_EASYTIER=0; shift ;;
        --with-host-deps) WITH_HOST_DEPS=1; shift ;;
        --no-path) MODIFY_PATH=0; shift ;;
        --no-systemd) USE_SYSTEMD=0; shift ;;
        --no-desktop) USE_DESKTOP=0; shift ;;
        --no-start) AUTO_START=0; shift ;;
        --force) FORCE_STOP=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知选项：$1" >&2; usage; exit 1 ;;
    esac
done

if [ ! -f "$SCRIPT_DIR/app/cli.py" ] || [ ! -f "$SCRIPT_DIR/bin/gpu-share" ]; then
    echo "错误：缺少程序文件，请解压完整的 Linux 发布包后运行 install.sh。" >&2
    exit 1
fi

if [ "$(id -u)" -eq 0 ]; then
    echo "提示：请使用普通 Linux 用户运行 ./install.sh（缺少系统依赖时脚本会自动调用 sudo 安装）。" >&2
    exit 1
fi

find_python310() {
    local cand
    for cand in python3 python3.13 python3.12 python3.11 python3.10; do
        if command -v "$cand" >/dev/null 2>&1; then
            if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
                command -v "$cand"
                return 0
            fi
        fi
    done
    return 1
}

has_sshd() {
    command -v sshd >/dev/null 2>&1 || [ -x /usr/sbin/sshd ] || [ -x /sbin/sshd ] || [ -x /usr/bin/sshd ]
}

has_sftp_server() {
    [ -x /usr/lib/openssh/sftp-server ] || [ -x /usr/libexec/openssh/sftp-server ] \
        || [ -x /usr/lib/ssh/sftp-server ] || command -v sftp-server >/dev/null 2>&1
}

detect_pkg_manager() {
    if command -v apt-get >/dev/null 2>&1; then echo "apt"
    elif command -v dnf >/dev/null 2>&1; then echo "dnf"
    elif command -v yum >/dev/null 2>&1; then echo "yum"
    elif command -v pacman >/dev/null 2>&1; then echo "pacman"
    elif command -v zypper >/dev/null 2>&1; then echo "zypper"
    elif command -v apk >/dev/null 2>&1; then echo "apk"
    else echo ""
    fi
}

append_unique_pkg() {
    local pkg="$1" existing
    for existing in "${MISSING_PKGS[@]:-}"; do
        [ "$existing" = "$pkg" ] && return 0
    done
    MISSING_PKGS+=("$pkg")
}

echo "[1/6] 正在检查系统运行环境..."
PY_BIN="$(find_python310 || true)"
NEED_PY=0
NEED_SSH_CLIENT=0
NEED_BWRAP=0
NEED_SSHD=0
IS_GPU_HOST=0

[ -z "$PY_BIN" ] && NEED_PY=1
if ! command -v ssh >/dev/null 2>&1 || ! command -v ssh-keygen >/dev/null 2>&1; then
    NEED_SSH_CLIENT=1
fi
if [ "$WITH_HOST_DEPS" -eq 1 ] || command -v nvidia-smi >/dev/null 2>&1; then
    IS_GPU_HOST=1
    command -v bwrap >/dev/null 2>&1 || NEED_BWRAP=1
    if ! has_sshd || ! has_sftp_server; then
        NEED_SSHD=1
    fi
fi

PKG_MGR="$(detect_pkg_manager)"
MISSING_PKGS=()
MISSING_LABELS=()

if [ "$NEED_PY" -eq 1 ]; then
    MISSING_LABELS+=("python3(>=3.10)")
    case "$PKG_MGR" in
        pacman) append_unique_pkg "python" ;;
        *) append_unique_pkg "python3" ;;
    esac
fi
if [ "$NEED_SSH_CLIENT" -eq 1 ]; then
    MISSING_LABELS+=("openssh-client")
    case "$PKG_MGR" in
        apt|apk) append_unique_pkg "openssh-client" ;;
        dnf|yum) append_unique_pkg "openssh-clients" ;;
        pacman|zypper) append_unique_pkg "openssh" ;;
        *) append_unique_pkg "openssh-client" ;;
    esac
fi
if [ "$NEED_BWRAP" -eq 1 ]; then
    MISSING_LABELS+=("bubblewrap")
    append_unique_pkg "bubblewrap"
fi
if [ "$NEED_SSHD" -eq 1 ]; then
    MISSING_LABELS+=("openssh-server")
    case "$PKG_MGR" in
        pacman|zypper) append_unique_pkg "openssh" ;;
        *) append_unique_pkg "openssh-server" ;;
    esac
fi

if [ "${#MISSING_PKGS[@]}" -gt 0 ]; then
    INSTALL_CMD_HINT=""
    case "$PKG_MGR" in
        apt) INSTALL_CMD_HINT="sudo apt-get update && sudo apt-get install -y ${MISSING_PKGS[*]}" ;;
        dnf) INSTALL_CMD_HINT="sudo dnf install -y ${MISSING_PKGS[*]}" ;;
        yum) INSTALL_CMD_HINT="sudo yum install -y ${MISSING_PKGS[*]}" ;;
        pacman) INSTALL_CMD_HINT="sudo pacman -Sy --noconfirm --needed ${MISSING_PKGS[*]}" ;;
        zypper) INSTALL_CMD_HINT="sudo zypper --non-interactive install ${MISSING_PKGS[*]}" ;;
        apk) INSTALL_CMD_HINT="sudo apk add --no-cache ${MISSING_PKGS[*]}" ;;
    esac

    if [ "$INSTALL_DEPS" -eq 1 ] && [ -n "$PKG_MGR" ] && command -v sudo >/dev/null 2>&1 \
       && { sudo -n true 2>/dev/null || [ -t 0 ]; }; then
        echo "  检测到缺少依赖：${MISSING_LABELS[*]}，正在自动安装（${PKG_MGR}）..."
        DEP_OK=0
        case "$PKG_MGR" in
            apt)
                sudo env DEBIAN_FRONTEND=noninteractive apt-get update \
                    && sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "${MISSING_PKGS[@]}" && DEP_OK=1 || true
                ;;
            dnf)
                sudo dnf install -y "${MISSING_PKGS[@]}" && DEP_OK=1 || true
                ;;
            yum)
                sudo yum install -y "${MISSING_PKGS[@]}" && DEP_OK=1 || true
                ;;
            pacman)
                sudo pacman -Sy --noconfirm --needed "${MISSING_PKGS[@]}" && DEP_OK=1 || true
                ;;
            zypper)
                sudo zypper --non-interactive install "${MISSING_PKGS[@]}" && DEP_OK=1 || true
                ;;
            apk)
                sudo apk add --no-cache "${MISSING_PKGS[@]}" && DEP_OK=1 || true
                ;;
        esac
        if [ "$DEP_OK" -eq 1 ]; then
            echo "  缺失依赖已自动安装完成。"
        else
            echo "  警告：自动安装部分或全部依赖失败，可稍后手动执行：" >&2
            [ -n "$INSTALL_CMD_HINT" ] && echo "    $INSTALL_CMD_HINT" >&2
        fi
    else
        echo "  提示：检测到缺少系统依赖：${MISSING_LABELS[*]}" >&2
        if [ "$INSTALL_DEPS" -eq 0 ]; then
            echo "  已指定 --no-deps，跳过自动安装。" >&2
        elif [ -n "$INSTALL_CMD_HINT" ]; then
            echo "  当前无免密/交互式 sudo 权限，无法自动安装系统包；如需补齐请执行：" >&2
            echo "    $INSTALL_CMD_HINT" >&2
        else
            echo "  未识别当前发行版包管理器，请手动安装：${MISSING_LABELS[*]}" >&2
        fi
    fi
    PY_BIN="$(find_python310 || true)"
else
    if [ "$IS_GPU_HOST" -eq 1 ]; then
        echo "  系统依赖已就绪（python3 / ssh / bubblewrap / openssh-server）。"
    else
        echo "  系统依赖已就绪（python3 / ssh）。"
    fi
fi

if [ -z "$PY_BIN" ]; then
    echo "错误：仍未检测到 Python 3.10 及以上版本，无法继续安装。" >&2
    exit 1
fi

INSTALL_DIR="$("$PY_BIN" -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$INSTALL_DIR")"
BIN_DIR="$("$PY_BIN" -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$BIN_DIR")"

if [ "$INSTALL_DIR" -ef / ] || [ "$INSTALL_DIR" -ef "$HOME" ]; then
    echo "错误：安装目录不能为根目录或用户主目录本身，请指定独立子目录。" >&2
    exit 1
fi

# 先确认是本程序的旧安装，避免把其他项目的 app、docs 当成可替换目录。
if [ "$SCRIPT_DIR" != "$INSTALL_DIR" ] && { [ ! -f "$INSTALL_DIR/app/cli.py" ] || [ ! -f "$INSTALL_DIR/bin/gpu-share" ]; }; then
    for entry in app docs bin/gpu-share easytier README.md LICENSE gpu-share.svg; do
        if [ -e "$INSTALL_DIR/$entry" ] || [ -L "$INSTALL_DIR/$entry" ]; then
            echo "错误：目标目录包含其他项目文件 $entry，请选择独立的安装目录。" >&2
            exit 1
        fi
    done
fi

# Check active leases before stopping an existing daemon during upgrade
if [ -x "$INSTALL_DIR/bin/gpu-share" ] && [ -f "$INSTALL_DIR/data/daemon.json" ]; then
    ACTIVE_COUNT="$("$INSTALL_DIR/bin/gpu-share" --data-dir "$INSTALL_DIR/data" status --json 2>/dev/null \
        | "$PY_BIN" -c 'import json,sys; d=json.load(sys.stdin); print(d.get("active_leases", 0))' 2>/dev/null || echo 0)"
    if [ "${ACTIVE_COUNT:-0}" -gt 0 ] && [ "$FORCE_STOP" -ne 1 ]; then
        echo "检测到当前有 $ACTIVE_COUNT 条生效中的 GPU 授权，已中止覆盖升级以防中断使用。" >&2
        echo "请先撤销授权后重试，或加 --force 强制重启升级。" >&2
        exit 1
    fi
    "$INSTALL_DIR/bin/gpu-share" --data-dir "$INSTALL_DIR/data" daemon stop >/dev/null 2>&1 || true
fi

if [ "$USE_SYSTEMD" -eq 1 ] && command -v systemctl >/dev/null 2>&1; then
    systemctl --user stop gpu-share-manager.service >/dev/null 2>&1 || true
fi

echo "[2/6] 正在部署程序文件到 $INSTALL_DIR（完整保留已有 data/）..."
mkdir -p "$INSTALL_DIR/bin" "$INSTALL_DIR/data"

if [ "$SCRIPT_DIR" != "$INSTALL_DIR" ]; then
    rm -rf "$INSTALL_DIR/app" "$INSTALL_DIR/docs"
    cp -r "$SCRIPT_DIR/app" "$INSTALL_DIR/app"
    [ -d "$SCRIPT_DIR/docs" ] && cp -r "$SCRIPT_DIR/docs" "$INSTALL_DIR/docs"
    [ -f "$SCRIPT_DIR/LICENSE" ] && cp "$SCRIPT_DIR/LICENSE" "$INSTALL_DIR/LICENSE"
    [ -f "$SCRIPT_DIR/README.md" ] && cp "$SCRIPT_DIR/README.md" "$INSTALL_DIR/README.md"
    cp "$SCRIPT_DIR/bin/gpu-share" "$INSTALL_DIR/bin/gpu-share"
    [ -f "$SCRIPT_DIR/gpu-share.svg" ] && cp "$SCRIPT_DIR/gpu-share.svg" "$INSTALL_DIR/gpu-share.svg"
    [ -f "$SCRIPT_DIR/uninstall.sh" ] && cp "$SCRIPT_DIR/uninstall.sh" "$INSTALL_DIR/uninstall.sh"
fi

chmod 755 "$INSTALL_DIR/bin/gpu-share"
[ -f "$INSTALL_DIR/uninstall.sh" ] && chmod 755 "$INSTALL_DIR/uninstall.sh"
find "$INSTALL_DIR/app" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

if [ "$INSTALL_EASYTIER" -eq 1 ] && [ ! -x "$INSTALL_DIR/easytier/easytier-core" ]; then
    echo "  正在检查/准备 EasyTier 免 root 跨网组件（按当前 CPU 架构校验 SHA256）..."
    ET_DL_CMD=("$PY_BIN" -c 'import sys; sys.path.insert(0, sys.argv[1]); import easytier_engine; c,_=easytier_engine.ensure_easytier_installed(True, timeout=6.0); print("  EasyTier 已就绪:", c)' "$INSTALL_DIR/app")
    if command -v timeout >/dev/null 2>&1; then
        ET_RUN=(timeout 18 "${ET_DL_CMD[@]}")
    else
        ET_RUN=("${ET_DL_CMD[@]}")
    fi
    if GPU_MANAGER_DATA_DIR="$INSTALL_DIR/data" "${ET_RUN[@]}" 2>/dev/null; then
        if [ -x "$INSTALL_DIR/data/easytier/easytier-core" ] && [ ! -e "$INSTALL_DIR/easytier/easytier-core" ]; then
            mkdir -p "$INSTALL_DIR/easytier"
            mv "$INSTALL_DIR/data/easytier/"* "$INSTALL_DIR/easytier/" 2>/dev/null || true
            rmdir "$INSTALL_DIR/data/easytier" 2>/dev/null || true
        fi
    else
        echo "  提示：暂未能预下载 EasyTier 组件（离线或 GitHub 较慢），不影响安装；首次使用 EasyTier 模式时会自动重试下载。"
    fi
fi

echo "[3/6] 正在安装命令链接 $BIN_DIR/gpu-share ..."
mkdir -p "$BIN_DIR"
ln -sf "$INSTALL_DIR/bin/gpu-share" "$BIN_DIR/gpu-share"

UPDATED_RC_FILES=""
if [ "$MODIFY_PATH" -eq 1 ]; then
    echo "[4/6] 正在自动配置 PATH 环境变量（卸载时将自动清理）..."
    UPDATED_RC_FILES="$("$PY_BIN" - "$HOME" "$BIN_DIR" "${SHELL:-}" "$INSTALL_DIR/.path_rc_files" <<'PYEOF'
import os
import re
import sys

home = os.path.abspath(sys.argv[1])
bin_dir = os.path.abspath(sys.argv[2])
shell_name = os.path.basename(sys.argv[3] or "")
record_path = sys.argv[4]

start_marker = "# >>> gpu-share-manager PATH >>>"
end_marker = "# <<< gpu-share-manager PATH <<<"

default_local_bin = os.path.abspath(os.path.join(home, ".local", "bin"))
if bin_dir == default_local_bin:
    expr = "$HOME/.local/bin"
else:
    expr = bin_dir.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")

block = (
    f"{start_marker}\n"
    'case ":$PATH:" in\n'
    f'    *":{expr}:"*) ;;\n'
    f'    *) export PATH="{expr}:$PATH" ;;\n'
    "esac\n"
    f"{end_marker}\n"
)

targets = []
bashrc = os.path.join(home, ".bashrc")
zshrc = os.path.join(home, ".zshrc")
profile = os.path.join(home, ".profile")

if os.path.isfile(bashrc) or shell_name == "bash":
    targets.append(bashrc)
if os.path.isfile(zshrc) or shell_name == "zsh":
    targets.append(zshrc)
if not targets:
    if shell_name in ("", "bash"):
        targets.append(bashrc)
    else:
        targets.append(profile)

pattern = re.compile(
    r"(?ms)^" + re.escape(start_marker) + r"\n.*?^" + re.escape(end_marker) + r"\n?"
)

updated = []
for rc in targets:
    existed = os.path.isfile(rc)
    mode = os.stat(rc).st_mode & 0o777 if existed else 0o644
    orig = open(rc, "r", encoding="utf-8", errors="surrogateescape").read() if existed else ""
    if pattern.search(orig):
        new_text = pattern.sub(lambda _m: block, orig, count=1)
    else:
        if orig == "":
            new_text = block
        elif orig.endswith("\n"):
            new_text = orig + block
        else:
            new_text = orig + "\n" + block
    if new_text != orig or not existed:
        tmp = rc + f".gpu-share-tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(new_text)
        os.chmod(tmp, mode)
        os.replace(tmp, rc)
    updated.append(rc)

with open(record_path, "w", encoding="utf-8") as f:
    for rc in updated:
        f.write(rc + "\n")

print("\n".join(updated))
PYEOF
)"
else
    echo "[4/6] 跳过 PATH 环境变量写入（已指定 --no-path）"
fi

SYSTEMD_INSTALLED=0
if [ "$USE_SYSTEMD" -eq 1 ] && command -v systemctl >/dev/null 2>&1 \
   && systemctl --user show --property=Version --value >/dev/null 2>&1; then
    echo "[5/6] 正在配置 systemd --user 后台服务 ..."
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/gpu-share-manager.service" <<EOF
[Unit]
Description=GPU Share Manager Local Daemon & Web UI
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
ExecStart=$INSTALL_DIR/bin/gpu-share --data-dir $INSTALL_DIR/data daemon run
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    if [ "$AUTO_START" -eq 1 ]; then
        systemctl --user enable --now gpu-share-manager.service >/dev/null 2>&1 || true
    fi
    SYSTEMD_INSTALLED=1
else
    echo "[5/6] 跳过 systemd --user（未启用或当前环境不可用，可用 gpu-share daemon start 手动后台运行）"
fi

if [ "$USE_DESKTOP" -eq 1 ]; then
    echo "[6/6] 正在创建桌面应用快捷方式 ..."
    APP_MENU_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    mkdir -p "$APP_MENU_DIR"
    cat > "$APP_MENU_DIR/gpu-share-manager.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=GPU Share Manager
Name[zh_CN]=GPU 共享管理器
Comment=Zero-root Linux GPU sharing manager & borrower client
Comment[zh_CN]=多机/本机 GPU 共享管理器与借用人一键连卡
Exec=$INSTALL_DIR/bin/gpu-share web --app
Icon=$INSTALL_DIR/gpu-share.svg
Terminal=false
Categories=Development;Utility;System;
EOF
else
    echo "[6/6] 跳过桌面图标创建"
fi

echo ""
echo "============================================================"
echo "  $APP_NAME 安装完成！"
echo "  安装目录：$INSTALL_DIR"
echo "  数据目录：$INSTALL_DIR/data（便携目录，升级与迁移均保留）"
echo "  命令入口：$BIN_DIR/gpu-share"
if [ -n "$UPDATED_RC_FILES" ]; then
    echo "  环境变量：已自动写入 $(printf '%s' "$UPDATED_RC_FILES" | tr '\n' ' ')"
fi
if [ "$SYSTEMD_INSTALLED" -eq 1 ]; then
    echo "  后台服务：gpu-share-manager.service (systemd --user)"
fi
echo "  卸载方式：$INSTALL_DIR/uninstall.sh（自动移除环境变量并默认保留 data/）"
echo "============================================================"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
        echo ""
        if [ -n "$UPDATED_RC_FILES" ]; then
            FIRST_RC="$(printf '%s\n' "$UPDATED_RC_FILES" | head -n 1)"
            echo "提示：环境变量已自动配置，新开终端即可直接运行 gpu-share；"
            echo "      当前终端如需立即生效，请执行：source \"$FIRST_RC\""
        else
            echo "提示：$BIN_DIR 当前不在 PATH 中，可将下面一行加入 ~/.bashrc 或 ~/.zshrc："
            echo "  export PATH=\"$BIN_DIR:\$PATH\""
        fi
        ;;
esac
echo ""
echo "常用命令："
echo "  gpu-share web                 # 打开本地安全 Web 图形界面"
echo "  gpu-share host add-local      # [机主] 一键把本机 Linux GPU 加入共享"
echo "  gpu-share import \"<连接码>\"    # [借用人] 一键导入加密连接码"
echo "  gpu-share --help              # 查看完整 CLI 命令"
