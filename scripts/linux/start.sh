#!/usr/bin/env bash
# Linux / InstaBox 一键拉起与保活恢复脚本
# - 在仓库根目录或 /data/relay 下均可直接执行
# - 支持 `--update`（或 AUTO_UPDATE=1）在重启服务前先拉取仓库最新代码
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
if [ -f "$SCRIPT_DIR/gateway/gateway.py" ] || [ -f "$SCRIPT_DIR/keepalive-gateway/gateway.py" ]; then
  DEFAULT_RELAY_DIR="$SCRIPT_DIR"
elif [ -f "$SCRIPT_DIR/../../gateway/gateway.py" ]; then
  DEFAULT_RELAY_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
else
  DEFAULT_RELAY_DIR="/data/relay"
fi

RELAY_DIR="${RELAY_DIR:-$DEFAULT_RELAY_DIR}"

if [ -f "$RELAY_DIR/.env" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
      ''|\#*) continue ;;
    esac
    if [[ "$line" == *=* ]]; then
      key="${line%%=*}"
      val="${line#*=}"
      key="${key#"${key%%[![:space:]]*}"}"
      key="${key%"${key##*[![:space:]]}"}"
      if [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ -z "${!key+x}" ]; then
        val="${val#\"}" ; val="${val%\"}"
        val="${val#\'}" ; val="${val%\'}"
        export "$key=$val"
      fi
    fi
  done < "$RELAY_DIR/.env"
fi

# 可选自更新：命令行 `--update` 或 .env / 环境变量 AUTO_UPDATE=1
UPDATE_REQUESTED=0
for _arg in "$@"; do
  case "$_arg" in
    --update) UPDATE_REQUESTED=1 ;;
  esac
done
if [ "${AUTO_UPDATE:-0}" = "1" ]; then
  UPDATE_REQUESTED=1
fi
REQUIREMENTS_CHANGED=0
if [ "$UPDATE_REQUESTED" = "1" ]; then
  UPDATE_BRANCH="${GATEWAY_UPDATE_BRANCH:-main}"
  if [ -d "$RELAY_DIR/.git" ] && command -v git >/dev/null 2>&1; then
    echo "[start] 检测到更新请求，正在拉取仓库最新代码 (origin/${UPDATE_BRANCH})..."
    OLD_HEAD="$(git -C "$RELAY_DIR" -c safe.directory="$RELAY_DIR" rev-parse HEAD 2>/dev/null || true)"
    if GIT_TERMINAL_PROMPT=0 git -C "$RELAY_DIR" -c safe.directory="$RELAY_DIR" pull --ff-only origin "$UPDATE_BRANCH"; then
      NEW_HEAD="$(git -C "$RELAY_DIR" -c safe.directory="$RELAY_DIR" rev-parse HEAD 2>/dev/null || true)"
      if [ -n "$OLD_HEAD" ] && [ -n "$NEW_HEAD" ] && [ "$OLD_HEAD" != "$NEW_HEAD" ]; then
        echo "[start] 代码已更新: ${OLD_HEAD:0:7} -> ${NEW_HEAD:0:7}"
        if git -C "$RELAY_DIR" -c safe.directory="$RELAY_DIR" diff --name-only "$OLD_HEAD" "$NEW_HEAD" -- requirements.txt 2>/dev/null | grep -q .; then
          REQUIREMENTS_CHANGED=1
        fi
      else
        echo "[start] 当前已是 ${UPDATE_BRANCH} 最新代码，无需更新"
      fi
    else
      echo "[start] 警告: git pull --ff-only origin ${UPDATE_BRANCH} 失败，请手动检查本地修改/未提交改动或分支冲突后再重试（也可在管理台 /admin → 概览 → 版本与仓库更新 中查看并拉取）" >&2
    fi
  elif [ -d "$RELAY_DIR/.git" ]; then
    echo "[start] 警告: 未找到 git 命令，无法自动拉取更新；请安装 git，或使用管理台 /admin → 概览 → 版本与仓库更新" >&2
  elif command -v curl >/dev/null 2>&1 && { command -v unzip >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1; }; then
    echo "[start] 提示: 当前部署目录缺少 .git，无法自动 git pull；可在管理台 /admin → 概览 → 版本与仓库更新 一键检查并拉取更新（自动以 ZIP 快照安全覆盖，保留 .env/cache/data/cloudflared），或改用 git clone 方式部署以便自动拉取更新"
  fi
fi

DOMAIN="${RELAY_DOMAIN:-example.com}"
TUNNEL_NAME="${CF_TUNNEL_NAME:-egg-relay}"
GW_PORT="${GATEWAY_PORT:-3001}"
AI_PORT="${AISTUDIO_PORT:-8080}"

if [ -d "$RELAY_DIR/gateway" ]; then
  GW_DIR="$RELAY_DIR/gateway"
elif [ -d "$RELAY_DIR/keepalive-gateway" ]; then
  GW_DIR="$RELAY_DIR/keepalive-gateway"
else
  echo "[start] 未找到 gateway/ 目录: $RELAY_DIR" >&2
  exit 1
fi

VENV_CREATED=0
if [ -x "$RELAY_DIR/.venv/bin/python" ]; then
  VENV_PY="$RELAY_DIR/.venv/bin/python"
elif [ -x "$RELAY_DIR/venv/bin/python" ]; then
  VENV_PY="$RELAY_DIR/venv/bin/python"
else
  echo "[start] 初始化 Python 虚拟环境 ($RELAY_DIR/.venv)..."
  python3 -m venv "$RELAY_DIR/.venv"
  "$RELAY_DIR/.venv/bin/pip" install -q -r "$RELAY_DIR/requirements.txt"
  VENV_PY="$RELAY_DIR/.venv/bin/python"
  VENV_CREATED=1
fi

if ! "$VENV_PY" -c "import fastapi, uvicorn, httpx" >/dev/null 2>&1; then
  "$VENV_PY" -m pip install -q -r "$RELAY_DIR/requirements.txt"
fi

if [ "$REQUIREMENTS_CHANGED" = "1" ] && [ "$VENV_CREATED" = "0" ]; then
  echo "[start] requirements.txt 已更新，正在同步虚拟环境依赖..."
  if ! "$VENV_PY" -m pip install -q -r "$RELAY_DIR/requirements.txt"; then
    echo "[start] 警告: 依赖更新失败，请手动执行 \"$VENV_PY\" -m pip install -r \"$RELAY_DIR/requirements.txt\"" >&2
  fi
fi

if [ "${ENABLE_TAILSCALE:-1}" != "0" ] && command -v tailscaled >/dev/null 2>&1; then
  if ! pgrep -x tailscaled >/dev/null 2>&1; then
    mkdir -p "$RELAY_DIR/tailscale-state"
    if [ "$(id -u)" -eq 0 ]; then
      mkdir -p /run/tailscale
      nohup tailscaled \
        --state="$RELAY_DIR/tailscale-state/tailscaled.state" \
        --socket=/run/tailscale/tailscaled.sock \
        >"$RELAY_DIR/tailscale-state/tailscaled.log" 2>&1 &
      sleep 2
      tailscale up --hostname="${TS_HOSTNAME:-egg-relay}" >/dev/null 2>&1 || true
    elif command -v sudo >/dev/null 2>&1; then
      sudo mkdir -p /run/tailscale
      sudo nohup tailscaled \
        --state="$RELAY_DIR/tailscale-state/tailscaled.state" \
        --socket=/run/tailscale/tailscaled.sock \
        >"$RELAY_DIR/tailscale-state/tailscaled.log" 2>&1 &
      sleep 2
      sudo tailscale up --hostname="${TS_HOSTNAME:-egg-relay}" >/dev/null 2>&1 || true
    fi
  fi
fi

GW_UPSTREAM="${GATEWAY_UPSTREAM:-http://127.0.0.1:${AI_PORT}}"
LOCAL_AISTUDIO_ENABLED=0
if [ -d "$RELAY_DIR/aistudio-api" ] && { [ "${START_AISTUDIO:-0}" = "1" ] || [[ "$GW_UPSTREAM" == *"127.0.0.1:${AI_PORT}"* ]] || [[ "$GW_UPSTREAM" == *"localhost:${AI_PORT}"* ]]; }; then
  LOCAL_AISTUDIO_ENABLED=1
  # 统一导出 aistudio-api 的数据/配置路径；aistudio-api/start.sh 会继承这些环境变量，
  # 确保后续子进程与网关读取的是同一份 config.yaml（优先使用已有环境变量）。
  export AISTUDIO_DATA_DIR="${AISTUDIO_DATA_DIR:-$RELAY_DIR/aistudio-api/data}"
  export AISTUDIO_CONFIG_FILE="${AISTUDIO_CONFIG_FILE:-$AISTUDIO_DATA_DIR/config.yaml}"
  mkdir -p "$AISTUDIO_DATA_DIR" "$(dirname "$AISTUDIO_CONFIG_FILE")"

  if [ -z "${AISTUDIO_WEB_PASSWORD:-}" ]; then
    WEB_PW_FILE="$AISTUDIO_DATA_DIR/.web_password"
    if [ -s "$WEB_PW_FILE" ]; then
      AISTUDIO_WEB_PASSWORD="$(tr -d ' \r\n' < "$WEB_PW_FILE")"
    else
      AISTUDIO_WEB_PASSWORD="$("$VENV_PY" -c "import secrets; print(secrets.token_urlsafe(12))")"
      (umask 077 && printf '%s\n' "$AISTUDIO_WEB_PASSWORD" > "$WEB_PW_FILE")
    fi
    export AISTUDIO_WEB_PASSWORD
  fi

  # 先准备网关推理 Key 并写入 config.yaml，再拉起 aistudio-api，
  # 避免子进程启动后才补写密钥导致上游鉴权失败（或写到错位路径）。
  AI_PY="$RELAY_DIR/aistudio-api/.venv/bin/python"
  CONFIG_PY="$VENV_PY"
  if [ -x "$AI_PY" ] && "$AI_PY" -c "import yaml" >/dev/null 2>&1; then
    CONFIG_PY="$AI_PY"
  fi
  GW_KEY_FILE="$AISTUDIO_DATA_DIR/.gateway_api_key"
  GW_KEY_NEWLY_WRITTEN=0
  if [ -z "${GATEWAY_UPSTREAM_API_KEY:-}" ]; then
    if [ -s "$GW_KEY_FILE" ]; then
      GATEWAY_UPSTREAM_API_KEY="$(tr -d ' \r\n' < "$GW_KEY_FILE")"
    else
      GATEWAY_UPSTREAM_API_KEY="$("$VENV_PY" -c "import secrets; print('sk-aistudio-' + secrets.token_hex(16))")"
      (umask 077 && printf '%s\n' "$GATEWAY_UPSTREAM_API_KEY" > "$GW_KEY_FILE")
      GW_KEY_NEWLY_WRITTEN=1
    fi
    export GATEWAY_UPSTREAM_API_KEY
  fi

  # 与 aistudio_api/config.py 的 resolve_config_file 保持一致：
  # 配置文件不存在时优先从 defaults/config.yaml 复制，其次从 aistudio-api/config.yaml 复制；
  # 已有配置绝不覆盖。
  if [ ! -f "$AISTUDIO_CONFIG_FILE" ]; then
    for CONFIG_TPL in "$RELAY_DIR/aistudio-api/defaults/config.yaml" "$RELAY_DIR/aistudio-api/config.yaml"; do
      if [ -f "$CONFIG_TPL" ]; then
        if cp "$CONFIG_TPL" "$AISTUDIO_CONFIG_FILE" 2>/dev/null; then
          break
        fi
      fi
    done
  fi

  AISTUDIO_WAS_RUNNING=0
  if curl -sf "http://127.0.0.1:${AI_PORT}/health" >/dev/null 2>&1; then
    AISTUDIO_WAS_RUNNING=1
  fi

  CONFIG_HAD_GATEWAY_KEY=0
  if [ -n "${GATEWAY_UPSTREAM_API_KEY:-}" ] && [ -f "$AISTUDIO_CONFIG_FILE" ] && grep -Fq -- "$GATEWAY_UPSTREAM_API_KEY" "$AISTUDIO_CONFIG_FILE" 2>/dev/null; then
    CONFIG_HAD_GATEWAY_KEY=1
  fi

  if [ -n "${GATEWAY_UPSTREAM_API_KEY:-}" ]; then
    # 成功写入时保持静默；任何异常都会打印明确警告，不再用 `|| true` 吞掉。
    if ! INJECT_OUTPUT="$(
      AISTUDIO_DATA_DIR="$AISTUDIO_DATA_DIR" \
      AISTUDIO_CONFIG_FILE="$AISTUDIO_CONFIG_FILE" \
      GATEWAY_UPSTREAM_API_KEY="$GATEWAY_UPSTREAM_API_KEY" \
      "$CONFIG_PY" - <<'PY' 2>&1
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

p = Path(os.environ["AISTUDIO_CONFIG_FILE"])
target = os.environ.get("GATEWAY_UPSTREAM_API_KEY", "").strip()
if not target:
    raise SystemExit(0)
p.parent.mkdir(parents=True, exist_ok=True)
text = p.read_text(encoding="utf-8") if p.is_file() else ""
created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
entry_name = "egg-gateway-inference"
try:
    import yaml
except ImportError:
    yaml = None

if yaml is not None:
    try:
        data = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise RuntimeError(f"解析 YAML 失败: {exc}") from exc
    if not isinstance(data, dict):
        data = {}
    keys = data.get("api_keys") if isinstance(data.get("api_keys"), list) else []
    existing = {item.get("key") if isinstance(item, dict) else str(item) for item in keys}
    if target in existing:
        raise SystemExit(0)
    keys.append({"name": entry_name, "key": target, "created_at": created_at})
    data["api_keys"] = keys
    content = yaml.dump(data, allow_unicode=True, sort_keys=False)
else:
    if target in text:
        raise SystemExit(0)
    new_block = (
        "api_keys:\n"
        f"  - name: {entry_name}\n"
        f"    key: {json.dumps(target)}\n"
        f"    created_at: '{created_at}'\n"
    ).rstrip("\n")
    content, replaced = re.subn(
        r"(?m)^api_keys:\s*\[\s*\]\s*(?:#.*)?$",
        lambda _match: new_block,
        text,
        count=1,
    )
    if not replaced:
        if text.strip():
            raise RuntimeError(
                "当前 Python 环境缺少 PyYAML，且现有 config.yaml 不是空 api_keys 模板，"
                "无法安全写入；请安装 PyYAML 或手动在 aistudio-api 后台添加该密钥"
            )
        content = new_block + "\n"

tmp = p.with_name(f"{p.name}.tmp")
fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.write(fd, content.encode("utf-8"))
finally:
    os.close(fd)
os.replace(tmp, p)
PY
    )"; then
      echo "[start] 警告: 无法将网关推理 Key 写入 $AISTUDIO_CONFIG_FILE: ${INJECT_OUTPUT:-未知错误}" >&2
    fi
  fi

  if [ "$AISTUDIO_WAS_RUNNING" = "1" ] && [ "$CONFIG_HAD_GATEWAY_KEY" = "0" ]; then
    echo "[start] 注意: 检测到 aistudio-api 已在运行，但此前配置中缺少当前网关推理 Key；已写入 $AISTUDIO_CONFIG_FILE，请重启 aistudio-api 使新密钥生效" >&2
  elif [ "$AISTUDIO_WAS_RUNNING" = "1" ] && [ "$GW_KEY_NEWLY_WRITTEN" = "1" ]; then
    echo "[start] 注意: aistudio-api 已在运行，刚刚新写入网关推理 Key；请重启 aistudio-api 使新密钥生效" >&2
  fi

  if [ "$AISTUDIO_WAS_RUNNING" = "0" ]; then
    echo "[start] 正在启动本地上游 aistudio-api (:$AI_PORT)..."
    nohup bash "$RELAY_DIR/aistudio-api/start.sh" --port "$AI_PORT" \
      >"$RELAY_DIR/aistudio-api/aistudio.out.log" 2>"$RELAY_DIR/aistudio-api/aistudio.err.log" &
    for _ in $(seq 1 20); do
      if curl -sf "http://127.0.0.1:${AI_PORT}/health" >/dev/null 2>&1; then
        break
      fi
      sleep 0.5
    done
  fi
