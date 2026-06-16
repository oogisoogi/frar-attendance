#!/usr/bin/env bash
# frar 교역자 대시보드 — Streamlit(127.0.0.1) + Cloudflare Tunnel 기동 (D-18)
#
# 데이터는 로컬 불변 — 터널은 TLS 화면 전송용일 뿐(절대원칙 1 단서, D-18).
# Streamlit 은 127.0.0.1 바인딩(N-6) 그대로며, cloudflared 는 아웃바운드 연결만 연다.
#
# 터널: named tunnel 'frar-dashboard' (~/.cloudflared/config.yml — 호스트 frar.example.com).
#
# ⚠️ Access 게이트(D-18 2중 인증 구조 강제):
#   Cloudflare Access 앱(이메일 OTP)이 frar.example.com 에 활성화된 것을 운영자가 확인한 뒤
#   `touch data/tunnel/access-confirmed.flag` 로 표식해야 기동된다. 표식 없으면 기동 거부 —
#   Access 없는 노출은 관리자 비밀번호 단일 인증이 되어 D-18 위반이기 때문.
#
# 사용: bash scripts/tunnel_start.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

RUN_DIR="data/tunnel"
ACCESS_FLAG="$RUN_DIR/access-confirmed.flag"
ST_PID="$RUN_DIR/streamlit.pid"
CF_PID="$RUN_DIR/cloudflared.pid"
mkdir -p "$RUN_DIR"

# 동시 실행 잠금(2026-06-13 사후): launchd 워치독과 수동 재기동이 동시에 tunnel_start 를
#   돌리면 재시도 단계의 pkill 이 상대 인스턴스의 cloudflared 를 죽여 기동이 흔들렸다.
#   mkdir 은 원자적이라(이미 있으면 실패) 단일 실행을 보장한다 — macOS 는 flock 미제공.
#   스테일 락(비정상 종료)은 5분 경과 시 무시·인계.
LOCK="$RUN_DIR/start.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +5 2>/dev/null)" ]; then
    echo "경고: 스테일 락(5분+) 인계." ; rmdir "$LOCK" 2>/dev/null; mkdir "$LOCK" 2>/dev/null || { echo "락 획득 실패 — 종료."; exit 0; }
  else
    echo "다른 tunnel_start 가 진행 중입니다 — 중복 실행 방지(정상 종료)."; exit 0
  fi
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

command -v cloudflared >/dev/null || { echo "오류: cloudflared 미설치 — brew install cloudflared"; exit 1; }
[ -f "$HOME/.cloudflared/config.yml" ] || { echo "오류: ~/.cloudflared/config.yml 없음(docs/ops-dashboard-tunnel.md)"; exit 1; }
if [ ! -f "$ACCESS_FLAG" ]; then
  echo "차단(D-18): Cloudflare Access(이메일 OTP) 활성 확인 표식이 없습니다."
  echo "  Access 앱이 frar.example.com 에 활성화된 것을 확인한 뒤:  touch $ACCESS_FLAG"
  exit 1
fi

# 1) Streamlit (이미 떠 있으면 재사용 — 127.0.0.1 바인딩은 run.py 가 강제, N-6)
if [ -f "$ST_PID" ] && kill -0 "$(cat "$ST_PID")" 2>/dev/null; then
  echo "Streamlit 이미 실행 중 (pid $(cat "$ST_PID"))"
else
  if [ -d ".venv" ]; then source .venv/bin/activate; fi
  nohup python run.py > "$RUN_DIR/streamlit.log" 2>&1 &
  echo $! > "$ST_PID"
  echo "Streamlit 기동 (pid $(cat "$ST_PID")) — 127.0.0.1:8501"
