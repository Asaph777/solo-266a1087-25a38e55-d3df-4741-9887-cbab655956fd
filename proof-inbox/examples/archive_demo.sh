#!/usr/bin/env bash
# 归档功能端到端样例 / 回归脚本：
#   - 按已登记稿号归档，原件同卷原子移到归档目录，稿号退出待校清单；
#   - 按原稿号下载的 PDF 与原件逐字节一致（归档前/后、多个等价路径）；
#   - 原件缺失、同名文件标识（inode / size / sha256）与登记不符 -> 报因、保留待校；
#   - 归档并发期间其他稿件照常出图、登记；同一稿号并发归档只确认一次；
#   - 强退 + 原卷重启：中断窗口两种状态都被启动对账收敛为
#     “仍待校且原件在出图目录” 或 “已归档且可下载”；
#   - 已确认归档重启后仍有效，重复归档返回原结果，已归档稿号不能再次出图。
#
# 用法：
#   ./examples/archive_demo.sh             # 默认 Docker Compose（交付启动方式）
#   MODE=local PI_DEPS=/tmp/pi-deps ./examples/archive_demo.sh
#   PORT=8010 BASE=http://127.0.0.1:8010 MODE=local ./examples/archive_demo.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
MODE="${MODE:-compose}"
PORT="${PORT:-8000}"
BASE="${BASE:-http://127.0.0.1:$PORT}"
DATA_DIR="$ROOT/data"
INBOX="$DATA_DIR/inbox"
ARCHIVE="$DATA_DIR/archive"
TMP="${TMP_DIR:-$(mktemp -d /tmp/pi-archive.XXXXXX)}"
UVLOG="$TMP/uvicorn.log"

pass=0; fail=0
# 报告写到 stderr：部分调用点把条件命令的 stdout 重定向到 /dev/null，
# 不能让 check 自身的 PASS/FAIL 报告也被吞掉（合并日志 2>&1 时照常可见）。
check() { # check <描述> <条件命令...>
  local desc="$1"; shift
  local out=""
  if out=$("$@" 2>&1); then
    echo "  [PASS] $desc" >&2
    pass=$((pass+1))
  else
    echo "  [FAIL] $desc" >&2
    fail=$((fail+1))
    if [ -n "$out" ]; then
      echo "$out" | sed 's/^/         /' >&2
    fi
  fi
}

# api <METHOD> <PATH> [JSON_BODY] -> stdout: http code；响应体写入 $TMP/body
api() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -o "$TMP/body" -w '%{http_code}' -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$body"
  else
    curl -sS -o "$TMP/body" -w '%{http_code}' -X "$method" "$BASE$path"
  fi
}
wait_health() {
  for _ in $(seq 1 60); do
    code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/health" 2>/dev/null || true)
    [ "$code" = "200" ] && return 0
    sleep 1
  done
  echo "service did not become healthy at $BASE"; return 1
}
wait_id() { # wait_id <manuscript>
  local want="$1"
  for _ in $(seq 1 30); do
    curl -sS "$BASE/manuscripts" > "$TMP/list"
    if jq -r '.manuscripts[]' "$TMP/list" 2>/dev/null | grep -qx "$want"; then
      return 0
    fi
    sleep 0.5
  done
  return 1
}
wait_port_down() {
  for _ in $(seq 1 20); do
    if ! curl -sS -m 1 -o /dev/null "$BASE/health" 2>/dev/null; then return 0; fi
    sleep 0.3
  done
}
sha_file() { sha256sum "$1" | awk '{print $1}'; }
publish_and_wait() { # publish_and_wait <manuscript> [title]
  local m="$1" title="${2:-Archive Demo}"
  local code
  code=$(api POST /publish "{\"manuscript\":\"$m\",\"title\":\"$title\"}")
  check "发布 $m 返回 200" test "$code" = "200"
  check "$m 进入待校清单" wait_id "$m"
}
download_to() { # download_to <manuscript> <outfile> [path-template]
  local m="$1" out="$2" tpl="${3:-}"
  if [ -z "$tpl" ]; then
    tpl="/manuscripts/$m/original"
  fi
  curl -sS "$BASE$tpl" -o "$out"
}

