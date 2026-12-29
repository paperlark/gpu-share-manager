#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$SCRIPT_DIR"
BIN_DIR="$HOME/.local/bin"
PURGE_DATA=0
FORCE_STOP=0

while [ $# -gt 0 ]; do
    case "$1" in
        --dir) INSTALL_DIR="$2"; shift 2 ;;
        --bin-dir) BIN_DIR="$2"; shift 2 ;;
        --purge-data) PURGE_DATA=1; shift ;;
        --force) FORCE_STOP=1; shift ;;
        -h|--help)
            echo "用法: ./uninstall.sh [--dir <目录>] [--bin-dir <目录>] [--purge-data] [--force]"
            exit 0
            ;;
        *) echo "未知选项：$1" >&2; exit 1 ;;
    esac
done

if command -v python3 >/dev/null 2>&1; then
    INSTALL_DIR="$(python3 -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$INSTALL_DIR")"
    BIN_DIR="$(python3 -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$BIN_DIR")"
fi

if [ ! -d "$INSTALL_DIR" ] || [ "$INSTALL_DIR" -ef / ] || [ "$INSTALL_DIR" -ef "$HOME" ] \
   || [ ! -f "$INSTALL_DIR/bin/gpu-share" ] || [ ! -f "$INSTALL_DIR/app/cli.py" ]; then
    echo "错误：未在目标目录确认 GPU 共享管理器安装文件，已中止卸载。" >&2
    exit 1
fi

if [ -x "$INSTALL_DIR/bin/gpu-share" ] && [ -f "$INSTALL_DIR/data/daemon.json" ]; then
    ACTIVE_COUNT="$("$INSTALL_DIR/bin/gpu-share" --data-dir "$INSTALL_DIR/data" status --json 2>/dev/null \
        | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("active_leases", 0))' 2>/dev/null || echo 0)"
    if [ "${ACTIVE_COUNT:-0}" -gt 0 ] && [ "$FORCE_STOP" -ne 1 ]; then
        echo "检测到当前有 $ACTIVE_COUNT 条生效中的 GPU 授权，已中止卸载以防中断使用。" >&2
        echo "请先撤销授权后重试，或加 --force 强制卸载。" >&2
        exit 1
    fi
fi

if [ -x "$INSTALL_DIR/bin/gpu-share" ]; then
    "$INSTALL_DIR/bin/gpu-share" --data-dir "$INSTALL_DIR/data" daemon stop >/dev/null 2>&1 || true
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now gpu-share-manager.service >/dev/null 2>&1 || true
    rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/gpu-share-manager.service"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
fi

rm -f "${XDG_DATA_HOME:-$HOME/.local/share}/applications/gpu-share-manager.desktop"
if [ -L "$BIN_DIR/gpu-share" ]; then
    TARGET="$(readlink -f "$BIN_DIR/gpu-share" 2>/dev/null || true)"
    EXPECTED_BIN="$(readlink -f "$INSTALL_DIR/bin/gpu-share" 2>/dev/null || echo "$INSTALL_DIR/bin/gpu-share")"
    if [ "$TARGET" = "$EXPECTED_BIN" ] || [ "$TARGET" = "$INSTALL_DIR/bin/gpu-share" ]; then
        rm -f "$BIN_DIR/gpu-share"
    fi
fi

CLEANED_RC_FILES=""
if command -v python3 >/dev/null 2>&1; then
    CLEANED_RC_FILES="$(python3 - "$HOME" "$INSTALL_DIR/.path_rc_files" <<'PYEOF'
import os
import re
import sys

home = os.path.abspath(sys.argv[1])
record_path = sys.argv[2]

start_marker = "# >>> gpu-share-manager PATH >>>"
end_marker = "# <<< gpu-share-manager PATH <<<"
pattern = re.compile(
    r"(?ms)^" + re.escape(start_marker) + r"\n.*?^" + re.escape(end_marker) + r"\n?"
)

candidates = []
if os.path.isfile(record_path):
    with open(record_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            p = line.strip()
            if p:
                candidates.append(p)

for name in (".bashrc", ".zshrc", ".bash_profile", ".profile"):
    candidates.append(os.path.join(home, name))

seen = set()
cleaned = []
for rc in candidates:
    norm = os.path.abspath(os.path.expanduser(rc))
    if norm in seen or not os.path.isfile(norm):
        continue
    seen.add(norm)
    orig = open(norm, "r", encoding="utf-8", errors="surrogateescape").read()
    if start_marker not in orig:
        continue
    new_text = pattern.sub("", orig)
    if new_text != orig:
        mode = os.stat(norm).st_mode & 0o777
        tmp = norm + f".gpu-share-tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(new_text)
        os.chmod(tmp, mode)
        os.replace(tmp, norm)
        cleaned.append(norm)

print("\n".join(cleaned))
PYEOF
)"
else
    for rc in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.bash_profile" "$HOME/.profile"; do
        if [ -f "$rc" ] && grep -qF "# >>> gpu-share-manager PATH >>>" "$rc"; then
            tmp="$rc.gpu-share-tmp.$$"
            awk '
                /^# >>> gpu-share-manager PATH >>>$/ { skip=1; next }
                /^# <<< gpu-share-manager PATH <<<$/ { skip=0; next }
                !skip { print }
            ' "$rc" > "$tmp" && mv "$tmp" "$rc"
            CLEANED_RC_FILES="${CLEANED_RC_FILES}${CLEANED_RC_FILES:+ }$rc"
        fi
    done
fi

if [ -n "$CLEANED_RC_FILES" ]; then
    echo "已从以下文件移除 gpu-share PATH 环境变量：$(printf '%s' "$CLEANED_RC_FILES" | tr '\n' ' ')"
fi

rm -rf -- "$INSTALL_DIR/app" "$INSTALL_DIR/docs" "$INSTALL_DIR/easytier"
rm -f -- "$INSTALL_DIR/bin/gpu-share" "$INSTALL_DIR/gpu-share.svg" "$INSTALL_DIR/LICENSE" "$INSTALL_DIR/README.md" "$INSTALL_DIR/.path_rc_files"
rmdir -- "$INSTALL_DIR/bin" 2>/dev/null || true
if [ "$PURGE_DATA" -eq 1 ]; then
    # --purge-data 只清理程序数据，保留用户放在安装目录中的其他内容。
    rm -rf -- "$INSTALL_DIR/data"
    rm -f -- "$INSTALL_DIR/uninstall.sh"
    rmdir -- "$INSTALL_DIR" 2>/dev/null || true
    echo "已卸载 GPU 共享管理器并清空数据目录：$INSTALL_DIR"
else
    echo "已卸载 GPU 共享管理器程序文件；你的数据目录保留在：$INSTALL_DIR/data"
    echo "如需清除保留的数据，请核对后手动删除 $INSTALL_DIR/data。"
fi
