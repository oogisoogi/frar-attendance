"""notion_export.py — Notion 출석 DB 페이로드 빌더 (순수·오프라인·생체경계 강제).

⒟ Notion 연동의 **순수 로직**만 둔다(네트워크 0 — 실 전송은 scripts CLI 가 담당).
이 분리로 페이로드 생성·멱등 분기·경계 화이트리스트를 네트워크 없이 회귀로 고정한다.

★절대경계(생체0·D-13·타협불가):
  외부(Notion)로 나가는 행 속성은 **allowed_fields(day_labels)** = 고정 4필드(이름·교구·
  목장·직분) + 동적 주차 컬럼(YYMMDD·services.date 산출)뿐이다. build_row_properties 는
  그 외 어떤 키도 만들지 않으며, 입력에 임베딩·사진·점수·sha·member_id 가 섞여 있어도
  **무시**한다(화이트리스트 통과만). 빌더가 생체/식별 키를 절대 직렬화하지 않음을 회귀가 검증.

토큰 보안: 이 모듈은 토큰을 다루지 않는다(CLI 가 .env.local 에서 읽음). mask_secret 만
제공해 어떤 로깅도 평문을 남기지 않게 돕는다.
"""

from __future__ import annotations

import csv as _csv

# Notion REST 안정 버전(헤더 Notion-Version).
NOTION_VERSION = "2022-06-28"
# 부모 FRAR 페이지 아래 만들 출석 DB 제목(멱등 키 — 같은 제목 재사용).
DB_TITLE = "FRAR 출석부 2주치"
# ★고정 식별 필드(생체0 화이트리스트의 기반). 주차 컬럼(YYMMDD)은 동적으로 더해진다.
BASE_FIELDS = ("이름", "교구", "목장", "직분")


def allowed_fields(day_labels) -> tuple:
    """외부 전송 허용 필드 = 고정 4필드 + 동적 주차(YYMMDD) 컬럼. 이 외 전송 금지(생체0)."""
    return tuple(BASE_FIELDS) + tuple(day_labels)


def mask_secret(token: str | None) -> str:
    """토큰을 로깅·표시용으로 마스킹한다(평문·접두 노출 0 — 길이만)."""
    if not token:
        return "***(none)"
    return f"***({len(token)} chars)"


def build_database_payload(parent_id: str, day_labels, title: str = DB_TITLE) -> dict:
    """부모 페이지 아래 출석 DB 를 만드는 POST /v1/databases 페이로드.

    스키마: 이름(title)·교구(select)·목장(select)·직분(rich_text)·<YYMMDD…>(select).
    주차 컬럼명은 services.date 동적 산출(하드코딩 Day1/Day2 폐기). select 옵션(O/검수대기)
    은 첫 사용 시 Notion 자동 생성.
    """
    props = {
        "이름": {"title": {}},
        "교구": {"select": {}},
        "목장": {"select": {}},
        "직분": {"rich_text": {}},
    }
    for label in day_labels:
        props[label] = {"select": {}}
    return {
        "parent": {"type": "page_id", "page_id": parent_id},
        "title": [{"type": "text", "text": {"content": title}}],
        "properties": props,
    }


def build_row_properties(row: dict, day_labels) -> dict:
    """csv 1행 → Notion page properties(화이트리스트 = 4고정 + 주차 컬럼만·생체0).

    · 이름=title · 교구/목장=select(빈값 생략) · 직분=rich_text(빈값=빈 배열)
    · <YYMMDD>=select(O|검수대기·공란은 속성 생략=blank). 그 외 키(임베딩·점수·member_id
      등)는 절대 직렬화하지 않는다.
    """
    name = (row.get("이름") or "").strip()
    props: dict = {"이름": {"title": [{"text": {"content": name}}]}}

    gugu = (row.get("교구") or "").strip()
    if gugu:
        props["교구"] = {"select": {"name": gugu}}
    mokjang = (row.get("목장") or "").strip()
    if mokjang:
        props["목장"] = {"select": {"name": mokjang}}

    title = (row.get("직분") or "").strip()
    props["직분"] = {"rich_text": ([{"text": {"content": title}}] if title else [])}

    for day in day_labels:
        v = (row.get(day) or "").strip()
        if v:  # 공란(미검출)은 생략 = Notion select blank.
            props[day] = {"select": {"name": v}}

    # ★경계 강제: 화이트리스트(4고정 + 주차) 밖 키는 만들지 않는다(불변식 — 회귀 검증).
    assert set(props).issubset(set(allowed_fields(day_labels))), "비허용 필드 누출(생체경계 위반)"
    return props