fi

if [ ! -f "$RELAY_DIR/cloudflared/config.yml" ]; then
  DEFAULT_GW_HOST="0.0.0.0"
else
  DEFAULT_GW_HOST="127.0.0.1"
fi
GW_BIND_HOST="${GATEWAY_HOST:-$DEFAULT_GW_HOST}"

# Cloudflare Quick Tunnel 协议：auto（默认，优先 QUIC 并回落 HTTP/2）/ quic / http2
# 兼容旧变量 CLOUDFLARED_PROTOCOL；非法值回落 auto，并导出给网关子进程使用。
CF_PROTO="${GATEWAY_CLOUDFLARED_PROTOCOL:-${CLOUDFLARED_PROTOCOL:-auto}}"
CF_PROTO="$(printf '%s' "$CF_PROTO" | tr '[:upper:]' '[:lower:]')"
case "$CF_PROTO" in
  auto|quic|http2) ;;
  *)
    echo "[start] 警告: 不支持的 cloudflared 协议 '${CF_PROTO}'，已回落为 auto（可选 auto|quic|http2）" >&2
    CF_PROTO="auto"
    ;;
esac
export GATEWAY_CLOUDFLARED_PROTOCOL="$CF_PROTO"
if [ -n "${GATEWAY_CLOUDFLARED_PROXY:-${CLOUDFLARED_PROXY:-}}" ]; then
  export GATEWAY_CLOUDFLARED_PROXY="${GATEWAY_CLOUDFLARED_PROXY:-${CLOUDFLARED_PROXY:-}}"
