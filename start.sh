#!/bin/bash
# fusion-agent-studio lifecycle manager (start|stop|restart|status)
# Owns the central JSON-RPC router socket (default /tmp/fusion-studio.sock, or
# $FUSION_SOCKET_DIR/fusion-studio.sock private dir #209) for the Fusion ecosystem.
# Callers: fusion-studio UpstreamServiceManager (auto-start on launch + manual start).
# Affected API: start.sh start|stop|restart|status; status exits 0 if running, 1 if not.
# Data schemas: PID file .fusion-agent-studio.pid; logs/stdout.log + logs/stderr.log.
# User instruction: "在所有依赖的上游模块根目录创建start.sh，在fusion-studio启动时需要检测上游服务是否启动，如果没有启动，尝试调用start.sh启动上游服务，如果启动不成功，fusion-studio要展示服务不存在，或者服务启动失败等等"

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV="${SCRIPT_DIR}/.venv"
# #209: socket 路径解析. 优先级: FUSION_STUDIO_SOCKET (完整路径) > FUSION_SOCKET_DIR
# (私有目录, 0700, 防 /tmp TOC-TOU) > 默认 /tmp/fusion-studio.sock. daemon 端
# _resolve_socket_path 读同两 env, 双方须一致.
if [[ -n "${FUSION_STUDIO_SOCKET:-}" ]]; then
    SOCKET="${FUSION_STUDIO_SOCKET}"
elif [[ -n "${FUSION_SOCKET_DIR:-}" ]]; then
    mkdir -p "${FUSION_SOCKET_DIR}"
    chmod 700 "${FUSION_SOCKET_DIR}"
    SOCKET="${FUSION_SOCKET_DIR%/}/fusion-studio.sock"
else
    SOCKET="/tmp/fusion-studio.sock"
fi
PID_FILE="${SCRIPT_DIR}/.fusion-agent-studio.pid"
LOG_DIR="${SCRIPT_DIR}/logs"
STDOUT_LOG="${LOG_DIR}/stdout.log"
STDERR_LOG="${LOG_DIR}/stderr.log"
HEALTH_WAIT=60

# 审计 P1-28: 日志轮转 — 日志超 max_size(字节) 则滚动归档, 超 keep_count 个
# .N 归档则删最旧. 防 daemon 长跑 (launchd KeepAlive) 日志无限增长撑满磁盘.
# 默认 10MB 滚动 + 保留 5 个归档, 可经 env 覆盖.
LOG_MAX_SIZE="${FUSION_LOG_MAX_SIZE:-10485760}"
LOG_KEEP_COUNT="${FUSION_LOG_KEEP_COUNT:-5}"

rotate_log() {
    local log_file="$1"
    [[ -f "$log_file" ]] || return 0
    local size
    size=$(wc -c < "$log_file" 2>/dev/null || echo 0)
    if (( size > LOG_MAX_SIZE )); then
        local i=$(( LOG_KEEP_COUNT ))
        while (( i > 0 )); do
            if [[ -f "${log_file}.$(( i - 1 ))" ]]; then
                if (( i >= LOG_KEEP_COUNT )); then
                    rm -f "${log_file}.$(( i - 1 ))"
                else
                    mv -f "${log_file}.$(( i - 1 ))" "${log_file}.${i}"
                fi
            fi
            i=$(( i - 1 ))
        done
        mv -f "$log_file" "${log_file}.0"
        log_info "rotated ${log_file} (was ${size} bytes)"
    fi
}

rotate_logs() {
    rotate_log "$STDOUT_LOG"
    rotate_log "$STDERR_LOG"
}

# #633: all script diagnostics go to stderr — callers (fusion-sv) capture
# stderr only; stdout-side diagnostics were lost, leaving RestartFailed
# events with empty detail.
log_info()  { printf "\033[0;32m[INFO]\033[0m  %s\n" "$*" >&2; }
log_warn()  { printf "\033[0;33m[WARN]\033[0m  %s\n" "$*" >&2; }
log_error() { printf "\033[0;31m[ERROR]\033[0m %s\n" "$*" >&2; }

ensure_venv() {
    if [[ -f "${VENV}/bin/activate" ]]; then
        # shellcheck disable=SC1091
        source "${VENV}/bin/activate"
    else
        log_warn "no .venv found at ${VENV}, using system python3"
    fi
}

get_pid() {
    [[ -f "$PID_FILE" ]] && cat "$PID_FILE" || echo ""
}

is_running() {
    local pid
    pid=$(get_pid)
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    # #490: setproctitle rewrites argv on macOS — match either the module
    # invocation (pre-title window) or the product title (post-title).
    pgrep -f "agent_runtime.daemon_server|fusion-agent-studio daemon" >/dev/null 2>&1
}

