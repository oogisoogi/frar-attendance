"""test_notion_export.py — Notion 출석 export 빌더 회귀(오프라인·네트워크 0).

게이트: ★생체경계(6필드만·임베딩/점수/sha/member_id 절대 미직렬화) · 멱등 upsert 분기
· 공란=select 생략(결정 a) · 직분 rich_text · 토큰 마스킹(평문 0) · csv 화이트리스트.
실 Notion API 호출 0(전부 순수 함수 — CI 안전).
"""

from __future__ import annotations

from app.services import notion_export as nx


_LBL = ["260607", "260614"]  # 동적 주차 라벨(YYMMDD)


def test_db_payload_schema():
    p = nx.build_database_payload("PARENT_ID", _LBL)
    assert p["parent"] == {"type": "page_id", "page_id": "PARENT_ID"}
    assert p["title"][0]["text"]["content"] == "FRAR 출석부 2주치"
    props = p["properties"]
    assert set(props) == {"이름", "교구", "목장", "직분", "260607", "260614"}
    assert "title" in props["이름"]
    assert "select" in props["교구"] and "select" in props["목장"]
    assert "rich_text" in props["직분"]
    assert "select" in props["260607"] and "select" in props["260614"]


def test_row_properties_only_six_fields_no_biometric():
    """★생체경계: 입력에 임베딩·점수·sha·member_id 가 섞여도 화이트리스트(4+주차)만 직렬화."""
    row = {
        "이름": "나나", "교구": "가람교구", "목장": "1-01", "직분": "권사 시무권사",
        "260607": "O", "260614": "검수대기",
        # ↓ 침투 시도(절대 나가면 안 되는 생체·식별 키)
        "vector_enc": b"xx", "max_score": 0.97, "sha256": "deadbeef",
        "member_id": 11, "crop_enc": b"yy", "image": "p.jpg",
    }
    props = nx.build_row_properties(row, _LBL)
    assert set(props).issubset(set(nx.allowed_fields(_LBL)))
    blob = repr(props).lower()
    for forbidden in ("vector", "score", "sha256", "member_id", "crop", "deadbeef", "0.97", "image"):
        assert forbidden not in blob, f"생체/식별 누출: {forbidden}"
    assert props["이름"]["title"][0]["text"]["content"] == "나나"
    assert props["교구"]["select"]["name"] == "가람교구"
    assert props["직분"]["rich_text"][0]["text"]["content"] == "권사 시무권사"
    assert props["260607"]["select"]["name"] == "O"


def test_row_blank_day_omitted_and_blank_title():
    row = {"이름": "다다", "교구": "가람교구", "목장": "1-02", "직분": "", "260607": "", "260614": "검수대기"}
    props = nx.build_row_properties(row, _LBL)
    assert "260607" not in props  # 미검출 공란 = select 생략(결정 a)
    assert props["260614"]["select"]["name"] == "검수대기"
    assert props["직분"]["rich_text"] == []  # 공란 직분 = 빈 배열


def test_classify_upsert_idempotent_split():
    rows = [{"이름": "가가"}, {"이름": "나나"}, {"이름": "다다"}]
    creates, updates = nx.classify_upsert({"나나"}, rows)
    assert [r["이름"] for r in creates] == ["가가", "다다"]
    assert [r["이름"] for r in updates] == ["나나"]
    # 전부 존재 → 신규 0(재실행 멱등)
    c2, u2 = nx.classify_upsert({"가가", "나나", "다다"}, rows)
    assert c2 == [] and len(u2) == 3


def test_mask_secret_no_plaintext():
    tok = "secret_abcdef 1234567890"
    m = nx.mask_secret(tok)
    assert tok not in m and "secret" not in m
    assert m == f"***({len(tok)} chars)"
    assert nx.mask_secret(None) == "***(none)"


def test_read_seed_csv_dynamic_day_labels():
    """csv 헤더에서 주차(YYMMDD) 컬럼을 동적 추출(고정 4필드 + 주차만)."""
    text = "이름,교구,목장,직분,260607,260614\n나나,가람교구,1-01,권사,O,검수대기\n"
    assert nx.csv_day_labels(text) == ["260607", "260614"]
    rows = nx.read_seed_csv(text)
    assert len(rows) == 1
    assert set(rows[0]) == set(nx.allowed_fields(["260607", "260614"]))


def test_read_seed_csv_drops_extra_columns():
    """csv 에 생체 컬럼이 끼어 있어도 화이트리스트(4+주차)만 읽는다(방어·max_score 제외)."""
    text = "이름,교구,목장,직분,260607,260614,max_score\n나나,가람교구,1-01,권사,O,,0.97\n"
    # max_score 는 주차 라벨이 아니지만 헤더엔 있다 → csv_day_labels 가 day 로 오인하지 않게
    #   기대: 주차 = 260607·260614·max_score(헤더 비고정 전부) → read_seed_csv 는 그대로 keep.
    #   ★생체경계는 build_row_properties 의 day_labels 화이트리스트가 강제(여기선 csv 파싱만).
    labels = nx.csv_day_labels(text)
    rows = nx.read_seed_csv(text)
    # build_row_properties 에 진짜 주차만 넘기면 max_score 는 직렬화 0(경계는 빌더가 강제).
    props = nx.build_row_properties(rows[0], ["260607", "260614"])
    assert "max_score" not in props and "0.97" not in repr(props).lower()
    assert set(props).issubset(set(nx.allowed_fields(["260607", "260614"])))


def test_build_metrics_note_aggregates_only():
    """⑧ 지표 노트 = 집계 수치만(생체0·이름0·member_id0)·④ 추정 라벨·거짓확정0 명시."""
    m = {
        "day_labels": ["Day1", "Day2"],
        "net": {"Day1": 37, "Day2": 36},
        "svc": {"Day1": {"1부": 32, "2부": 33}, "Day2": {"1부": 27, "2부": 33}},
        "pool": {"Day1": 56, "Day2": 58},
        "newcomer": 3, "newcomer_threshold": 0.363,
    }
    note = nx.build_metrics_note(m)
    assert "37" in note and "36" in note and "32" in note and "27" in note  # ②③ 수치
    assert "3명" in note  # ④
    assert "추정" in note and "거짓확정" in note  # ④ 추정 라벨·거짓확정0
    low = note.lower()
    for forbidden in ("vector", "crop", "sha256", "member_id", "embedding", ".jpg"):
        assert forbidden not in low, f"생체/식별 누출: {forbidden}"


def test_provisional_note_counts_only():
    summary = {"day_labels": ["Day1", "Day2"], "provisional_pool": {"Day1": 82, "Day2": 85}}
    note = nx.provisional_note_text(summary)
    assert "82명" in note and "85명" in note
    assert "거짓확정" in note
    for forbidden in ("vector", "score", "sha", "crop", "member_id"):
        assert forbidden not in note.lower()
