#!/usr/bin/env bash
# ur_socks.sh — URnetwork 用户态 SOCKS5 出口管理（github.com/urnetwork/proxy/socks）
#
# 用法:
#   ./scripts/ur_socks.sh build                 # 构建 ur-socks（需 ../connect ../glog ../userwireguard ../gvisor）
#   ./scripts/ur_socks.sh start                 # 起 N 条出口：开号 → 起来 → 真实 Step1 探活 → 不行就换
#   ./scripts/ur_socks.sh rotate <port> [slot]  # 运行期换 IP：杀掉该端口实例 → 新号 → 换地区 → 重启 → 探活
#
# start 环境变量:
#   UR_INSTANCES        实例数（默认 1；多线程共用同一条出口）
#   UR_BASE_PORT        起始端口（默认 9001）
#   UR_LOCATIONS        逗号分隔地区，如 "United States,Germany,Japan"（留空=最佳可用）
#   UR_AUTO_ACCOUNTS=1  每个实例自动开一个 UR 即时账号（ur_instant.py）
#   UR_CREDENTIALS      备选：手工凭证，每行 jwt:<jwt> / authcode:<code> / <user_auth>:<password>
#   UR_PROBE=1          出口起来后用真实 Step1 探活（默认 1）
#   UR_PROBE_RETRIES    探活失败时最多换几次号/地区（默认 3）
set -uo pipefail

MODE="${1:-start}"
BUILD_DIR="${BUILD_DIR:-$PWD/ur-build}"
BIN="${BIN:-$PWD/ur-socks}"
# connect/proxy 的 go.mod 有 replace ../quic-go、../glog、../gvisor、../userwireguard
REPOS="connect glog quic-go userwireguard gvisor proxy"
PROBE="${UR_PROBE:-1}"
PROBE_RETRIES="${UR_PROBE_RETRIES:-3}"

# 日志走 stderr：stdout 要留给 bring_up 返回出口 IP
log() { echo "[ur-socks] $*" >&2; }

build() {
    mkdir -p "$BUILD_DIR"; cd "$BUILD_DIR"
    for r in $REPOS; do
        [ -d "$r/.git" ] || { log "cloning urnetwork/$r ..."; git clone --depth 1 "https://github.com/urnetwork/$r.git" "$r"; }
    done
    cd proxy
    log "go build ./socks ..."
    if ! CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o "$BIN" ./socks; then
        echo "[ur-socks] ERROR: go build failed" >&2
        return 1
    fi
    [ -x "$BIN" ] || { echo "[ur-socks] ERROR: build output missing: $BIN" >&2; return 1; }
    ls -lh "$BIN"
    log "build ok: $BIN"
}

# ---------- helpers ----------
read_creds() {
    local creds=()
    if [ "${UR_AUTO_ACCOUNTS:-0}" = "1" ]; then
        local n="${1:-1}"
        log "auto-provisioning $n UR instant account(s) ..."
        python scripts/ur_instant.py create -n "$n" --delay 2 --out ur_accounts.jsonl > ur_accounts.log 2>&1 || true
        while IFS= read -r c; do if [ -n "$c" ]; then creds+=("$c"); fi; done < <(python scripts/ur_jwts.py ur_accounts.jsonl)
        log "auto accounts ready: ${#creds[@]}"
    elif [ -n "${UR_CREDENTIALS:-}" ]; then
        while IFS= read -r line; do
            line="$(echo "$line" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
            [ -n "$line" ] && creds+=("$line")
        done < <(echo "$UR_CREDENTIALS" | tr ',' '\n')
    fi
    printf '%s\n' "${creds[@]:-}"
}

new_account_cred() {
    python scripts/ur_instant.py create -n 1 --delay 1 --out ur_accounts.jsonl > ur_accounts.log 2>&1 || true
    python scripts/ur_jwts.py ur_accounts.jsonl 2>/dev/null | tail -1
}

