"""run.py — frar 진입점(Streamlit 앱 + localhost 강제 + 기동 자동파기 스윕).

실행 방법(둘 다 동일하게 localhost 로 뜬다):
  · 가장 쉬움:  python run.py
      → 이 스크립트가 streamlit 런타임 밖이면 subprocess 로 자기 자신을
        `streamlit run run.py --server.address=127.0.0.1 ...` 로 **재실행**한다(N-6 강제).
  · 직접:       streamlit run run.py
      → 이미 .streamlit/config.toml 이 address=127.0.0.1·gatherUsageStats=false 를
        강제하므로 동일하게 localhost·텔레메트리 off 로 뜬다(이중 방어).

로컬 전용(절대원칙 1 · N-6 · PB-7):
  Streamlit 은 기본 0.0.0.0(LAN 노출)이라 반드시 127.0.0.1 로 묶는다. 이 파일에는
  0.0.0.0 이 등장하지 않으며(grep 검증), 텔레메트리는 config.toml + 명령행 양쪽에서
  끈다. 앱 코드 어디서도 네트워크 호출을 하지 않는다(모델 조달만 app.engine 경계).

부트스트랩(앱 본체 1회 — @st.cache_resource):
  ① init_db(DB_PATH) ② connect 단일 연결 ③ KeyManager.generate(최초 키)·Crypto·Audit
  ④ 기동 스윕(§7.3: purge_expired_unknowns + purge_service_videos — 멱등·실패는 홈 배너)
  ⑤ OpenCVEngine 로드(모델 부재 시 ensure_models 시도 → 실패 시 친절한 메시지).

import 안전(검증 ①): 앱 본체·부트스트랩·스윕을 모두 **함수로 분리**하고 top-level
부작용을 최소화했다 — `import run` 은 streamlit 런타임 밖에서 main() 의 subprocess
분기로 빠지지 않는다(main 은 `__main__` 일 때만 실행). 화면 모듈은 app.ui 에서 따로
import 가능하다.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# 프로젝트 루트를 import 경로에 둔다(어디서 실행하든 `import config`·`app.*` 가능).
_PROJECT_ROOT = Path(__file__).resolve().parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# localhost 강제 바인딩(N-6) — 절대 0.0.0.0(LAN 노출) 금지. 단일 출처 상수.
_BIND_ADDRESS = "127.0.0.1"


# ═════════════════════════════════════════════════════════════════════════════
# Streamlit 런타임 감지 + (밖이면) localhost 강제 재실행
# ═════════════════════════════════════════════════════════════════════════════
def _in_streamlit_runtime() -> bool:
    """현재 프로세스가 streamlit 스크립트 런타임 안에서 도는지 판정한다.

    streamlit 런타임이 있으면 get_script_run_ctx() 가 컨텍스트를 돌려준다(없으면
    None). streamlit 미설치/구버전 등으로 import 가 실패하면 '런타임 아님'으로 본다.
    """
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        return get_script_run_ctx() is not None
    except Exception:
        return False


def _relaunch_with_streamlit() -> int:
    """`streamlit run run.py --server.address=127.0.0.1 ...` 로 재실행한다(N-6).

    `python run.py` 로 직접 실행됐을 때 호출된다. config.toml 과 명령행 양쪽에서
    localhost·헤드리스·텔레메트리 off 를 강제한다(이중 방어). streamlit 미설치 시
    친절한 한국어 안내를 출력한다.
    """
    cmd = [
        sys.executable, "-m", "streamlit", "run", str(Path(__file__).resolve()),
        "--server.address", _BIND_ADDRESS,        # N-6: localhost 강제
        "--server.headless", "true",              # [C3-1] 헤드리스 강제(config.toml CWD 의존 제거)
        "--browser.gatherUsageStats", "false",    # PB-7: 텔레메트리 off
    ]
    print(
        "frar 출석 프로그램을 시작합니다(로컬 전용 — 이 컴퓨터에서만 접속됩니다)…\n"
        f"  주소: http://{_BIND_ADDRESS}:8501  (브라우저가 자동으로 열립니다)\n"
    )
    try:
        # [C3-1] CWD 를 프로젝트 루트로 고정 — 다른 폴더에서 `python run.py` 를 실행해도
        #   streamlit 이 frar/.streamlit/config.toml 을 찾도록(이중 방어 주장 정합).
        return subprocess.call(cmd, cwd=str(_PROJECT_ROOT))
    except FileNotFoundError:
        print(
            "Streamlit 이 설치되어 있지 않습니다 — 다음 명령으로 설치한 뒤 다시 "
            "실행해 주세요:\n  pip install streamlit\n"
            "또는 직접:  streamlit run run.py",
            file=sys.stderr,
        )
        return 1


# ═════════════════════════════════════════════════════════════════════════════
# 부트스트랩 + 기동 스윕(streamlit 없이도 호출 가능 — 검증 ③ 용으로 분리)
# ═════════════════════════════════════════════════════════════════════════════
def run_startup_sweep(conn, repo, audit, *, config=None) -> dict:
    """기동 자동파기 스윕(§7.3 B2 + P6 §5.7 — CONSENT_ENFORCEMENT 게이트).

    **Phase II behavior change(P6 §0 예외·§5.7)**: 현행 무조건 호출을
    `config.CONSENT_ENFORCEMENT` 게이트 뒤로 이동한다. dev(False)에서는 자동파기를
    보류한다(데이터 보존 — 운영자 지침: D-13/D-14 파기 해제·재처리·실측 반복). prod(True)
    에서는 현행 + 잠정 생체 보존상한 스윕 + 모드 전환 backfill 을 멱등 실행한다.

    True 분기 순서(계약 §5.7):
      purge_expired_unknowns(now)          — D-13: 만료 미동의 crop 파기(상한 도달분).
      purge_service_videos(now)            — D-14: 검수완료 영상 파기 표시.
      persons.purge_expired_provisionals   — [신규] 잠정 생체 보존상한(휴면 전환).
      reconcile_consent_enforcement        — [신규] §6.3 모드 전환 backfill(멱등).

    실패해도 예외를 삼켜 dict 의 'error' 로 돌린다(앱 기동을 막지 않음 — 홈 배너로
    경고, 다음 기동 재시도. 멱등이라 안전).

    Args:
        conn: init_db.connect() 단일 연결.
        repo: app.db.repository 모듈(함수형).
        audit: app.security.audit.Audit — 파기 비식별 기록(자체 append).
        config: config 모듈(주입 — 테스트 격리). 기본은 전역 config.

    Returns:
        dev: {'enforcement': False, 'skipped': True} (파기 보류).
        prod: {'enforcement': True, 'unknowns_purged', 'videos_purged',
               'provisionals_purged', 'reconciled'} 또는 {'error': str}.
    """
    from datetime import datetime

    if config is None:
        import config as config

    # ── dev(False): 자동파기 보류 — 코드는 보존, 호출만 게이트(§5.7) ────────────
    if not getattr(config, "CONSENT_ENFORCEMENT", False):
        return {"enforcement": False, "skipped": True}

    now = datetime.now().isoformat()
    try:
        unknowns_purged = repo.purge_expired_unknowns(conn, now)
        videos_purged = repo.purge_service_videos(conn, now)

        # [신규] 잠정 생체 보존상한 스윕(휴면 전환) — 서비스 계층이 tx·audit·WAL 소유.
        from app.services import persons

        provisionals_purged = persons.purge_expired_provisionals(
            conn=conn, repo=repo, audit=audit, as_of=now
        )

        # [신규] 모드 전환 backfill(§6.3) — dev 누적 잠정 인물에 보존상한 부여(멱등).
        reconciled = repo.reconcile_consent_enforcement(
            conn, as_of=now,
            retention_days=int(getattr(config, "PROVISIONAL_RETENTION_DAYS", 90)),
        )

        # 파기가 있었으면 비식별 audit 기록(target=None — service 단위·가명 원칙).
        try:
            if unknowns_purged:
                audit.log(
                    "unknown_purge", None,
                    detail=f"만료 미동의 검출 {unknowns_purged}건 자동파기",
                    user="startup_sweep",
                )
            if videos_purged:
                audit.log(
                    "video_purge", None,
                    detail=f"검수완료 영상 {videos_purged}건 파기 표시",
                    user="startup_sweep",
                )
        except Exception:
            # audit 기록 실패가 파기 자체를 무효화하지 않는다(파기는 이미 커밋됨).
            pass
        return {
            "enforcement": True,
            "unknowns_purged": int(unknowns_purged),
            "videos_purged": int(videos_purged),
            "provisionals_purged": int(provisionals_purged),
            "reconciled": int(reconciled),
        }
    except Exception as exc:
        return {"error": str(exc)}


def _load_engine(config):
    """OpenCVEngine 을 로드한다. 모델 부재 시 ensure_models 시도 → (engine|None, err).

    Returns:
        (engine, error_message) — 성공 시 (OpenCVEngine, None), 실패 시 (None, str).
        앱 기동은 막지 않고(등록·처리·검수 화면이 메시지로 안내), 홈·출석부는 동작한다.
    """
    from app.engine.face_engine import OpenCVEngine

    try:
        return OpenCVEngine(), None
    except FileNotFoundError:
        # 모델 부재 — 자동 조달 1회 시도(최초 실행). 실패 시 친절한 메시지.
        try:
            from app.engine.model_procurement import ensure_models

            ensure_models(config.MODELS_DIR)
            return OpenCVEngine(), None
        except Exception as exc:
            return None, (
                "얼굴 인식 모델을 준비하지 못했습니다 — 인터넷 연결을 확인하거나, "
                "오프라인 환경이면 OpenCV Zoo 에서 모델 파일을 받아 "
                f"'{config.MODELS_DIR}' 폴더에 넣어 주세요.\n(기술 정보: {exc})"
            )
    except Exception as exc:
        return None, f"얼굴 인식 모델 로드 중 문제가 발생했습니다(기술 정보: {exc})."


def bootstrap_once():
    """1회 부트스트랩(무겁고 전역 공유가 안전한 것만) — 스키마·키·스윕·엔진.

    streamlit 안에서는 @st.cache_resource 로 1회만 호출된다. **DB 연결은 여기서
    만들지 않는다** — sqlite3 연결은 생성 스레드에서만 사용 가능한데, Streamlit 은
    rerun 마다 다른 script-runner 스레드를 쓰므로 캐시된 단일 연결 공유는
    ProgrammingError("SQLite objects created in a thread ...")로 폭발한다(실측
    2026-06-12 원격 세션). 연결은 build_run_context() 가 rerun 마다 새로 만든다.

    스윕용 연결은 이 함수 안에서 열고 닫는다(같은 스레드 — 수명 내 완결).
    """
    import config
    from app.db import init_db, repository
    from app.security.audit import Audit
    from app.security.crypto import KeyManager

    # ① 스키마 초기화(멱등).
    init_db.init_db(config.DB_PATH)

    # ② 키관리 부트스트랩(최초 키·무결성 키 보장 — 멱등).
    #   load_active() 는 활성 키가 없으면 generate() 로 부트스트랩하고, 있으면 기존
    #   활성 키를 그대로 돌려준다 — 매 기동마다 무조건 generate() 하면 orphan kid 가
    #   누적(최대 256 슬롯 소진)되므로, load_active() 로 "없을 때만 1회 생성"한다.
    km = KeyManager()
    km.load_active()

    # ③ 기동 자동파기 스윕(§7.3) — 멱등·실패는 홈 배너. 전용 연결(열고 즉시 닫음).
    conn = init_db.connect(config.DB_PATH)
    try:
        sweep_result = run_startup_sweep(conn, repository, Audit(km))
    finally:
        conn.close()

    # ④ 엔진 로드(모델 부재 시 친절 안내 — 앱 기동은 막지 않음).
    engine, engine_error = _load_engine(config)

    return engine, engine_error, sweep_result


def build_run_context(engine, engine_error, sweep_result):
    """rerun(=script-runner 스레드)마다 호출 — **새 DB 연결**로 AppContext 구성.

    설계 근거(스레드 안전):
      - sqlite3 연결은 생성 스레드 전용(기본 check_same_thread=True 유지) — rerun 마다
        새로 만들면 항상 현재 스레드 소유라 안전하다. 직전 rerun 의 연결은 ctx 참조가
        끊기며 GC 가 닫는다(WAL — 안전).
      - 다중 연결 동시성은 I4 설계 전제 그대로: 연결단위 PRAGMA(WAL·busy_timeout·
        fk·secure_delete)가 connect() 에서 적용되고, 쓰기는 BEGIN IMMEDIATE 가 DB
        수준에서 직렬화한다(2인 세션 동시 사용 안전 — busy_timeout 대기).
      - audit 해시체인은 같은 트랜잭션 안에서 직전 행을 읽으므로 연결 수와 무관하게
        무결(ADV-2).
      - KeyManager/Crypto/Audit 는 키 파일 읽기 수준(수 ms) — rerun 마다 재생성해
        공유 상태를 0 으로 만든다. 무거운 engine 만 cache_resource 공유.
    """
    import config
    from app.db import init_db, repository
    from app.security.audit import Audit
    from app.security.crypto import Crypto, KeyManager
    from app.ui import AppContext

    conn = init_db.connect(config.DB_PATH)
    km = KeyManager()
    km.load_active()
    return AppContext(
        conn=conn,
        repo=repository,
        engine=engine,
        crypto=Crypto(km),
        audit=Audit(km),
        km=km,
        config=config,
        engine_error=engine_error,
        sweep_result=sweep_result,
    )


# ═════════════════════════════════════════════════════════════════════════════
# Streamlit 앱 본체(런타임 안에서만 실행 — 사이드바 라우팅)
# ═════════════════════════════════════════════════════════════════════════════
def _run_app() -> None:
    """Streamlit 앱 본체 — 부트스트랩 + 사이드바 5화면 라우팅."""
    import streamlit as st

    import config
    from app.ui import attendance, enroll, home, login, persons, process, review

    st.set_page_config(page_title="frar 출석", page_icon="⛪", layout="wide")

    # ── 관리자 로그인 게이트(인증 전에는 데이터에 접근하지 않는다) ───────────────
    #   인증을 부트스트랩보다 *먼저* 통과시켜, 로그인 전에는 DB·엔진을 로드하지 않는다
    #   (최소 공격면 — 로그인 화면은 config 만 보고 얼굴 데이터를 건드리지 않는다).
    if not login.require_auth(st, config):
        return  # 미인증 — 로그인 화면만 그리고 종료(데이터 화면 미노출).

    # 무거운 부트스트랩(스키마·키·스윕·엔진)만 1회 캐시. **DB 연결은 캐시 금지** —
    # rerun 마다 다른 스레드라 단일 연결 공유는 sqlite3 ProgrammingError(실측).
    @st.cache_resource
    def _cached_bootstrap():
        return bootstrap_once()

    try:
        ctx = build_run_context(*_cached_bootstrap())
    except Exception as exc:
        st.error(
            "프로그램을 시작하는 중 문제가 발생했습니다 — 잠시 후 다시 시도해 주세요.\n"
            f"(기술 정보: {exc})"
        )
        return

    pages = {
        "🏠 대시보드": home.render,
        "📊 출석부": attendance.render,
        "🎬 영상 처리": process.render,
        "🔎 검수": review.render,
        "👥 인물(라벨링)": persons.render,
        "👤 등록": enroll.render,
    }
    # K-2: 【보기】(요약 대시보드·출석부) / 【작업】(영상처리·검수·라벨링·등록) 2그룹.
    #   버튼 기반 내비게이션 — 선택은 session_state 에 보존, render(ctx) 호출은 불변.
    _VIEW = ["🏠 대시보드", "📊 출석부"]
    _WORK = ["🎬 영상 처리", "🔎 검수", "👥 인물(라벨링)", "👤 등록"]
    st.sidebar.title("⛪ frar 출석")
    st.sidebar.caption("예배 영상 얼굴 인식 출석 — 로컬 전용")
    if "nav_choice" not in st.session_state:
        st.session_state.nav_choice = _VIEW[0]
    st.sidebar.markdown("**【보기】**")
    for _p in _VIEW:
        if st.sidebar.button(_p, key=f"nav_{_p}", use_container_width=True):
            st.session_state.nav_choice = _p
    st.sidebar.markdown("**【작업】**")
    for _p in _WORK:
        if st.sidebar.button(_p, key=f"nav_{_p}", use_container_width=True):
            st.session_state.nav_choice = _p
    choice = st.session_state.nav_choice
    st.sidebar.caption(f"현재 화면: {choice}")
    st.sidebar.divider()
    if st.sidebar.button("🔒 로그아웃"):
        login.logout(st)
        st.rerun()
    st.sidebar.caption(
        "이 프로그램은 이 컴퓨터에서만 동작합니다(외부 전송 없음). 얼굴 데이터는 "
        "암호화되어 저장됩니다."
    )

    # 이 rerun 의 연결을 명시적으로 닫는다(적대검토 A-M2): GC 의존을 계약화하지 않고
    #   rerun 끝에 결정론적으로 해제 — ResourceWarning·비-refcount 런타임 취약성 차단.
    #   엔진은 캐시 공유라 닫지 않는다(conn 만 rerun 수명).
    try:
        pages[choice](ctx)
    finally:
        try:
            ctx.conn.close()
        except Exception:
            pass


def main() -> int:
    """진입점: streamlit 런타임 안이면 앱 실행, 밖이면 localhost 강제 재실행."""
    if _in_streamlit_runtime():
        _run_app()
        return 0
    return _relaunch_with_streamlit()


# streamlit 런타임 안에서는 모듈이 스크립트로 실행되며 __name__ == "__main__" 이 아닐
# 수 있으나(streamlit 이 exec), 실제로는 __main__ 으로 실행된다. 두 경우 모두 안전:
#   - streamlit run run.py  → __main__ + 런타임 안 → _run_app()
#   - python run.py         → __main__ + 런타임 밖 → subprocess 재실행
#   - import run            → __main__ 아님 → 아무 부작용 없음(import 안전 — 검증 ①)
if __name__ == "__main__":
    sys.exit(main())
