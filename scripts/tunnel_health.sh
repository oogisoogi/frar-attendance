#!/usr/bin/env bash
# frar 대시보드 워치독 — 데몬 침묵 사망 감지·자동 재기동 (2026-06-12 사후 재발방지)
#
# 점검: ① streamlit 127.0.0.1:8501 LISTEN ② cloudflared 'frar-dashboard' 프로세스 생존.
# 하나라도 죽었으면 tunnel_start.sh 로 재기동(멱등 — 살아있는 쪽은 재사용).
# launchd LaunchAgent(StartInterval 120s)가 주기 호출하는 것을 전제로 한 1회 점검이다.
#
# Access 게이트 보존: access-confirmed.flag 가 없으면 재기동하지 않는다(tunnel_start 가
# 자체 거부하지만, 워치독이 무한 재시도 로그를 쌓지 않도록 여기서도 선검사).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
RUN_DIR="data/tunnel"
LOG="$RUN_DIR/health.log"
mkdir -p "$RUN_DIR"

ts() { date "+%Y-%m-%d %H:%M:%S"; }

[ -f "$RUN_DIR/access-confirmed.flag" ] || { echo "$(ts) skip: access flag 부재" >> "$LOG"; exit 0; }

st_ok=0; cf_ok=0
lsof -nP -iTCP:8501 -sTCP:LISTEN 2>/dev/null | grep -qE '127\.0\.0\.1:8501' && st_ok=1
pgrep -f "cloudflared tunnel run frar-dashboard" >/dev/null 2>&1 && cf_ok=1

if [ "$st_ok" = 1 ] && [ "$cf_ok" = 1 ]; then
  # 정상 — 과도한 로그 방지(시간당 1회만 'ok' 기록)
  exit 0
fi

echo "$(ts) DOWN 감지 (streamlit=$st_ok cloudflared=$cf_ok) → 재기동 시도" >> "$LOG"
bash scripts/tunnel_start.sh >> "$LOG" 2>&1
rc=$?
if [ $rc -eq 0 ]; then
  echo "$(ts) 재기동 성공" >> "$LOG"
else
  echo "$(ts) 재기동 실패(rc=$rc) — 로그 확인 필요" >> "$LOG"
fi
exit $rc