SRV_PID=""
cleanup() {
  if [ "$MODE" = compose ]; then
    (cd "$ROOT" && docker compose down -v >/dev/null 2>&1 || true)
  else
    [ -n "$SRV_PID" ] && kill -9 "$SRV_PID" >/dev/null 2>&1 || true
  fi
  if [ "${KEEP_TMP:-0}" = "1" ]; then
    echo "KEEP_TMP=$TMP (uvicorn log: $UVLOG)" >&2
  else
    rm -rf "$TMP"
  fi
}
trap cleanup EXIT

launch_local() {
  local py="${PY:-python3}" deps="${PI_DEPS:-/tmp/pi-deps}"
  if ! PYTHONPATH="$deps" "$py" -c "import fastapi" 2>/dev/null; then
    "$py" -m pip install --target "$deps" -r "$ROOT/requirements.txt"
  fi
  INBOX_DIR="$INBOX" ARCHIVE_DIR="$ARCHIVE" DB_PATH="$DATA_DIR/registry.db" \
    PYTHONPATH="$deps${PYTHONPATH:+:$PYTHONPATH}" \
    "$py" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
    --app-dir "$ROOT" >"$UVLOG" 2>&1 &
  SRV_PID=$!
}
stop_server() {
  if [ "$MODE" = compose ]; then
    (cd "$ROOT" && docker compose kill proof-inbox >/dev/null 2>&1 || true)
  else
    [ -n "$SRV_PID" ] && kill -9 "$SRV_PID" >/dev/null 2>&1 || true
    SRV_PID=""
    wait_port_down || true
  fi
}
start_server() {
  if [ "$MODE" = compose ]; then
    (cd "$ROOT" && docker compose up -d --build)
  else
    launch_local
  fi
  wait_health
}
restart_server() {
  echo "    >> 强退服务并挂回原卷重启（MODE=$MODE）"
  stop_server
  if [ "$MODE" = compose ]; then
    (cd "$ROOT" && docker compose up -d)
  else
    sleep 1
    launch_local
  fi
  wait_health
  if [ "$MODE" = local ]; then
    grep -E "archive-reconcile|Application startup complete" "$UVLOG" | tail -5 || true
  else
    (cd "$ROOT" && docker compose logs --tail=100 proof-inbox 2>/dev/null \
      | grep -E "archive-reconcile|Application startup complete" | tail -5 || true)
  fi
}

echo "== 0. 准备数据目录（$DATA_DIR；compose 下即容器 /data 同一挂载卷）=="
rm -rf "$DATA_DIR"; mkdir -p "$DATA_DIR"

echo "== 1. 启动服务（$MODE）=="
start_server
code=$(api GET /health)
check "/health 返回 200" test "$code" = "200"
check "归档目录与出图目录在同一数据卷" jq -e '.archive_same_volume_as_inbox == true' "$TMP/body" >/dev/null
curl -sS "$BASE/health" | jq '{inbox_path, archive_path, archive_same_volume_as_inbox, pending, archived}'

echo "== 2. 正常归档 arc-001：核验身份 -> 同卷移动 -> 逐字节下载 -> 幂等 -> 禁用再出图 =="
M=arc-001
publish_and_wait "$M" "Archive Demo One"
curl -sS "$BASE/manuscripts/$M" > "$TMP/reg.json"
REG_INO=$(jq -r '.inode' "$TMP/reg.json")
REG_SHA=$(jq -r '.sha256' "$TMP/reg.json")
check "登记记录保存了原件 inode" test -n "$REG_INO" && test "$REG_INO" != "null"
check "登记记录保存了原件 sha256" test -n "$REG_SHA" && test "$REG_SHA" != "null"
download_to "$M" "$TMP/before.pdf"
BEFORE_SHA=$(sha_file "$TMP/before.pdf")
check "归档前下载与出图目录原件逐字节一致" cmp -s "$TMP/before.pdf" "$INBOX/$M.pdf"
check "下载字节指纹与登记 sha256 一致" test "$BEFORE_SHA" = "$REG_SHA"

code=$(api POST "/manuscripts/$M/archive")
check "归档接口返回 200" test "$code" = "200"
check "归档响应 status=archived 且 idempotent=false" \
  jq -e '.status=="archived" and .idempotent==false' "$TMP/body" >/dev/null
