"""가명 감사 로그 + 해시체인 무결성 (D-15 / TC-1 — P2 §4 동결 스펙 구현).

왜 이렇게 하는가:
  모든 민감 동작(등록·철회·삭제·검수·내보내기·키관리·자동파기)을 **가명
  (member_id)** 으로 audit_log 에 남긴다(D-15 — 실명·교번 등 직접식별자 금지). 또한
  DB 를 직접 수정해 기록을 위·변조하거나 삭제하는 공격을 탐지하기 위해, 매 행에
  HMAC-SHA256 해시체인을 건다(TC-1 — append-only 변조 탐지).

해시체인(P2 §4.3 — 동결):
    row_hash = HMAC-SHA256(integrity_key,
                           prev_hash || action || target || detail || timestamp)
  prev_hash = 직전 행의 row_hash. 한 행이라도 바뀌면 이후 모든 row_hash 가
  어긋나므로 변조·삭제가 드러난다.

직렬화·원자성(P2 §4.3 A3 / ADV-2):
  prev_hash 읽기 + row_hash 계산 + INSERT 를 단일 트랜잭션에서 원자 수행한다.
  동시에 두 호출자가 append 하면 같은 prev_hash 를 읽어 체인이 분기(fork)되므로,
  BEGIN IMMEDIATE(write-lock 선점) + busy_timeout 대기로 직렬화한다.
  **fcntl 금지(Windows 호환)** — 파일락 비의존, SQLite write-lock 으로만 직렬화.

트랜잭션 합류(ADV-2 — 의무):
  호출자가 진행 중인 BEGIN IMMEDIATE 트랜잭션(conn)을 넘기면 audit append 는 그
  트랜잭션에 **합류**해 함께 커밋/롤백된다(원자 withdraw/enroll/회전 정합). conn
  이 없을 때만 log() 가 자체 BEGIN IMMEDIATE 로 원자 append 한다. 이중 커밋 금지.

무결성 키는 crypto.KeyManager 가 관리한다(B3). Audit 는 생성자에서 KeyManager 를
받아 integrity_key 를 가져온다(순환 import 회피 — audit 가 crypto 에 의존).
"""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from dataclasses import dataclass
from datetime import datetime

import config

# ── action 열거 (P2 §4.2 — 동결) ──────────────────────────────────────────
# 신규 action 추가는 계약(§4.2 표) 갱신을 동반한다(여기 임의 추가 금지).
ACTIONS = frozenset({
    "enroll", "withdraw", "delete", "reaffirm",   # 등록·교인
    "verify", "verify_reject",                    # 검수·출석
    "export", "photo_export",                     # 내보내기
    "key_generated", "key_backed_up",             # 키 관리(D-12)
    "key_rotated", "key_recovered",
    "unknown_purge", "video_purge",               # 자동파기
    # ── Phase II: 잠정 인물 라이프사이클(P6 §5.6 — 8종) ──────────────────────
    # 가명 원칙 불변(D-15): target=가명(member_id)·실명·교번 등 직접식별자 detail 금지.
    "person_create",   # 처리 회차 잠정 인물 창설(회차 요약 1행 — target=None)
    "person_name",     # 이름 부여(실명 detail 미기록)
    "person_consent",  # notified/consented 동의 상태 전이(detail=구→신 state)
    "person_merge",    # 병합(target=into 가명, detail=from id + status 충돌)
    "person_split",    # 분리(target=원 인물 가명, detail=새 인물 id)
    "person_optout",   # 본인 거부 전체 완전삭제(target=가명)
    "person_purge",    # prod 상한 생체 파기(휴면 전환)·고아 정리
    "person_promote",  # 정식 전환(detail=consent_id·이관 건수만 — 교번 금지)
    "person_rep_update",  # D-19: 대표 사진 개선(crop만 — 벡터 불변. detail=품질 구→신)
    "person_template_add",  # C안: 다지점 템플릿 추가(ADD-only 신규 vector — 기존 불변. detail=추가 수)
    "person_classify",  # R3: 잠정 인물 분류(기신자/새신자/방문자 — 행정 라벨. detail=분류값)
    "blind_audit",     # CCP-2: auto 무작위 재검수 판정(detail=pass|fail·service — 거짓양성률 측정)
    "reclassify",      # CCP-1 소급: 창설-auto→pending 정책 재분류(회차 요약 target=None·detail=건수)
    # ── v6(출석부 정책 대개편 2026-06-15): 수동 출석 추가·취소(④⑤⑥⑦·D3·D4) ──
    "attendance_add_manual",     # 수동 출석 추가(target=가명·detail=출처 source. 미등록=롤백, A팀 M-1)
    "attendance_remove_manual",  # 수동 출석 취소(오입력 정정·target=가명, A팀 H-1)
})

