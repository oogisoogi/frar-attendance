"""app.ui — Streamlit 5화면 + 공유 컨텍스트 (I9, UI 계층).

이 패키지는 교역자(비개발자)가 쓰는 Streamlit 화면 5개(home·enroll·process·
review·attendance)를 담는다. 각 화면 모듈은 `render(ctx)` 함수 하나를 노출하며,
run.py(진입점)가 사이드바 라우팅으로 그 함수를 호출한다.

설계 원칙(절대원칙 6 — 서비스 계층만 호출):
  UI 는 **조립·표시만** 한다. 비즈니스 로직·SQL 을 직접 작성하지 않고, 전부
  app.services.*(processing·review·enrollment·report)와 app.db·app.security·
  app.engine 을 *호출만* 한다. 모든 서비스 함수는 conn 을 주입받으므로(repository
  함수형), UI 는 단일 연결(ctx.conn)을 그 함수들에 일관 전달한다.

평문 비영속(절대원칙 5 — D-13):
  검수 화면이 unknown crop 의 복호 PNG(crop_png)를 st.image 로 표시하되, 그
  bytes 를 디스크에 저장하거나 외부로 전송하지 않는다(메모리에서만 — 표시 후 폐기).

로컬 전용(절대원칙 1): UI 코드 어디서도 네트워크 호출을 하지 않는다(모델 조달은
  app.engine.model_procurement 의 단일 경계에서만, 그 외 0).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class AppContext:
    """5화면이 공유하는 런타임 컨텍스트(run.py 가 **rerun 마다** 구성).

    각 화면 모듈의 render(ctx)에 그대로 전달된다. UI 는 이 안의 서비스/리포지토리/
    엔진/암호화/감사 핸들만 호출한다(직접 SQL·비즈니스 로직 금지 — 절대원칙 6).

    Attributes:
        conn:   init_db.connect() 연결(isolation_level=None autocommit). **rerun(=
                script-runner 스레드)마다 새로 생성**된다 — sqlite3 연결은 생성 스레드
                전용이라 캐시 공유가 금지(2026-06-12 원격 실측 ProgrammingError →
                구조 수정). 한 rerun 안에서는 모든 서비스·repo·audit 호출에 이 연결을
                일관 전달(연결 일관성). 세션/스레드 간 동시성은 *서로 다른 연결* 이
                되므로 WAL + busy_timeout + BEGIN IMMEDIATE 가 DB 수준에서 직렬화한다
                (C3-3 해소 — 2인 동시 세션 안전).
        repo:   app.db.repository 모듈(함수형 CRUD — 첫 인자 conn).
        engine: FaceEngine(OpenCVEngine) 또는 None(모델 부재 시). 등록·처리·검수가 사용.
        crypto: app.security.crypto.Crypto — 임베딩·crop 복호/암호화(키는 모름).
        audit:  app.security.audit.Audit — 가명 감사 기록(conn 합류).
        km:     app.security.crypto.KeyManager — 키 백업·미백업 배너(I9 home).
        config: 임계·정책 상수 모듈(단일 출처).
        engine_error: 엔진 로드 실패 시 친절한 한국어 메시지(없으면 None — 등록/처리
                화면이 이 메시지로 비개발자에게 다음 행동을 안내).
        sweep_result: run.py 기동 스윕(§7.3) 결과 요약(홈 배너 표시용). 키:
                'unknowns_purged'·'videos_purged'(int) 또는 'error'(str).
    """

    conn: object
    repo: object
    engine: object | None
    crypto: object
    audit: object
    km: object
    config: object
    engine_error: str | None = None
    sweep_result: dict | None = None