fi

mkdir -p "$RELAY_DIR/cloudflared"
QUICK_URL_FILE="${GATEWAY_QUICK_URL_FILE:-$RELAY_DIR/cloudflared/current-url.txt}"
QUICK_LOG_FILE="${GATEWAY_QUICK_LOG_FILE:-$RELAY_DIR/cloudflared/quick-gw.log}"

sync_cf_kv() {
  local new_url="$1"
  if [ -n "${new_url:-}" ] && [ -n "${CF_KV_ACCOUNT_ID:-}" ] && [ -n "${CF_KV_NAMESPACE_ID:-}" ] && [ -n "${CF_KV_API_TOKEN:-}" ] && command -v curl >/dev/null 2>&1; then
    local kv_key="${CF_KV_KEY_NAME:-ORIGIN_URL}"
    if curl -fsS -m 10 -X PUT \
      "https://api.cloudflare.com/client/v4/accounts/${CF_KV_ACCOUNT_ID}/storage/kv/namespaces/${CF_KV_NAMESPACE_ID}/values/${kv_key}" \
      -H "Authorization: Bearer ${CF_KV_API_TOKEN}" \
      --data "$new_url" >/dev/null 2>&1; then
      echo "[start] 已同步最新临时地址到 Cloudflare Worker KV (${kv_key})"
    else
      echo "[start] 警告: 同步 Cloudflare Worker KV 失败，请检查 CF_KV_* 参数与网络" >&2
    fi
  fi
}

