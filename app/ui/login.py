"""login.py — 관리자 로그인 게이트 화면(I9 UI · 인증).

대시보드 접근 전에 관리자 인증을 강제한다(app.security.auth). 인증은 **데이터
접근(부트스트랩) 전에** 통과해야 하므로, 이 화면은 config 만 받고 DB·얼굴 데이터를
건드리지 않는다(최소 공격면). 인증 상태는 st.session_state 에 보관한다(세션 단위).

범위: 이 게이트는 *로컬 대시보드의 관리자 접근 통제*다. frar 데이터는 여전히 이
기기에만 있으며 외부로 나가지 않는다(절대 원칙 1 불변).

로컬 전용(절대 원칙 1): 네트워크 호출 0. 비밀번호는 평문 저장 안 함(auth 모듈이
PBKDF2 솔트 해시만 저장).
"""

from __future__ import annotations

from app.security import auth

# 세션 상태 키 — 인증 통과 플래그.
_AUTH_FLAG = "frar_admin_authed"


def is_authenticated(st) -> bool:
    """현재 세션이 인증을 통과했는지 여부."""
    return bool(st.session_state.get(_AUTH_FLAG))


def logout(st) -> None:
    """로그아웃 — 인증 플래그를 내린다(다음 렌더에서 로그인 화면)."""
    st.session_state[_AUTH_FLAG] = False


def require_auth(st, config) -> bool:
    """인증 게이트. 통과면 True, 아니면 로그인 화면을 그리고 False 를 반환한다.

    호출 측(run.py _run_app)은 False 면 즉시 return 해 데이터 화면을 그리지 않는다
    (부트스트랩보다 먼저 호출 — 인증 전 DB·엔진 로드 회피).

    Args:
        st: streamlit 모듈(주입 — 테스트 시 목 주입 가능).
        config: 설정 모듈(KEY_DIR — 인증 파일 위치).

    Returns:
        인증 통과 여부.
    """
    if is_authenticated(st):
        return True
    _render_login(st, config)
    return False


def _render_login(st, config) -> None:
    """로그인 화면 — 최초엔 비밀번호 설정, 이후엔 비밀번호 입력."""
    auth_dir = config.KEY_DIR

    st.title("⛪ frar 출석 — 관리자 로그인")
    st.caption("이 프로그램은 이 컴퓨터에서만 동작합니다(외부 전송 없음).")

    if not auth.is_admin_password_set(auth_dir=auth_dir):
        # ── 최초 실행 — 관리자 비밀번호 설정 ─────────────────────────────────
        st.info(
            "처음 실행입니다 — 관리자 비밀번호를 정해 주세요(8자 이상). 이 비밀번호로 "
            "이후 대시보드에 로그인합니다."
        )
        with st.form("set_pw_form"):
            pw1 = st.text_input("새 비밀번호", type="password")
            pw2 = st.text_input("비밀번호 확인", type="password")
            submitted = st.form_submit_button("비밀번호 설정")
        if submitted:
            if pw1 != pw2:
                st.error("두 비밀번호가 서로 다릅니다 — 다시 입력해 주세요.")
            else:
                try:
                    auth.set_admin_password(pw1, auth_dir=auth_dir)
                    st.session_state[_AUTH_FLAG] = True
                    st.success("비밀번호가 설정되었습니다. 대시보드로 이동합니다…")
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))
        return

    # ── 일반 로그인 ──────────────────────────────────────────────────────────
    with st.form("login_form"):
        pw = st.text_input("관리자 비밀번호", type="password")
        submitted = st.form_submit_button("로그인")
    if submitted:
        if auth.verify_admin_password(pw, auth_dir=auth_dir):
            st.session_state[_AUTH_FLAG] = True
            st.rerun()
        else:
            st.error("비밀번호가 일치하지 않습니다 — 다시 입력해 주세요.")
