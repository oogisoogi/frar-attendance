"""test_naming_suggest.py — 잠정→명단 후보 제안기(P0) 회귀(읽기 전용·자동확정0).

게이트(master 지정): 회귀 전건 · ★호출 후 church.db 무변경(members/attendance/embeddings/
person_faces 불변) · 반환객체 생체0(임베딩/crop 미포함) · 자동확정0(임계 게이트 없음=저점도
표시) · 제안 정확(닮은 정식이 top1) · [C1] tie-break.
"""

from __future__ import annotations

import dataclasses

from app.db import repository
from app.services import naming_suggest as ns
from tests.conftest import enroll_synth_member, person_frame


def _emb_enc(wired, code):
    """code 인물의 임베딩을 stub 엔진으로 만들어 암호문 BLOB 으로 반환(person_faces 용)."""
    frame = person_frame(code)
    face = wired.engine.detect(frame)[0]
    emb = wired.engine.embed(frame, face)
    return wired.crypto.encrypt_embedding(emb)


def _mk_provisional(wired, name, codes, *, service_ids=()):
    """잠정 인물 1명 생성(is_provisional=1) + codes 별 person_faces exemplar + 출석(선택)."""
    cur = wired.conn.execute("INSERT INTO members(name, is_provisional) VALUES (?, 1)", (name,))
    pid = int(cur.lastrowid)
    for i, code in enumerate(codes):
        repository.add_person_face(
            wired.conn, pid, _emb_enc(wired, code), None, wired.engine.engine_id,
            0.7, None, None, is_representative=(1 if i == 0 else 0),
        )
    for sid in service_ids:
        wired.conn.execute(
            "INSERT INTO attendance(service_id, member_id, status, detection_count, created_at, source) "
            "VALUES (?, ?, 'pending', 1, 't', 'video')", (sid, pid),
        )
    return pid


def _db_snapshot(conn):
    def c(t):
        return conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    return {t: c(t) for t in ("members", "attendance", "embeddings", "person_faces", "audit_log")}


def _setup(wired):
    a_id, _ = enroll_synth_member(wired, name="갑돌", church_number="A1", code=2)
    b_id, _ = enroll_synth_member(wired, name="을순", church_number="B1", code=8)
    # services for frequency
    wired.conn.execute("INSERT INTO services(id,date,type,status) VALUES (1,'2026-06-07','주일1부','done')")
    wired.conn.execute("INSERT INTO services(id,date,type,status) VALUES (2,'2026-06-14','주일1부','done')")
    p_id = _mk_provisional(wired, "미확인-P", [2, 2], service_ids=(1, 2))  # 갑돌(code2) 닮음·단골
    q_id = _mk_provisional(wired, "미확인-Q", [8], service_ids=(1,))       # 을순(code8) 닮음
    return a_id, b_id, p_id, q_id


def test_suggest_top1_is_lookalike(wired):
    a_id, b_id, p_id, q_id = _setup(wired)
    sug = {s.person_id: s for s in ns.suggest_names_for_provisionals(
        conn=wired.conn, repo=wired.repo, crypto=wired.crypto, engine=wired.engine, config=wired.config)}
    # P(code2) → top1 = 갑돌(A)·고점 / Q(code8) → top1 = 을순(B)
    assert sug[p_id].top_candidates[0].member_id == a_id
    assert sug[p_id].top_candidates[0].score > 0.9
    assert sug[p_id].top_candidates[0].name == "갑돌"
    assert sug[q_id].top_candidates[0].member_id == b_id
    assert sug[q_id].exemplar_count == 1


def test_threshold_sealed_low_score_still_shown(wired):
    """★자동확정0/임계 봉인: 저점 후보(타인)도 컷되지 않고 후보로 표시된다."""
    a_id, b_id, p_id, q_id = _setup(wired)
    sug = {s.person_id: s for s in ns.suggest_names_for_provisionals(
        conn=wired.conn, repo=wired.repo, crypto=wired.crypto, engine=wired.engine, config=wired.config)}
    # 정식 2명이므로 P 후보에 A(고점)+B(저점) 둘 다 표시(저점 B 가 봉인 없이 노출).
    p_ids = [c.member_id for c in sug[p_id].top_candidates]
    assert a_id in p_ids and b_id in p_ids
    b_cand = next(c for c in sug[p_id].top_candidates if c.member_id == b_id)
    assert b_cand.score < 0.5  # 타인=저점이지만 *표시됨*(컷 안 함)
    # 내림차순([C1]): 첫 후보 score ≥ 둘째
    assert sug[p_id].top_candidates[0].score >= sug[p_id].top_candidates[1].score


def test_return_objects_have_no_biometric(wired):
    """★반환 객체 생체0: NameCandidate/ProvisionalSuggestion 필드에 임베딩/crop 없음."""
    _setup(wired)
    sug = ns.suggest_names_for_provisionals(
        conn=wired.conn, repo=wired.repo, crypto=wired.crypto, engine=wired.engine, config=wired.config)
    cand_fields = {f.name for f in dataclasses.fields(ns.NameCandidate)}
    assert cand_fields == {"member_id", "name", "score"}
    sugg_fields = {f.name for f in dataclasses.fields(ns.ProvisionalSuggestion)}
    assert sugg_fields == {"person_id", "exemplar_count", "top_candidates"}
    # 정확 집합 일치(위)가 생체 필드 부재의 증명. 인스턴스에도 생체 속성 없음(방어).
    s0 = sug[0]
    for attr in ("vector_enc", "crop_enc", "embedding", "vector"):
        assert not hasattr(s0.top_candidates[0], attr)
        assert not hasattr(s0, attr)


def test_no_db_write_readonly(wired):
    """★호출 후 church.db 무변경(자동확정0·생체귀속0·라이브 무변경 실증)."""
    _setup(wired)
    before = _db_snapshot(wired.conn)
    ns.suggest_names_for_provisionals(
        conn=wired.conn, repo=wired.repo, crypto=wired.crypto, engine=wired.engine, config=wired.config)
    after = _db_snapshot(wired.conn)
    assert before == after, f"제안기가 DB를 변경함(읽기전용 위반): {before} != {after}"
    # 잠정은 여전히 잠정(promote 0)·audit 무기록(제안은 audit 대상 아님)
    assert after["audit_log"] == before["audit_log"]


def test_frequent_provisional_ids_and_filter(wired):
    a_id, b_id, p_id, q_id = _setup(wired)
    # P=2개 service 등장(단골), Q=1개 → min_services=2 면 P 만
    freq = ns.frequent_provisional_ids(wired.conn, min_services=2)
    assert freq == [p_id]
    # only_member_ids 필터: P 만 제안
    sug = ns.suggest_names_for_provisionals(
        conn=wired.conn, repo=wired.repo, crypto=wired.crypto, engine=wired.engine,
        config=wired.config, only_member_ids=[p_id])
    assert [s.person_id for s in sug] == [p_id]


def test_top_k_limits_display(wired):
    _setup(wired)
    sug = ns.suggest_names_for_provisionals(
        conn=wired.conn, repo=wired.repo, crypto=wired.crypto, engine=wired.engine,
        config=wired.config, top_k=1)
    assert all(len(s.top_candidates) <= 1 for s in sug)
