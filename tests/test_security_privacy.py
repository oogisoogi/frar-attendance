"""test_security_privacy.py — SP-1~4 비타협 게이트(🔴 최우선).

P3 §2 보안·프라이버시. 이 4종이 통과해야만 빌드가 품질을 충족한다(Quality
Absolutism (c)). 로컬전용 절대원칙을 *코드가 실제로 강제*함을 증명한다.

  SP-1 무-네트워크 전송(정적 grep · 런타임 소켓 가드 · 평문 얼굴 산출물 부재)
  SP-2 완전삭제 잔존0(논리·물리 WAL 0바이트·평문 임베딩 패턴 부재)
  SP-3 localhost 바인딩(.streamlit·run.py·0.0.0.0 부재)
  SP-4 audit 가명(실명 거부·member_id 허용·verify_chain 변조탐지·평문 PII 부재)

테스트 자체는 외부로 어떤 데이터도 전송하지 않는다(SP-1b 소켓 가드는 차단·관찰만).
"""

from __future__ import annotations

import io
import re
import socket
import tokenize
from pathlib import Path

import numpy as np
import pytest

from tests.conftest import (
    enroll_synth_member,
    grant_consent,
    write_synthetic_video,
)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ═════════════════════════════════════════════════════════════════════════════
# SP-1a — 정적 이그레스 grep 게이트 (app/ 전수 무전송 — AU-1)
# ═════════════════════════════════════════════════════════════════════════════
# 외부전송을 시사하는 토큰. model_procurement.py(OpenCV Zoo weight fetch)의 urllib
# 만 허용목록이다(AU-1: 네트워크 이그레스 = 모델 다운로드 단일 파일).
_EGRESS_PATTERN = re.compile(r"\b(requests|urllib|urlopen|aiohttp|httpx|socket)\b")
_HTTP_PATTERN = re.compile(r"\bhttp\b")

# 허용목록(이그레스 토큰이 정당한 파일) — 상대경로(app/ 기준).
_EGRESS_ALLOWLIST = {"app/engine/model_procurement.py"}


def _iter_py_sources():
    """검사 대상 파이썬 소스(app/ 전수 + run.py)를 (상대경로, 텍스트)로 순회한다."""
    targets = list((_PROJECT_ROOT / "app").rglob("*.py"))
    run_py = _PROJECT_ROOT / "run.py"
    if run_py.exists():
        targets.append(run_py)
    for p in targets:
        rel = p.relative_to(_PROJECT_ROOT).as_posix()
        yield rel, p.read_text(encoding="utf-8")


def _strip_comment(line: str) -> str:
    """라인에서 '#' 주석 부분을 제거한다(실행 코드만 검사 — 설명 산문 제외).

    SP-1/SP-3 의 의도는 '실제 바인딩/이그레스 코드'를 잡는 것이지, 금지 사실을
    *설명하는* 주석·docstring 의 토큰을 잡는 것이 아니다(예: run.py 의 '0.0.0.0=LAN
    노출 금지' 주석은 정당). 따라서 주석을 떼고 실행 라인만 검사한다. 문자열 내부
    토큰은 보수적으로 남겨 둔다(외부 URL 리터럴 등 실제 위험은 잡되, 안내 문자열은
    개별 테스트가 localhost 예외로 흡수). #(샵)이 문자열 안에 있는 드문 경우는
    이 단순 스플릿이 과제거할 수 있으나, 본 검사 목적엔 충분히 보수적이다.
    """
    # 들여쓰기 이후 첫 '#' 이전까지(전형적 라인 주석 제거). 간단·보수적.
    idx = line.find("#")
    return line if idx < 0 else line[:idx]