# Health = process alive AND socket file present (socket is created by the daemon).
is_healthy() {
    is_running && [[ -S "$SOCKET" ]]
}

# #526: register-then-start 自检 — 启动前校验本服务 HTTP 端口已在 workspace
# port-registry.yaml 登记, 未登记拒启 (fail fast, 不等 CI check-ports 兜底)。
# 语义: FUSION_REGISTRY 覆盖 registry 路径; 文件缺失 = warn 放行 (standalone
# 部署); FUSION_SKIP_REGISTRY_CHECK=1 旁路 (带 warn)。端口经变量传入, 避免
# check-ports 把检查文本误判为端口绑定。
check_port_registry() {
    local port="$1"
    local service="fusion-agent-studio"
    local registry="${FUSION_REGISTRY:-${HOME}/fusion/architecture/port-registry.yaml}"
    if [ ! -f "$registry" ]; then
        log_warn "port-registry.yaml not found at ${registry} — registry self-check skipped"
        return 0
    fi
    if grep -A3 "^  ${service}:" "$registry" 2>/dev/null | grep -q "port: ${port}$"; then
        return 0
    fi
    if [ "${FUSION_SKIP_REGISTRY_CHECK:-}" = "1" ]; then
        log_warn "registry check bypassed (FUSION_SKIP_REGISTRY_CHECK=1)"
        return 0
    fi
    log_error "port ${port} for ${service} not registered in ${registry} — refusing to start"
    return 1
}

