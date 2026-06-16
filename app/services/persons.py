"""잠정 인물 라이프사이클 서비스 (Phase II — P6 §5.5.2).

소유 경계(P6 §5.5 — I6 review·I4 withdraw 패턴 동일):
  **트랜잭션(BEGIN IMMEDIATE)·audit 합류(ADV-2)·wal_checkpoint_truncate 확인은 이
  서비스 계층이 단일 소유**한다. repository(§5.5.1)는 무트랜잭션 CRUD 단계 연산만
  제공하며 audit 의무가 없다 — 이 모듈이 그것들을 한 트랜잭션으로 엮고 완전삭제
  계약(커밋 → WAL 절단 확인 → 대량이면 VACUUM)을 집행한다.

P-D 범위(라벨링·병합·분리·거부 — §5.5.2):
  본 모듈은 교역자가 "사진만 보고" 잠정 인물의 신원을 다듬는 서비스 계층을 제공한다.
  ① name_person(이름 부여 none→named) ② merge_persons(같은 사람 합치기 — cannot-link
  경고+override) ③ split_person(다른 사람 분리 — 양쪽 대표 재선정) ④ optout_person
  (본인 거부 = 전체 완전삭제) ⑤ delete_orphan_provisionals(§5.3 고아 정리)
  ⑥ build_person_board(라벨링 화면 데이터 — triage·휴면 구획) ⑦ suggest_merges(회수
  지향 최근접 이웃 — 임계 무관 top-N). 모든 변경 함수는 BEGIN IMMEDIATE → repository
  단계 연산 → audit 합류 → COMMIT → (삭제 경로) WAL 절단 확인 순서를 따른다.

  prod 기동 스윕이 호출하는 `purge_expired_provisionals`(P-B)도 같은 모듈에 있다.
  record_consent_state 는 D-16 동의서 정책 확정 후 증분 빌드한다(§3.4·§9).

  promote(정식 전환 — 분류→갤러리 편입 선순환, 운영자 승인 2026-06-13 D-16 dev 해제):
  ⑧ promote_person_returning(기신자 — 잠정→기존 정식 X 편입·ADD-only) ⑨ promote_
  person_newcomer(새신자 — 잠정→신규 정식 승격·dev 동의 행 생성·ADD-only). **자동
  promote 절대 금지** — 교역자 분류 큐의 명시 1클릭 확정만 호출한다(거짓확정 0 불변·
  벡터 ADD-only·audit person_promote 가명 기록). dev 동의는 D-16 정책 확정 시 정식
  동의 절차로 대체한다(prod CONSENT_ENFORCEMENT=True 전환과 함께).

D-13 평문 비영속(절대원칙 5):
  build_person_board·suggest_merges 가 담는 대표 crop(복호 PNG bytes)은 **표시 시점
  복호·표시 후 폐기** 규약을 따른다(ReviewQueue 와 동일 — PersonBoard/MergeSuggestion
  를 디스크에 영속하거나 외부로 전송하지 말 것). 그 외 모든 경로는 디스크에 평문
  crop 을 남기지 않는다(완전삭제 경로는 WAL 사이드카까지 절단).

로컬 전용(절대원칙 1): 네트워크 호출 0. Mac+Win(절대원칙 4): pathlib·표준 sqlite3.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


def _now_iso() -> str:
    return datetime.now().isoformat()


# ═════════════════════════════════════════════════════════════════════════════
# 라벨링 화면 자료구조 (§5.5.2·§7.1 — frozen dataclass. 표시용 crop 은 표시 후 폐기)
# ═════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class PersonCard:
    """잠정 인물 카드 1장(라벨링 화면 — 불변, §7.1).

    **D-13 평문 비영속**: rep_crop_png 는 대표 얼굴 crop 의 복호 평문 PNG 로,
    **표시 시점에만** 채워지고 표시 후 폐기 대상이다(이 객체를 디스크에 영속하거나
    외부로 전송하지 말 것). 휴면 인물(생체 파기됨)은 rep_crop_png=None.
    """

    member_id: int
    label: str  # name 컬럼("미확인-0017" 또는 교역자가 부여한 이름)
    consent_state: str | None  # none|named|...(정식 전환 게이트 판별용)
    attendance_count: int  # 출석 회차수(triage·정렬 키)
    last_seen_date: str | None  # 최근 등장 예배 날짜(정렬 보조 키)
    rep_crop_png: bytes | None  # 대표 crop 복호 PNG(표시 시점에만 — 표시 후 폐기, D-13)
    low_quality: bool  # 저품질 배지(대표 quality < REPRESENTATIVE_MIN_QUALITY)
    dormant: bool  # 휴면 여부(person_faces 0행 — 보존상한 경과 생체 파기됨)
    person_class: str = "unclassified"  # R3 분류(기신자/새신자/방문자 — 행정 라벨)
    created_from_service_id: int | None = None  # 창설 영상(신규 인식 분류 큐 판별)


@dataclass(frozen=True)
class PersonBoard:
    """라벨링 화면 데이터 묶음(불변 — §7.1 triage 포함).

    **D-13**: 카드의 rep_crop_png 는 복호 평문(표시 직전 채움)이므로, 이 묶음을
    디스크에 영속하거나 외부로 전송하지 말 것 — UI 표시 후 폐기한다.

    Attributes:
        triage: 출석 ≥ LABEL_MIN_ATTENDANCE 인 활성 잠정 인물(기본 표시 — 유령·단발
            숨김). 출석수 desc → last_seen desc 정렬.
        hidden: triage 미만(저출석·단발)인 활성 잠정 인물(전체 보기 토글용).
        dormant: 휴면 인물(생체 파기됨 — 이름·출석만, 사진 없음). 별도 구획(§7.1).
    """

    triage: list[PersonCard]
    hidden: list[PersonCard]
    dormant: list[PersonCard]


@dataclass(frozen=True)
class MergeSuggestion:
    """병합 제안 1건(회수 지향 최근접 이웃 — 불변, §5.5.2).

    **D-13 평문 비영속**: crop_a_png·crop_b_png 는 두 인물 대표 crop 의 복호 평문
    PNG 로, **표시 시점에만** 채워지고 표시 후 폐기 대상이다(이 목록을 디스크에
    영속하거나 외부로 전송하지 말 것). 휴면 인물의 대표 crop 은 None 일 수 있다.

    Attributes:
        member_a/member_b: 제안 쌍(member_a < member_b — 결정적 정규화).
        score: exemplar 교차 max-link 유사도(**임계 무관** — 사람 확인 전제).
        co_appearance: 동시 등장 기록이 있으면 True(경고 표식 — 제외하지 않음).
        crop_a_png/crop_b_png: 두 대표 crop 복호 PNG(표시 시점에만 — 표시 후 폐기).
    """

    member_a: int
    member_b: int
    score: float
    co_appearance: bool
    crop_a_png: bytes | None
    crop_b_png: bytes | None


# ── cannot-link 근사 검사(§5.5.2 ①·CL-3) ─────────────────────────────────────
def _co_appearance_pairs(conn, member_ids: list[int]) -> set[tuple[int, int]]:
    """주어진 인물들 중 **동시 관측**(같은 service·seen_sec 근방)이 있는 쌍을 찾는다.

    저장 후엔 exemplar 표본만 남아 within-video 하드 cannot-link(누적 frames 집합)는
    재현 불가하므로 **근사**한다(§4.3 하드 제약과 구분 — §5.5.2). 두 인물의
    person_faces 가 같은 service_id 안에서 |seen_sec 차| ≤ interval_sec/2 이면 동시
    등장으로 본다(interval_sec = 그 service 의 추출 간격 — 인접 추출 프레임 = 같은
    순간). interval_sec 이 없으면(NULL) 같은 service 안에 양쪽 exemplar 가 존재하면
    보수적으로 동시 등장으로 본다.

    **차단이 아니라 경고용**이다 — 프로젝션 스크린·거울 반사로 같은 사람이 한
    프레임에 2회 검출되는 거짓 전제가 가능하므로, 호출 서비스가 override 로 진행할 수
    있게 사실만 보고한다(§4.7 R2A-3).

    Returns:
        동시 관측이 있는 (작은 id, 큰 id) 쌍 집합.
    """
    if len(member_ids) < 2:
        return set()
    placeholders = ",".join("?" for _ in member_ids)
    # 같은 service 안의 (member_id, seen_sec, interval_sec) 표본을 한 번에 읽는다.
    rows = conn.execute(
        "SELECT pf.member_id, pf.service_id, pf.seen_sec, s.interval_sec "
        "FROM person_faces pf "
        "LEFT JOIN services s ON s.id = pf.service_id "
        f"WHERE pf.member_id IN ({placeholders}) AND pf.service_id IS NOT NULL "
        "ORDER BY pf.service_id ASC, pf.seen_sec ASC",
        member_ids,
    ).fetchall()

    # service_id -> [(member_id, seen_sec, interval_sec)] 로 묶는다.
    by_service: dict[int, list] = {}
    for mid, sid, seen, interval in rows:
        by_service.setdefault(int(sid), []).append((int(mid), seen, interval))

    pairs: set[tuple[int, int]] = set()
    for samples in by_service.values():
        for i in range(len(samples)):
            mi, si, ii = samples[i]
            for j in range(i + 1, len(samples)):
                mj, sj, ij = samples[j]
                if mi == mj:
                    continue  # 같은 인물의 두 exemplar — 동시성 무의미.
                # interval_sec(둘 중 하나라도 있으면 사용 — 같은 service 라 동일값).
                interval = ii if ii is not None else ij
                if si is None or sj is None:
                    # seen_sec 미상 — 같은 service 공존만으로 보수적 경고.
                    near = True
                elif interval is not None:
                    near = abs(float(si) - float(sj)) <= (float(interval) / 2.0)
                else:
                    # interval 미상 + seen_sec 있음 — 같은 service 공존을 보수적 경고.
                    near = True
                if near:
                    pairs.add((min(mi, mj), max(mi, mj)))
    return pairs


def _reassign_representative(conn, repo, member_id: int) -> None:
    """인물의 대표 얼굴을 quality 최고 exemplar 로 (재)지정한다(§5.5.2 — 병합·분리).

    잔여 exemplar 가 없으면(전부 이속) no-op. quality 동률은 face_id 오름차순
    tie-break(결정성 — §4.8). 대표 교대는 set_representative_face 가 원자 수행한다.
    """
    faces = repo.list_person_faces(conn, member_id)
    if not faces:
        return
    # quality desc → id asc tie-break(결정적). quality None 은 최하위(-inf).
    best = sorted(
        faces, key=lambda f: (-(f.quality if f.quality is not None else float("-inf")), f.id)
    )[0]
    repo.set_representative_face(conn, member_id, best.id)


def purge_expired_provisionals(*, conn, repo, audit, as_of: str) -> int:
    """[prod 스윕] 보존상한 도달 잠정 인물의 **생체만 파기**한다(휴면 전환 — §3.4 PR-2).

    인물별로(결정적 — member_id 오름차순):
      ① delete_person_faces_for_member(공용 헬퍼) — exemplar 물리삭제
      ② clear_unknown_best_guess(expire_at=now, **hard_delete=False**) — 인물은
         휴면으로 보존되므로 참조 unknown 은 기한 당김으로 충분(opt-out 과 달리 즉시
         삭제 불요)
      ③ clear_provisional_expires(member_id) — provisional_expires_at=NULL(파기 완료
         표시 — 휴면 판별 = is_provisional=1 ∧ person_faces 0행)
    **members 행(이름·라벨)·attendance 는 보존**한다 — 교역자가 입력한 이름과 3개월
    출석이 자동 증발하지 않는다(생체와 비생체의 분리 — PR-2).

    전 과정을 단일 BEGIN IMMEDIATE 로 감싸고(작업+audit 원자), 커밋 후
    wal_checkpoint_truncate()==True 로 생체 평문 WAL 잔존 제거를 확인한다(미확인 시
    완전삭제 미완 예외 — ADV-1). 멱등(0건이면 no-op). audit 'person_purge'(가명).

    Args:
        conn: 단일 연결(autocommit — 수동 BEGIN IMMEDIATE 전제).
        repo: app.db.repository 모듈.
        audit: app.security.audit.Audit(conn 합류 호출).
        as_of: 스윕 기준 시각(ISO8601).

    Returns:
        휴면 전환(생체 파기)한 잠정 인물 수.
    """
    targets = repo.purge_expired_provisionals(conn, as_of)
    if not targets:
        return 0

    now = _now_iso()
    faces_total = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for member_id in targets:
            faces_total += repo.delete_person_faces_for_member(conn, member_id)
            repo.clear_unknown_best_guess(
                conn, member_id, expire_at=now, hard_delete=False
            )
            repo.clear_provisional_expires(conn, member_id)
            audit.log(
                "person_purge", member_id,
                detail="보존상한 도달 — 생체 파기(휴면 전환)",
                user="startup_sweep", conn=conn,
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 완전삭제 계약(§2.4): 생체 BLOB 평문이 -wal 사이드카에 잔존하지 않게 절단 확인.
    if faces_total > 0 and not repo.wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "잠정 인물의 얼굴 데이터를 완전히 정리하지 못했습니다(저장소 정리 미완) "
            "— 다른 작업을 닫은 뒤 다시 시도해 주세요(다음 기동 시 재시도됩니다)."
        )
    return len(targets)


# ═════════════════════════════════════════════════════════════════════════════
# 라벨링 액션 — 이름 부여 (§5.5.2 — none→named)
# ═════════════════════════════════════════════════════════════════════════════
def name_person(member_id, name, *, conn, repo, audit, by) -> None:
    """잠정 인물에 이름을 부여한다(none→named — §5.5.2·§7.1 "이름 붙이기").

    한 BEGIN IMMEDIATE 트랜잭션 안에서(작업+audit 원자 — ADV-2):
      ① set_person_name(member_id, name) — name 컬럼을 라벨에서 실명으로 갱신
      ② set_person_consent_state(member_id, 'named') — 동의 상태 전이(전이표 검증.
         none→named 만 합법 — 이미 named/opted_out 이면 repository 가 거부)
      ③ audit 'person_name'(target=가명 member_id, detail="이름 부여" — **실명 detail
         금지**, D-15). 가명만 남기고 부여한 실명은 audit 에 기록하지 않는다.

    Args:
        member_id: 대상 잠정 인물(가명).
        name: 부여할 이름(교역자 입력 — DB members.name 에만 저장, audit 에는 미기록).
        conn: 단일 연결(autocommit — 수동 BEGIN IMMEDIATE 전제).
        repo: app.db.repository 모듈.
        audit: app.security.audit.Audit(conn 합류 호출 — ADV-2).
        by: 조작 주체(운영자 역할/세션 — 실명 아님, audit user).

    Raises:
        ValueError: 잠정 인물이 아니거나 none→named 불법 전이일 때(repository 검증).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        repo.set_person_name(conn, member_id, name)
        repo.set_person_consent_state(conn, member_id, "named")
        # 실명은 detail 에 싣지 않는다(D-15 가명 원칙) — 가명 target 만으로 추적.
        audit.log(
            "person_name", member_id, detail="이름 부여", user=by, conn=conn
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def classify_person(member_id, person_class, *, conn, repo, audit, by) -> None:
    """잠정 인물을 분류한다(R3 — 기신자/새신자/방문자, 행정 라벨).

    한 BEGIN IMMEDIATE 트랜잭션(작업+audit 원자 — ADV-2): set_person_class +
    audit 'person_classify'(target=가명·detail=분류값 — 비식별 코드라 detail 허용).
    분류는 **매칭 갤러리·strict 출석 판정과 무관**한 메타다(거짓확정 영향 0). 정식 전환
    (promote)은 D-16 동의 보류라 dev 에선 라벨까지만(갤러리 자동 편입 없음).

    Raises:
        ValueError: 분류값 불법 / 인물 부재. PermissionError: 정식 교인 대상.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        repo.set_person_class(conn, member_id, person_class)
        audit.log(
            "person_classify", member_id, detail=person_class, user=by, conn=conn
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ═════════════════════════════════════════════════════════════════════════════
# 라벨링 액션 — 병합 (§5.5.2 — cannot-link 경고+override)
# ═════════════════════════════════════════════════════════════════════════════
def merge_persons(
    into_member_id,
    from_member_id,
    *,
    conn,
    repo,
    crypto,
    audit,
    by,
    override_cannot_link=False,
) -> dict:
    """두 잠정 인물을 하나로 합친다(같은 사람 합치기 — §5.5.2·§7.1).

    ① **cannot-link 근사 검사(차단 아닌 경고 — CL-3)**: 두 인물 exemplar 가 같은
       service·seen_sec 근방(±interval_sec/2)에 동시 관측이면, override_cannot_link
       미지정 시 **병합을 수행하지 않고** 경고 dict 를 반환한다(UI 가 "같은 화면에
       동시 등장한 기록이 있습니다. 그래도 합치시겠습니까?" 확인 후 override=True 로
       재호출). 차단하지 않는 이유: 저장 후엔 exemplar 표본만 남아 검사 자체가 근사
       이고, 프로젝션 스크린·거울 반사로 같은 사람이 한 프레임에 2회 검출되는 거짓
       전제가 가능하다(§4.7 R2A-3 — within-video 하드 제약과 구분).

    override 또는 동시 등장 없음이면 한 BEGIN IMMEDIATE 트랜잭션으로(원자 — ADV-2):
      ② move_person_faces(from→into) — exemplar 이속(is_representative=0 강등)
      ③ 대표 재지정(원자): into 의 faces 중 quality 최대 1건을 set_representative_face
         (from 측 대표는 이속되며 강등됨 — §5.5.2 R2-10. cross-week 교대 아님)
      ④ merge_attendance(from→into) — UNIQUE 충돌 회차 결정 병합 + from 행 명시 DELETE
         (status 충돌 시 그 사실을 audit detail 에 기록 — ATK-11)
      ⑤ clear_unknown_best_guess(from, expire_at=now, hard_delete=False) — from 참조
         unknown 의 best_guess 해제 + 기한 당김(인물 보존이 아닌 from 소멸이므로 해제)
      ⑥ delete_member_row(from) — from members 행 제거(person_faces 는 이미 이속됨)
      ⑦ audit 'person_merge'(target=into 가명, detail='from=<id>' + status 충돌)
    커밋 후 wal_checkpoint_truncate()==True 확인(exemplar 이동·행 삭제 동반 — 생체
    BLOB 평문 WAL 잔존 제거). 미확인 시 삭제 미완 예외(ADV-1).

    Args:
        into_member_id: 합쳐 남길 인물(대표·이름·이력 보유 권장 — 휴면 into 가능).
        from_member_id: 합쳐 사라질 인물(생체 보유 권장).
        crypto: 미사용(시그니처 정합 — board/suggest 와 주입 일관성). 병합 자체는 암호문
            BLOB 을 복호 없이 그대로 이속하므로 복호가 필요 없다.
        override_cannot_link: True 면 동시 등장 경고를 무시하고 진행.

    Returns:
        성공: {merged, reassigned, status_conflicts, faces_moved, blocked: False}.
        cannot-link 경고(미수행): {blocked: True, reason: 'co_appearance', ...}.

    Raises:
        ValueError: into/from 가 같거나 둘 중 하나가 잠정 인물이 아닐 때.
        RuntimeError: 커밋 후 WAL 절단 미확인(완전삭제 미완).
    """
    if int(into_member_id) == int(from_member_id):
        raise ValueError("같은 인물을 자기 자신과 합칠 수 없습니다.")

    # ① cannot-link 근사 검사 — 경고면 병합 미수행(override 아닐 때).
    co_pairs = _co_appearance_pairs(conn, [int(into_member_id), int(from_member_id)])
    co_appearance = len(co_pairs) > 0
    if co_appearance and not override_cannot_link:
        return {
            "blocked": True,
            "reason": "co_appearance",
            "into_member_id": int(into_member_id),
            "from_member_id": int(from_member_id),
            "message": (
                "두 사람이 같은 화면에 동시에 나온 기록이 있습니다"
                "(프로젝션 화면·반사 등으로 같은 분이 두 번 찍혔을 수도 있습니다). "
                "그래도 합치시겠습니까?"
            ),
        }

    now = _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # ② exemplar 이속(from→into, 전부 is_representative=0 로 강등).
        faces_moved = repo.move_person_faces(conn, from_member_id, into_member_id)
        # ③ 대표 재지정 — into 잔여(이속 포함) exemplar 중 quality 최고 1건.
        _reassign_representative(conn, repo, into_member_id)
        # ④ 출석 병합(결정 규칙 + from 행 명시 DELETE — ATK-11).
        att = repo.merge_attendance(conn, from_member_id, into_member_id)
        # ⑤ from 참조 unknown best_guess 해제(인물 소멸 — 기한 당김).
        repo.clear_unknown_best_guess(
            conn, from_member_id, expire_at=now, hard_delete=False
        )
        # ⑥ from members 행 제거.
        repo.delete_member_row(conn, from_member_id)
        # ⑦ audit(가명 target=into, detail=from id + status 충돌 사실).
        conflicts = att.get("status_conflicts", [])
        detail = f"from={int(from_member_id)} faces={faces_moved}"
        if co_appearance:
            detail += " override_cannot_link"
        if conflicts:
            detail += f" status_conflict_services={conflicts}"
        audit.log(
            "person_merge", int(into_member_id), detail=detail, user=by, conn=conn
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 완전삭제 계약: exemplar 이동·from 행 삭제로 비워진 페이지의 평문 WAL 잔존 제거.
    if not repo.wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "두 인물을 합친 뒤 저장소 정리를 마치지 못했습니다 — 다른 창/작업을 "
            "모두 닫은 뒤 다시 시도해 주세요(병합 자체는 반영되었습니다)."
        )

    return {
        "blocked": False,
        "merged": att.get("merged", 0),
        "reassigned": att.get("reassigned", 0),
        "status_conflicts": conflicts,
        "faces_moved": int(faces_moved),
    }


# ═════════════════════════════════════════════════════════════════════════════
# 라벨링 액션 — 정식 전환(promote) (D-16 dev 해제 — 분류→갤러리 편입 선순환)
# ═════════════════════════════════════════════════════════════════════════════
#: promote 임베딩 이관 출처 태그(embeddings.source — 추적·롤백 식별용. 가명만).
_PROMOTE_SOURCE_RETURNING = "promote_returning"
_PROMOTE_SOURCE_NEWCOMER = "promote_newcomer"
#: 생체 동의 종류(D-11 — repository [D1] 게이트가 요구하는 type).
_CONSENT_TYPE_BIOMETRIC = "biometric_longterm"
#: dev 동의 행 문구(새신자 promote 시 생성 — 동의서 정책 D-16 확정 전 임시).
_DEV_CONSENT_PURPOSE = "주일예배 출석 자동기록(개발·검증 단계 dev 동의 — D-16 확정 전)"
_DEV_CONSENT_ITEMS = "얼굴 임베딩(생체)·대표 얼굴 사진 장기보존"


def _copy_person_faces_to_embeddings(
    conn, repo, *, from_member_id: int, into_member_id: int, source: str
) -> int:
    """잠정 인물(from)의 exemplar 임베딩을 정식 갤러리(into embeddings)로 ADD-only 복사.

    **벡터 불변(ADD-only) 핵심 통로**: person_faces.vector_enc 는 embeddings.vector_enc
    와 동일 §3 암호문(dtype 'emb'·같은 kid)이므로 **복호·재암호화 없이 그대로** add_
    embedding 으로 INSERT 한다 — into 의 기존 임베딩은 한 건도 수정·삭제되지 않는다
    (max-over-templates 라 매칭 점수는 ↑ 또는 유지, 거짓확정 0). add_embedding 의 [D1]
    게이트가 into 에 active biometric_longterm 동의를 요구하므로, 호출자가 (새신자는
    동의 행 생성 후 / 기신자는 정식 X 가 이미 보유) 이 함수를 부른다.

    Returns:
        복사한 임베딩 건수(person_faces 행수).
    """
    faces = repo.list_person_faces(conn, from_member_id)
    copied = 0
    for pf in faces:
        repo.add_embedding(
            conn,
            into_member_id,
            pf.vector_enc,   # 암호문 그대로(ADD-only — 복호 없음)
            pf.engine,
            pf.quality,
            source,
        )
        copied += 1
    return copied


def promote_person_returning(
    member_id, target_member_id, *, conn, repo, crypto, audit, by
) -> dict:
    """잠정 인물을 **기존 정식 교인(기신자)** 으로 편입한다(promote — 정식↔잠정 merge).

    교역자가 분류 큐에서 "이 잠정 인물 = 기존 교인 X(오랜만 출석)"로 **명시 1클릭
    확정**한 건만 호출된다(자동 promote 절대 금지 — 절대 게이트 ①). 한 BEGIN IMMEDIATE
    트랜잭션(원자 — ADV-2):
      ① 검증: member_id=잠정(is_provisional=1)·target=정식(is_provisional=0)·서로 다름.
      ② _copy_person_faces_to_embeddings(from→target, ADD-only) — target 기존 벡터 불변
         (절대 게이트 ②). target 은 정식이라 [D1] 동의 이미 보유(매칭 유지).
      ③ merge_attendance(from→target) — 잠정 출석을 X 에 귀속(UNIQUE 충돌 결정 병합).
      ④ clear_unknown_best_guess(from, 기한 당김) — from 참조 unknown best_guess 해제.
      ⑤ delete_person_faces_for_member(from) — 잠정 exemplar 명시 삭제(흡수 — 잠정
         갤러리서 제거. 임베딩은 ②로 이미 X 에 이관됨).
      ⑥ delete_member_row(from) — 잠정 members 행 제거.
      ⑦ audit 'person_promote'(target=X 가명·detail='returning from=<id> faces=<n>' —
         교번·실명 금지, D-15. 누가/언제/분류는 audit user·시각·detail 로 소급 추적).
    커밋 후 wal_checkpoint_truncate()==True 확인(person_faces 생체 BLOB 삭제 동반 —
    평문 WAL 잔존 제거. 미확인 시 예외 — 완전삭제 계약 ADV-1).

    Args:
        member_id: 편입할 잠정 인물(흡수되어 사라짐).
        target_member_id: 편입 대상 기존 정식 교인 X(존속).
        crypto: 미사용(merge_persons 와 주입 일관성 — ADD-only 라 복호 불필요).
        by: 조작 주체(audit user — 교역자 역할). audit 가 '누가' 를 남긴다.

    Returns:
        {promoted: 'returning', target_member_id, faces_copied, merged, reassigned,
         status_conflicts}.

    Raises:
        ValueError: 같은 id / member 가 잠정이 아님 / target 부재.
        PermissionError: target 이 정식 교인이 아님(잠정에 잠정 편입 금지 — merge 사용).
        RuntimeError: 커밋 후 WAL 절단 미확인(완전삭제 미완).
    """
    if int(member_id) == int(target_member_id):
        raise ValueError("잠정 인물과 편입 대상이 같을 수 없습니다.")
    from_m = repo.get_member(conn, member_id)
    target = repo.get_member(conn, target_member_id)
    if from_m is None:
        raise ValueError(f"편입할 잠정 인물을 찾을 수 없습니다(번호 {member_id}).")
    if int(from_m.is_provisional) != 1:
        raise ValueError(
            f"정식 교인은 promote 대상이 아닙니다(번호 {member_id}) — 잠정 인물만 "
            "기존 교인으로 편입할 수 있습니다."
        )
    if target is None:
        raise ValueError(
            f"편입 대상 교인을 찾을 수 없습니다(번호 {target_member_id})."
        )
    if int(target.is_provisional) != 0:
        raise PermissionError(
            "편입 대상이 정식 교인이 아닙니다 — 잠정 인물끼리는 ‘합치기(merge)’를 "
            f"사용하세요(번호 {target_member_id})."
        )

    now = _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # ② ADD-only 임베딩 이관(target 기존 벡터 불변). target 은 정식 → [D1] 동의 보유.
        faces_copied = _copy_person_faces_to_embeddings(
            conn, repo, from_member_id=member_id, into_member_id=target_member_id,
            source=_PROMOTE_SOURCE_RETURNING,
        )
        # ③ 잠정 출석을 X 에 귀속(결정 병합 + from 행 명시 DELETE — ATK-11).
        att = repo.merge_attendance(conn, member_id, target_member_id)
        # ④ from 참조 unknown best_guess 해제(인물 소멸 — 기한 당김).
        repo.clear_unknown_best_guess(
            conn, member_id, expire_at=now, hard_delete=False
        )
        # ⑤ 잠정 exemplar 명시 삭제(임베딩은 ②로 X 에 이관 완료 — 흡수).
        repo.delete_person_faces_for_member(conn, member_id)
        # ⑥ 잠정 members 행 제거.
        repo.delete_member_row(conn, member_id)
        # ⑦ audit(가명 target=X, detail=from id·이관 건수·status 충돌 — 교번/실명 금지).
        conflicts = att.get("status_conflicts", [])
        detail = f"returning from={int(member_id)} faces={faces_copied}"
        if conflicts:
            detail += f" status_conflict_services={conflicts}"
        audit.log(
            "person_promote", int(target_member_id), detail=detail, user=by, conn=conn
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 완전삭제 계약: person_faces 생체 BLOB 삭제로 비워진 페이지의 평문 WAL 잔존 제거.
    if not repo.wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "편입 후 저장소 정리를 마치지 못했습니다 — 다른 창/작업을 모두 닫은 뒤 "
            "다시 시도해 주세요(편입 자체는 반영되었습니다)."
        )

    return {
        "promoted": "returning",
        "target_member_id": int(target_member_id),
        "faces_copied": int(faces_copied),
        "merged": att.get("merged", 0),
        "reassigned": att.get("reassigned", 0),
        "status_conflicts": conflicts,
    }


def promote_person_newcomer(
    member_id, name, *, conn, repo, audit, by, granted_at=None
) -> dict:
    """잠정 인물을 **새 정식 교인(새신자)** 으로 승격한다(promote — 잠정→정식).

    교역자가 분류 큐에서 "이 사람은 새 교인"으로 **명시 1클릭 확정**한 건만 호출된다
    (자동 promote 절대 금지 — 절대 게이트 ①). 한 BEGIN IMMEDIATE 트랜잭션(원자 —
    ADV-2):
      ① 검증: member_id=잠정(is_provisional=1).
      ② dev 동의 행 생성(create_consent biometric_longterm·reaffirm_due_at=None=무기한)
         — embeddings 갤러리 로드 조건([D2]) 충족. consent_date 도 기록. **D-16 동의서
         정책 확정 전 dev 임시 동의**(prod 전환 시 정식 동의 절차로 대체).
      ③ _copy_person_faces_to_embeddings(self→self, ADD-only) — exemplar 임베딩을
         embeddings(정식)로 복사(②의 동의로 [D1] 게이트 통과). **벡터 불변**(절대 게이트
         ②) — 새 행 INSERT 만.
      ④ set_member_formal(is_provisional 1→0·보존상한 해제) — 잠정 갤러리서 자연 제외.
      ⑤ (name 지정 시) set_person_name — 라벨을 교역자 부여 이름으로.
      ⑥ audit 'person_promote'(target=가명 member_id·detail='newcomer consent=<id>
         faces=<n>' — 교번/실명 금지, D-15).
    person_faces 행은 **유지**한다(대표 crop 표시용 — is_provisional=0 이라 잠정 갤러리
    자동 제외, 매칭엔 미사용). 생체 삭제가 없으므로 WAL 절단 불요(merge/optout 와 구분).

    Args:
        member_id: 승격할 잠정 인물.
        name: 부여할 실명(교역자 입력 — DB members.name 에만 저장, audit 미기록 D-15).
            None/빈 문자열이면 기존 라벨 유지(이름은 나중에 name_person 으로 부여 가능).
        granted_at: dev 동의 시각(ISO8601). None 이면 현재 시각.
        by: 조작 주체(audit user — 교역자 역할).

    Returns:
        {promoted: 'newcomer', member_id, consent_id, faces_copied}.

    Raises:
        ValueError: member 부재. PermissionError: 이미 정식(set_member_formal 게이트).
    """
    m = repo.get_member(conn, member_id)
    if m is None:
        raise ValueError(f"승격할 잠정 인물을 찾을 수 없습니다(번호 {member_id}).")
    if int(m.is_provisional) != 1:
        raise PermissionError(
            f"이미 정식 교인입니다(번호 {member_id}) — 새신자 승격 대상이 아닙니다."
        )

    granted = granted_at or _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # ② dev 동의 행(무기한 reaffirm — dev. embeddings 갤러리 로드 조건 충족).
        consent_id = repo.create_consent(
            conn, member_id, _CONSENT_TYPE_BIOMETRIC,
            _DEV_CONSENT_PURPOSE, _DEV_CONSENT_ITEMS, granted, None,
        )
        repo.update_member(conn, member_id, consent_date=granted)
        # ③ ADD-only 임베딩 복사(person_faces→embeddings). [D1] 게이트는 ②로 통과.
        faces_copied = _copy_person_faces_to_embeddings(
            conn, repo, from_member_id=member_id, into_member_id=member_id,
            source=_PROMOTE_SOURCE_NEWCOMER,
        )
        # ④ 정식 전환(is_provisional 1→0·보존상한 해제).
        repo.set_member_formal(conn, member_id)
        # ⑤ 이름 부여(교역자 입력 시 — 실명은 audit 미기록 D-15).
        if name and str(name).strip():
            repo.set_person_name(conn, member_id, str(name).strip())
        # ⑥ audit(가명 target=member_id·detail=consent_id·이관 건수 — 교번/실명 금지).
        audit.log(
            "person_promote", int(member_id),
            detail=f"newcomer consent={int(consent_id)} faces={faces_copied}",
            user=by, conn=conn,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "promoted": "newcomer",
        "member_id": int(member_id),
        "consent_id": int(consent_id),
        "faces_copied": int(faces_copied),
    }


# ═════════════════════════════════════════════════════════════════════════════
# 라벨링 액션 — 분리 (§5.5.2 — 양쪽 대표 재선정)
# ═════════════════════════════════════════════════════════════════════════════
def split_person(member_id, face_ids: list[int], *, conn, repo, audit, by) -> int:
    """선택한 exemplar 를 새 잠정 인물로 분리한다(다른 사람 분리 — §5.5.2·§7.1).

    교역자가 [자세히]에서 "이 사진들은 다른 사람"으로 체크한 face_ids 를 새 잠정
    인물로 떼어낸다. 한 BEGIN IMMEDIATE 트랜잭션으로(원자 — ADV-2):
      ① create_provisional_person — 새 members 행 창설(created_from_service_id =
         이속 face 중 최다 출처 service. 보존상한 = 원 인물 상한 승계 — prod 게이트
         통과). 새 라벨 "미확인-{새id}".
      ② 선택 face 들을 새 인물로 이속(UPDATE person_faces.member_id — is_representative=0)
      ③ **양쪽 대표 재선정**(각자 잔여/이속 faces 중 quality 최고 — set_representative_face
         원자, §5.5.2 R2-10)
      ④ audit 'person_split'(target=원 인물 가명, detail=새 인물 id + 이속 건수)

    출석 정책(§5.5.2): **과거 출석은 원 인물에 유지**(자동 재귀속 불가 — 정직).
    분리 이후 회차부터 양쪽이 독립 매칭·누적된다. 명백한 회차의 수동 이속은 §7.1 UI.
    분리는 생체 *이동*만 하므로(삭제 0) WAL 절단은 불필요하다.

    Args:
        member_id: 분리 원본 잠정 인물(가명).
        face_ids: 새 인물로 떼어낼 exemplar id 목록(member_id 소속이어야 함).
        by: 조작 주체(audit user).

    Returns:
        새로 창설한 잠정 인물 member_id.

    Raises:
        ValueError: face_ids 가 비었거나, member_id 소속이 아닌 face 가 섞였거나,
            전체 face 를 떼어내려 할 때(원 인물이 빈 껍데기가 됨 — 분리 무의미).
    """
    if not face_ids:
        raise ValueError("분리할 얼굴 사진을 한 장 이상 선택해 주세요.")
    target_ids = {int(f) for f in face_ids}

    # 원 인물 exemplar 전체 — 소속 검증 + 출처 service 집계 + 전량 분리 방지.
    faces = repo.list_person_faces(conn, member_id)
    owned_ids = {f.id for f in faces}
    if not target_ids.issubset(owned_ids):
        raise ValueError(
            "선택한 사진 중 이 인물의 것이 아닌 사진이 있습니다 — 다시 확인해 주세요."
        )
    if target_ids == owned_ids:
        raise ValueError(
            "이 인물의 모든 사진을 떼어낼 수는 없습니다(분리할 일부만 선택해 주세요)."
        )

    # 이속 face 중 최다 출처 service(결정적 — 동률은 service_id 오름차순) + 보존상한 승계.
    moving = [f for f in faces if f.id in target_ids]
    svc_counts: dict[int, int] = {}
    for f in moving:
        if f.service_id is not None:
            svc_counts[int(f.service_id)] = svc_counts.get(int(f.service_id), 0) + 1
    if svc_counts:
        # count desc → service_id asc tie-break.
        created_from = sorted(svc_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    else:
        created_from = None

    origin = repo.get_member(conn, member_id)
    first_seen = origin.first_seen_date if origin is not None else None
    expires = origin.provisional_expires_at if origin is not None else None

    conn.execute("BEGIN IMMEDIATE")
    try:
        # ① 새 잠정 인물 창설(보존상한 승계 — prod 게이트 통과).
        new_id = repo.create_provisional_person(
            conn,
            label="",
            created_from_service_id=created_from,
            first_seen_date=first_seen,
            provisional_expires_at=expires,
        )
        # ② 선택 face 이속(member_id 재배선 — is_representative 0 으로 강등).
        placeholders = ",".join("?" for _ in target_ids)
        conn.execute(
            "UPDATE person_faces SET member_id = ?, is_representative = 0 "
            f"WHERE id IN ({placeholders}) AND member_id = ?",
            (new_id, *sorted(target_ids), member_id),
        )
        # ③ 양쪽 대표 재선정(각자 quality 최고 — 원자).
        _reassign_representative(conn, repo, member_id)
        _reassign_representative(conn, repo, new_id)
        # ④ audit(원 인물 가명 target + 새 인물 id·이속 건수).
        audit.log(
            "person_split", int(member_id),
            detail=f"new={new_id} faces={len(target_ids)}",
            user=by, conn=conn,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return int(new_id)


# ═════════════════════════════════════════════════════════════════════════════
# 라벨링 액션 — 거부(완전삭제) (§5.5.2 — opt-out 전체 완전삭제)
# ═════════════════════════════════════════════════════════════════════════════
def optout_person(member_id, *, conn, repo, audit, by) -> dict:
    """잠정 인물을 본인 거부 처리한다(전체 완전삭제 — §5.5.2·§7.1 "이 사람 삭제").

    방문자·유령·본인 거부 시 이 인물의 모든 흔적을 물리적으로 지운다(§3.4 opted_out).
    한 BEGIN IMMEDIATE 트랜잭션으로(원자 — ADV-2):
      ① delete_person_faces_for_member(member_id) — exemplar 생체 물리삭제
         (**공용 헬퍼 DRY** — purge·withdraw 와 단일 구현, R2A-9/R2B-2)
      ② clear_unknown_best_guess(member_id, expire_at=now, **hard_delete=True**) —
         이 인물 참조 unknown 행을 **모드 무관 즉시 물리삭제**(R2B-3: dev 스윕 보류
         여도 "본인 거부=완전삭제" 약속을 지킨다 — expires 당김만으로는 dev 에서
         crop 무기한 잔존)
      ③ anonymize_attendance(member_id) — 출석 익명화(SET NULL — 통계 보존·신원 제거)
      ④ delete_member_row(member_id) — members 행 제거
      ⑤ audit 'person_optout'(target=가명)
    커밋 후 wal_checkpoint_truncate()==True 확인(faces·unknown crop 평문이 WAL
    사이드카까지 제거돼야 완전삭제 성립 — ADV-1). 미확인 시 삭제 미완 예외. 생체가
    실제로 지워졌으면 VACUUM 으로 물리 공간 회수 후 재절단(§2.4).

    Args:
        member_id: 거부 대상 잠정 인물(가명).
        by: 조작 주체(audit user).

    Returns:
        {faces_deleted, attendance_anonymized, unknowns_deleted}.

    Raises:
        RuntimeError: 커밋 후 WAL 절단 미확인(완전삭제 미완).
    """
    now = _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # ① exemplar 생체 물리삭제(공용 헬퍼 DRY).
        faces_deleted = repo.delete_person_faces_for_member(conn, member_id)
        # ② 참조 unknown 즉시 물리삭제(opt-out 전용 hard_delete — R2B-3).
        unknowns_deleted = repo.clear_unknown_best_guess(
            conn, member_id, expire_at=now, hard_delete=True
        )
        # ③ 출석 익명화(SET NULL — 통계 보존).
        attendance_anonymized = repo.anonymize_attendance(conn, member_id)
        # ④ members 행 제거.
        repo.delete_member_row(conn, member_id)
        # ⑤ audit(가명 target).
        audit.log(
            "person_optout", int(member_id),
            detail=(
                f"완전삭제 faces={faces_deleted} unknowns={unknowns_deleted} "
                f"attendance_anon={attendance_anonymized}"
            ),
            user=by, conn=conn,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 완전삭제 계약(§2.4): 커밋 → WAL 절단 확인 → (생체 지웠으면) VACUUM → 재절단.
    if not repo.wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "이 사람의 얼굴 데이터를 완전히 삭제하지 못했습니다(저장소 정리 미완 — "
            "삭제된 데이터가 일시적으로 잔존할 수 있습니다). 다른 창/작업을 모두 닫은 "
            "뒤 다시 시도해 주세요(자동으로 다음 실행 시 재시도됩니다)."
        )
    if faces_deleted + unknowns_deleted > 0:
        repo.vacuum(conn)
        if not repo.wal_checkpoint_truncate(conn):
            raise RuntimeError(
                "이 사람의 얼굴 데이터 삭제 후 저장소 정리를 마치지 못했습니다 — "
                "다른 창/작업을 모두 닫은 뒤 다시 시도해 주세요."
            )

    return {
        "faces_deleted": int(faces_deleted),
        "attendance_anonymized": int(attendance_anonymized),
        "unknowns_deleted": int(unknowns_deleted),
    }


# ═════════════════════════════════════════════════════════════════════════════
# 관리 도구 — 고아 잠정 인물 정리 (§5.3·§5.5.2 — 운영자 명시 호출)
# ═════════════════════════════════════════════════════════════════════════════
def delete_orphan_provisionals(
    created_from_service_id, *, conn, repo, audit, by, untouched_only=True
) -> int:
    """특정 영상이 창설한 **손대지 않은** 잠정 인물을 일괄 완전삭제한다(§5.3 관리 도구).

    재처리(같은 영상 재실행) 등으로 생긴 잠정 인물 중 교역자가 아직 손대지 않은 것만
    안전하게 정리한다. 대상 술어(untouched_only=True):
      · created_from_service_id 가 그 영상
      · consent_state='none'(이름 미부여 — named/opted_out 제외)
      · 이름 미변경(name 이 라벨 "미확인-NNNN" 그대로 — 교역자 편집 흔적 없음)
      · 타 서비스 출석 0(이 영상 외 회차에서 매칭된 적 없음 — 사람이 인정한 활동 없음)
    각 대상은 optout 과 **동일 단계·동일 완전삭제 계약**으로 지운다(§2.4: faces 물리
    삭제 + unknown hard_delete + attendance 익명화 + members 행 + WAL 절단 + VACUUM).
    audit 'person_purge'(detail='orphan service=<id> n=<건수>'). **자동 호출 금지 —
    운영자 명시 동작**(§5.5.2).

    Args:
        created_from_service_id: 정리 대상 창설 영상 id.
        by: 조작 주체(audit user).
        untouched_only: True(기본·권장)면 위 가드 전부 적용. False 면 가드 없이
            그 영상 창설 잠정 인물 전체(위험 — 명시 선택 시에만).

    Returns:
        완전삭제한 잠정 인물 수(0건이면 0 — no-op, 멱등).
    """
    # 대상 식별(읽기 전용 — 트랜잭션 밖). 결정성: member_id 오름차순.
    if untouched_only:
        rows = conn.execute(
            "SELECT m.id FROM members m "
            "WHERE m.is_provisional = 1 "
            "AND m.created_from_service_id = ? "
            "AND m.consent_state = 'none' "
            # 이름 미변경 — 라벨 규약 "미확인-{id:04d}" 그대로(교역자 편집 흔적 없음).
            "AND m.name = '미확인-' || substr('0000' || m.id, -4, 4) "
            # 타 서비스 출석 0(이 영상 외 회차 매칭 없음).
            "AND NOT EXISTS ("
            "  SELECT 1 FROM attendance a "
            "  JOIN services s ON s.id = a.service_id "
            "  WHERE a.member_id = m.id AND a.service_id != ?"
            ") "
            "ORDER BY m.id ASC",
            (created_from_service_id, created_from_service_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT m.id FROM members m "
            "WHERE m.is_provisional = 1 AND m.created_from_service_id = ? "
            "ORDER BY m.id ASC",
            (created_from_service_id,),
        ).fetchall()
    targets = [int(r[0]) for r in rows]
    if not targets:
        return 0

    now = _now_iso()
    faces_total = 0
    unknowns_total = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for member_id in targets:
            faces_total += repo.delete_person_faces_for_member(conn, member_id)
            unknowns_total += repo.clear_unknown_best_guess(
                conn, member_id, expire_at=now, hard_delete=True
            )
            repo.anonymize_attendance(conn, member_id)
            repo.delete_member_row(conn, member_id)
        # 회차 단위 1행 요약(가명 target 없음 — 인물별 아님). detail 비식별.
        audit.log(
            "person_purge", None,
            detail=(
                f"orphan service={int(created_from_service_id)} n={len(targets)} "
                f"faces={faces_total} unknowns={unknowns_total}"
            ),
            user=by, conn=conn,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 완전삭제 계약(§2.4): WAL 절단 확인 → (생체 지웠으면) VACUUM → 재절단.
    if not repo.wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "재처리로 생긴 임시 인물 정리 중 저장소 정리를 마치지 못했습니다 — "
            "다른 창/작업을 모두 닫은 뒤 다시 시도해 주세요."
        )
    if faces_total + unknowns_total > 0:
        repo.vacuum(conn)
        if not repo.wal_checkpoint_truncate(conn):
            raise RuntimeError(
                "임시 인물 정리 후 저장소 정리를 마치지 못했습니다 — 다른 창/작업을 "
                "모두 닫은 뒤 다시 시도해 주세요."
            )
    return len(targets)


# ═════════════════════════════════════════════════════════════════════════════
# 라벨링 화면 데이터 (§5.5.2·§7.1 — triage·휴면 구획·표시용 crop)
# ═════════════════════════════════════════════════════════════════════════════
def _attendance_count(conn, member_id: int) -> tuple[int, str | None]:
    """이 인물의 출석 회차수와 최근 출석일(service.date max)을 반환한다(triage 키)."""
    row = conn.execute(
        "SELECT COUNT(*), MAX(s.date) FROM attendance a "
        "JOIN services s ON s.id = a.service_id WHERE a.member_id = ?",
        (member_id,),
    ).fetchone()
    cnt = int(row[0]) if row is not None and row[0] is not None else 0
    last = row[1] if row is not None else None
    return cnt, last


def build_person_board(*, conn, repo, crypto, config) -> PersonBoard:
    """라벨링 화면 데이터를 만든다(§7.1 — triage·휴면 구획·대표 crop 복호).

    잠정 인물 전체를 읽어 카드로 구성하고 세 구획으로 나눈다:
      · triage: 활성(생체 보유) ∧ 출석 ≥ LABEL_MIN_ATTENDANCE — 기본 표시(유령·단발
        숨김). 출석수 desc → last_seen desc 정렬(자주 오는 사람부터 — 체감 효율).
      · hidden: 활성 ∧ 출석 < LABEL_MIN_ATTENDANCE — "전체 보기" 토글용.
      · dormant: 휴면(person_faces 0행 — 보존상한 경과 생체 파기) — 사진 없음.

    각 카드의 대표 crop 은 **표시 시점에만 복호**(crypto.decrypt_image)해 rep_crop_png
    에 담는다(D-13 평문 비영속 — PersonBoard 를 디스크 영속·외부전송 금지). 휴면 인물·
    대표 crop 없음·복호 실패는 rep_crop_png=None(사진 없음 표지로 표시).

    Args:
        conn: 단일 연결(읽기 전용 — 트랜잭션 불요).
        repo: app.db.repository 모듈.
        crypto: app.security.crypto.Crypto(대표 crop 복호 — 키는 crypto 가 보유).
        config: config 모듈(LABEL_MIN_ATTENDANCE·REPRESENTATIVE_MIN_QUALITY 주입).

    Returns:
        PersonBoard(triage·hidden·dormant). 잠정 인물 0명이면 세 구획 모두 빈 목록.
    """
    min_att = int(getattr(config, "LABEL_MIN_ATTENDANCE", 3))
    rep_min_q = float(getattr(config, "REPRESENTATIVE_MIN_QUALITY", 0.4))

    triage: list[PersonCard] = []
    hidden: list[PersonCard] = []
    dormant: list[PersonCard] = []

    # 전체 잠정 인물(opted_out 은 삭제되어 자연 부재). order 무관 — 아래서 재정렬.
    members = repo.list_provisional_members(conn, order="id")
    for m in members:
        rep = repo.get_representative_face(conn, m.id)
        is_dormant = rep is None  # 휴면 = 대표 부재(생체 0행).
        rep_png: bytes | None = None
        low_quality = False
        if rep is not None:
            low_quality = rep.quality is None or rep.quality < rep_min_q
            if rep.crop_enc is not None:
                try:
                    # 표시 시점 복호 — 표시 후 폐기(D-13). 복호 실패는 사진 없음 표지.
                    rep_png = crypto.decrypt_image(rep.crop_enc)
                except Exception:
                    rep_png = None
        att_count, last_seen = _attendance_count(conn, m.id)
        # last_seen_date(members) 가 있으면 정렬 보조에 우선(없으면 출석 기준 최근일).
        last_seen_sort = m.last_seen_date or last_seen
        card = PersonCard(
            member_id=m.id,
            label=m.name,
            consent_state=m.consent_state,
            attendance_count=att_count,
            last_seen_date=last_seen_sort,
            rep_crop_png=rep_png,
            low_quality=low_quality,
            dormant=is_dormant,
            person_class=getattr(m, "person_class", "unclassified") or "unclassified",
            created_from_service_id=getattr(m, "created_from_service_id", None),
        )
        if is_dormant:
            dormant.append(card)
        elif att_count >= min_att:
            triage.append(card)
        else:
            hidden.append(card)

    # 정렬: 출석수 desc → last_seen desc(최근 먼저) → member_id asc(결정적 tie-break).
    #   reverse=True 로 일괄 내림차순하되 member_id 만 음수화해(음의 음 = 오름차순)
    #   동률 시 작은 번호가 앞에 오게 한다. last_seen None 은 ""(최하위)로 밀린다.
    def _key(c: PersonCard):
        return (c.attendance_count, c.last_seen_date or "", -c.member_id)

    triage.sort(key=_key, reverse=True)
    hidden.sort(key=_key, reverse=True)
    dormant.sort(key=_key, reverse=True)
    return PersonBoard(triage=triage, hidden=hidden, dormant=dormant)


# ═════════════════════════════════════════════════════════════════════════════
# 병합 제안 — 회수 지향 최근접 이웃 (§5.5.2 — 임계 무관 top-N)
# ═════════════════════════════════════════════════════════════════════════════
def suggest_merges(*, conn, repo, crypto, engine, config) -> list[MergeSuggestion]:
    """잠정 인물별 최근접 이웃 top-N 병합 제안을 만든다(회수 지향 — §5.5.2·§4.7).

    over-split·cannot-link 거짓 분열·정식 교인 중복 창설을 사람이 회수하도록, 각 잠정
    인물의 최근접 이웃을 **임계 무관**(사람 확인 전제 — 제안 임계 ≠ 링크 임계)으로
    제시한다. [0.30,0.45)·<0.30 분열 쌍도 사각 없이 후보로 떠오른다(유사도가 낮을수록
    순위가 밀릴 뿐 컷으로 사라지지 않음).

    풀(§5.5.2 R2A-7):
      · **§7.1 triage 숨김과 무관하게 전체 잠정 인물 대상**(저출석 분열쌍·재등장쌍
        포함 — 숨김이 회수를 막으면 over-split 영구 고착).
      · 이웃 풀 = 잠정 인물 갤러리(생체 보유분). 정식 교인 갤러리 통합은 별도 단계로
        남긴다(본 구현은 잠정∩잠정 회수에 집중 — 정식 교인 닮음 제안은 §7.1 이름
        부여 시 동명 검색이 보조). [정식 교인 포함 확장점은 docstring 으로 명시.]

    유사도 = exemplar 교차 **max-link**(두 인물 exemplar 쌍 중 최고 compare). 갤러리를
    **1회 복호**해(매 쌍 재복호 금지) match_gallery 류 최근접으로 산출한다. 동시 등장
    기록이 있는 쌍은 co_appearance=True 표식만 달고 제외하지 않는다(override 정합).

    Args:
        conn: 단일 연결(읽기 전용).
        repo: app.db.repository 모듈.
        crypto: Crypto(잠정 갤러리·대표 crop 복호).
        engine: FaceEngine(compare 유사도 원천 — 추상화 준수, 엔진 교체 2일).
        config: config 모듈(SUGGEST_MERGE_TOP_N 주입).

    Returns:
        MergeSuggestion 목록(member_a < member_b 정규화·중복 제거, score desc 정렬).
        대표 crop 은 표시 시점 복호(표시 후 폐기 — D-13). 잠정 인물 < 2명이면 빈 목록.
    """
    top_n = int(getattr(config, "SUGGEST_MERGE_TOP_N", 3))
    engine_id = getattr(engine, "engine_id", None) or getattr(engine, "name", "opencv_sface")

    # 전체 잠정 인물(triage 무관) — 생체 보유분만 갤러리에 든다(휴면 자연 제외).
    # 미래 시점(as_of)을 줘 보존상한 도래분도 회수 후보에 포함(임계 무관 정신).
    far_future = "9999-12-31T23:59:59"
    gallery_enc = repo.load_provisional_gallery_enc(conn, engine_id, as_of=far_future)
    if len(gallery_enc) < 2:
        return []

    # 1회 복호 — {member_id: [임베딩(np)...]}. 매 쌍 재복호 금지(§4.9).
    gallery: dict[int, list] = {}
    for mid, enc_list in gallery_enc.items():
        vecs = [crypto.decrypt_embedding(blob) for blob in enc_list]
        if vecs:
            gallery[int(mid)] = vecs

    member_ids = sorted(gallery.keys())
    # 동시 등장 쌍(경고 표식 — 제외 안 함).
    co_pairs = _co_appearance_pairs(conn, member_ids)

    # 인물 쌍 max-link 유사도(상삼각만 — 대칭). i<j.
    pair_scores: dict[tuple[int, int], float] = {}
    for ai in range(len(member_ids)):
        a = member_ids[ai]
        for bi in range(ai + 1, len(member_ids)):
            b = member_ids[bi]
            best = float("-inf")
            for ea in gallery[a]:
                for eb in gallery[b]:
                    s = engine.compare(ea, eb)
                    if s > best:
                        best = s
            pair_scores[(a, b)] = best

    # 인물별 top-N 이웃을 모아 제안 쌍 집합을 만든다(중복 쌍은 1회만 — 정규화).
    chosen: set[tuple[int, int]] = set()
    for a in member_ids:
        # a 의 이웃 후보(점수 desc → 상대 member_id asc tie-break — 결정적).
        neighbors = []
        for b in member_ids:
            if b == a:
                continue
            key = (min(a, b), max(a, b))
            neighbors.append((pair_scores[key], b))
        neighbors.sort(key=lambda t: (-t[0], t[1]))
        for score, b in neighbors[:top_n]:
            chosen.add((min(a, b), max(a, b)))

    # 제안 쌍 → MergeSuggestion(대표 crop 표시 시점 복호 — 표시 후 폐기).
    suggestions: list[MergeSuggestion] = []
    for a, b in chosen:
        suggestions.append(
            MergeSuggestion(
                member_a=a,
                member_b=b,
                score=float(pair_scores[(a, b)]),
                co_appearance=(a, b) in co_pairs,
                crop_a_png=_rep_crop_png(conn, repo, crypto, a),
                crop_b_png=_rep_crop_png(conn, repo, crypto, b),
            )
        )
    # 정렬: 유사도 desc → (a,b) asc(결정적).
    suggestions.sort(key=lambda s: (-s.score, s.member_a, s.member_b))
    return suggestions


def _rep_crop_png(conn, repo, crypto, member_id: int) -> bytes | None:
    """대표 crop 을 표시 시점 복호해 PNG bytes 로 반환한다(없거나 실패면 None — D-13)."""
    rep = repo.get_representative_face(conn, member_id)
    if rep is None or rep.crop_enc is None:
        return None
    try:
        return crypto.decrypt_image(rep.crop_enc)
    except Exception:
        return None