# HMAC 직렬화 필드 구분자 — 필드 경계 모호성(예: "ab"+"c" vs "a"+"bc")을 막는다.
# 가명/코드만 들어오므로 평문에 등장하지 않는 단위 구분 문자(U+001F)를 쓴다.
_SEP = "\x1f"


@dataclass
class VerifyResult:
    """체인 검증 결과(verify_chain 반환).

    Attributes:
        ok: 무결성 정상 여부.
        message: 사람이 읽는 한국어 결과 메시지(친절한 톤).
        broken_row_id: 처음 어긋난 audit_log 행 id(정상이면 None).
        checked: 검사한 행 수.
    """

    ok: bool
    message: str
    broken_row_id: int | None = None
    checked: int = 0

    def __bool__(self) -> bool:
        # `if verify_chain(conn):` 형태(bool 호환)를 만족시킨다(§4.4).
        return self.ok


def _normalize(value) -> str:
    """HMAC 입력 필드를 결정적 문자열로 정규화한다.

    None → 빈 문자열, int → 10진 문자열, str → 그대로. 동일 입력이 항상 동일
    바이트열을 만들어야 체인 재계산이 결정적이다(§4.3).
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        # bool 은 int 의 하위형이라 먼저 거른다(True/False 가 1/0 으로 새지 않게).
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    return str(value)


def _compute_row_hash(
    integrity_key: bytes,
    prev_hash: str | None,
    action: str,
    target: int | None,
    detail: str | None,
    timestamp: str,
) -> str:
    """row_hash = HMAC-SHA256(integrity_key, prev_hash||action||target||detail||timestamp).

    필드는 _SEP 구분자로 결합해 경계 모호성을 제거한다(결정적).
    """
    msg = _SEP.join((
        _normalize(prev_hash),
        _normalize(action),
        _normalize(target),
        _normalize(detail),
        _normalize(timestamp),
    )).encode("utf-8")
    return hmac.new(integrity_key, msg, hashlib.sha256).hexdigest()


class Audit:
    """감사 로그 기록기 — 가명 검증 + 해시체인 무결성(P2 §4).

    무결성 키는 생성자에서 받은 KeyManager(crypto.py)로부터 가져온다(B3). 키가
    분실되면 verify_chain 이 예외 대신 친절한 한국어 경고 결과를 노출한다.
    """

    def __init__(self, key_manager) -> None:
        """Args: key_manager: crypto.KeyManager — integrity_key 조회 위임."""
        self._km = key_manager

    # ── 기록 (P2 §4.1 시그니처) ───────────────────────────────────────────
    def log(
        self,
        action: str,
        target: int | None,
        detail: str | None = None,
        user: str | None = None,
        *,
        conn: sqlite3.Connection | None = None,
        timestamp: str | None = None,
    ) -> None:
        """감사 로그 1행을 append 한다(해시체인 연결).

        Args:
            action: §4.2 열거 중 하나(검증). 외 값은 거부.
            target: 가명(member_id: int) 또는 None 만 허용. str 등 직접식별자 거부(D-15).
            detail: 비식별 보조정보(평문 PII 금지 — 운영규율).
            user: 조작 주체(운영자 역할/세션 — 실명 아님).
            conn: 진행 중 BEGIN IMMEDIATE 트랜잭션. 주면 합류(독립 커밋 안 함),
                없으면 자체 연결로 원자 append.
            timestamp: ISO8601 주입(테스트·재현용). 기본은 현재시각.

        Raises:
            ValueError: action 미허용 또는 target 이 가명(int)·None 이 아닐 때.
        """
        # ── target 가명 검증(D-15) — 실명·교번 등 str 직접식별자 거부 ──────
        if target is not None:
            if isinstance(target, bool) or not isinstance(target, int):
                raise ValueError(
                    "감사 로그 대상(target)은 가명 번호(member_id) 또는 없음(None)만 "
                    "허용됩니다 — 실명·교번 등 직접 식별자는 기록할 수 없습니다(D-15)."
                )

        # ── action 열거 검증 ──────────────────────────────────────────────
        if action not in ACTIONS:
            raise ValueError(
                f"허용되지 않은 감사 동작입니다: '{action}'. "
                f"허용된 동작만 기록할 수 있습니다(계약 §4.2)."
            )

        ts = timestamp if timestamp is not None else datetime.now().isoformat()
        integrity_key = self._km.get_integrity_key()  # 부재 시 여기서 친절한 예외.

        if conn is not None:
            # ── 합류(ADV-2): 호출자 트랜잭션 안에서 직렬화. 독립 커밋 안 함 ──
            self._append_locked(conn, action, target, detail, user, ts, integrity_key)
        else:
            # ── 자체 원자 append: 자체 연결 + BEGIN IMMEDIATE ──────────────
            own = self._open_conn()
            try:
                own.execute("BEGIN IMMEDIATE")
                self._append_locked(
                    own, action, target, detail, user, ts, integrity_key
                )
                own.execute("COMMIT")
            except Exception:
                own.execute("ROLLBACK")
                raise
            finally:
                own.close()

    def _append_locked(
        self,
        conn: sqlite3.Connection,
        action: str,
        target: int | None,
        detail: str | None,
        user: str | None,
        ts: str,
        integrity_key: bytes,
    ) -> None:
        """prev_hash 읽기 + row_hash 계산 + INSERT(직렬화 구간 — A3).

        호출자가 이미 write-lock 을 쥐고 있다고 가정한다(합류 시 호출자 BEGIN
        IMMEDIATE, 자체 append 시 log() 가 BEGIN IMMEDIATE 선점). 따라서 prev_hash
        읽기와 INSERT 사이에 다른 writer 가 끼어들 수 없다(체인 분기 차단).
        """
        cur = conn.execute(
            "SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1"
        )
        row = cur.fetchone()
        prev_hash = row[0] if row is not None else None  # 최초 행이면 None.

        row_hash = _compute_row_hash(
            integrity_key, prev_hash, action, target, detail, ts
        )
        conn.execute(
            "INSERT INTO audit_log "
            "(user, action, target, detail, timestamp, prev_hash, row_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user, action, _normalize(target) or None, detail, ts, prev_hash, row_hash),
        )

    @staticmethod
    def _open_conn() -> sqlite3.Connection:
        """자체 append 용 연결을 연다(busy_timeout 적용 — 직렬 대기 보장).

        I4 연결 팩토리 미완성이므로 여기서 최소 PRAGMA(busy_timeout)만 적용한다.
        직렬화는 BEGIN IMMEDIATE + busy_timeout 으로 달성한다(fcntl 금지).
        """
        conn = sqlite3.connect(str(config.DB_PATH), isolation_level=None)
        conn.execute(f"PRAGMA busy_timeout = {int(config.BUSY_TIMEOUT_MS)}")
        return conn

    # ── 검증 (P2 §4.3/§4.4) ───────────────────────────────────────────────
    def verify_chain(self, conn: sqlite3.Connection) -> VerifyResult:
        """전체 해시체인을 재계산해 무결성을 검증한다(TC-1 회귀).

        integrity_key 부재(분실) 시 예외가 아니라 친절한 한국어 경고 결과로 노출한다
        (B3). 어긋난 첫 행을 broken_row_id 로 보고한다.
        """
        try:
            integrity_key = self._km.get_integrity_key()
        except FileNotFoundError:
            return VerifyResult(
                ok=False,
                message=(
                    "무결성 키 분실로 감사 로그 무결성을 검증할 수 없습니다 — "
                    "이후 기록은 새 키로 정상 보호됩니다(키 백업에서 복구하면 과거 "
                    "기록도 다시 검증할 수 있습니다)."
                ),
                broken_row_id=None,
                checked=0,
            )

        cur = conn.execute(
            "SELECT id, action, target, detail, timestamp, prev_hash, row_hash "
            "FROM audit_log ORDER BY id ASC"
        )
        expected_prev: str | None = None
        checked = 0
        for row_id, action, target, detail, timestamp, prev_hash, row_hash in cur:
            checked += 1
            # 체인 연결 검사: 저장된 prev_hash 가 직전 행 row_hash 와 일치하는가.
            if prev_hash != expected_prev:
                return VerifyResult(
                    ok=False,
                    message=(
                        f"감사 로그 {row_id}번 행의 연결고리(prev_hash)가 직전 행과 "
                        "일치하지 않습니다 — 중간 행이 삭제·변조되었을 수 있습니다."
                    ),
                    broken_row_id=row_id,
                    checked=checked,
                )
            # target 은 DB 에 문자열로 저장되므로(_normalize) 그대로 재계산 입력.
            recomputed = _compute_row_hash(
                integrity_key, prev_hash, action, target, detail, timestamp
            )
            if not hmac.compare_digest(recomputed, row_hash or ""):
                return VerifyResult(
                    ok=False,
                    message=(
                        f"감사 로그 {row_id}번 행의 무결성 해시가 일치하지 않습니다 "
                        "— 내용이 변조되었을 수 있습니다."
                    ),
                    broken_row_id=row_id,
                    checked=checked,
                )
            expected_prev = row_hash

        return VerifyResult(
            ok=True,
            message=f"감사 로그 무결성 정상({checked}건 검증).",
            broken_row_id=None,
            checked=checked,
        )