cred_args() {
    local cred="$1"
    if [[ "$cred" == jwt:* ]]; then
        echo "--jwt ${cred#jwt:}"
    elif [[ "$cred" == authcode:* ]]; then
        echo "--auth-code ${cred#authcode:}"
    elif [ -n "$cred" ]; then
        echo "--user-auth ${cred%%:*} --password ${cred#*:}"
    fi
}

# 地区：每次尝试按 state 文件轮换
pick_location() {
    local port="$1"
    local locations="${UR_LOCATIONS:-}"
    local locs=()
    if [ -n "$locations" ]; then
        IFS=',' read -r -a locs <<< "$locations"
    fi
    local n=${#locs[@]}
    if [ "$n" -eq 0 ]; then echo ""; return; fi
    local state="ur-loc-$port.idx"
    local idx=0
    if [ -f "$state" ]; then idx=$(cat "$state" 2>/dev/null || echo 0); fi
    idx=$(( (idx + 1) % n ))
    echo "$idx" > "$state"
    echo "${locs[$idx]}"
}

kill_port() {
    local port="$1"
    if [ -f "ur-socks-$port.pid" ]; then
        kill "$(cat "ur-socks-$port.pid")" 2>/dev/null || true
        rm -f "ur-socks-$port.pid"
    fi
    pkill -f -- "--addr 127.0.0.1:$port" 2>/dev/null || true
    sleep 1
}

wait_socks() {
    local port="$1"
    local tries="${UR_WAIT_TRIES:-10}"
    local pause="${UR_WAIT_PAUSE:-2}"
    local ip=""
    for _ in $(seq 1 "$tries"); do
        ip=$(curl -s --max-time 8 --socks5-hostname "127.0.0.1:$port" https://api.ipify.org 2>/dev/null || true)
        [ -n "$ip" ] && { echo "$ip"; return 0; }
        sleep "$pause"
    done
    return 1
}

probe_exit() {
    local port="$1"
    [ "$PROBE" = "1" ] || return 0
    local out
    out=$(python scripts/probe_egress.py "socks5h://127.0.0.1:$port" 2>&1 | grep -E "^PROBE " | tail -1 || true)
    [ -n "$out" ] || out="PROBE FAIL no-output"
    log "  [$port] $out"
    [[ "$out" == PROBE\ OK* ]]
}

start_one() {
    # $1=port $2=cred $3=location
    local port="$1" cred="$2" loc="$3"
    kill_port "$port"
    local args=("--addr" "127.0.0.1:$port")
    local ca
    ca=$(cred_args "$cred")
    # shellcheck disable=SC2206
    local extra=($ca)
    args+=("${extra[@]}")
    if [ -n "$loc" ]; then
        if [[ "$loc" == */* ]]; then
            args+=(--country "${loc%%/*}" --city "${loc##*/}")
        else
            args+=(--country "$loc")
        fi
    fi
    log "  starting 127.0.0.1:$port location=${loc:-best-available}"
    nohup "$BIN" "${args[@]}" > "ur-socks-$port.log" 2>&1 &
    echo $! > "ur-socks-$port.pid"
}

# 起来 + 探活；失败自动换号/换地区重试
bring_up() {
    # $1=port $2=cred(初始) $3=slot
    local port="$1" cred="$2" slot="${3:-0}"
    local attempt
    for attempt in $(seq 1 "$PROBE_RETRIES"); do
        local loc
        loc=$(pick_location "$port")
        if [ "$attempt" -gt 1 ] && [ "${UR_AUTO_ACCOUNTS:-0}" = "1" ]; then
            log "  [$port] 换新号重试 (attempt $attempt/$PROBE_RETRIES)"
            local fresh
            fresh=$(new_account_cred)
            if [ -n "$fresh" ]; then cred="$fresh"; fi
        fi
        start_one "$port" "$cred" "$loc"
        local ip=""
        if ip=$(wait_socks "$port"); then
            log "  [$port] UP exit=$ip (attempt $attempt/$PROBE_RETRIES)"
            if probe_exit "$port"; then
                echo "$ip"
                return 0
            fi
            log "  [$port] Step1 探活失败 → 换出口"
        else
            log "  [$port] SOCKS 未就绪 → 换出口"
            tail -n 10 "ur-socks-$port.log" 2>/dev/null | sed 's/^/    /' || true
        fi
        kill_port "$port"
    done
    return 1
}

start() {
    local instances="${UR_INSTANCES:-1}"
    local base_port="${UR_BASE_PORT:-9001}"
    [ -x "$BIN" ] || { echo "::error::ur-socks not found at $BIN"; exit 1; }

    local creds_raw
    creds_raw=$(read_creds "$instances")
    local creds=()
    while IFS= read -r c; do if [ -n "$c" ]; then creds+=("$c"); fi; done <<< "$creds_raw"
    local ncred=${#creds[@]}
    if [ "$ncred" -eq 0 ] && [ -z "${UR_JWT:-}" ] && { [ -z "${UR_USER_AUTH:-}" ] || [ -z "${UR_PASSWORD:-}" ]; }; then
        echo "::error::需要 UR_AUTO_ACCOUNTS=1 或 UR_CREDENTIALS 或 UR_JWT / (UR_USER_AUTH + UR_PASSWORD)"
        exit 1
    fi
    if [ "$ncred" -gt 0 ]; then log "UR 账号: $ncred 个（worker i 用第 i 个）"; fi

    log "starting $instances instance(s) from port $base_port, locations=${UR_LOCATIONS:-best-available}, probe=$PROBE"
    local ok=()
    for ((i = 0; i < instances; i++)); do
        local port=$((base_port + i))
        local cred=""
        if [ "$ncred" -gt 0 ]; then cred="${creds[$((i % ncred))]}"; fi
        local ip
        if ip=$(bring_up "$port" "$cred" "$i"); then
            ok+=("socks5h://127.0.0.1:$port")
            log "  [$port] usable (exit=$ip)"
        else
            echo "::warning::UR 出口 $port 多次重试仍不可用（换号/换地区都失败）"
        fi
    done

    if [ ${#ok[@]} -eq 0 ]; then
        echo "::error::no usable UR socks exit"
        exit 1
    fi
    local joined
    joined=$(IFS=,; echo "${ok[*]}")
    log "usable exits: ${#ok[@]}/$instances -> $joined"
    echo "EGRESS_LIST=$joined"
    if [ -n "${GITHUB_ENV:-}" ]; then echo "EGRESS_LIST=$joined" >> "$GITHUB_ENV"; fi
}

rotate() {
    local port="${1:?usage: rotate <port> [slot]}"
    local slot="${2:-0}"
    log "rotate egress on port $port ..."
    local cred=""
    if [ "${UR_AUTO_ACCOUNTS:-0}" = "1" ]; then
        cred=$(new_account_cred)
        log "  new UR account: $([ -n "$cred" ] && echo yes || echo no)"
    elif [ -n "${UR_CREDENTIALS:-}" ]; then
        local creds=()
        while IFS= read -r line; do
            line="$(echo "$line" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
            [ -n "$line" ] && creds+=("$line")
        done < <(echo "$UR_CREDENTIALS" | tr ',' '\n')
        if [ ${#creds[@]} -gt 0 ]; then cred="${creds[$((slot % ${#creds[@]}))]}"; fi
    elif [ -n "${UR_JWT:-}" ]; then
        cred="jwt:$UR_JWT"
    elif [ -n "${UR_USER_AUTH:-}" ] && [ -n "${UR_PASSWORD:-}" ]; then
        cred="$UR_USER_AUTH:$UR_PASSWORD"
    fi
    local ip
    if ip=$(bring_up "$port" "$cred" "$slot"); then
        log "rotate OK: port $port exit=$ip"
        exit 0
    fi
    echo "::error::rotate failed for port $port"
    exit 1
}

case "$MODE" in
    build) build ;;
    start) start ;;
    rotate) shift; rotate "$@" ;;
    *) echo "usage: $0 build|start|rotate <port> [slot]"; exit 2 ;;
esac
