"""verification.py — 영상-only 출석부 검증지표 계층 (V0 · 읽기전용).

설계 SOT: docs/design-video-only-attendance.md §2.6/§5(V0) + 적대검증 REVIEW(§D GO조건).
운영자 승인 2026-06-14: V0부터(자동확정 보류·외부 GT 우선).

목적: "영상만으로 출석부가 충분한가"를 **수치로 측정**하기 위한 읽기전용 계층. 현 baseline
(전건 pending율·로스터 중복률·검출 분포·측정가능 정밀도·창설-auto 노출)을 Day1/Day2 기존
데이터로 산출한다. **DB 무변경·벡터 무접촉(복호는 메모리만·중복률 산출 시)·네트워크 0**.

경계(절대):
  - **읽기전용**: INSERT/UPDATE/DELETE 0. 모든 SQL 은 SELECT(파라미터 바인딩 — 인젝션 0).
  - **벡터 ADD/수정 0**: 중복률은 person_faces 암호문을 메모리에서 복호해 유사도만 계산하고
    버린다(D-13 평문 비영속 — 디스크/외부 0). crypto 미주입 시 중복률은 None(스킵).
  - **자기참조 한계 명시**(REVIEW §B): 여기서 나오는 정밀도/재현율은 *검출된 얼굴* 기준이며,
    검출 안 된 출석자(측면·후면·가림)는 측정 불가다. 재현율의 참값은 **외부 수기 GT**로만
    잡힌다 — 본 계층의 모든 '정밀도'는 그 한계를 달고 보고된다.

로컬 전용(절대원칙 1)·Mac+Win(절대원칙 4: 표준 sqlite3·numpy).
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: 로스터 중복률(과분리) 측정용 max-exemplar 유사도 임계 후보.
#:   0.363=MATCH_THRESHOLD(체이닝 과병합 하한) ~ 0.55(거의 미병합 상한). 단일연결 한계 명시.
_DUP_THRESHOLDS = (0.40, 0.45, 0.50, 0.55)

#: 출석 status 정본(schema attendance L117 — auto|pending|manual_confirmed|manual_rejected).
_STATUSES = ("auto", "pending", "manual_confirmed", "manual_rejected")


# ═════════════════════════════════════════════════════════════════════════════
# 자료구조 (frozen — 읽기전용 산출. 외부 전송·영속 금지)
# ═════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class StatusBreakdown:
    """예배별/전체 출석 status 분해 + pending율·auto율."""
    service_id: int | None          # None=전체 합계
    date: str | None
    type: str | None
    counts: dict                    # {status: n}
    total: int
    pending_rate: float             # pending / total
    auto_rate: float                # auto / total
    confirmed_rate: float           # (auto+manual_confirmed) / total


@dataclass(frozen=True)
class CreationAutoExposure:
    """창설-auto 노출(REVIEW C-1 — 거짓확정0 최대 구멍의 정량화).

    창설 출석 = 그 영상에서 처음 생성된 잠정(created_from_service_id==service_id)의
    status='auto' 행. 임계·마진·established **게이트 0개**의 무조건 auto다(processing.py
    L757-767). 이 수가 클수록 무방비 자동확정 비중이 크다.
    """
    service_id: int
    date: str
    type: str
    founding_auto: int              # 창설-auto 출석 수(무게이트)
    matched_auto: int               # 그 외 auto(정식 등 — 게이트 있음)
    total_auto: int


@dataclass(frozen=True)
class RosterDuplication:
    """로스터 과분리(중복) — 잠정 인물 병합 시 distinct 수(connected-components).

    단일연결 한계: 낮은 임계는 체이닝으로 과병합(하한), 높은 임계는 미병합(상한).
    진짜 distinct 는 이 사이 + **외부 GT 로만 확정**(REVIEW §B). 중복률은 추정 폭으로 보고.
    """
    provisional_total: int
    exemplar_total: int
    distinct_by_threshold: dict     # {threshold: components}
    note: str


@dataclass(frozen=True)
class DetectionDistribution:
    """검출 분포 — 잠정 exemplar 품질·인당 템플릿 수·미식별·검출횟수 분포."""
    person_faces_total: int
    exemplars_per_person: dict      # {"min/median/max": ...}
    quality_buckets: dict           # {"<0.4": n, "0.4-0.6": n, ...}
    unknowns_total: int
    detection_count_dist: dict      # attendance.detection_count {min/median/max/mean}


@dataclass(frozen=True)
class MeasurablePrecision:
    """측정 가능한 정밀도(자기참조 한계 명시 — 외부 GT 아님).

    현 단계는 교역자 전수검수 미완(manual 거의 0)이라 정밀도 분모가 빈약하다 → 대부분
    N/A 로 정직 보고. auto→manual_rejected(조용한 오확정 포착분)만 실측 가능.
    """
    auto_total: int
    auto_rejected: int              # auto 였다가 manual_rejected 된 수(거짓양성 포착분)
    auto_precision_proxy: float | None   # 1 - auto_rejected/auto_total (None=분모0)
    manual_confirmed: int
    manual_rejected: int
    review_coverage: float          # (manual_confirmed+manual_rejected)/total = 검수 진행률
    caveat: str


@dataclass(frozen=True)
class BaselineReport:
    """V0 baseline 종합(읽기전용)."""
    date_from: str
    date_to: str
    per_service_status: tuple
    total_status: StatusBreakdown
    creation_auto: tuple
    duplication: RosterDuplication | None
    detection: DetectionDistribution
    precision: MeasurablePrecision
    interpretation: tuple = field(default_factory=tuple)


# ═════════════════════════════════════════════════════════════════════════════
# 측정 함수 (전부 SELECT — 읽기전용)
# ═════════════════════════════════════════════════════════════════════════════
def _services_in_range(conn, date_from, date_to):
    return conn.execute(
        "SELECT id, date, type FROM services WHERE date >= ? AND date <= ? "
        "ORDER BY date, id", (date_from, date_to),
    ).fetchall()


def status_breakdown(conn, *, date_from, date_to) -> tuple:
    """예배별 + 전체 출석 status 분해(pending율·auto율·확정율)."""
    out = []
    agg = {s: 0 for s in _STATUSES}
    for sid, sdate, stype in _services_in_range(conn, date_from, date_to):
        rows = conn.execute(
            "SELECT status, COUNT(*) FROM attendance WHERE service_id = ? GROUP BY status",
            (sid,),
        ).fetchall()
        counts = {s: 0 for s in _STATUSES}
        for st, n in rows:
            counts[st] = counts.get(st, 0) + n
            agg[st] = agg.get(st, 0) + n
        total = sum(counts.values())
        out.append(StatusBreakdown(
            service_id=sid, date=sdate, type=stype, counts=counts, total=total,
            pending_rate=(counts["pending"] / total) if total else 0.0,
            auto_rate=(counts["auto"] / total) if total else 0.0,
            confirmed_rate=((counts["auto"] + counts["manual_confirmed"]) / total) if total else 0.0,
        ))
    gtotal = sum(agg.values())
    total_bd = StatusBreakdown(
        service_id=None, date=date_from, type="ALL", counts=agg, total=gtotal,
        pending_rate=(agg["pending"] / gtotal) if gtotal else 0.0,
        auto_rate=(agg["auto"] / gtotal) if gtotal else 0.0,
        confirmed_rate=((agg["auto"] + agg["manual_confirmed"]) / gtotal) if gtotal else 0.0,
    )
    return tuple(out), total_bd


def creation_auto_exposure(conn, *, date_from, date_to) -> tuple:
    """창설-auto 노출 정량화(REVIEW C-1 — 무게이트 auto 비중)."""
    out = []
    for sid, sdate, stype in _services_in_range(conn, date_from, date_to):
        founding = conn.execute(
            "SELECT COUNT(*) FROM attendance a JOIN members m ON m.id = a.member_id "
            "WHERE a.service_id = ? AND a.status = 'auto' AND m.is_provisional = 1 "
            "AND m.created_from_service_id = ?",
            (sid, sid),
        ).fetchone()[0]
        total_auto = conn.execute(
            "SELECT COUNT(*) FROM attendance WHERE service_id = ? AND status = 'auto'",
            (sid,),
        ).fetchone()[0]
        out.append(CreationAutoExposure(
            service_id=sid, date=sdate, type=stype,
            founding_auto=founding, matched_auto=total_auto - founding, total_auto=total_auto,
        ))
    return tuple(out)


def roster_duplication(conn, crypto, *, thresholds=_DUP_THRESHOLDS) -> RosterDuplication | None:
    """잠정 로스터 과분리율 — max-exemplar 유사도 connected-components(임계별 distinct).

    crypto 미주입 시 None(복호 불가). 복호는 메모리만(평문 비영속 — D-13).
    """
    if crypto is None:
        return None
    import numpy as np

    prov = [r[0] for r in conn.execute(
        "SELECT id FROM members WHERE is_provisional = 1 ORDER BY id")]
    embs = {}
    exemplar_total = 0
    for mid in prov:
        vs = []
        for (blob,) in conn.execute(
            "SELECT vector_enc FROM person_faces WHERE member_id = ?", (mid,)):
            v = crypto.decrypt_embedding(bytes(blob)).astype(np.float64)
            n = np.linalg.norm(v)
            if n > 0:
                vs.append(v / n)
        if vs:
            embs[mid] = np.vstack(vs)
            exemplar_total += len(vs)
    ids = list(embs)

    def components(T):
        parent = {i: i for i in ids}
        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]; x = parent[x]
            return x
        for i in range(len(ids)):
            Ai = embs[ids[i]]
            for j in range(i + 1, len(ids)):
                if float((Ai @ embs[ids[j]].T).max()) >= T:
                    ra, rb = find(ids[i]), find(ids[j])
                    if ra != rb:
                        parent[ra] = rb
        return len({find(i) for i in ids})

    dist = {round(T, 3): components(T) for T in thresholds}
    return RosterDuplication(
        provisional_total=len(prov), exemplar_total=exemplar_total,
        distinct_by_threshold=dist,
        note=("단일연결 connected-components: 낮은 임계=체이닝 과병합(하한), 높은 임계="
              "미병합(상한). 진짜 distinct 는 이 사이 + 외부 GT 로만 확정."),
    )


def detection_distribution(conn) -> DetectionDistribution:
    """검출 분포 — exemplar 품질·인당 템플릿·미식별·검출횟수."""
    import statistics as st

    pf_total = conn.execute("SELECT COUNT(*) FROM person_faces").fetchone()[0]
    per = [r[0] for r in conn.execute(
        "SELECT COUNT(*) FROM person_faces GROUP BY member_id")]
    epp = {
        "min": min(per) if per else 0,
        "median": st.median(per) if per else 0,
        "max": max(per) if per else 0,
    }
    quals = [r[0] for r in conn.execute(
        "SELECT quality FROM person_faces WHERE quality IS NOT NULL")]
    buckets = {"<0.4": 0, "0.4-0.6": 0, "0.6-0.8": 0, ">=0.8": 0}
    for q in quals:
        if q < 0.4: buckets["<0.4"] += 1
        elif q < 0.6: buckets["0.4-0.6"] += 1
        elif q < 0.8: buckets["0.6-0.8"] += 1
        else: buckets[">=0.8"] += 1
    unknowns = conn.execute("SELECT COUNT(*) FROM unknowns").fetchone()[0]
    dc = [r[0] for r in conn.execute(
        "SELECT detection_count FROM attendance WHERE detection_count IS NOT NULL")]
    dc_dist = {
        "min": min(dc) if dc else 0, "max": max(dc) if dc else 0,
        "median": st.median(dc) if dc else 0,
        "mean": round(st.mean(dc), 2) if dc else 0,
    }
    return DetectionDistribution(
        person_faces_total=pf_total, exemplars_per_person=epp,
        quality_buckets=buckets, unknowns_total=unknowns, detection_count_dist=dc_dist,
    )


def measurable_precision(conn, *, date_from, date_to) -> MeasurablePrecision:
    """측정 가능한 정밀도(자기참조 한계 — 외부 GT 아님)."""
    svc_ids = [r[0] for r in _services_in_range(conn, date_from, date_to)]
    if not svc_ids:
        return MeasurablePrecision(0, 0, None, 0, 0, 0.0, "기간 내 예배 없음")
    ph = ",".join("?" for _ in svc_ids)
    g = lambda st_: conn.execute(
        f"SELECT COUNT(*) FROM attendance WHERE service_id IN ({ph}) AND status = ?",
        (*svc_ids, st_)).fetchone()[0]
    auto = g("auto"); mc = g("manual_confirmed"); mr = g("manual_rejected")
    total = conn.execute(
        f"SELECT COUNT(*) FROM attendance WHERE service_id IN ({ph})", svc_ids).fetchone()[0]
    # auto→manual_rejected 은 status 가 manual_rejected 로 덮어써져 직접 분리 불가(현 스키마).
    #   verified_by 가 있고 status=manual_rejected 인 행을 '교역자가 뒤집은 것'으로 본다(근사).
    auto_rejected = conn.execute(
        f"SELECT COUNT(*) FROM attendance WHERE service_id IN ({ph}) "
        "AND status = 'manual_rejected'", svc_ids).fetchone()[0]
    review_cov = ((mc + mr) / total) if total else 0.0
    prox = (1 - auto_rejected / auto) if auto else None
    return MeasurablePrecision(
        auto_total=auto, auto_rejected=auto_rejected, auto_precision_proxy=prox,
        manual_confirmed=mc, manual_rejected=mr, review_coverage=review_cov,
        caveat=("정밀도 분모는 *검출된 얼굴*뿐 — 검출 안 된 출석자(측면/후면/가림)는 측정 "
                "불가(재현율 참값=외부 수기 GT). 검수 미완 구간은 auto_precision_proxy 가 "
                "낙관 편향(틀린 auto 가 아직 안 뒤집힘) → blind audit 필요."),
    )


@dataclass(frozen=True)
class BlindAuditItem:
    """blind audit 표본 1건(비식별 — crop 은 UI 가 표시 시점 복호. 여기엔 id·점수만)."""
    service_id: int
    service_type: str
    member_id: int
    is_provisional: int
    max_score: float | None
    detection_count: int | None


def sample_auto_for_blind_audit(conn, *, n, seed, date_from=None, date_to=None) -> tuple:
    """auto 출석 중 **결정적 무작위** n건 표본을 반환한다(CCP-2 — 읽기전용·재현 가능).

    조용한 오확정(auto 인데 틀림)의 발생률을 측정하기 위해, 교역자가 재검수할 auto 표본을
    뽑는다. **결정성**: random.Random(seed) 로만 섞는다(Math.random/시계 금지 — 같은 seed·
    같은 데이터면 같은 표본 → 감사·재현 가능). 표본은 **status='auto'** 출석에서만 뽑는다
    (pending/manual_* 제외 — blind audit 대상은 검수 생략된 auto 다).

    Args:
        n: 표본 수(0 이하면 빈 튜플). 모집단보다 크면 전체.
        seed: 결정적 시드(config.BLIND_AUDIT_SEED 권장).
        date_from/date_to: 기간 필터(None=전체).

    Returns:
        tuple[BlindAuditItem...] — service_id, member_id 순 정렬된 표본(재현 가능).
    """
    import random

    where = ["a.status = 'auto'"]
    params: list = []
    if date_from is not None and date_to is not None:
        where.append("s.date >= ? AND s.date <= ?")
        params += [date_from, date_to]
    rows = conn.execute(
        "SELECT a.service_id, s.type, a.member_id, "
        "  COALESCE(m.is_provisional, 0), a.max_score, a.detection_count "
        "FROM attendance a JOIN services s ON s.id = a.service_id "
        "LEFT JOIN members m ON m.id = a.member_id "
        "WHERE " + " AND ".join(where) +
        " ORDER BY a.service_id, a.member_id",
        params,
    ).fetchall()
    if n is None or n <= 0 or not rows:
        return tuple()
    # 결정적 표본: 고정 정렬된 모집단을 seed 로만 섞어 앞 n 개(재현 가능).
    idx = list(range(len(rows)))
    random.Random(seed).shuffle(idx)
    picked = sorted(idx[: min(n, len(rows))])
    out = []
    for i in picked:
        r = rows[i]
        out.append(BlindAuditItem(
            service_id=int(r[0]), service_type=r[1], member_id=int(r[2]),
            is_provisional=int(r[3]),
            max_score=float(r[4]) if r[4] is not None else None,
            detection_count=int(r[5]) if r[5] is not None else None,
        ))
    return tuple(out)


def blind_audit_results(conn, *, date_from=None, date_to=None) -> dict:
    """기록된 blind audit 판정 집계 — 표본 오확정률(거짓양성률 추정·CCP-2).

    audit_log action='blind_audit' detail 의 pass/fail 을 센다(읽기전용).
    """
    rows = conn.execute(
        "SELECT detail FROM audit_log WHERE action = 'blind_audit'"
    ).fetchall()
    passed = sum(1 for (d,) in rows if d and d.startswith("pass"))
    failed = sum(1 for (d,) in rows if d and d.startswith("fail"))
    total = passed + failed
    return {
        "sampled": total, "pass": passed, "fail": failed,
        "false_positive_rate": (failed / total) if total else None,
        "note": "표본 거짓양성률(검출된 auto 한정 — 검출 안 된 출석자는 외부 GT 몫).",
    }


def run_baseline(conn, repo=None, crypto=None, config=None, *, date_from, date_to) -> BaselineReport:
    """V0 baseline 종합 산출(읽기전용). repo/config 는 시그니처 정합(미사용 가능)."""
    per_svc, total = status_breakdown(conn, date_from=date_from, date_to=date_to)
    ca = creation_auto_exposure(conn, date_from=date_from, date_to=date_to)
    dup = roster_duplication(conn, crypto)
    det = detection_distribution(conn)
    prec = measurable_precision(conn, date_from=date_from, date_to=date_to)
    interp = (
        f"pending율 {total.pending_rate:.0%}(전건 검수 부담) · auto율 {total.auto_rate:.0%}",
        f"창설-auto 노출 합 {sum(c.founding_auto for c in ca)}건(무게이트 — REVIEW C-1)",
        "재현율 참값=외부 수기 GT 필요(영상-only 맹점 측정 불가 — REVIEW §B)",
    )
    return BaselineReport(
        date_from=date_from, date_to=date_to, per_service_status=per_svc,
        total_status=total, creation_auto=ca, duplication=dup, detection=det,
        precision=prec, interpretation=interp,
    )