if ! pgrep -f "$GW_DIR/gateway.py" >/dev/null 2>&1; then
  echo "[start] 正在启动 Egg Relay 网关 (${GW_BIND_HOST}:$GW_PORT -> $GW_UPSTREAM)..."
  cd "$GW_DIR"
  GATEWAY_HOST="$GW_BIND_HOST" \
  GATEWAY_PORT="$GW_PORT" \
  GATEWAY_UPSTREAM="$GW_UPSTREAM" \
  GATEWAY_UPSTREAM_API_KEY="${GATEWAY_UPSTREAM_API_KEY:-}" \
  GATEWAY_UPSTREAM_ADMIN_PASSWORD="${GATEWAY_UPSTREAM_ADMIN_PASSWORD:-${AISTUDIO_WEB_PASSWORD:-}}" \
  GATEWAY_QUICK_ALLOW_ADMIN="${GATEWAY_QUICK_ALLOW_ADMIN:-0}" \
  GATEWAY_QUICK_URL_FILE="$QUICK_URL_FILE" \
  GATEWAY_QUICK_LOG_FILE="$QUICK_LOG_FILE" \
  GATEWAY_CLOUDFLARED_PROTOCOL="$CF_PROTO" \
  GATEWAY_CLOUDFLARED_PROXY="${GATEWAY_CLOUDFLARED_PROXY:-${CLOUDFLARED_PROXY:-}}" \
  GATEWAY_DOMAIN_SUFFIX="${GATEWAY_DOMAIN_SUFFIX:-.${DOMAIN}}" \
  nohup "$VENV_PY" "$GW_DIR/gateway.py" \
    >"$GW_DIR/gw.out.log" 2>"$GW_DIR/gw.err.log" &
