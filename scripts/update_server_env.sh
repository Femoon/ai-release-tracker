#!/usr/bin/env bash
# 更新生产服务器 .env 中的一个变量（默认 LLM_API_KEY），用于轮换过期的密钥。
#
# 目标读取自 .deploy.env（DEPLOY_HOST、DEPLOY_PATH、DEPLOY_LOCK），与 deploy.sh 相同。
# 新值从 stdin 读取（终端下不回显），不会出现在命令行参数、shell 历史或服务器进程列表中。
#
# 流程：
#   1. 若变量是 LLM_API_KEY 且端点为 OpenRouter，先在服务器上用 GET /key 校验新 key，
#      校验不通过则不做任何修改。
#   2. 持有与 cron 共用的 flock 锁，备份 .env 为 .env.bak-<时间戳>（权限 600），
#      再原子替换该变量（不存在则追加）。其他变量原样保留。
#
# 若守护容器正在运行，更新后会平滑重建容器使其立即生效；不需要重新构建镜像。
#
# 用法：
#   scripts/update_server_env.sh                    # 交互输入新的 LLM_API_KEY
#   scripts/update_server_env.sh ALERT_BOT_TOKEN    # 更新其他变量（不做在线校验）
#   printf '%s\n' "$NEW_KEY" | scripts/update_server_env.sh
set -euo pipefail

cd "$(dirname "$0")/.."

var="${1:-LLM_API_KEY}"
if ! [[ "$var" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
  echo "变量名不合法: $var" >&2
  exit 2
fi

if [ -f .deploy.env ]; then
  set -a
  . ./.deploy.env
  set +a
fi
: "${DEPLOY_HOST:?未设置 DEPLOY_HOST（见 .deploy.env.example）}"
: "${DEPLOY_PATH:?未设置 DEPLOY_PATH（见 .deploy.env.example）}"
DEPLOY_LOCK="${DEPLOY_LOCK:-/var/lock/ai-tracker.lock}"

if [ -t 0 ]; then
  IFS= read -rs -p "输入新的 $var（不回显）: " value
  echo
else
  IFS= read -r value || true
fi

if [ -z "$value" ]; then
  echo "值为空，已取消" >&2
  exit 1
fi
if [[ "$value" =~ [[:space:]\"\'\$\`\\] ]]; then
  echo "值包含空白、引号、\$、反引号或反斜杠，拒绝写入 .env" >&2
  exit 1
fi

# 在服务器上执行的脚本。通过 base64 放进命令参数（不含密钥），密钥经 ssh 的 stdin 传入。
read -r -d '' remote_script <<'REMOTE' || true
set -euo pipefail
var="$1"; dir="$2"; lock="$3"
env_file="$dir/.env"
IFS= read -r value

[ -f "$env_file" ] || { echo "找不到 $env_file" >&2; exit 1; }

if [ "$var" = "LLM_API_KEY" ]; then
  # 未配置 LLM_BASE_URL 时 grep 返回 1，需显式忽略，否则 pipefail + set -e 会静默退出
  base="$( { grep -E '^LLM_BASE_URL=' "$env_file" || true; } | tail -n 1 | cut -d= -f2- | tr -d "\"'")"
  base="${base:-https://openrouter.ai/api/v1}"
  case "$base" in
    *openrouter.ai*)
      # 通过 curl -K - 从 stdin 传入请求头，避免密钥出现在进程参数中
      code="$(printf 'header = "Authorization: Bearer %s"\n' "$value" \
        | curl -sS -o /dev/null -w '%{http_code}' --max-time 20 -K - "${base%/}/key" || true)"
      if [ "$code" != "200" ]; then
        echo "✗ OpenRouter 校验失败（HTTP ${code:-无响应}），未修改 .env" >&2
        exit 1
      fi
      echo "✓ OpenRouter 校验通过"
      ;;
    *)
      echo "⚠️  LLM_BASE_URL 不是 OpenRouter（$base），跳过在线校验"
      ;;
  esac
fi

exec 9>"$lock"
flock -w 900 9 || { echo "等待锁超时: $lock" >&2; exit 1; }

backup="$env_file.bak-$(date +%Y%m%d-%H%M%S)"
# 同一秒内重复运行时不覆盖上一份备份，否则会丢失最初的 .env
[ -e "$backup" ] && backup="$backup-$$"
cp -p "$env_file" "$backup"
chmod 600 "$backup"

tmp="$(mktemp "$dir/.env.tmp.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
# 新值经环境变量传给 awk，不出现在参数中；替换第一处定义并删除重复定义，没有则追加
NEW_VALUE="$value" awk -v var="$var" '
  BEGIN { done = 0 }
  index($0, var "=") == 1 {
    if (!done) { print var "=" ENVIRON["NEW_VALUE"]; done = 1 }
    next
  }
  { print }
  END { if (!done) print var "=" ENVIRON["NEW_VALUE"] }
' "$env_file" > "$tmp"

[ "$(grep -c "^$var=" "$tmp")" = "1" ] || { echo "写入结果异常，未修改 .env" >&2; exit 1; }
chmod --reference="$env_file" "$tmp"
chown --reference="$env_file" "$tmp"
mv "$tmp" "$env_file"
trap - EXIT

if [ "${#value}" -gt 8 ]; then tail_hint="…${value: -4}"; else tail_hint="${#value} 个字符"; fi
echo "✓ 已更新 $env_file 中的 $var（$tail_hint）"
echo "  备份: $backup"
cid="$(cd "$dir" && docker compose ps -q version-checker)"
if [ -n "$cid" ]; then
  rotate_ts="$(date +%s)"
  (cd "$dir" && docker compose up -d --force-recreate --no-build version-checker)
  ready=0
  new_cid=""
  state=""
  restarts=""
  for _ in $(seq 1 60); do
    new_cid="$(cd "$dir" && docker compose ps -aq version-checker)"
    if [ -n "$new_cid" ] && [ "$new_cid" != "$cid" ]; then
      state="$(docker inspect -f '{{.State.Status}}' "$new_cid")"
      restarts="$(docker inspect -f '{{.RestartCount}}' "$new_cid")"
      if [ "$state" = "running" ] && [ "$restarts" = "0" ]; then
        if docker exec "$new_cid" python -c "import main, sys; sys.exit(main.check_health(min_ts=float(sys.argv[1])))" "$rotate_ts" >/dev/null 2>&1; then
          sleep 2
          state2="$(docker inspect -f '{{.State.Status}}' "$new_cid")"
          restarts2="$(docker inspect -f '{{.RestartCount}}' "$new_cid")"
          if [ "$state2" = "running" ] && [ "$restarts2" = "0" ]; then
            ready=1
            break
          fi
        fi
      fi
    fi
    sleep 1
  done
  if [ "$ready" != "1" ]; then
    echo "✗ 守护容器重建校验失败（old=$cid new=${new_cid:-none} state=${state:-unknown} restarts=${restarts:-unknown}）" >&2
    exit 1
  fi
  echo "✓ 已重建并验证守护容器（$new_cid, $state, restarts=$restarts），新配置已生效"
else
  echo "ℹ️  当前未检测到运行中的守护容器；需通过 docker compose up -d --force-recreate 重新创建容器使新配置生效"
fi
REMOTE

encoded="$(printf '%s' "$remote_script" | base64 | tr -d '\n')"
printf '%s\n' "$value" | ssh "$DEPLOY_HOST" \
  "bash -c \"\$(printf %s $encoded | base64 -d)\" update-env $var $DEPLOY_PATH $DEPLOY_LOCK"

echo "配置已生效（若运行守护容器已自动重启，否则下一轮运行生效）。"
