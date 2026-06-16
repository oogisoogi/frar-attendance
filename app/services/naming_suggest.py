"""naming_suggest.py — 잠정 인물 → 명단 후보 *제안*기 (검수 P0·읽기 전용·제안만).

영상에서 자동 검출된 **잠정 인물**(이름 미확정·exemplar 보유)을, 정식+사진 갤러리와
생체 비교해 "이 잠정 = 명단의 누구?" **상위 N 후보(점수 포함)** 를 *제안*만 한다.

★거짓확정 0 / D-2(타협불가):
  · 이 모듈은 **자동 확정을 절대 하지 않는다**. 임계로 후보를 거르지도 않는다(외부 GT
    보정 전 임계 봉인) — 저점 후보도 순위만 밀릴 뿐 *표시*된다. 확정은 교역자 1클릭
    (후속 P1 UI·P2 promote)뿐이며, 이 함수는 *추천 리스트*만 만든다.
  · **church.db 쓰기 0 · Notion 쓰기 0 · promote 0 · name 0.** 순수 읽기.
  · 생체는 **읽기(복호 후 비교)만**·평문 비영속: 복호 임베딩은 지역변수로만 존재하고
    반환 객체에는 **member_id·이름·점수만** 담는다(임베딩·crop 미포함).

알고리즘(match_gallery max-rule[C1] 재사용):
  정식 갤러리(load_gallery_enc·[D2] 동의 필터)와 잠정 exemplar(load_provisional_gallery_enc)
  를 각 1회 복호 → 각 정식 member 점수 = (잠정 exemplar × member 임베딩) engine.compare 의
  **max**(member 당 1점 환원) → 내림차순·[C1] 동점 member_id 오름차순 → 상위 top_k.

로컬 전용(절대원칙 1): 네트워크 0. GPU 비의존(엔진 보장). 신규 의존성 0.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# 잠정 갤러리 로드 시 보존상한 도래분도 포함(제안은 임계·만료 무관 — 사람 확인 전제).
_FAR_FUTURE = "9999-12-31T23:59:59"


@dataclass(frozen=True)
class NameCandidate:
    """제안 후보 1건 — 명단(정식) 교인. ★생체 미포함(member_id·이름·점수만)."""

    member_id: int
    name: str | None
    score: float  # (잠정 exemplar × member 임베딩) compare 의 max. 표시 보조(확정 임계 아님)


@dataclass(frozen=True)
class ProvisionalSuggestion:
    """잠정 인물 1명에 대한 명단 후보 제안(상위 top_k). ★생체 미포함."""

    person_id: int  # 잠정 member_id(가명)
    exemplar_count: int
    top_candidates: tuple  # NameCandidate ... (내림차순·[C1], 길이 ≤ top_k)


def frequent_provisional_ids(conn, *, min_services: int) -> list[int]:
    """min_services 개 이상의 예배에 등장한 잠정 인물 id 목록(단골 우선 타깃·읽기)."""
    rows = conn.execute(
        "SELECT a.member_id FROM attendance a JOIN members m ON a.member_id = m.id "
        "WHERE m.is_provisional = 1 GROUP BY a.member_id "
        "HAVING COUNT(DISTINCT a.service_id) >= ? ORDER BY a.member_id ASC",
        (min_services,),
    ).fetchall()
    return [int(r[0]) for r in rows]


def suggest_names_for_provisionals(
    *, conn, repo, crypto, engine, config,
    only_member_ids=None, top_k: int = 3, as_of: str | None = None,
) -> list[ProvisionalSuggestion]:
    """잠정 인물별 명단 후보 상위 top_k 를 *제안*한다(읽기 전용·자동확정 0·임계 봉인).

    Args:
        conn: 단일 연결(읽기 전용 — 이 함수는 쓰기 0).
        repo: app.db.repository 모듈.
        crypto: Crypto(갤러리·exemplar 복호 — 평문 비영속).
        engine: FaceEngine(compare 유사도 원천 — 추상화 준수).
        config: config 모듈(시그니처 정합·현재 미사용 파라미터 예비).
        only_member_ids: 제안 대상 잠정 id(예: 단골 69명). None 이면 전체 잠정.
        top_k: 후보 표시 개수(확정 게이트 아님 — 표시 한도일 뿐).
        as_of: 정식 갤러리 [D2] 필터 기준 시각(기본 현재 — active+미만료 동의 포함).

    Returns:
        ProvisionalSuggestion 목록(생체 미포함 — member_id·이름·점수만). 쓰기 0.
    """
    _ = config  # 시그니처 계약(예비).
    engine_id = getattr(engine, "engine_id", None) or getattr(engine, "name", "opencv_sface")
    as_of = as_of or datetime.now().isoformat()

    # 정식+사진 갤러리 1회 복호([D2] active+미만료 동의 필터). {member_id: [emb(np)...]}.
    formal_enc = repo.load_gallery_enc(conn, engine_id, as_of=as_of)
    formal: dict[int, list] = {}
    names: dict[int, str | None] = {}
    for mid, enc_list in formal_enc.items():
        vecs = [crypto.decrypt_embedding(b) for b in enc_list]
        if vecs:
            formal[int(mid)] = vecs
            m = repo.get_member(conn, int(mid))
            names[int(mid)] = (m.name if m is not None else None)

    # 잠정 exemplar 갤러리 1회 로드(보존상한 무관 — 제안은 임계·만료 무관).
    prov_enc = repo.load_provisional_gallery_enc(conn, engine_id, as_of=_FAR_FUTURE)
    targets = (
        [int(x) for x in only_member_ids]
        if only_member_ids is not None
        else [int(k) for k in prov_enc]
    )

    out: list[ProvisionalSuggestion] = []
    for pid in targets:
        enc_list = prov_enc.get(pid)
        if not enc_list:
            continue
        exemplars = [crypto.decrypt_embedding(b) for b in enc_list]  # 평문·지역·비영속
        if not exemplars or not formal:
            out.append(ProvisionalSuggestion(person_id=pid, exemplar_count=len(exemplars), top_candidates=()))
            continue
        # member-max 집계(match_gallery step1) — 임계로 거르지 않음(저점도 후보·봉인).
        scored: list[tuple[int, float]] = []
        for mid, embs in formal.items():
            best = max(
                (float(engine.compare(ex, fe)) for ex in exemplars for fe in embs),
                default=None,
            )
            if best is not None:
                scored.append((mid, best))
        # 내림차순·[C1] 동점 member_id 오름차순 → 상위 top_k(표시 한도·확정 게이트 아님).
        scored.sort(key=lambda t: (-t[1], t[0]))
        top = tuple(
            NameCandidate(member_id=mid, name=names.get(mid), score=score)
            for mid, score in scored[:top_k]
        )
        out.append(ProvisionalSuggestion(person_id=pid, exemplar_count=len(exemplars), top_candidates=top))
    return out
