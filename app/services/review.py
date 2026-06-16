"""review.py — 검수 큐 + 검수 액션(확정·부정·회수·무시) (I6, 운영 모듈).

이 모듈은 frar 의 "자동 + 사람 검수 하이브리드" 중 **사람 검수 절반**이다. 교역자가
검수대기(pending) 출석과 미동의(unknown)를 빠르게 확정/부정/회수/무시할 수 있도록
검수 큐(`build_review_queue`)와 4개의 검수 액션을 제공한다.

설계 경계(중요 — 이 모듈이 *직접* 하지 않는 것):
  · DB 접근은 **repo**(app.db.repository 함수형)로만 한다(SQL 단일 경계 — I4).
    예외: [D3] 회수/무시 시 미동의 crop 즉시 완전파기는 repository 에 unknown 행
    삭제 헬퍼가 없어(또 repository 수정은 금지) review 내부에서 conn 으로 직접
    `DELETE FROM unknowns WHERE id=?`(파라미터 바인딩 — 인젝션 0) 후
    `wal_checkpoint_truncate` 를 호출한다(평문 crop 잔존 제거).
  · 암복호는 **crypto**(Crypto)로만 한다(키는 모른다 — D-12 키-DB 분리).
  · 얼굴 검출·비교는 **FaceEngine 추상화**(engine.compare)와 matching.match_gallery
    로만 한다(엔진 내부 가정 0 — 절대원칙 6, 엔진 교체 2일).
  · **검수에서 직접 갤러리 오염 금지(R-1)**: unknown 을 신규 교인으로 *등록*하는
    것은 검수 서비스의 책임이 아니다 — I7 enrollment 경로로 분기한다(검수 액션은
    갤러리에 임베딩을 추가하지 않는다). 회수(resolve_unknown_as_member)는 unknown 을
    *기존* 교인의 출석으로 귀속할 뿐 갤러리에 임베딩을 더하지 않는다.

D-13 얼굴 crop 평문 비영속(절대원칙 5):
  unknown 의 crop 평문(복호 PNG bytes)은 **표시 시점에만** ReviewItem/UnknownItem
  의 `crop_png` 에 담긴다. 이 값은 UI 가 화면에 그린 뒤 폐기 대상이다 — ReviewQueue
  를 디스크에 영속하거나 외부로 전송하지 않는다(평문 crop 디스크 저장·외부전송 0).
  회수/무시 시 미동의 crop 은 [D3]에 따라 즉시 완전파기(DELETE + WAL 절단)된다.

conn 주입(계약 §7.2 구체화):
  §7.2 시그니처는 repo 주입형이나, repository(I4)가 **함수형**(첫 인자 conn)이므로
  conn 이 필수다. processing.py(I5)와 동일하게 conn 을 키워드 주입받아 repo·audit
  호출에 일관 사용한다(연결 일관성). audit 합류(ADV-2)도 같은 conn 으로 한다.

검수완료 술어 연동([ADV-3/RV-3]):
  모든 액션 끝에서 `mark_service_review_done(conn, service_id, now)` 를 호출한다.
  이 repository 함수가 술어(pending attendance 0 AND resolved=0 unknown 0)를 직접
  검사해 충족 시에만 review_done_at 을 기록한다(미충족이면 no-op). 미검수 unknown
  이 잔존하는 동안에는 review_done 미판정 → 영상파기 금지(원천 증거 보존 — D-14).

로컬 전용(절대원칙 1): 네트워크 호출 0. 얼굴/임베딩 외부 전송 0.
GPU 비의존(절대원칙 2): CPU 동작(엔진 보장). 신규 의존성 0(numpy·표준만).
Mac+Win(절대원칙 3·4): pathlib·표준만, 경로 하드코딩 0, fcntl 0(직렬화는 SQLite
  write-lock — BEGIN IMMEDIATE).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import config


# ═════════════════════════════════════════════════════════════════════════════
# 검수 큐 자료구조 (§7.2 [E2] frozen dataclass 동결 — 필드·타입 변경은 계약 변경)
# ═════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class ReviewItem:
    """검수대기(pending) 출석 1건(불변 — §7.2 [E2] 동결).

    attendance 행(status='pending')에서 채운다. pending 출석은 자동 종합판정이
    검수밴드에 든 *기존 교인* 후보이므로 crop 표시가 필요 없다 — crop_png 는 항상
    None 이다(crop 표시는 미동의 unknown 만, 아래 UnknownItem).
    """

    member_id: int
    max_score: float
    avg_score: float
    detection_count: int
    first_seen_sec: float
    last_seen_sec: float
    crop_png: bytes | None  # pending 출석엔 crop 없음 → 항상 None(crop 표시는 unknown 만)


@dataclass(frozen=True)
class Candidate:
    """미동의 unknown 의 후보 교인 1명(갤러리 재비교 결과, 불변 — §7.2 [E2] 동결).

    score 는 §7.2 재계산(R-3 — best_guess 불신)으로 산출한 갤러리 재비교 코사인이다.
    top_candidates 는 내림차순·[C1] 동점 member_id 오름차순으로 정렬된다(정렬은
    match_gallery 의 ranked 가 보장).
    """

    member_id: int
    score: float  # 갤러리 재비교 코사인(§7.2 재계산), 내림차순·[C1] 동점 member_id 오름차순


@dataclass(frozen=True)
class UnknownItem:
    """미동의(미매칭) 검출 1건의 검수 항목(불변 — §7.2 [E2] 동결).

    **D-13 평문 비영속**: crop_png 는 복호 평문 PNG 로, **표시 시점에만** 채워지고
    표시 후 폐기 대상이다(ReviewQueue 영속·외부전송 금지). top_candidates 는 R-3
    재계산(best_guess 불신) 상위 3명(길이 ≤ 3)이다.
    """

    unknown_id: int
    service_id: int
    seen_sec: float
    top_candidates: tuple[Candidate, ...]  # 상위 3명(R-3 재계산), 길이 ≤ 3
    crop_png: bytes | None  # 복호 PNG(표시 시점에만, 표시 후 폐기 — D-13 평문 비영속)


@dataclass(frozen=True)
class ReviewQueue:
    """검수 큐 — 검수대기 출석 + 미동의 검출(불변 — §7.2 [E2] 동결).

    **D-13**: unknowns 의 crop_png 는 복호 평문(표시 직전 채움)이므로, 이 큐 객체를
    디스크에 영속하거나 외부로 전송하지 말 것 — UI 표시 후 폐기한다.
    """

    pending: list[ReviewItem]
    unknowns: list[UnknownItem]


# ═════════════════════════════════════════════════════════════════════════════
# 내부 헬퍼
# ═════════════════════════════════════════════════════════════════════════════
def _now_iso() -> str:
    """현재 시각 ISO8601 문자열(검수시각·expires 조기화 기준)."""
    return datetime.now().isoformat()


def _load_gallery_decrypted(conn, *, repo, crypto, engine_id, as_of):
    """갤러리를 1회 복호해 메모리 numpy dict 로 반환한다({member_id: [emb...]}).

    [D2] active+미만료 동의 필터는 load_gallery_enc 가 적용한다(철회·만료자 격리).
    회차(큐 빌드) 1회 로드 권장 — 매 unknown 마다 재로드/재복호하지 않는다(TD §7).

    Args:
        engine_id: 갤러리 임베딩 엔진 식별자(다른 엔진 임베딩 격리).
        as_of: 큐 빌드 시점 ISO8601(스냅샷 일관성·만료 필터 기준).

    Returns:
        {member_id: [복호 임베딩(np.ndarray)...]}. 빈 갤러리면 빈 dict.
    """
    gallery_enc = repo.load_gallery_enc(conn, engine_id, as_of=as_of)
    gallery: dict[int, list] = {}
    for member_id, enc_list in gallery_enc.items():
        vecs = [crypto.decrypt_embedding(blob) for blob in enc_list]
        if vecs:
            gallery[member_id] = vecs
    return gallery


# ═════════════════════════════════════════════════════════════════════════════
# build_review_queue — 검수 큐 구성 (§7.2 동결)
# ═════════════════════════════════════════════════════════════════════════════
def build_review_queue(
    service_id: int,
    *,
    conn,
    repo,
    crypto,
    engine,
    config=config,
) -> ReviewQueue:
    """검수 큐를 구성해 반환한다 — 검수대기 출석 + 미동의 검출(§7.2 동결).

    [conn 주입 — 계약 §7.2 구체화]:
      §7.2 시그니처는 `build_review_queue(service_id, *, repo, crypto, engine,
      config)` 이나, repository(I4)가 함수형(첫 인자 conn)이라 conn 이 필수다.
      processing.py(I5)와 동일하게 conn 을 키워드 주입받는다(연결 일관성).

    구성(§7.2 동결):
      · pending: list_attendance(status='pending') → 각 행을 ReviewItem 으로.
        pending 은 *기존 교인* 검수밴드 후보이므로 crop 표시 불필요 → crop_png=None.
      · unknowns: list_unknowns(resolved=0) → 각 unknown 에 대해 —
          - 후보 상위 3명 재계산(R-3·best_guess 불신): embedding_enc 복호 → 갤러리
            (회차 1회 로드·복호한 메모리 numpy) → match_gallery 재비교 → ranked 상위
            3명을 Candidate 로([C1] tie-break 은 match_gallery 보장).
          - crop_png: crop_enc 를 crypto.decrypt_image 로 복호한 평문 PNG(표시 시점).
            **D-13**: 이 평문은 표시 후 폐기 대상 — 큐 영속·외부전송 금지.
          - embedding_enc/crop_enc 가 None 이면 후보/crop 없이(빈 튜플/None) 구성.

    Args:
        service_id: 검수 대상 예배 id.
        conn: init_db.connect() 연결(isolation_level=None autocommit). repo 공유.
        repo: app.db.repository 모듈(함수형 — 첫 인자 conn).
        crypto: security.crypto.Crypto — unknown 임베딩·crop 복호.
        engine: FaceEngine(OpenCVEngine) — compare(후보 재계산).
        config: 임계·정책 상수 모듈(기본 config — 테스트 주입 가능).

    Returns:
        ReviewQueue(pending·unknowns). **D-13**: unknowns 의 crop_png 는 복호 평문 —
        반환 후 UI 표시 시점에만 사용하고 표시 후 폐기한다(큐 영속·외부전송 금지).

    Raises:
        ValueError: service 부재(친절한 한국어).
    """
    from app.engine.matching import match_gallery

    service = repo.get_service(conn, service_id)
    if service is None:
        raise ValueError(
            f"예배(service) 정보를 찾을 수 없습니다(번호 {service_id}). "
            "검수할 예배를 먼저 선택해 주세요."
        )

    # as_of 는 build 시점 1회 ISO8601(만료 동의 필터·스냅샷 일관성).
    as_of = _now_iso()
    engine_id = service.engine or "opencv_sface"

    # ── pending 출석 → ReviewItem(crop 표시 없음 → crop_png=None) ──────────────
    pending: list[ReviewItem] = []
    for att in repo.list_attendance(conn, service_id, status="pending"):
        pending.append(
            ReviewItem(
                member_id=att.member_id,
                max_score=float(att.max_score) if att.max_score is not None else 0.0,
                avg_score=float(att.avg_score) if att.avg_score is not None else 0.0,
                detection_count=int(att.detection_count),
                first_seen_sec=(
                    float(att.first_seen_sec) if att.first_seen_sec is not None else 0.0
                ),
                last_seen_sec=(
                    float(att.last_seen_sec) if att.last_seen_sec is not None else 0.0
                ),
                crop_png=None,
            )
        )

    # ── unknowns → UnknownItem(후보 재계산 R-3 + crop 복호 D-13) ───────────────
    unknown_rows = repo.list_unknowns(conn, service_id, resolved=0)

    # 갤러리는 회차 1회 로드·복호(매 unknown 재로드 금지 — TD §7). 미동의가 0건이면
    # 굳이 갤러리를 로드/복호하지 않는다(불필요 복호 회피).
    gallery: dict[int, list] = {}
    if unknown_rows:
        gallery = _load_gallery_decrypted(
            conn, repo=repo, crypto=crypto, engine_id=engine_id, as_of=as_of
        )

    margin_threshold = config.MARGIN_THRESHOLD

    unknowns: list[UnknownItem] = []
    for u in unknown_rows:
        # 후보 상위 3명 재계산(R-3 — best_guess 불신). embedding_enc/갤러리 없으면 빈 튜플.
        top: tuple[Candidate, ...] = ()
        if u.embedding_enc is not None and gallery:
            probe = crypto.decrypt_embedding(u.embedding_enc)
            gm = match_gallery(
                probe, gallery, engine, margin_threshold=margin_threshold
            )
            # ranked = ((member_id, score)...) 내림차순·[C1] tie-break(match_gallery 보장).
            top = tuple(
                Candidate(member_id=int(mid), score=float(sc))
                for mid, sc in gm.ranked[:3]
            )

        # crop_png 복호(표시 시점 — D-13: 표시 후 폐기 대상). crop_enc 없으면 None.
        crop_png: bytes | None = None
        if u.crop_enc is not None:
            crop_png = crypto.decrypt_image(u.crop_enc)

        unknowns.append(
            UnknownItem(
                unknown_id=int(u.id),
                service_id=int(u.service_id),
                seen_sec=float(u.seen_sec) if u.seen_sec is not None else 0.0,
                top_candidates=top,
                crop_png=crop_png,
            )
        )

    return ReviewQueue(pending=pending, unknowns=unknowns)


# ═════════════════════════════════════════════════════════════════════════════
# 검수 액션 — 확정·부정 (출석 검수, §7.2 멱등·R-2)
# ═════════════════════════════════════════════════════════════════════════════
def confirm_attendance(
    service_id: int,
    member_id: int,
    *,
    conn,
    repo,
    audit,
    verified_by: str,
) -> None:
    """검수대기 출석을 **확정**한다(→ manual_confirmed). 멱등(§7.2 R-2).

    흐름(원자 트랜잭션 — 작업 + audit 합류):
      1. set_attendance_verified(.., 'manual_confirmed', verified_by, now)
      2. audit.log('verify', member_id, '검수 확정', verified_by, conn=conn) — 합류
      3. mark_service_review_done(conn, service_id, now) — 검수완료 술어 갱신
         ([ADV-3/RV-3]: pending 0 AND resolved=0 unknown 0 일 때만 review_done 기록.
          repository 가 술어를 검사하므로 미충족이면 no-op).

    멱등: set_attendance_verified 는 재호출해도 동일 상태로 수렴한다(§2.5). audit 는
    재호출 시 1행이 추가되나(append-only 기록 보존) 상태 의미는 불변(R-2 멱등 보장).

    Args:
        service_id: 대상 예배 id.
        member_id: 확정할 교인(가명 — audit target 으로도 사용).
        conn: init_db.connect() 연결(autocommit). audit 합류에 동일 conn 사용.
        repo: app.db.repository 모듈.
        audit: security.audit.Audit — conn 합류 기록(ADV-2).
        verified_by: 검수자(운영자 역할/세션 — 실명 아님, audit user·verified_by).
    """
    now = _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        repo.set_attendance_verified(
            conn, service_id, member_id, "manual_confirmed", verified_by, now
        )
        audit.log(
            "verify", member_id, detail="검수 확정", user=verified_by, conn=conn
        )
        repo.mark_service_review_done(conn, service_id, now)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def reject_attendance(
    service_id: int,
    member_id: int,
    *,
    conn,
    repo,
    audit,
    verified_by: str,
) -> None:
    """검수대기 출석을 **부정**한다(→ manual_rejected). 멱등(§7.2 R-2).

    흐름(원자 트랜잭션 — 작업 + audit 합류):
      1. set_attendance_verified(.., 'manual_rejected', verified_by, now)
      2. audit.log('verify_reject', member_id, '검수 부정', verified_by, conn=conn)
      3. mark_service_review_done(conn, service_id, now) — 검수완료 술어 갱신.

    **R-2 rejected 재제시 금지**: build_review_queue 의 pending 조회는 status='pending'
    만 가져오므로, manual_rejected 가 된 출석은 자연히 검수 큐에 다시 나타나지 않는다
    (재제시 안 됨). 별도 제외 로직 불필요 — 상태 전이로 보장된다.

    Args: confirm_attendance 와 동일(action 만 verify_reject·상태만 manual_rejected).
    """
    now = _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        repo.set_attendance_verified(
            conn, service_id, member_id, "manual_rejected", verified_by, now
        )
        audit.log(
            "verify_reject", member_id, detail="검수 부정", user=verified_by, conn=conn
        )
        repo.mark_service_review_done(conn, service_id, now)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def add_manual_attendance(
    service_id: int,
    member_id: int,
    source: str,
    *,
    conn,
    repo,
    audit,
    added_by: str,
) -> None:
    """수동 출석을 추가한다(→ manual_confirmed·출처 명시 — ④⑤⑥⑦·D3·D4). 멱등.

    영상에 안 잡힌 출석자(방송실·자모실·교회학교·기타)를 교역자가 직접 추가하는 경로다.
    흐름(원자 트랜잭션 — 작업 + audit 합류):
      1. add_manual_attendance(conn, service, member, source, added_by)
      2. audit.log('attendance_add_manual', member_id, detail=source, user=added_by, conn=conn)

    ★audit ACTIONS 에 'attendance_add_manual' 이 등록돼 있어야 한다(미등록=log 가
    ValueError → 트랜잭션 롤백, A팀 M-1). 생체·갤러리 무접촉(members.id 참조만).

    Args:
        service_id: 대상 예배 id.
        member_id: 출석 추가할 교인(가명 — audit target).
        source: 수동 출처(broadcast_room|nursery|church_school|other_present).
        conn/repo/audit: 와이어링(audit 는 conn 합류).
        added_by: 추가한 운영자(역할/세션 — 실명 아님).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        repo.add_manual_attendance(conn, service_id, member_id, source, added_by=added_by)
        audit.log(
            "attendance_add_manual", member_id, detail=source, user=added_by, conn=conn
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def remove_manual_attendance(
    service_id: int,
    member_id: int,
    *,
    conn,
    repo,
    audit,
    removed_by: str,
) -> int:
    """수동 출석을 취소한다(오입력 정정 — A팀 H-1). 삭제 행수를 반환(멱등).

    **수동 출처 행만** 삭제한다(영상 검출 출석은 검수 reject 경로의 몫 — repo 가 보장).
    삭제가 0건이어도(이미 없음) audit 는 남기지 않는다(실제 변경 없을 때 잡음 방지).

    흐름(원자 트랜잭션): remove_manual_attendance(repo) → 1건 이상 삭제 시 audit 합류.
    ★audit ACTIONS 에 'attendance_remove_manual' 등록 필수(미등록=롤백, A팀 M-1).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        n = repo.remove_manual_attendance(conn, service_id, member_id)
        if n > 0:
            audit.log(
                "attendance_remove_manual", member_id,
                detail="수동 출석 취소", user=removed_by, conn=conn,
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return n


def record_blind_audit(
    service_id: int,
    member_id: int,
    *,
    verdict: str,
    conn,
    repo,
    audit,
    verified_by: str,
) -> None:
    """blind audit(auto 무작위 재검수) 1건 판정을 기록한다(CCP-2 — REVIEW C-2).

    auto 는 검수 생략이라 틀린 auto 가 조용히 잔류한다 → 표본을 무작위로 뽑아 교역자가
    맞음/틀림을 판정해 **거짓양성률을 측정**한다. 원자 트랜잭션(작업+audit 합류 — ADV-2):
      · verdict='pass'(맞음): 상태 무변경 + audit 'blind_audit' detail='pass'(표본 분모 기록).
      · verdict='fail'(틀림): set_attendance_verified(manual_rejected) — **기존 reject 의미
        재사용**(조용한 오확정 제거·R-2 멱등) + audit 'blind_audit' detail='fail'.
    blind audit 는 검수 완료 술어(mark_service_review_done)와 무관하다(직교 — auto 표본 점검).

    Args:
        verdict: 'pass'(맞음) | 'fail'(틀림 — 오확정).
        verified_by: 재검수자(운영자 역할/세션 — 실명 아님, audit user).

    Raises:
        ValueError: verdict 가 'pass'/'fail' 가 아닐 때.
    """
    if verdict not in ("pass", "fail"):
        raise ValueError("재검수 판정은 'pass'(맞음) 또는 'fail'(틀림)이어야 합니다.")
    now = _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if verdict == "fail":
            repo.set_attendance_verified(
                conn, service_id, member_id, "manual_rejected", verified_by, now
            )
        audit.log(
            "blind_audit", member_id,
            detail=f"{verdict} service={service_id}", user=verified_by, conn=conn,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ═════════════════════════════════════════════════════════════════════════════
# 검수 액션 — 회수·무시 (미동의 검수, §7.2 [D3] crop 즉시파기)
# ═════════════════════════════════════════════════════════════════════════════
def resolve_unknown_as_member(
    unknown_id: int,
    member_id: int,
    *,
    conn,
    repo,
    audit,
    verified_by: str,
) -> None:
    """미동의 unknown 을 **기존 교인의 출석으로 회수**한다(§7.2 [D3]).

    회수 = unknown 을 *기존* 교인(member_id)의 출석으로 귀속하는 것이다(신규 등록이
    아니다 — R-1: 신규 교인 등록은 I7 enrollment 경로). 갤러리에 임베딩을 추가하지
    않는다(검수에서 직접 갤러리 오염 금지).

    [D3] 미동의 crop 즉시 완전파기(기본 경로): 회수의 목적은 출석 귀속이고 unknown
    crop 은 검수 증거로서 소임이 끝났으므로, 회수 직후 평문 crop 이 디스크에 남지
    않도록 unknown 행을 즉시 물리삭제하고 WAL 사이드카까지 절단한다(D-13 정합).
    **미동의 crop 을 동의 없이 photos 로 영속하는 경로는 금지**(D1 active consent 가
    있을 때만 옵션 이관 가능 — 기본은 즉시파기. 본 구현은 기본 경로만 제공).

    흐름(전체를 단일 원자 트랜잭션으로 — BEGIN IMMEDIATE):
      1. 출석 귀속: 해당 service 에 member_id 출석 행이 없을 수 있으므로
         upsert_attendance(.., 'manual_confirmed', count=1, avg=max=best_score,
         first=last=seen_sec)로 회수 출석을 만들고, set_attendance_verified 로
         검수자·검수시각을 기록한다(회수 = 사람이 확정한 출석).
         (best_score/seen_sec 은 unknown 행에서 가져온다 — 비식별 요약.)
      2. crop 즉시 완전파기: resolve_unknown(expires_at=now — 조기화) 로 resolved=1
         표시 후, DELETE FROM unknowns WHERE id=? 로 물리삭제(평문 crop 잔존 제거).
      3. audit.log('verify', member_id, '미동의 회수', verified_by, conn=conn) — 합류.
      4. (커밋 후) wal_checkpoint_truncate — WAL 사이드카의 평문 crop 잔존 제거.
      5. mark_service_review_done — 검수완료 술어 갱신([ADV-3/RV-3]).

    멱등·재개안전(R-2): 이미 삭제된 unknown_id 로 재호출하면 1단계 출석 귀속은
    upsert 멱등(manual_confirmed 보존)으로 무해하고, 2단계 DELETE 는 0행(no-op)이다.

    Args:
        unknown_id: 회수 대상 미동의 검출 id.
        member_id: 귀속할 *기존* 교인(가명 — audit target·출석 키).
        conn: init_db.connect() 연결(autocommit). audit 합류·삭제에 동일 conn.
        repo: app.db.repository 모듈.
        audit: security.audit.Audit — conn 합류 기록(ADV-2).
        verified_by: 검수자(운영자 역할/세션 — 실명 아님).

    Raises:
        RuntimeError: 커밋 후 WAL 절단이 확인되지 않을 때(crop 완전파기 미완 —
            친절한 한국어). 평문 crop 이 일시 잔존할 수 있어 삭제 미완으로 처리한다.
    """
    now = _now_iso()

    # 출석 귀속에 쓸 비식별 요약(service_id·best_score·seen_sec)을 unknown 행에서 읽는다.
    # repository 에 unknown 단건 조회 헬퍼가 없으므로 conn 으로 직접 1행 조회(파라미터
    # 바인딩 — 인젝션 0). 회수 시점에 unknown 이 이미 삭제됐을 수 있다(멱등 재호출).
    row = conn.execute(
        "SELECT service_id, best_score, seen_sec FROM unknowns WHERE id = ?",
        (unknown_id,),
    ).fetchone()
    if row is None:
        # 이미 파기된 unknown 재호출(멱등) — 출석 귀속만 보존하고 무해 종료할 수도
        # 있으나, service_id 를 알 수 없으므로 친절한 한국어로 안내(재처리 불가).
        raise ValueError(
            f"회수할 미동의 검출(번호 {unknown_id})을 찾을 수 없습니다 — 이미 "
            "처리되었거나 보존 기한이 지나 파기되었을 수 있습니다."
        )
    service_id, best_score, seen_sec = int(row[0]), row[1], row[2]
    best_score_f = float(best_score) if best_score is not None else 0.0
    seen_sec_f = float(seen_sec) if seen_sec is not None else 0.0

    conn.execute("BEGIN IMMEDIATE")
    try:
        # 1) 출석 귀속(회수 = 기존 교인 출석으로 전환, manual_confirmed).
        #    [C2-1] 기존 출석 집계 보존: 그 교인이 이 예배에 *이미* 출석 행을 가지면
        #    (정상 검출로 auto/pending — 측면 프레임이 unknown 으로 빠진 전형), 회수는
        #    출석 *귀속*이지 집계 *대체*가 아니므로 count/score 를 1·best_score(미매칭
        #    <0.30)로 덮지 않는다. 기존 행이 있으면 검수 확정(status·검수자)만 기록해
        #    detection_count·avg/max·first/last_seen 을 보존한다. 행이 없을 때만 회수
        #    1건으로 신규 생성한다(unknown 만 있고 정상 검출 출석이 없던 경우).
        existing = repo.get_attendance(conn, service_id, member_id)
        if existing is None:
            repo.upsert_attendance(
                conn,
                service_id,
                member_id,
                "manual_confirmed",
                1,                 # detection_count(회수 1건 — 신규 생성 시에만)
                best_score_f,      # avg_score
                best_score_f,      # max_score
                seen_sec_f,        # first_seen_sec
                seen_sec_f,        # last_seen_sec
            )
        # 기존 행 유무와 무관하게 검수 확정 기록(status=manual_confirmed·검수자·시각).
        #   set_attendance_verified 는 status·verified_by·verified_at 만 갱신하므로
        #   기존 집계(count/score)는 보존된다.
        repo.set_attendance_verified(
            conn, service_id, member_id, "manual_confirmed", verified_by, now
        )

        # 2) crop 즉시 완전파기(기본 경로 — D3). resolved=1 + expires 조기화 후 물리삭제.
        repo.resolve_unknown(conn, unknown_id, expires_at=now)
        conn.execute("DELETE FROM unknowns WHERE id = ?", (unknown_id,))

        # 3) audit(conn 합류 — 같은 트랜잭션. 독립커밋 금지 ADV-2). target=가명 member_id.
        audit.log(
            "verify", member_id, detail="미동의 회수", user=verified_by, conn=conn
        )

        # 4) 검수완료 술어 갱신([ADV-3/RV-3]) — **트랜잭션 안**에서 수행한다. crop DELETE
        #    이후라 술어(pending 0 AND resolved=0 unknown 0)는 파기 반영된 상태를 본다.
        #    트랜잭션 안에 두는 이유: 커밋 후 wal_checkpoint(TRUNCATE) 한 번이 crop 삭제와
        #    review_done UPDATE 를 함께 플러시해 "삭제 성공 = WAL 0바이트" 불변식이 깨지지
        #    않게 한다(truncate 뒤 비민감 UPDATE 로 WAL 이 재성장하는 것을 방지 — confirm/
        #    reject 와 동일한 트랜잭션 경계). review_done UPDATE 자체는 비민감(timestamp)이나,
        #    crop 삭제 절단과 한 truncate 로 묶어 불변식을 일관되게 유지한다.
        repo.mark_service_review_done(conn, service_id, now)

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 커밋 후: WAL 사이드카의 평문 crop 잔존을 제거(완전삭제는 여기까지 닿아야 성립 — A2/B1).
    # 위에서 review_done UPDATE 까지 한 트랜잭션에 묶었으므로, 이 truncate 한 번이 crop
    # 삭제와 timestamp 갱신을 모두 main DB 로 병합·절단한다(WAL 0바이트 — 평문 crop 잔존 0).
    if not repo.wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "회수한 미동의 얼굴 데이터를 완전히 삭제하지 못했습니다(저장소 정리 미완 "
            "— 삭제된 데이터가 일시적으로 잔존할 수 있습니다). 다른 창/작업을 모두 "
            "닫은 뒤 다시 시도해 주세요(자동으로 다음 실행 시 재시도됩니다)."
        )


def ignore_unknown(
    unknown_id: int,
    *,
    conn,
    repo,
    audit,
    verified_by: str,
) -> None:
    """미동의 unknown 을 **방문자/무시**로 처리한다(출석 귀속 없음, §7.2 [D3]).

    방문자(교인이 아닌 제3자)이므로 출석 귀속이 없다 — resolved=1 표시 + crop 즉시
    완전파기만 한다(회수와 동일하게 평문 crop 비영속). 방문자도 평문 crop 을 남길
    이유가 없으므로 즉시 DELETE + WAL 절단으로 제거한다(D-13 단기·완전삭제).

    흐름(원자 트랜잭션 — BEGIN IMMEDIATE):
      1. resolve_unknown(expires_at=now — 조기화)로 resolved=1 표시.
      2. DELETE FROM unknowns WHERE id=? — crop 즉시 물리삭제.
      3. audit.log('verify_reject', None, '방문자/무시', verified_by, conn=conn) —
         방문자는 member 가 아니므로 target=None(D-15: target=None 안전).
      4. (커밋 후) wal_checkpoint_truncate — WAL 사이드카 평문 crop 잔존 제거.
      5. mark_service_review_done — 검수완료 술어 갱신([ADV-3/RV-3]).

    **R-2 방문자 반복안전·멱등**: 이미 삭제된 unknown_id 로 재호출하면 1·2단계가
    no-op(0행)이라 무해하다(방문자 반복 검수 안전). audit 는 append-only 라 1행
    추가되나 상태 의미 불변.

    Args:
        unknown_id: 무시 대상 미동의 검출 id.
        conn: init_db.connect() 연결(autocommit). audit 합류·삭제에 동일 conn.
        repo: app.db.repository 모듈.
        audit: security.audit.Audit — conn 합류 기록(ADV-2).
        verified_by: 검수자(운영자 역할/세션 — 실명 아님).

    Raises:
        RuntimeError: 커밋 후 WAL 절단 미확인 시(crop 완전파기 미완 — 친절한 한국어).
    """
    now = _now_iso()

    # service_id 는 mark_service_review_done 에 필요 — 삭제 전 비식별 조회(파라미터 바인딩).
    row = conn.execute(
        "SELECT service_id FROM unknowns WHERE id = ?", (unknown_id,)
    ).fetchone()
    if row is None:
        # 이미 파기된 unknown 재호출(멱등 — R-2 방문자 반복안전). 무해 종료(no-op).
        return
    service_id = int(row[0])

    conn.execute("BEGIN IMMEDIATE")
    try:
        # 1) resolved=1 + expires 조기화. 2) crop 즉시 물리삭제(방문자 crop 비영속).
        repo.resolve_unknown(conn, unknown_id, expires_at=now)
        conn.execute("DELETE FROM unknowns WHERE id = ?", (unknown_id,))

        # 3) audit(conn 합류). target=None(방문자는 member 아님 — D-15 None 안전).
        audit.log(
            "verify_reject", None, detail="방문자/무시", user=verified_by, conn=conn
        )

        # 4) 검수완료 술어 갱신([ADV-3/RV-3]) — **트랜잭션 안**(crop DELETE 이후라 술어가
        #    파기 반영 상태를 본다). 커밋 후 truncate 한 번이 crop 삭제 + review_done
        #    UPDATE 를 함께 절단해 "삭제 성공 = WAL 0바이트" 불변식을 유지한다(resolve 와 동일).
        repo.mark_service_review_done(conn, service_id, now)

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 커밋 후: WAL 사이드카 평문 crop 잔존 제거(완전삭제 — A2/B1). review_done 까지 한
    # 트랜잭션이라 이 truncate 한 번으로 WAL 0바이트(평문 crop 잔존 0).
    if not repo.wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "무시한 방문자 얼굴 데이터를 완전히 삭제하지 못했습니다(저장소 정리 미완 "
            "— 삭제된 데이터가 일시적으로 잔존할 수 있습니다). 다른 창/작업을 모두 "
            "닫은 뒤 다시 시도해 주세요(자동으로 다음 실행 시 재시도됩니다)."
        )