check "归档响应 sha256 与登记原件一致" bash -c "test \"\$(jq -r '.sha256' '$TMP/body')\" = '$BEFORE_SHA'"
check "归档响应 bytes 为正整数" bash -c "test \"\$(jq -r '.bytes' '$TMP/body')\" -gt 0"
check "归档响应 archive_path 指向归档目录/<稿号>.pdf" \
  bash -c "test \"\$(jq -r '.archive_path' '$TMP/body')\" = '$ARCHIVE/$M.pdf'"
ARCH_AT=$(jq -r '.archived_at' "$TMP/body")

check "归档后出图目录中原件已移走" bash -c "test ! -e '$INBOX/$M.pdf'"
check "归档目录中存在 <稿号>.pdf" bash -c "test -f '$ARCHIVE/$M.pdf'"
check "同卷 rename 保留 inode（归档 inode == 登记 inode）" \
  bash -c "test \"\$(stat -c %i '$ARCHIVE/$M.pdf')\" = '$REG_INO'"
check "归档文件与归档前下载逐字节一致" cmp -s "$ARCHIVE/$M.pdf" "$TMP/before.pdf"

curl -sS "$BASE/manuscripts/$M/original" -o "$TMP/after.pdf"
check "归档后 GET /manuscripts/<id>/original 下载逐字节一致" cmp -s "$TMP/before.pdf" "$TMP/after.pdf"
curl -sS "$BASE/archive/$M" -o "$TMP/alias.pdf"
check "等价路径 GET /archive/<id> 下载逐字节一致" cmp -s "$TMP/before.pdf" "$TMP/alias.pdf"
curl -sS -D "$TMP/hdr" -o /dev/null "$BASE/manuscripts/$M/original"
check "下载响应为 application/pdf 且带 attachment 文件名" \
  bash -c "grep -qi 'content-type: application/pdf' '$TMP/hdr' \
    && grep -qi 'content-disposition: attachment; filename=\"$M.pdf\"' '$TMP/hdr'"
check "归档下载响应带 X-Original-Status: archived 与 X-SHA256" \
  bash -c "grep -qi 'x-original-status: archived' '$TMP/hdr' \
    && grep -qi \"x-sha256: $BEFORE_SHA\" '$TMP/hdr'"

curl -sS "$BASE/manuscripts" > "$TMP/list"
check "待校清单不再包含已归档稿号" \
  bash -c "! jq -r '.manuscripts[]' '$TMP/list' | grep -qx '$M'"
check "清单响应 archived_count >= 1" bash -c "test \$(jq -r '.archived_count' '$TMP/list') -ge 1"
curl -sS "$BASE/manuscripts/$M" > "$TMP/one.json"
check "GET /manuscripts/<id> 仍可查且 archived=true 带归档明细" \
  jq -e '.archived==true and .archive.manuscript=="'"$M"'" and .archive.sha256=="'"$BEFORE_SHA"'"' "$TMP/one.json" >/dev/null
curl -sS "$BASE/archives" > "$TMP/arcs.json"
check "GET /archives 归档清单包含该稿号" \
  jq -e --arg m "$M" '.manuscripts | index($m)' "$TMP/arcs.json" >/dev/null

code=$(api POST /archive "{\"manuscript\":\"$M\"}")
check "重复归档（请求体式 /archive）返回 200" test "$code" = "200"
check "重复归档 idempotent=true 且返回原 archived_at/sha256" \
  jq -e '.idempotent==true and .archived_at=="'"$ARCH_AT"'" and .sha256=="'"$BEFORE_SHA"'"' "$TMP/body" >/dev/null
code=$(api POST "/manuscripts/$M/archive")
check "重复归档（路径式）同样返回原结果" \
  bash -c "test '$code' = 200 && jq -e '.idempotent==true and .archived_at==\"$ARCH_AT\"' '$TMP/body' >/dev/null"
code=$(api POST /publish "{\"manuscript\":\"$M\"}")
check "已归档稿号再次 /publish 返回 409" test "$code" = "409"
check "409 报明该稿号已归档/已用" bash -c "grep -qi 'archiv' '$TMP/body'"

