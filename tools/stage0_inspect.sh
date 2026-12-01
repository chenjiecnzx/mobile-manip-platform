#!/usr/bin/env bash
# S1：阶段 0 只读开机盘点与车端源码比对脚本（严格只读，不启动运动节点、不写 /dev/rrc、不在车上留文件）。
#
# 用法 1（推荐，从自己电脑通过 ssh 流式执行，车端不落盘任何脚本或临时文件）：
#   mkdir -p ~/stage0 && ssh ubuntu@192.168.149.1 'bash -s' < tools/stage0_inspect.sh > ~/stage0/$(date +%F)-盘点原始输出.md
#
# 用法 2（在车上直接只读运行）：
#   bash tools/stage0_inspect.sh --inspect > ~/stage0_inspect.md
#
# 用法 3（在自己电脑上比对车端源码与厂家源码包，不在车上留任何压缩包）：
#   bash tools/stage0_inspect.sh --compare-src ubuntu@192.168.149.1 /tmp/rosorin_vendor_src/src_ros2/src
#
# 用法 4（对已解压到本地的两个 src 目录做只读文件名比对）：
#   bash tools/stage0_inspect.sh --diff-dirs <车端src目录> <厂家src目录>

set -euo pipefail

COMPARE_TMP_DIR=""

cleanup_tmp() {
    if [ -n "${COMPARE_TMP_DIR:-}" ] && [ -d "$COMPARE_TMP_DIR" ]; then
        rm -rf "$COMPARE_TMP_DIR"
    fi
}
trap cleanup_tmp EXIT

usage() {
    cat <<'EOF'
用法：
  stage0_inspect.sh [--inspect]
      在目标车机上执行阶段 0 只读盘点（操作方案 5.2 节），输出 Markdown 到标准输出。

  stage0_inspect.sh --compare-src <ssh_target> <vendor_src_dir> [remote_ws_dir]
      从本机通过 ssh 流式拉取车端 <remote_ws_dir>/src（默认 ~/ros2_ws）到本机临时目录，
      并与 <vendor_src_dir> 用 diff -rq 比对，仅输出差异文件名；不在车上留文件。

  stage0_inspect.sh --diff-dirs <onboard_src_dir> <vendor_src_dir>
      直接比对本地两个已解压的源码目录（仅输出差异文件名，不输出代码正文）。
EOF
}

run_cmd() {
    local title="$1"
    local cmd="$2"
    printf '\n### %s\n\n```text\n$ %s\n' "$title" "$cmd"
    bash -c "$cmd" 2>&1 || printf '[退出码 %s]\n' "$?"
    printf '```\n'
}

