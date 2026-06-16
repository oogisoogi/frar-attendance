#!/usr/bin/env bash
# frar 교역자 대시보드 — Streamlit + Cloudflare Tunnel 중지 (D-18 생명주기)
# 사용: bash scripts/tunnel_stop.sh
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
RUN_DIR="data/tunnel"

for name in cloudflared streamlit; do
  PIDF="$RUN_DIR/$name.pid"
  if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
    PID="$(cat "$PIDF")"
    # 자식까지 종료(적대검토 D-MED2): run.py 는 subprocess 로 streamlit 자식을 띄우고
    #   대기하므로 부모 PID 만 kill 하면 streamlit 자식이 고아로 8501 리스닝을 유지한다.
    pkill -P "$PID" 2>/dev/null
    kill "$PID" 2>/dev/null && echo "$name 중지 (pid $PID)"
  fi
  rm -f "$PIDF"
done
# 잔존 보강(이름 기반 — **frar 한정**: 머신의 다른 cloudflared/streamlit 보호, 적대검토 D-MED3).
pkill -f "cloudflared tunnel run frar-dashboard" 2>/dev/null && echo "cloudflared(frar) 잔존 정리"
pkill -f "streamlit run .*frar/run.py" 2>/dev/null && echo "streamlit(frar) 잔존 정리"
echo "중지 완료."