echo "== 3. 原件缺失：报明原因并保留待校登记 =="
M=arc-miss
publish_and_wait "$M"
rm -f "$INBOX/$M.pdf"
code=$(api POST "/manuscripts/$M/archive")
check "原件缺失时归档返回 409" test "$code" = "409"
check "错误原因码为 original_missing 且 detail 说明原因" \
  jq -e '.reason=="original_missing" and (.detail | test("缺失"))' "$TMP/body" >/dev/null
curl -sS "$BASE/manuscripts" > "$TMP/list"
check "缺失场景稿号仍在待校清单" bash -c "jq -r '.manuscripts[]' '$TMP/list' | grep -qx '$M'"
check "缺失场景未在归档目录产生文件" bash -c "test ! -e '$ARCHIVE/$M.pdf'"
code=$(curl -sS -o "$TMP/body-miss-dl" -w '%{http_code}' "$BASE/manuscripts/$M/original")
check "缺失原件的下载同样明确报错（409）" test "$code" = "409"

echo "== 4. 同名文件标识与登记不符：拒绝归档、保留待校 =="
M=arc-bad1
publish_and_wait "$M"
REG_INO=$(curl -sS "$BASE/manuscripts/$M" | jq -r '.inode')
# 替换件放在*同一数据卷*（$DATA_DIR）再 mv 进出图目录：同卷 rename 会以新 inode
# 替换原文件，精确构造“同名文件标识（inode）与登记不符”。
printf '%%PDF-1.4\nreplacement-file-different-inode\n%%%%EOF\n' > "$DATA_DIR/other-$M.pdf"
mv "$DATA_DIR/other-$M.pdf" "$INBOX/$M.pdf"   # 同卷改名替换 -> inode 变化
check "替换后当前 inode 与登记不同" bash -c "test \"\$(stat -c %i '$INBOX/$M.pdf')\" != '$REG_INO'"
code=$(api POST "/manuscripts/$M/archive")
check "inode 不符时归档返回 409" test "$code" = "409"
check "原因码 identity_mismatch 且明细指出 inode 不符" \
  bash -c "jq -e '.reason==\"identity_mismatch\"' '$TMP/body' >/dev/null && jq -r '.detail' '$TMP/body' | grep -q 'inode'"
curl -sS "$BASE/manuscripts" > "$TMP/list"
check "标识不符场景稿号保留待校" bash -c "jq -r '.manuscripts[]' '$TMP/list' | grep -qx '$M'"
check "被替换的同名文件原样留在出图目录（未被移动/覆盖）" bash -c "test -f '$INBOX/$M.pdf'"
check "归档目录没有该稿号" bash -c "test ! -e '$ARCHIVE/$M.pdf'"

M=arc-bad2
publish_and_wait "$M"
REG_SHA2=$(curl -sS "$BASE/manuscripts/$M" | jq -r '.sha256')
printf '%%PDF-1.4\ntampered-in-place-same-inode\n%%%%EOF\n' > "$INBOX/$M.pdf"  # 截断覆写：inode 不变
sleep 6  # 跨过一个周期兜底扫描，确认登记指纹不会被回写
code=$(api POST "/manuscripts/$M/archive")
check "同 inode 内容被改（sha256/size 不符）时归档 409" test "$code" = "409"
check "原因码 identity_mismatch 且明细指出 sha256/大小不符" \
  bash -c "jq -r '.detail' '$TMP/body' | grep -Eq 'sha256|大小'"
NOW_SHA=$(curl -sS "$BASE/manuscripts/$M" | jq -r '.sha256')
check "登记中的原始指纹保持不变" test "$NOW_SHA" = "$REG_SHA2"
curl -sS "$BASE/manuscripts" > "$TMP/list"
check "内容篡改场景稿号仍在待校清单" bash -c "jq -r '.manuscripts[]' '$TMP/list' | grep -qx '$M'"