do_inspect() {
    local host_name now_str
    host_name="$(hostname 2>/dev/null || echo unknown)"
    now_str="$(date '+%Y-%m-%d %H:%M:%S %z' 2>/dev/null || date)"

    cat <<EOF
# 阶段 0 开机盘点原始输出

- 采集时间：$now_str
- 主机名：$host_name
- 说明：由 \`tools/stage0_inspect.sh\` 只读采集的原始输出，未经完整脱敏；整理进 \`records/\` 提交前须逐段检查命令行与输出，剔除任何口令、令牌或个人信息。
EOF

    run_cmd "1. L4T 版本" 'cat /etc/nv_tegra_release'
    run_cmd "2. JetPack 与 L4T 软件包版本" 'dpkg -l | grep -E "nvidia-jetpack|nvidia-l4t-core" || true'
    run_cmd "3. 系统与内核版本" 'lsb_release -a; uname -a'
    run_cmd "4. 内存、磁盘与块设备（留意原装固态盘型号与容量）" 'free -h; echo "---"; df -h; echo "---"; lsblk -o NAME,SIZE,TYPE,MOUNTPOINT,MODEL'
    run_cmd "5. 厂商机型与环境变量配置（~/ros2_ws/.typerc）" 'cat "$HOME/ros2_ws/.typerc"'
    run_cmd "6. 开机自启系统服务与用户服务" 'systemctl list-unit-files --state=enabled --no-pager; echo "--- user ---"; systemctl --user list-unit-files --state=enabled --no-pager || true'
    run_cmd "7. start_app_node.service 与 wifi.service 状态" 'systemctl status -n 0 start_app_node.service wifi.service --no-pager || true'
    run_cmd "8. 正在监听的端口（若需要进程 PID/名称请在车上改用 sudo ss -tulpn）" 'if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then sudo ss -tulpn; else ss -tulpn || netstat -tulpn; fi'
    run_cmd "9. 相关进程（openclaw / rosbridge / web_video / ros2）" 'ps aux | grep -i -E "[o]penclaw|[r]osbridge|[w]eb_video|[r]os_robot_controller|[o]dom_publisher" || true'
    run_cmd "10. 本地大模型（Ollama）" 'ollama --version && ollama list'
    run_cmd "11. 容器环境（Docker）" 'docker --version && docker ps -a'
    run_cmd "12. 串口设备与联网模式（只读，不打开串口、不读取 Wi-Fi 密码）" 'ls -l /dev/rrc /dev/ttyUSB* /dev/ttyACM* 2>/dev/null || true; echo "--- wifi_conf.py (脱敏) ---"; if [ -f "$HOME/wifi_manager/wifi_conf.py" ]; then grep -E "^[[:space:]]*(HW_)?WIFI_MODE[[:space:]]*=" "$HOME/wifi_manager/wifi_conf.py" || echo "存在 wifi_conf.py（未匹配到 WIFI_MODE 行，其余字段已隐藏）"; else echo "未找到 ~/wifi_manager/wifi_conf.py"; fi'
}

do_diff_dirs() {
    local onboard_dir="$1"
    local vendor_dir="$2"
    if [ ! -d "$onboard_dir" ]; then
        echo "错误：车端源码目录不存在：$onboard_dir" >&2
        exit 2
    fi
    if [ ! -d "$vendor_dir" ]; then
        echo "错误：厂家源码目录不存在：$vendor_dir" >&2
        exit 2
    fi

    printf '# 车端源码与厂家源码包差异清单（只列文件名）\n\n'
    printf -- '- 车端对比目录：%s\n' "$onboard_dir"
    printf -- '- 厂家源码基准：%s\n\n' "$vendor_dir"
    printf '```text\n'
    # -r 递归，-q 仅报告存在差异的文件名，不输出源码正文
    diff -rq -x '*.pt' -x '*.engine' -x '__pycache__' -x '*.pyc' -x '.git' \
        "$onboard_dir" "$vendor_dir" || true
    printf '```\n'
}

do_compare_src() {
    local ssh_target="$1"
    local vendor_dir="$2"
    local remote_ws="${3:-~/ros2_ws}"
    if [ ! -d "$vendor_dir" ]; then
        echo "错误：厂家源码目录不存在：$vendor_dir" >&2
        exit 2
    fi

    COMPARE_TMP_DIR="$(mktemp -d)"

    # 通过 ssh 标准输出流式回传 tar 包并在本机解压，不在车端磁盘生成压缩文件
    ssh "$ssh_target" "tar czf - -C $remote_ws --exclude='*.pt' --exclude='*.engine' --exclude='__pycache__' src" \
        | tar xzf - -C "$COMPARE_TMP_DIR"

    do_diff_dirs "$COMPARE_TMP_DIR/src" "$vendor_dir"
    rm -rf "$COMPARE_TMP_DIR"
    COMPARE_TMP_DIR=""
}

main() {
    if [ "$#" -eq 0 ]; then
        do_inspect
        exit 0
    fi
    case "$1" in
        --inspect)
            [ "$#" -eq 1 ] || { usage >&2; exit 2; }
            do_inspect
            ;;
        --diff-dirs)
            [ "$#" -eq 3 ] || { usage >&2; exit 2; }
            do_diff_dirs "$2" "$3"
            ;;
        --compare-src)
            [ "$#" -eq 3 ] || [ "$#" -eq 4 ] || { usage >&2; exit 2; }
            do_compare_src "$2" "$3" "${4:-~/ros2_ws}"
            ;;
        -h|--help)
            usage
            ;;
        *)
            echo "未知参数：$1" >&2
            usage >&2
            exit 2
            ;;
    esac
}

main "$@"