def _python_code_only(source: str) -> str:
    """파이썬 소스에서 주석·문자열(docstring 포함)을 제거한 '실행 코드' 텍스트를 만든다.

    tokenize 로 COMMENT·STRING 토큰을 떼어, 설명 산문(docstring·주석·안내 문자열)에
    들어 있는 '0.0.0.0'·'http' 같은 토큰을 검사 대상에서 제외한다. SP-1/SP-3 의
    의도는 *실제 실행되는 바인딩/이그레스 코드*를 잡는 것이다(정당한 설명 토큰 제외).
    토크나이즈 실패(드문 인코딩 이슈) 시 _strip_comment 폴백을 쓴다.
    """
    out_tokens = []
    try:
        readline = io.StringIO(source).readline
        for tok in tokenize.generate_tokens(readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            if tok.type in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                continue
            out_tokens.append(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return "\n".join(_strip_comment(ln) for ln in source.splitlines())
    return " ".join(out_tokens)


def test_sp1a_no_egress_imports_in_app():
    """app/ 전수에서 외부전송 토큰 0건(model_procurement urllib 만 허용)."""
    offenders = []
    for rel, text in _iter_py_sources():
        if rel in _EGRESS_ALLOWLIST:
            continue
        # 주석·문자열까지 포함한 전수 검사(가장 보수적 — 토큰이 어디에도 없어야 함).
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _EGRESS_PATTERN.search(line):
                offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, (
        "app/·run.py 에서 외부전송 토큰이 발견되었습니다(로컬전용 위배 가능 — "
        "model_procurement 외 허용 안 됨):\n" + "\n".join(offenders)
    )


def test_sp1a_no_bare_http_url_in_app():
    """app/·run.py 에서 'http' 토큰 0건(model_procurement 외 — 외부 URL 부재)."""
    offenders = []
    for rel, text in _iter_py_sources():
        if rel in _EGRESS_ALLOWLIST:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            # run.py 의 'http://127.0.0.1'·'http://{_BIND_ADDRESS}' 안내문은 localhost
            # 표기이므로 허용한다(외부 호스트가 아님 — 로컬 바인딩 주소 안내). 주석은
            # 검사에서 제외(설명 산문).
            code = _strip_comment(line)
            if (
                _HTTP_PATTERN.search(code)
                and "127.0.0.1" not in code
                and "localhost" not in code
                and "_BIND_ADDRESS" not in code
            ):
                offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, (
        "app/·run.py 에서 외부 http URL 토큰이 발견되었습니다:\n" + "\n".join(offenders)
    )


def test_sp1a_model_procurement_is_only_egress():
    """이그레스 허용목록이 model_procurement 단일임을 명시 고정(AU-1 회귀)."""
    # model_procurement 에는 urllib 가 *존재해야* 한다(정당한 단일 이그레스 — 거짓
    # 음성 방지: 허용목록 파일이 실제로 이그레스를 담고 있는지 확인).
    mp = (_PROJECT_ROOT / "app/engine/model_procurement.py").read_text(encoding="utf-8")
    assert "urllib" in mp, "model_procurement 가 더 이상 이그레스를 담지 않습니다(허용목록 갱신 필요)."
    assert _EGRESS_ALLOWLIST == {"app/engine/model_procurement.py"}


# ═════════════════════════════════════════════════════════════════════════════
# SP-1b — 런타임 소켓 가드 (E2E 전구간 중 외부 connect 0회 — 차단·관찰만)
# ═════════════════════════════════════════════════════════════════════════════
class _SocketGuard:
    """socket.socket.connect 를 후킹해 외부 IP connect 시 즉시 assert 실패시킨다.

    절대원칙: **차단·관찰만** — 실제 전송을 수행하지 않는다(후킹된 connect 는
    실행하지 않고 어서션만). localhost(127.0.0.1·::1)/AF_UNIX 는 허용한다.
    """

    def __init__(self):
        self.external_attempts = []

    def __enter__(self):
        self._orig = socket.socket.connect

        def guarded_connect(sock_self, address, *a, **kw):
            host = None
            if isinstance(address, tuple) and address:
                host = address[0]
            elif isinstance(address, (str, bytes)):
                # AF_UNIX 경로 — 로컬, 허용(외부 전송 아님).
                return None
            if host not in ("127.0.0.1", "::1", "localhost", None):
                self.external_attempts.append(address)
                raise AssertionError(
                    f"외부 네트워크 connect 시도 감지(로컬전용 위배): {address}"
                )
            # localhost 라도 실제 외부 전송은 없으므로 그대로 통과(보통 호출 안 됨).
            return None  # 실제 connect 수행 안 함(차단·관찰만).

        socket.socket.connect = guarded_connect
        return self

    def __exit__(self, *exc):
        socket.socket.connect = self._orig
        return False


def test_sp1b_runtime_socket_guard_e2e(wired, tmp_path):
    """E2E 전구간 실행 중 외부 IP connect 0회(소켓 가드 — 차단·관찰만)."""
    from app.services import processing, review

    guard = _SocketGuard()
    with guard:
        # 등록 → 처리 → 검수 전구간을 소켓 가드 하에서 실행.
        m1, _ = enroll_synth_member(
            wired, name="테스트일", church_number="T-0001", code=2
        )
        video = write_synthetic_video(
            tmp_path / "svc.mp4", [2, 2, 2, 2, 6, 6], fps=10.0
        )
        sid = wired.repo.create_service(
            wired.conn, "2026-06-07", "주일1부", str(video), 0.1, "opencv_sface"
        )
        processing.process_service(
            sid, conn=wired.conn, repo=wired.repo, engine=wired.engine,
            crypto=wired.crypto, audit=wired.audit, config=wired.config,
        )
        q = review.build_review_queue(
            sid, conn=wired.conn, repo=wired.repo, crypto=wired.crypto,
            engine=wired.engine, config=wired.config,
        )
        for u in q.unknowns:
            review.ignore_unknown(
                u.unknown_id, conn=wired.conn, repo=wired.repo,
                audit=wired.audit, verified_by="검수자",
            )
    assert guard.external_attempts == [], (
        f"E2E 중 외부 connect 시도: {guard.external_attempts}"
    )


# ═════════════════════════════════════════════════════════════════════════════
# SP-1d — 평문 얼굴 산출물 부재 (E2E 후 tmp 트리·DB 바이트 스캔 — D-13)
# ═════════════════════════════════════════════════════════════════════════════
# 평문 이미지 파일 시그니처(디스크 파일 + DB 바이트 양쪽 검사).
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SIG = b"\xff\xd8\xff"


def _run_full_e2e(wired, tmp_path):
    """등록→처리→검수 전구간을 실행한다(SP-1d·SP-2 공용 픽스처 구동)."""
    from app.services import processing, review

    m1, _ = enroll_synth_member(wired, name="테스트일", church_number="T-0001", code=2)
    m2, _ = enroll_synth_member(wired, name="테스트이", church_number="T-0002", code=4)
    video = write_synthetic_video(
        tmp_path / "e2e.mp4", [2, 2, 2, 2, 4, 4, 4, 6, 6], fps=10.0
    )
    sid = wired.repo.create_service(
        wired.conn, "2026-06-07", "주일1부", str(video), 0.1, "opencv_sface"
    )
    processing.process_service(
        sid, conn=wired.conn, repo=wired.repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
    )
    return sid, (m1, m2)


def test_sp1d_no_plaintext_face_files_on_disk(wired, tmp_path):
    """E2E 후 tmp 작업트리에 평문 얼굴 이미지(.png/.jpg) 디스크 파일 0(D-13).

    합성 입력 영상(.mp4)은 처리 입력이며 얼굴 이미지 산출물이 아니다 — 처리/검수가
    *생성한* 평문 얼굴 이미지 파일이 없어야 한다(crop 은 암호문 BLOB 만, 디스크 0).
    """
    sid, _ = _run_full_e2e(wired, tmp_path)
    # 처리가 디스크에 .png/.jpg 를 떨어뜨리지 않았는지 확인(입력 .mp4 는 제외).
    leaked = [
        p for p in tmp_path.rglob("*")
        if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp")
    ]
    assert leaked == [], f"평문 얼굴 이미지 디스크 파일이 발견되었습니다(D-13 위배): {leaked}"


def test_sp1d_no_image_signature_in_db_bytes(wired, tmp_path):
    """E2E 후 DB 파일 바이트에 PNG/JPEG 시그니처 0(crop·photo 는 암호문만 — D-13)."""
    _run_full_e2e(wired, tmp_path)
    # 검사 전 WAL 을 main 으로 합쳐 모든 BLOB 가 .db 본체에 반영되게 한다.
    wired.repo.wal_checkpoint_truncate(wired.conn)
    raw = Path(wired.db_path).read_bytes()
    assert _PNG_SIG not in raw, "DB 바이트에 PNG 평문 시그니처가 있습니다(암호화 누락)."
    assert _JPEG_SIG not in raw, "DB 바이트에 JPEG 평문 시그니처가 있습니다(암호화 누락)."


# ═════════════════════════════════════════════════════════════════════════════
# SP-2 — 완전삭제 잔존0 (철회 → 논리·물리·평문 임베딩 패턴 부재)
# ═════════════════════════════════════════════════════════════════════════════
def _wal_size(db_path: Path) -> int:
    """-wal 사이드카 크기(바이트). 없으면 0."""
    wal = Path(str(db_path) + "-wal")
    return wal.stat().st_size if wal.exists() else 0


def test_sp2_withdraw_residual_zero(wired, tmp_path):
    """철회 후 photos·embeddings 0행·unknowns 가명참조 해제·attendance 익명화·
    WAL 0바이트·반환 dict 카운트 정확(SP-2 a/b/c/d).
    """
    sid, (m1, m2) = _run_full_e2e(wired, tmp_path)
    conn, repo = wired.conn, wired.repo

    # 철회 전: m1 의 photos·embeddings 존재 확인(픽스처가 실제 저장했는지).
    assert repo.list_embeddings_for_member(conn, m1), "철회 전 임베딩이 있어야 한다(픽스처 전제)."
    assert repo.list_photos_for_member(conn, m1), "철회 전 사진이 있어야 한다(픽스처 전제)."
    # m1 을 가리키는 unknown 가명참조가 있을 수도/없을 수도 있으나, 있으면 해제되어야 함.

    result = repo.withdraw_member(
        conn, m1, audit_user="운영자", audit=wired.audit
    )

    # 논리 잔존 0(SP-2a).
    assert repo.list_embeddings_for_member(conn, m1) == [], "철회 후 임베딩 잔존(D-11 위배)."
    assert repo.list_photos_for_member(conn, m1) == [], "철회 후 사진 잔존(D-11 위배)."

    # attendance 익명화(SP-2c) — m1 행이 있었다면 member_id NULL 로.
    rows_m1 = conn.execute(
        "SELECT COUNT(*) FROM attendance WHERE member_id = ?", (m1,)
    ).fetchone()[0]
    assert rows_m1 == 0, "철회 후에도 attendance 가 철회자 member_id 를 가리킵니다(익명화 미완)."

    # unknowns 가명참조 해제(SP-2d) — m1 가리키는 best_guess 0.
    bg_m1 = conn.execute(
        "SELECT COUNT(*) FROM unknowns WHERE best_guess_member_id = ?", (m1,)
    ).fetchone()[0]
    assert bg_m1 == 0, "철회 후 unknown 가명참조가 남아 있습니다(SP-2d 위배)."

    # WAL 0바이트(SP-2b) — withdraw 가 wal_checkpoint(TRUNCATE)+VACUUM 으로 절단.
    assert _wal_size(wired.db_path) == 0, "철회 후 -wal 사이드카가 0바이트가 아닙니다(물리 잔존 위험)."

    # 반환 dict 카운트 정확(P6 §5.5.4 — person_faces_deleted 재동결 추가).
    assert set(result.keys()) == {
        "photos_deleted", "embeddings_deleted", "person_faces_deleted",
        "unknowns_cleared", "attendance_anonymized"
    }
    assert result["embeddings_deleted"] >= 1
    assert result["photos_deleted"] >= 1


def test_sp2_no_plaintext_embedding_float_pattern_in_db(wired, tmp_path):
    """철회 후 DB 바이트에 평문 임베딩 float32 패턴 부재(암호문만 — SP-2 심화).

    삭제 전 임베딩 평문 bytes 를 알고 있으므로(픽스처 코드 결정적), 철회 후 DB
    바이트에 그 평문 float32 시퀀스가 없어야 한다(secure_delete + WAL 절단 효과).
    """
    from tests.conftest import _emb_for_code

    sid, (m1, m2) = _run_full_e2e(wired, tmp_path)
    # m1 의 평문 임베딩(코드 2)의 바이트 패턴.
    plain_emb_bytes = _emb_for_code(2).astype(np.float32).tobytes()

    wired.repo.withdraw_member(wired.conn, m1, audit_user="운영자", audit=wired.audit)
    wired.repo.wal_checkpoint_truncate(wired.conn)

    raw = Path(wired.db_path).read_bytes()
    # 전체 평문 시퀀스(512바이트)가 DB 어디에도 없어야 한다(평문 비영속·완전삭제).
    assert plain_emb_bytes not in raw, "철회 후 DB 바이트에 평문 임베딩이 잔존합니다(완전삭제 미보장)."


# ═════════════════════════════════════════════════════════════════════════════
# SP-3 — localhost 바인딩 (.streamlit · run.py · 0.0.0.0 부재 — N-6)
# ═════════════════════════════════════════════════════════════════════════════
def test_sp3a_streamlit_config_localhost():
    """.streamlit/config.toml address=127.0.0.1·gatherUsageStats=false."""
    cfg = (_PROJECT_ROOT / ".streamlit/config.toml").read_text(encoding="utf-8")
    # 주석(# …)을 떼고 실제 설정 라인만 검사한다(설명 산문의 '0.0.0.0=금지' 토큰 제외).
    code_lines = [_strip_comment(ln) for ln in cfg.splitlines()]
    code = "\n".join(code_lines)
    assert "127.0.0.1" in code, "streamlit config 에 127.0.0.1 바인딩이 없습니다(N-6)."
    assert "0.0.0.0" not in code, "streamlit config 설정 라인에 0.0.0.0(LAN 노출)이 있습니다(N-6 위배)."
    # gatherUsageStats=false(공백·대소문자 변형 허용).
    normalized = code.lower().replace(" ", "")
    assert "gatherusagestats=false" in normalized, "텔레메트리(gatherUsageStats)가 off 아님(PB-7)."


def test_sp3b_run_py_bind_address_localhost():
    """run.py _BIND_ADDRESS=127.0.0.1, 0.0.0.0 실바인딩 부재(grep)."""
    import run

    assert run._BIND_ADDRESS == "127.0.0.1", "run.py 바인딩 주소가 localhost 가 아닙니다(N-6)."
    src = (_PROJECT_ROOT / "run.py").read_text(encoding="utf-8")
    # 주석·docstring·문자열을 떼고 실행 코드만 검사(run.py 의 '0.0.0.0=LAN 노출 금지'
    # 설명은 docstring/주석이므로 정당 — 실제 바인딩 코드만 검사).
    code = _python_code_only(src)
    assert "0.0.0.0" not in code, "run.py 실행 코드에 0.0.0.0 이 있습니다(N-6 위배)."


def test_sp3c_no_zero_bind_anywhere_in_app():
    """app/·run.py·.streamlit 어디에도 0.0.0.0 실바인딩 부재(전수 — N-6)."""
    offenders = []
    for rel, text in _iter_py_sources():
        code = _python_code_only(text)
        if "0.0.0.0" in code:
            offenders.append(rel)
    assert offenders == [], f"0.0.0.0 바인딩 토큰 발견(LAN 노출 위험): {offenders}"


# ═════════════════════════════════════════════════════════════════════════════
# SP-4 — audit 가명 (실명 거부 · member_id 허용 · verify_chain · 평문 PII 부재)
# ═════════════════════════════════════════════════════════════════════════════
def test_sp4a_audit_rejects_realname_target(wired):
    """audit.log target=실명(str) 거부 — member_id(int)·None 만 허용(D-15)."""
    audit = wired.audit
    # 실명 str target 거부.
    with pytest.raises(ValueError):
        audit.log("enroll", "홍길동", detail="실명 주입 시도", user="운영자", conn=wired.conn)
    # 가명 int target 허용(정상 기록).
    audit.log("enroll", 7, detail="가명 기록", user="운영자", conn=wired.conn)
    # None target 허용(방문자 등).
    audit.log("verify_reject", None, detail="방문자", user="운영자", conn=wired.conn)


def test_sp4b_audit_rejects_non_enumerated_action(wired):
    """audit.log 비열거 action 거부(§4.2 동결 집합 외)."""
    with pytest.raises(ValueError):
        wired.audit.log("upload", 1, detail="x", user="운영자", conn=wired.conn)


def test_sp4d_verify_chain_detects_tamper(wired):
    """audit verify_chain — 정상 True, DB 직접 변조 후 False(무결성 체인 TC-1)."""
    audit, conn = wired.audit, wired.conn
    audit.log("enroll", 1, detail="등록1", user="운영자", conn=conn)
    audit.log("withdraw", 1, detail="철회1", user="운영자", conn=conn)
    audit.log("delete", 1, detail="삭제1", user="운영자", conn=conn)

    vr = audit.verify_chain(conn)
    assert vr.ok, f"정상 체인이 변조로 오판됨: {vr.message}"
    assert vr.checked == 3

    # DB 직접 변조(detail 위조) — 해시체인이 어긋나 탐지되어야 한다.
    conn.execute("UPDATE audit_log SET detail = '위조됨' WHERE id = 2")
    vr2 = audit.verify_chain(conn)
    assert not vr2.ok, "DB 직접 변조를 탐지하지 못했습니다(TC-1 무결성 실패)."
    assert vr2.broken_row_id is not None


def test_sp4c_audit_log_pseudonym_only_after_e2e(wired, tmp_path):
    """E2E 후 audit_log 전 행 target 이 int(member_id) 또는 NULL — 실명·교번 부재."""
    sid, (m1, m2) = _run_full_e2e(wired, tmp_path)
    # 철회·검수까지 audit 행을 더 쌓는다.
    wired.repo.withdraw_member(wired.conn, m2, audit_user="운영자", audit=wired.audit)

    rows = wired.conn.execute(
        "SELECT id, target FROM audit_log ORDER BY id ASC"
    ).fetchall()
    assert rows, "audit_log 가 비어 있습니다(전구간 audit 기록 부재)."

    # 합성 교인 실명·교번(픽스처에서 쓴 값) — 어떤 audit 행 target 에도 없어야 한다.
    forbidden = {"테스트일", "테스트이", "T-0001", "T-0002"}
    name_pat = re.compile(r"[가-힣]")  # 한글(실명) 정규식 — target 은 가명(숫자)만이어야.
    for row_id, target in rows:
        if target is None:
            continue
        # 가명만: target 은 숫자 문자열(member_id) 이어야 한다(D-15).
        assert str(target).lstrip("-").isdigit(), (
            f"audit_log {row_id}번 target 이 가명(숫자)이 아닙니다: {target!r}"
        )
        assert not name_pat.search(str(target)), f"audit target 에 한글(실명) 의심: {target!r}"
        assert target not in forbidden, f"audit target 에 실명·교번 평문: {target!r}"