echo "== 5. 归档期间其他稿件照常出图与登记；并发归档幂等 =="
for n in $(seq 0 7); do i=$(printf '%02d' "$n"); M="arc-c$i"; publish_and_wait "$M"; download_to "$M" "$TMP/c$i.orig"; done
# 注意：只 wait 本脚本拉起的并发任务 PID；绝不能用裸 `wait`——
# 它会连常驻的 uvicorn（也是本 shell 的后台子进程）一起等，导致脚本挂死。
PUB_PID=""
(
  for n in $(seq 0 11); do
    i=$(printf '%02d' "$n")
    curl -sS -o /dev/null -X POST "$BASE/publish" -H 'Content-Type: application/json' \
      -d "{\"manuscript\":\"arc-p$i\"}" || true
    sleep 0.05
  done
) &
PUB_PID=$!
ARC_PIDS=()
for n in $(seq 0 7); do
  i=$(printf '%02d' "$n")
  ( c=$(curl -sS -o "$TMP/c$i.resp" -w '%{http_code}' -X POST "$BASE/manuscripts/arc-c$i/archive")
    echo "$c" > "$TMP/c$i.code" ) &
  ARC_PIDS+=("$!")
done
for p in "${ARC_PIDS[@]}"; do wait "$p" 2>/dev/null || true; done
wait "$PUB_PID" 2>/dev/null || true
for n in $(seq 0 7); do
  i=$(printf '%02d' "$n")
  check "并发归档 arc-c$i 返回 200" test "$(cat "$TMP/c$i.code")" = "200"
  download_to "arc-c$i" "$TMP/c$i.post"
  check "并发归档 arc-c$i 下载与原件逐字节一致" cmp -s "$TMP/c$i.orig" "$TMP/c$i.post"
done
for n in $(seq 0 11); do
  i=$(printf '%02d' "$n")
  check "归档并发期间发布的 arc-p$i 照常登记" wait_id "arc-p$i"
done

M=arc-race
publish_and_wait "$M"
RACE_PIDS=()
for k in 1 2 3 4; do
  ( curl -sS -o "$TMP/race$k.json" -w '%{http_code}' -X POST "$BASE/manuscripts/$M/archive" \
      > "$TMP/race$k.code" ) &
  RACE_PIDS+=("$!")
done
for p in "${RACE_PIDS[@]}"; do wait "$p" 2>/dev/null || true; done
for k in 1 2 3 4; do check "同一稿号并发归档请求 $k 返回 200" test "$(cat "$TMP/race$k.code")" = "200"; done
first_count=0
for k in 1 2 3 4; do
  if [ "$(jq -r '.idempotent' "$TMP/race$k.json" 2>/dev/null || true)" = "false" ]; then
    first_count=$((first_count+1))
  fi
done
check "4 个并发归档中恰好 1 个执行首次归档（其余返回原结果）" test "$first_count" -eq 1
check "archives 表中该稿号只有 1 条确认记录" \
  bash -c "curl -sS '$BASE/archives' | jq '[.archives[] | select(.manuscript==\"$M\")] | length' | grep -qx 1"
check "归档目录中该稿号只有 1 个 PDF" bash -c "test \$(find '$ARCHIVE' -maxdepth 1 -name '$M.pdf' | wc -l) -eq 1"

echo "== 6. 强退 + 原卷重启：中断窗口 A（rename 后、确认前）-> 启动对账补确认 =="
M=arc-crash-a
publish_and_wait "$M"
download_to "$M" "$TMP/crash-a.before.pdf"
CA_SHA=$(sha_file "$TMP/crash-a.before.pdf")
mv "$INBOX/$M.pdf" "$ARCHIVE/$M.pdf"   # 归档的原子移动已完成，但确认行尚未写入
code=$(api GET "/archives/$M")
check "重启前该稿号尚无归档确认（409 registered but not archived）" test "$code" = "409"
restart_server
curl -sS "$BASE/manuscripts" > "$TMP/list"
check "重启对账后该稿号退出待校清单" bash -c "! jq -r '.manuscripts[]' '$TMP/list' | grep -qx '$M'"
curl -sS "$BASE/manuscripts/$M" > "$TMP/ca.json"
check "重启后该稿号为已归档，且明细标注启动对账恢复" \
  jq -e '.archived==true and (.archive.note | contains("reconciliation"))' "$TMP/ca.json" >/dev/null