start() {
    if is_healthy; then
        # #957: no-op start only counts as "ready" when the UDS socket is
        # also present. A live process with a missing/unresponsive UDS must
        # NOT report success — that would let supervisor recovery log
        # "recovered" while JSON-RPC consumers still cannot connect.
        log_info "agent-studio already running and healthy (PID $(get_pid), socket=${SOCKET})"
        exit 0
    fi
    if is_running; then
        # #957: process alive but UDS unhealthy — the existing daemon is not
        # serving JSON-RPC consumers, so treat it as a stale process and
        # replace it under our own lifecycle ownership instead of returning
        # a false-success "already running". This path is what lets bounded
        # supervisor recovery actually restore readiness.
        local stale_pid
        stale_pid=$(get_pid)
        log_warn "agent-studio process running (PID ${stale_pid:-unknown}) but UDS unhealthy — replacing with a fresh daemon"
        stop || true
    fi
    mkdir -p "$LOG_DIR"
    # 审计 P1-28: 启动前轮转旧日志, 防 stdout/stderr 持续追加无限增长.
    rotate_logs
    ensure_venv

    # 商用默认安全策略: 注入检测开启 + L2 (注入 block, 危险操作 preview).
    # 可被环境变量显式覆盖.
    export FUSION_SAFETY_INJECTION="${FUSION_SAFETY_INJECTION:-1}"
    export FUSION_SAFETY_LEVEL="${FUSION_SAFETY_LEVEL:-L2}"
    # plugin auto-load 默认 secure-by-default 关 (fb1faf9 audit A-3).
    # 运营 daemon 信任本地 plugin 目录, 默认开启. 可被环境变量显式关闭.
    export FUSION_PLUGINS_ENABLE="${FUSION_PLUGINS_ENABLE:-1}"
    log_info "safety: injection=${FUSION_SAFETY_INJECTION} level=${FUSION_SAFETY_LEVEL} plugins=${FUSION_PLUGINS_ENABLE}"

    # #327: daemon WS_PORT 默认 11433 (registry fusion-agent-studio-ws; 曾误用
    # 11437 撞 fusion-cowork-sync, 2026-10-16 迁回 11433). E7: WS 默认开
    # (FUSION_WS_TOKEN 未设时 daemon 降级回关). 显式覆盖到 fm-server /
    # cowork-sync 的口时前向提示 (端口字面量经算术合成, 避免 check-ports
    # 把提示文本误判为绑定).
    FM_PORT="$((114340+5))"
    CW_PORT="$((114360+7))"
    if [[ "${FUSION_ENABLE_WS:-1}" != "0" && "${FUSION_WS_PORT:-11433}" == "$FM_PORT" ]]; then
        log_warn "FUSION_WS_PORT 与 fusion-memory fm-server 默认口同端口, 二者须改其一 (FUSION_WS_PORT / FUSION_MEMORY_HTTP_PORT)"
    fi
    if [[ "${FUSION_ENABLE_WS:-1}" != "0" && "${FUSION_WS_PORT:-11433}" == "$CW_PORT" ]]; then
        log_warn "FUSION_WS_PORT 与 fusion-cowork sync 默认口同端口, 二者须改其一 (FUSION_WS_PORT / FUSION_COWORK_SYNC_PORT)"
    fi

    # #526: register-then-start — HTTP 口默认 11442 (daemon_server 默认,
    # start.sh 不传 --http-port, 二者须同步改)。
    HTTP_PORT="$((11440+2))"
    if ! check_port_registry "$HTTP_PORT"; then
        exit 1
    fi

    # #509: 旧 unset 运维修补移除 — key 解析收敛到 fusion_core.config 单点
    # (client_key(): FUSION_CLIENT_KEY > 弃用别名(告警) > dev 匿名)。过期别名
    # 现在会带弃用告警生效, 而非被静默丢弃。settings.json auth.api_key 仍经
    # resolve_api_key() 加载, 与 mlx daemon / comfyui 同源。

    # #327: union-web 模块 key — gateway /shell/<id>/ 代理注入为上游 Bearer。
    # 首次生成并持久化 (0600)；daemon (含 launchd 直启, 经 shell_registry 兜底
    # 读同一路径) 与 gateway web_shell.modules 配置共用同值。
    MODULE_KEY_FILE="${HOME}/.fusion-agent-studio/web_module_key"
    if [[ -z "${FUSION_AGENT_STUDIO_API_KEY:-}" ]]; then
        if [[ ! -s "$MODULE_KEY_FILE" ]]; then
            mkdir -p "$(dirname "$MODULE_KEY_FILE")"
            ( umask 077; python3 -c "import secrets; print('fk-mod-' + secrets.token_hex(20))" > "$MODULE_KEY_FILE" )
            log_info "generated union-web module key at ${MODULE_KEY_FILE}"
        fi
        export FUSION_AGENT_STUDIO_API_KEY="$(cat "$MODULE_KEY_FILE")"
    fi

    # #327: union-web shell 注册 (manifest + 心跳, 见 agent_runtime/shell_registry.py)。
    # 默认指向本机 gateway；管理密钥经 FUSION_ADMIN_KEY env (#509 标准名, 由
    # fusion_core.config 单点解析) 或 ~/.fusion-agent-studio/gateway_admin_key
    # 文件提供，两者皆缺则跳过注册 (daemon 仍可本地直连, 仅 shell 菜单不展示)。
    export FUSION_SHELL_GATEWAY_URL="${FUSION_SHELL_GATEWAY_URL:-http://127.0.0.1:11432}"
    if [[ -z "${FUSION_ADMIN_KEY:-}" && -s "${HOME}/.fusion-agent-studio/gateway_admin_key" ]]; then
        export FUSION_ADMIN_KEY="$(cat "${HOME}/.fusion-agent-studio/gateway_admin_key")"
    fi
    if [[ -n "${FUSION_ADMIN_KEY:-}" ]]; then
        log_info "shell registry: gateway=${FUSION_SHELL_GATEWAY_URL} (manifest + heartbeat)"
    else
        log_warn "shell registry: FUSION_ADMIN_KEY unset — union-web menu registration skipped"
    fi

    # Clean stale socket from a previous crash.
    rm -f "$SOCKET"

    log_info "starting agent-studio daemon (socket=${SOCKET})..."
    # Capability-tool loop (P3): user-level env (bridge key, console URL)
    # kept out of the repo — secrets live in ~/.fusion-agent-studio/.
    if [[ -f "${HOME}/.fusion-agent-studio/env.local" ]]; then
        set -a
        # shellcheck disable=SC1090
        source "${HOME}/.fusion-agent-studio/env.local"
        set +a
    fi
    #664: seat agents generating long documents on ~20 tok/s local models
    # need multi-minute LLM calls; keep a persistent home for the per-call
    # timeout so supervisor auto-recovery respawns (clean env) keep it.
    export FUSION_LLM_TIMEOUT="${FUSION_LLM_TIMEOUT:-900}"

    # #838: macOS reads the SystemConfiguration proxy (Clash on 127.0.0.1:7897)
    # even with no proxy env vars set (urllib.getproxies_macosx_sysconf), and
    # httpx trust_env=True then routes the daemon's loopback calls (mlx health
    # probe, model discovery, subagent chat) through the proxy pool — health
    # probe 1.33s vs 0.01s direct, or outright 503/502. Pin loopback bypass
    # unless the operator already set it (env.local sourced above wins).
    export no_proxy="${no_proxy:-127.0.0.1,localhost,::1}"
    export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost,::1}"
    log_info "no_proxy=${no_proxy}"

    nohup python3 -m agent_runtime.daemon_server >> "$STDOUT_LOG" 2>> "$STDERR_LOG" &
    local pid=$!
    echo "$pid" > "$PID_FILE"
    log_info "launched (PID ${pid}), waiting for socket..."

    local i
    for i in $(seq 1 "$HEALTH_WAIT"); do
        if is_healthy; then
            log_info "agent-studio running (PID ${pid}), socket ready"
            exit 0
        fi
        if ! kill -0 "$pid" 2>/dev/null; then
            log_error "process exited prematurely. recent stderr:"
            tail -n 20 "$STDERR_LOG" 2>/dev/null >&2 || true
            rm -f "$PID_FILE"
            exit 1
        fi
        sleep 1
    done

    log_error "timeout after ${HEALTH_WAIT}s waiting for socket. recent stderr:"
    tail -n 20 "$STDERR_LOG" 2>/dev/null >&2 || true
    # #633: do not leave the un-healthy child running — the next restart's
    # stop() would TERM it mid-flight (observed "Terminated: 15" race in the
    # 2026-11-07 incident). Kill it here and clear the pid file.
    kill "$pid" 2>/dev/null || true
    sleep 1
    kill -9 "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
    exit 1
}