fi

CF_BIN=""
if [ -x "$RELAY_DIR/bin/cloudflared" ]; then
  CF_BIN="$RELAY_DIR/bin/cloudflared"
elif command -v cloudflared >/dev/null 2>&1; then
  CF_BIN="$(command -v cloudflared)"
fi

CF_FAIL_RE='(TLS handshake timeout|tls: |http2: .*(EOF|timeout|connection|failed)|failed to connect|Unable to establish connection|context deadline exceeded|connection reset by peer)'
QUICK_TUNNEL_STATE="none"

if [ -n "$CF_BIN" ] && [ -f "$RELAY_DIR/cloudflared/config.yml" ]; then
  QUICK_TUNNEL_STATE="named"
  rm -f "$QUICK_URL_FILE"
  if ! pgrep -f "run $TUNNEL_NAME" >/dev/null 2>&1; then
    rm -f "$RELAY_DIR/cloudflared/named.log"
    nohup "$CF_BIN" tunnel \
      --config "$RELAY_DIR/cloudflared/config.yml" \
      --logfile "$RELAY_DIR/cloudflared/named.log" \
      run "$TUNNEL_NAME" >/dev/null 2>&1 &
  fi
elif [ -n "$CF_BIN" ] && [ "${AUTO_QUICK_TUNNEL:-1}" != "0" ]; then
  if ! pgrep -f "tunnel --url http://127.0.0.1:${GW_PORT}" >/dev/null 2>&1; then
    echo "[start] 未检测到自定义域名隧道，自动拉起 Cloudflare Quick Tunnel (protocol=${CF_PROTO})..."
    rm -f "$QUICK_LOG_FILE" "$QUICK_URL_FILE"
    nohup "$CF_BIN" tunnel \
      --url "http://127.0.0.1:${GW_PORT}" \
      --logfile "$QUICK_LOG_FILE" \
      --protocol "$CF_PROTO" \
      --edge-ip-version 4 \
      --no-autoupdate >/dev/null 2>&1 &
    qurl=""
    fail_hits=0
    for _ in $(seq 1 40); do
      if [ -z "$qurl" ]; then
        qurl="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$QUICK_LOG_FILE" 2>/dev/null | head -n1 || true)"
      fi
      if [ -n "$qurl" ] && grep -qF 'Registered tunnel connection' "$QUICK_LOG_FILE" 2>/dev/null; then
        QUICK_TUNNEL_STATE="registered"
        break
      fi
      if grep -qEi "$CF_FAIL_RE" "$QUICK_LOG_FILE" 2>/dev/null; then
        fail_hits=$((fail_hits + 1))
      else
        fail_hits=0
      fi
      if [ "$fail_hits" -ge 2 ] && { [ -n "$qurl" ] || [ "$fail_hits" -ge 4 ]; }; then
        QUICK_TUNNEL_STATE="failed"
        break
      fi
      sleep 0.5
    done
    if [ "$QUICK_TUNNEL_STATE" = "registered" ] && [ -n "$qurl" ]; then
      printf '%s\n' "$qurl" > "$QUICK_URL_FILE"
      sync_cf_kv "$qurl"
    fi
    if [ -z "$QUICK_TUNNEL_STATE" ] || [ "$QUICK_TUNNEL_STATE" = "none" ]; then
      QUICK_TUNNEL_STATE="pending"
    fi
    if [ "$QUICK_TUNNEL_STATE" = "pending" ] && [ ! -s "$QUICK_URL_FILE" ]; then
      (
        for _ in $(seq 1 40); do
          late_url="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$QUICK_LOG_FILE" 2>/dev/null | head -n1 || true)"
          if [ -n "$late_url" ] && grep -qF 'Registered tunnel connection' "$QUICK_LOG_FILE" 2>/dev/null; then
            printf '%s\n' "$late_url" > "$QUICK_URL_FILE"
            sync_cf_kv "$late_url"
            break
          fi
          sleep 0.5
        done
      ) >/dev/null 2>&1 &
    fi
  elif [ ! -s "$QUICK_URL_FILE" ] && [ -f "$QUICK_LOG_FILE" ]; then
    qurl="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$QUICK_LOG_FILE" 2>/dev/null | head -n1 || true)"
    if [ -n "$qurl" ] && grep -qF 'Registered tunnel connection' "$QUICK_LOG_FILE" 2>/dev/null; then
      printf '%s\n' "$qurl" > "$QUICK_URL_FILE"
      sync_cf_kv "$qurl"
      QUICK_TUNNEL_STATE="registered"
    elif grep -qEi "$CF_FAIL_RE" "$QUICK_LOG_FILE" 2>/dev/null; then
      QUICK_TUNNEL_STATE="failed"
    elif [ -n "$qurl" ]; then
      QUICK_TUNNEL_STATE="pending"
    fi
  elif [ -f "$QUICK_LOG_FILE" ] || [ -s "$QUICK_URL_FILE" ]; then
    if [ -f "$QUICK_LOG_FILE" ] && grep -qF 'Registered tunnel connection' "$QUICK_LOG_FILE" 2>/dev/null; then
      QUICK_TUNNEL_STATE="registered"
    elif [ -f "$QUICK_LOG_FILE" ] && grep -qEi "$CF_FAIL_RE" "$QUICK_LOG_FILE" 2>/dev/null; then
      QUICK_TUNNEL_STATE="failed"
    elif [ -s "$QUICK_URL_FILE" ]; then
      QUICK_TUNNEL_STATE="pending"
    fi
  fi