def classify_upsert(existing_names: set, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """멱등 분기 — 기존 이름은 update, 신규 이름은 create(중복행 0)."""
    creates, updates = [], []
    for r in rows:
        nm = (r.get("이름") or "").strip()
        (updates if nm in existing_names else creates).append(r)
    return creates, updates


def csv_day_labels(text: str) -> list:
    """notion-seed csv 헤더에서 주차(YYMMDD) 컬럼을 동적 추출(고정 4필드 제외)."""
    reader = _csv.DictReader(text.splitlines())
    header = reader.fieldnames or []
    return [c for c in header if c not in BASE_FIELDS]


def read_seed_csv(text: str) -> list[dict]:
    """notion-seed csv → 행 리스트(고정 4필드 + 동적 주차 컬럼). 화이트리스트 외 무시."""
    labels = csv_day_labels(text)
    keep = allowed_fields(labels)
    reader = _csv.DictReader(text.splitlines())
    rows: list[dict] = []
    for raw in reader:
        rows.append({k: (raw.get(k) or "") for k in keep})
    return rows


def build_metrics_note(m: dict) -> str:
    """⑧ 노션 지표 노트(집계 수치만·생체0) — DB description 멱등 갱신용.

    입력 m: {day_labels, net{day:int}, svc{day:{'1부':int,'2부':int}}, newcomer:int,
    newcomer_threshold:float, pool{day:int}}. ★숫자·라벨만 — 이름·member_id·임베딩/사진/
    점수 0(거짓확정0: O=확정만·④는 추정 라벨 명시). report 단일출처로 대시보드와 일관.
    """
    days = list(m.get("day_labels", []))
    net = m.get("net", {})
    svc = m.get("svc", {})
    pool = m.get("pool", {})
    thr = m.get("newcomer_threshold", 0.0)
    lines = [
        "[FRAR 출석 지표]",
        "③ 순출석(1·2부 중복제외): " + " · ".join(f"{d} {int(net.get(d, 0))}" for d in days),
        "② 예배별 확정 출석: " + " / ".join(
            f"{d} 1부 {int(svc.get(d, {}).get('1부', 0))}·2부 {int(svc.get(d, {}).get('2부', 0))}"
            for d in days
        ),
        f"④ 새신자 가능성(교적 명단 미매칭·최선매칭<{thr:.3f}·추정·검수 유도): {int(m.get('newcomer', 0))}명",
        "검수대기 잠정(미확인): " + " · ".join(f"{d} {int(pool.get(d, 0))}" for d in days),
        "※ O=자동확정+검수확정만(거짓확정0)·④는 추정(자동등록 0)·임베딩/사진/생체 미전송(로컬).",
    ]
    return "\n".join(lines)


def provisional_note_text(summary: dict) -> str:
    """미확인 잠정(이름無)을 Notion 노트에 넣을 텍스트(은폐0·생체0·카운트만)."""
    pool = summary.get("provisional_pool", {})
    parts = " · ".join(f"{d} {int(pool.get(d, 0))}명" for d in summary.get("day_labels", []))
    return (
        "거짓확정 0: O = 확정(자동확정 + 교역자 확정)만. pending 은 검수대기. "
        f"미확인 잠정(영상 검출·이름 미확정)은 명단행 밖 검수대기 집계 — {parts}. "
        "임베딩·사진·생체는 전송하지 않음(로컬 전용)."
    )