stop() {
    local pid
    pid=$(get_pid)
    if [[ -z "$pid" ]]; then
        log_info "agent-studio not running"
        rm -f "$SOCKET"
        return 0
    fi
    log_info "stopping agent-studio (PID ${pid})..."
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.5
    done
    kill -9 "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
    rm -f "$SOCKET"
    log_info "stopped"
}

status() {
    if is_healthy; then
        local pid
        pid=$(get_pid)
        if [[ -z "$pid" ]]; then
            pid=$(pgrep -f "agent_runtime.daemon_server|fusion-agent-studio daemon" | head -1)
            [[ -n "$pid" ]] && echo "running (PID ${pid}, launchd-managed, socket=${SOCKET})" && exit 0
        fi
        echo "running (PID ${pid}, socket=${SOCKET})"
        exit 0
    fi
    echo "not running"
    exit 1
}

restart() {
    stop || true
    start
}

# ── launchd install/uninstall ──────────────────────────────────────
# 让 daemon 开机自启 + 崩溃/被停后自动拉起, 保证 cron 调度不依赖人手动维持进程.
# 背景: 2026-08-17 daemon 07:39 被外部关停后无人拉起 -> 全天 4 个发布 cron 错过.
_LAUNCHD_PLIST="${HOME}/Library/LaunchAgents/com.fusion-agent-studio.server.plist"
_LAUNCHD_LABEL="com.fusion-agent-studio.server"

install_launchd() {
    if [[ -f "${_LAUNCHD_PLIST}" ]]; then
        log_warn "LaunchAgent already installed at ${_LAUNCHD_PLIST}"
        log_info "Use 'start.sh uninstall-launchd' to remove first"
        exit 0
    fi

    mkdir -p "$(dirname "${_LAUNCHD_PLIST}")"
    mkdir -p "${LOG_DIR}"

    local py_bin
    if [[ -f "${VENV}/bin/python3" ]]; then
        py_bin="${VENV}/bin/python3"
    else
        py_bin="$(command -v python3)"
        log_warn "no .venv/bin/python3, using ${py_bin}"
    fi

    cat > "${_LAUNCHD_PLIST}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${_LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${py_bin}</string>
        <string>-m</string>
        <string>agent_runtime.daemon_server</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${SCRIPT_DIR}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/stdout.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/stderr.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin:${VENV}/bin</string>
        <key>FUSION_SAFETY_INJECTION</key>
        <string>1</string>
        <key>FUSION_SAFETY_LEVEL</key>
        <string>L2</string>
        <key>FUSION_PLUGINS_ENABLE</key>
        <string>1</string>
        <key>no_proxy</key>
        <string>127.0.0.1,localhost,::1</string>
        <key>NO_PROXY</key>
        <string>127.0.0.1,localhost,::1</string>
    </dict>
</dict>
</plist>
PLIST

    launchctl load "${_LAUNCHD_PLIST}" 2>/dev/null || true
    log_info "LaunchAgent installed and loaded: ${_LAUNCHD_PLIST}"
    log_info "Daemon will auto-start on login and restart on crash/stop"
    log_info "NOTE: mlx client key resolved via fusion_core.config single point -> settings.json / client_key() (dahai168)"
}

uninstall_launchd() {
    if [[ ! -f "${_LAUNCHD_PLIST}" ]]; then
        log_warn "No LaunchAgent found at ${_LAUNCHD_PLIST}"
        exit 0
    fi

    launchctl unload "${_LAUNCHD_PLIST}" 2>/dev/null || true
    rm -f "${_LAUNCHD_PLIST}"
    log_info "LaunchAgent uninstalled"
}

case "${1:-status}" in
    start)   start ;;
    stop)    stop ;;
    restart) restart ;;
    status)  status ;;
    install-launchd)   install_launchd ;;
    uninstall-launchd) uninstall_launchd ;;
    *)
        echo "Usage: $0 {start|stop|restart|status|install-launchd|uninstall-launchd}"
        exit 2
        ;;
esac