elif ! pgrep -f "tunnel --url http://127.0.0.1:${GW_PORT}" >/dev/null 2>&1; then
  rm -f "$QUICK_URL_FILE"
fi

for _ in $(seq 1 10); do
  if curl -sf "http://127.0.0.1:${GW_PORT}/healthz" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done

PORTAL_TOKEN="${GATEWAY_ADMIN_PORTAL_TOKEN:-}"
if [ -z "$PORTAL_TOKEN" ] && [ -f "$GW_DIR/cache/.admin_portal_token" ]; then
  PORTAL_TOKEN="$(tr -d ' \r\n' < "$GW_DIR/cache/.admin_portal_token")"
fi

TS_IP=""
if command -v tailscale >/dev/null 2>&1; then
  TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
fi

QUICK_URL=""
if [ -f "$QUICK_URL_FILE" ]; then
  QUICK_URL="$(tr -d ' \r\n' < "$QUICK_URL_FILE")"
fi

echo "------------------------------------------------------------"
if [ "$QUICK_TUNNEL_STATE" = "failed" ]; then
  echo "[start] 警告: Cloudflare Quick Tunnel 未建立注册连接 (protocol=${CF_PROTO})" >&2
  echo "[start] 排障提示: 若日志出现 TLS handshake timeout / EOF / failed to connect（Clash Verge TUN 等虚拟网卡环境常见），请在 .env 设置 CLOUDFLARED_PROTOCOL=quic（或 GATEWAY_CLOUDFLARED_PROTOCOL=quic）后重启；并确认 UDP 443 出站未被拦截。" >&2