fi
# 바인딩 **양성 확인**(적대검토 D-MED1): 죽은 origin 으로 터널을 여는 false-negative 를
#   막는다 — 최대 30초 폴링하며 (a)0.0.0.0/[::] 와일드카드면 즉시 중단(N-6 위반)
#   (b)127.0.0.1:8501 LISTEN 을 확인해야만 cloudflared 로 진행, 미확인이면 거부.
# 60초 폴링(2026-06-12 사후): cv2 등 무거운 import 로 streamlit 콜드스타트가 30초를
#   넘길 수 있어, 짧은 타임아웃이 정상 기동을 오판·중단시킨 사례가 있었다.
# ⚠️ set -e 회피(2026-06-13 사후): 콜드스타트 첫 반복엔 8501 미바인딩 → lsof 가 exit 1 을
#   반환하는데, 명령치환 할당 실패가 set -e 를 트리거해 streamlit 바인딩 전에 스크립트가
#   조용히 중단됐다(cloudflared 미기동). `|| true` 로 폴링이 비매칭을 정상 흡수하게 한다.
bound=""
for _ in $(seq 1 60); do
  line="$(lsof -nP -iTCP:8501 -sTCP:LISTEN 2>/dev/null || true)"
  if printf '%s' "$line" | grep -qE '(\*|\[::\]):8501'; then
    echo "치명: Streamlit 이 와일드카드(0.0.0.0/[::])에 바인딩됨 — N-6 위반. 중단."
    bash scripts/tunnel_stop.sh; exit 1
  fi
  if printf '%s' "$line" | grep -qE '127\.0\.0\.1:8501'; then bound=1; break; fi
  sleep 1
done
if [ -z "$bound" ]; then
  echo "치명: Streamlit 이 127.0.0.1:8501 에 뜨지 않았습니다(로그: $RUN_DIR/streamlit.log) — 터널 기동 거부."
  bash scripts/tunnel_stop.sh; exit 1
fi

# 2) cloudflared (named tunnel — 아웃바운드 전용)
#   이미 살아 있으면 재사용. 아니면 **등록 양성 확인 + 재시도 1회**로 기동한다.
if [ -f "$CF_PID" ] && kill -0 "$(cat "$CF_PID")" 2>/dev/null; then
  echo "cloudflared 이미 실행 중 (pid $(cat "$CF_PID"))"
else
  # cloudflared **등록 양성 확인**(2026-06-12 침묵사망 사후): spawn 만으로 '성공' 보고하던
  #   과거 결함 방지 — 최대 25초간 (a)프로세스 생존 (b)로그 'Registered tunnel connection'
  #   출현을 둘 다 확인해야 성공. **재시도 1회**(2026-06-13 Day2 사후): 직전 cloudflared 종료
  #   직후 빠른 재기동 시 엣지 연결 드레이닝으로 등록이 25초 내 실패하는 일과성 경합이
  #   관측됨 — 실패하면 그 인스턴스를 정리하고 5초 settle 후 1회 더 시도한다.
  start_cloudflared() {
    nohup cloudflared tunnel run frar-dashboard > "$RUN_DIR/cloudflared.log" 2>&1 &
    echo $! > "$CF_PID"
    local pid; pid="$(cat "$CF_PID")"
    echo "cloudflared 기동 (pid $pid)"
    local i
    for i in $(seq 1 25); do
      if ! kill -0 "$pid" 2>/dev/null; then return 1; fi
      if grep -q "Registered tunnel connection" "$RUN_DIR/cloudflared.log" 2>/dev/null; then
        return 0
      fi
      sleep 1
    done
    return 1
  }
  if ! start_cloudflared; then
    echo "경고: cloudflared 1차 등록 실패(엣지 드레이닝 추정) — 정리 후 5초 settle, 재시도."
    pkill -f "cloudflared tunnel run frar-dashboard" 2>/dev/null
    rm -f "$CF_PID"; sleep 5
    if ! start_cloudflared; then
      echo "치명: cloudflared 가 엣지에 등록되지 못했습니다(2회 시도·로그: $RUN_DIR/cloudflared.log) — 터널 미가동."
      exit 1
    fi
  fi
fi
echo "cloudflared 엣지 등록 확인 (pid $(cat "$CF_PID")) — https://frar.example.com"
echo "완료 — 접근 = Cloudflare Access(이메일 OTP) + 관리자 비밀번호 2중 인증."