download_to "$M" "$TMP/crash-a.after.pdf"
check "对账补确认后下载与原件逐字节一致" cmp -s "$TMP/crash-a.before.pdf" "$TMP/crash-a.after.pdf"
check "对账后 sha256 与原登记一致" bash -c "test \"\$(jq -r '.archive.sha256' '$TMP/ca.json')\" = '$CA_SHA'"
check "原件只在归档目录、不在出图目录" \
  bash -c "test -f '$ARCHIVE/$M.pdf' && test ! -e '$INBOX/$M.pdf'"
code=$(api POST "/manuscripts/$M/archive")
check "对账恢复后重复归档返回原结果（幂等）" \
  bash -c "test '$code' = 200 && jq -e '.idempotent==true and .sha256==\"$CA_SHA\"' '$TMP/body' >/dev/null"

echo "== 7. 强退 + 原卷重启：中断窗口 B（rename 前）-> 仍待校且原件在出图目录 =="
M=arc-crash-b
publish_and_wait "$M"
download_to "$M" "$TMP/crash-b.before.pdf"
CB_SHA=$(sha_file "$TMP/crash-b.before.pdf")
restart_server   # 直接强退重启，不做任何移动
curl -sS "$BASE/manuscripts" > "$TMP/list"
check "重启后该稿号仍在待校清单" bash -c "jq -r '.manuscripts[]' '$TMP/list' | grep -qx '$M'"
curl -sS "$BASE/manuscripts/$M" > "$TMP/cb.json"
check "重启后该稿号未归档" jq -e '.archived==false' "$TMP/cb.json" >/dev/null
check "原件仍在出图目录" bash -c "test -f '$INBOX/$M.pdf'"
check "归档目录无该稿号" bash -c "test ! -e '$ARCHIVE/$M.pdf'"
download_to "$M" "$TMP/crash-b.after.pdf"
check "重启后待校原件下载逐字节一致" cmp -s "$TMP/crash-b.before.pdf" "$TMP/crash-b.after.pdf"
code=$(api POST "/manuscripts/$M/archive")
check "重启后可正常归档（200，首次）" bash -c "test '$code' = 200 && jq -e '.idempotent==false' '$TMP/body' >/dev/null"
check "重启后归档指纹与原登记一致" bash -c "test \"\$(jq -r '.sha256' '$TMP/body')\" = '$CB_SHA'"
download_to "$M" "$TMP/crash-b.final.pdf"
check "归档后下载仍逐字节一致" cmp -s "$TMP/crash-b.before.pdf" "$TMP/crash-b.final.pdf"
curl -sS "$BASE/manuscripts" > "$TMP/list"
check "归档后该稿号退出待校清单" bash -c "! jq -r '.manuscripts[]' '$TMP/list' | grep -qx '$M'"

echo "== 8. 已确认归档重启后仍有效 =="
M=arc-keep
publish_and_wait "$M"
download_to "$M" "$TMP/keep.before.pdf"
K_SHA=$(sha_file "$TMP/keep.before.pdf")
code=$(api POST "/manuscripts/$M/archive")
K_AT=$(jq -r '.archived_at' "$TMP/body")
check "arc-keep 首次归档 200" test "$code" = "200"
restart_server
curl -sS "$BASE/manuscripts/$M" > "$TMP/keep.json"
check "重启后归档状态仍在" jq -e '.archived==true and .archive.sha256=="'"$K_SHA"'"' "$TMP/keep.json" >/dev/null
code=$(api POST "/manuscripts/$M/archive")
check "重启后重复归档返回原结果（同 archived_at/sha，idempotent）" \
  jq -e '.idempotent==true and .archived_at=="'"$K_AT"'" and .sha256=="'"$K_SHA"'"' "$TMP/body" >/dev/null
download_to "$M" "$TMP/keep.after.pdf"
check "重启后下载归档原件逐字节一致" cmp -s "$TMP/keep.before.pdf" "$TMP/keep.after.pdf"
check "归档文件仍在原归档目录" bash -c "test -f '$ARCHIVE/$M.pdf'"
curl -sS "$BASE/health" | jq '{pending, archived, registered_total, archive_same_volume_as_inbox}'

echo
echo "================ 归档清单 ================"
curl -sS "$BASE/archives" | jq '.manuscripts'
echo "================ 待校清单 ================"
curl -sS "$BASE/manuscripts" | jq '.manuscripts'
echo
echo "RESULT: pass=$pass fail=$fail"
[ "$fail" -eq 0 ]