elif [ "$QUICK_TUNNEL_STATE" = "pending" ] && [ -f "$QUICK_LOG_FILE" ] && grep -qF 'Requesting new quick Tunnel' "$QUICK_LOG_FILE" 2>/dev/null && [ -z "$QUICK_URL" ]; then
  echo "[start] 排障提示: quick-gw.log 仍停在 Requesting new quick Tunnel on trycloudflare.com...（20 秒内未拿到临时地址）。若本机直连 api.trycloudflare.com 被阻断，请开启代理 TUN 模式、在分流规则中让 trycloudflare.com 走代理，或在 .env 设置 GATEWAY_CLOUDFLARED_PROXY（如 inherit 或 http://127.0.0.1:7897）。" >&2
fi
echo "[start] Egg Relay 已就绪 (监听 ${GW_BIND_HOST}:${GW_PORT})"
if [ -n "$TS_IP" ]; then
  echo "[start] Tailscale 统一管理面板: http://${TS_IP}:${GW_PORT}/admin"
fi
if [ -f "$RELAY_DIR/cloudflared/config.yml" ] && [ "$DOMAIN" != "example.com" ]; then
  echo "[start] 自定义域名管理面板: https://admin.${DOMAIN}/admin"
fi
if [ -n "$QUICK_URL" ]; then
  if [ "$QUICK_TUNNEL_STATE" = "registered" ]; then
    echo "[start] Cloudflare Quick Tunnel 已就绪（已注册连接, protocol=${CF_PROTO}）: ${QUICK_URL}"
    echo "[start] 朋友 API 地址: ${QUICK_URL}/v1"
    if [ -n "$PORTAL_TOKEN" ]; then
      if [ -t 1 ]; then
        echo "[start] 私密公网管理入口: ${QUICK_URL}/portal-${PORTAL_TOKEN}"
      else
        echo "[start] 私密公网管理入口已生成，可执行查看: printf '%s/portal-%s\n' \"$QUICK_URL\" \"\$(cat \"$GW_DIR/cache/.admin_portal_token\")\""
      fi
    elif [ -f "$GW_DIR/cache/.admin_portal_token" ]; then
      echo "[start] 私密入口令牌文件: $GW_DIR/cache/.admin_portal_token"
    fi
  elif [ "$QUICK_TUNNEL_STATE" = "failed" ]; then
    echo "[start] 临时隧道地址（尚未注册连接，请先按上方提示切换协议）: ${QUICK_URL}"
  else
    echo "[start] 临时隧道地址（仍在等待 Registered tunnel connection, protocol=${CF_PROTO}）: ${QUICK_URL}"
  fi
fi
echo "[start] 本机/端口转发入口: http://127.0.0.1:${GW_PORT}/login (InstaBox 端口预览域名也可直接打开 /login)"
if [ -n "${GATEWAY_ADMIN_PASSWORD:-}" ]; then
  echo "[start] 管理员密码: 已由 .env GATEWAY_ADMIN_PASSWORD 指定"
elif [ -f "$GW_DIR/cache/.admin_password" ]; then
  echo "[start] 自动生成管理员密码文件: $GW_DIR/cache/.admin_password (查看: cat \"$GW_DIR/cache/.admin_password\")"
fi
echo "------------------------------------------------------------"
