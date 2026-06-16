"""at-rest 암호화 + 키-DB 분리 (D-11/D-12 — P2 §3 동결 스펙 구현).

왜 이렇게 하는가:
  임베딩·원본사진·미동의 crop 은 생체/개인정보이므로 평문으로 디스크(DB)에 절대
  남기지 않는다(TD §6). 대신 모든 BLOB 을 Fernet(AES-128-CBC + HMAC-SHA256)로
  암호화해 저장하되, **암호화 키는 DB(church.db)와 분리**해 별도 디렉터리
  (config.KEY_DIR)에 둔다(D-12). 단일 클라우드 트리로 DB 를 동기화해도 키가 함께
  새지 않아 at-rest 가치가 유지된다.

BLOB 직렬화 포맷(P2 §3.1 — 동결):
    [ magic(4B)=b'FRA1' | ver(1B)=0x01 | kid(1B) | dtype(1B) | reserved(1B)=0x00
      | fernet_token(가변) ]
  8바이트 고정 헤더가 *키 라우팅(kid)* 과 *타입 태그(dtype)* 만 담당하고, nonce/IV·
  무결성은 Fernet 토큰이 내장한다(매 호출 랜덤 IV — 별도 필드 불필요).

키 회전(D-12):
  키는 kid(1바이트, 0~255)로 식별한다. 회전 시 새 kid 키를 만들어 활성으로 바꾸되,
  구 kid 로 암호화된 기존 BLOB 은 헤더 kid 로 라우팅해 그대로 복호 가능하다(혼재
  복호 — 회전 중 무손실). reencrypt_all_stale 이 전 테이블을 신 kid 로 수렴
  재암호화하고, 구 kid 잔존이 0 이 되면 retire_kid 가 구키를 폐기한다(E5 게이트).

로컬 전용(절대원칙 1): 이 모듈은 어떤 네트워크 호출도 하지 않는다.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

import numpy as np
from cryptography.fernet import Fernet, InvalidToken

import config

# ── BLOB 헤더 상수 (P2 §3.1 동결) ──────────────────────────────────────────
MAGIC = b"FRA1"          # frar 암호 BLOB 식별 매직(4B)
VERSION = 0x01           # 포맷 버전(1B)
HEADER_FMT = ">4sBBBB"   # magic(4s) | ver(B) | kid(B) | dtype(B) | reserved(B)
HEADER_LEN = 8           # struct.calcsize(HEADER_FMT) == 8
RESERVED = 0x00

# dtype 페이로드 종류(P2 §3.1)
DTYPE_EMBEDDING = 0x01   # np.float32 벡터
DTYPE_IMAGE = 0x02       # 원본 사진 bytes(JPEG/PNG)
DTYPE_CROP = 0x03        # 얼굴 crop 이미지 bytes

# 임베딩 직렬화 dtype — SFace 임베딩은 float32 고정(shape 미저장, 1D 복원)
_EMB_DTYPE = np.float32

# 재암호화 대상 테이블·컬럼 맵 (P2 §3.3 — 전 암호화 테이블 전수)
#   (테이블, BLOB 컬럼, 페이로드종류 'emb'|'img')
# Phase II(P6 §5.4): person_faces 2튜플 추가(4→6). 이 상수가
#   count_blobs_with_kid(폐기 전 게이트)·reencrypt_all_stale(수렴 드라이버)의 공통
#   스캔 목록이므로, **2튜플 추가만으로 잔존 집계·재암호화·retire 가 person_faces 를
#   자동 포괄**한다(드라이버 수정 0 — id PK·BLOB 구조가 기존 4테이블과 동형).
#   미추가 시 위험(R3-6): person_faces 가 스캔에서 빠지면 그 구-kid BLOB 이 0으로
#   오집계 → retire_kid 가 *오인 성공* → 구키 폐기 → person_faces 영구 복호불능
#   (위험측 실패·데이터 손실). 따라서 2튜플 추가는 필수다.
_ENC_COLUMNS = (
    ("embeddings", "vector_enc", "emb"),
    ("photos", "image_enc", "img"),
    ("unknowns", "crop_enc", "img"),
    ("unknowns", "embedding_enc", "emb"),
    ("person_faces", "vector_enc", "emb"),
    ("person_faces", "crop_enc", "img"),
)


def _pack_header(kid: int, dtype: int) -> bytes:
    """8바이트 고정 헤더를 직렬화한다(magic|ver|kid|dtype|reserved)."""
    if not (0 <= kid <= 255):
        raise ValueError(f"kid 는 0~255 범위여야 합니다(받은 값: {kid}).")
    return struct.pack(HEADER_FMT, MAGIC, VERSION, kid, dtype, RESERVED)


def _parse_header(blob: bytes) -> tuple[int, int]:
    """BLOB 헤더를 검증·해석해 (kid, dtype) 를 반환한다.

    잘못된 magic/ver/길이는 비개발자도 이해할 친절한 한국어 예외로 보고한다.
    """
    if not isinstance(blob, (bytes, bytearray)):
        raise ValueError("암호화 데이터가 bytes 형식이 아닙니다.")
    if len(blob) < HEADER_LEN:
        raise ValueError(
            "암호화 데이터가 손상되었습니다(헤더 길이 부족 — 정상 BLOB 이 아닙니다)."
        )
    magic, ver, kid, dtype, _reserved = struct.unpack(
        HEADER_FMT, bytes(blob[:HEADER_LEN])
    )
    if magic != MAGIC:
        raise ValueError(
            "frar 암호화 데이터 형식이 아닙니다(식별 표지가 일치하지 않습니다)."
        )
    if ver != VERSION:
        raise ValueError(
            f"지원하지 않는 암호화 형식 버전입니다(버전 {ver}). "
            "프로그램을 최신 버전으로 갱신해 주세요."
        )
    return kid, dtype


class KeyManager:
    """암호화 키·무결성 키를 DB 와 분리해 관리한다(D-12 — P2 §3.3).

    키 파일 레이아웃(config.KEY_DIR 아래 — 절대경로 하드코딩 0, pathlib):
      - key_<kid>.key   : kid 별 Fernet 키(urlsafe base64, 44바이트). 0644 대신
                          소유자 전용 권한(0600)으로 생성한다.
      - active.kid      : 현재 활성 kid 를 담은 포인터 파일(텍스트 정수 1줄).
      - integrity.key   : audit 해시체인 HMAC 용 무결성 키(B3 — 암호화 키와 분리
                          가능한 별도 키. 백업·회전에 함께 포함).

    키가 church.db 안에 없으므로(D-12) DB 만 동기화돼도 at-rest 가치가 유지된다.
    """

    _ACTIVE_FILE = "active.kid"
    _INTEGRITY_FILE = "integrity.key"
    _KEY_PREFIX = "key_"
    _KEY_SUFFIX = ".key"

    def __init__(self, key_dir: Path | None = None) -> None:
        """KeyManager 를 초기화한다.

        Args:
            key_dir: 키 저장 디렉터리. 기본값은 config.KEY_DIR(테스트 시 임시 경로
                주입 가능 — 절대경로 하드코딩 회피).
        """
        self._key_dir = Path(key_dir) if key_dir is not None else Path(config.KEY_DIR)
        self._key_dir.mkdir(parents=True, exist_ok=True)
        # 키 캐시(kid -> Fernet 키 bytes). 디스크 I/O 절감.
        self._cache: dict[int, bytes] = {}

    # ── 내부 경로 헬퍼 ─────────────────────────────────────────────────────
    def _key_path(self, kid: int) -> Path:
        return self._key_dir / f"{self._KEY_PREFIX}{kid}{self._KEY_SUFFIX}"

    def _active_path(self) -> Path:
        return self._key_dir / self._ACTIVE_FILE

    def _integrity_path(self) -> Path:
        return self._key_dir / self._INTEGRITY_FILE

    @staticmethod
    def _write_secret(path: Path, data: bytes) -> None:
        """비밀 파일을 소유자 전용(0600) 권한으로 원자적으로 쓴다.

        임시 파일에 쓴 뒤 os.replace 로 교체해(원자성) 부분 기록을 막는다.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        # 소유자 읽기/쓰기만(0600) — POSIX 에서 적용. Windows 는 os.open 모드 무시되나
        # 무해(파일 자체는 정상 생성). 직접 os.open 으로 권한 명시.
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))

    def _next_kid(self) -> int:
        """사용 중이지 않은 가장 작은 kid(0~255)를 찾는다."""
        existing = set()
        for p in self._key_dir.glob(f"{self._KEY_PREFIX}*{self._KEY_SUFFIX}"):
            stem = p.name[len(self._KEY_PREFIX): -len(self._KEY_SUFFIX)]
            if stem.isdigit():
                existing.add(int(stem))
        for kid in range(256):
            if kid not in existing:
                return kid
        raise RuntimeError(
            "키 슬롯(0~255)을 모두 사용했습니다 — 더 이상 키를 회전할 수 없습니다. "
            "폐기된 구 키 슬롯을 정리해 주세요."
        )

    # ── 공개 API (P2 §3.3 시그니처) ───────────────────────────────────────
    def generate(self) -> int:
        """신규 Fernet 키를 생성하고 그 kid 를 반환한다(최초/회전 시).

        최초 호출 시 무결성 키(integrity.key)도 함께 생성하고, active.kid 포인터가
        없으면 이 키를 활성으로 지정한다.
        """
        kid = self._next_kid()
        key = Fernet.generate_key()
        self._write_secret(self._key_path(kid), key)
        self._cache[kid] = key
        # 활성 포인터가 아직 없으면(최초 생성) 이 키를 활성으로.
        if not self._active_path().exists():
            self._write_secret(self._active_path(), str(kid).encode("ascii"))
        # 무결성 키가 없으면 최초 생성(audit 해시체인용 — B3).
        if not self._integrity_path().exists():
            self._write_secret(self._integrity_path(), Fernet.generate_key())
        return kid

    def load_active(self) -> tuple[int, bytes]:
        """현재 활성 키를 (kid, key) 로 반환한다.

        활성 키가 아직 없으면(최초 기동) generate() 로 만든다(부트스트랩).
        """
        ap = self._active_path()
        if not ap.exists():
            kid = self.generate()
            return kid, self.load_by_kid(kid)
        raw = ap.read_bytes().strip()
        if not raw.isdigit():
            raise ValueError(
                "활성 키 포인터 파일이 손상되었습니다(active.kid). "
                "키 백업에서 복구하거나 관리자에게 문의하세요."
            )
        kid = int(raw)
        return kid, self.load_by_kid(kid)

    def load_by_kid(self, kid: int) -> bytes:
        """kid 로 Fernet 키를 읽어 반환한다(회전 후 구키 복호용).

        키 파일이 없으면(폐기됐거나 분실) 친절한 한국어 예외를 던진다.
        """
        if kid in self._cache:
            return self._cache[kid]
        kp = self._key_path(kid)
        if not kp.exists():
            raise FileNotFoundError(
                f"키(번호 {kid})를 찾을 수 없습니다 — 이 키로 암호화된 데이터를 "
                "복호할 수 없습니다. 키가 폐기되었거나 키 디렉터리가 분실되었을 수 "
                "있습니다(키 백업에서 복구가 필요합니다)."
            )
        key = kp.read_bytes().strip()
        self._cache[kid] = key
        return key

    def get_integrity_key(self) -> bytes:
        """audit 해시체인 HMAC 용 무결성 키를 반환한다(B3 — audit.py 가 사용).

        무결성 키가 없으면(분실) 친절한 한국어 예외를 던진다. audit.verify_chain 은
        이 예외를 잡아 '검증 불능' friendly 경고로 변환한다(B3).
        """
        ip = self._integrity_path()
        if not ip.exists():
            raise FileNotFoundError(
                "무결성 키(integrity.key)를 찾을 수 없습니다 — 감사 로그 무결성을 "
                "검증할 수 없습니다(키 백업에서 복구가 필요합니다)."
            )
        return ip.read_bytes().strip()

    def has_integrity_key(self) -> bool:
        """무결성 키 존재 여부(verify_chain 의 friendly 경고 분기용)."""
        return self._integrity_path().exists()

    def is_backed_up(self) -> bool:
        """키가 백업된 적이 있는지 반환한다(미백업 시 홈 경고배너 — I9).

        백업 시 남기는 마커 파일(.backed_up) 존재로 판정한다. 백업 산출물 자체는
        동기화 트리 밖/외장 매체에 둘 수 있으므로 경로가 아니라 '백업 수행 사실'을
        로컬 마커로 기록한다.
        """
        return (self._key_dir / ".backed_up").exists()

    # ── 백업·복구 (D-12 — 패스프레이즈 이중보호 + B3 integrity_key 동봉) ────
    def _derive_backup_key(self, passphrase: str, salt: bytes) -> bytes:
        """패스프레이즈에서 백업 봉인용 Fernet 키를 파생한다(Scrypt KDF).

        Scrypt 는 cryptography(Apache-2.0/BSD) 내장 — 신규 의존성 없음. 오프라인
        무차별 대입에 강하도록 비용 파라미터를 높게 잡는다(로컬 1회 백업/복구이므로
        지연 허용 — 절대기준 1: 품질 우선).
        """
        import base64

        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

        kdf = Scrypt(salt=salt, length=32, n=2**15, r=8, p=1)
        raw = kdf.derive(passphrase.encode("utf-8"))
        # Fernet 키는 urlsafe base64 32바이트.
        return base64.urlsafe_b64encode(raw)

    def backup(self, passphrase: str) -> Path:
        """모든 키(전 kid + 무결성 키)를 패스프레이즈로 봉인 백업한다(D-12/B3).

        백업 산출물은 단일 파일(.frarkeys)로, 패스프레이즈에서 파생한 키로 Fernet
        암호화된다. 내부에 전 kid 키·활성 kid·무결성 키를 모두 담아(B3) 복구 시
        감사 로그 검증까지 복원되게 한다.

        Args:
            passphrase: 백업 봉인 패스프레이즈(복구 시 동일 입력 필요).

        Returns:
            생성된 백업 파일 경로(config.KEY_DIR 아래 기본 — 운영자가 외장/동기화
            트리 밖으로 옮긴다).
        """
        import base64
        import json

        if not passphrase:
            raise ValueError("백업 패스프레이즈가 비어 있습니다 — 입력해 주세요.")

        # 전 kid 키 수집.
        keys: dict[str, str] = {}
        for p in self._key_dir.glob(f"{self._KEY_PREFIX}*{self._KEY_SUFFIX}"):
            stem = p.name[len(self._KEY_PREFIX): -len(self._KEY_SUFFIX)]
            if stem.isdigit():
                keys[stem] = p.read_bytes().strip().decode("ascii")

        active_kid = None
        if self._active_path().exists():
            active_kid = self._active_path().read_bytes().strip().decode("ascii")

        integrity = None
        if self._integrity_path().exists():
            integrity = self._integrity_path().read_bytes().strip().decode("ascii")

        payload = {
            "version": 1,
            "keys": keys,                 # kid -> Fernet 키
            "active_kid": active_kid,
            "integrity_key": integrity,   # B3 — 동봉
        }
        plaintext = json.dumps(payload).encode("utf-8")

        salt = os.urandom(16)
        sealing_key = self._derive_backup_key(passphrase, salt)
        token = Fernet(sealing_key).encrypt(plaintext)

        # 백업 파일 = [ magic | salt(16B) | fernet_token ]. salt 는 평문 동봉(KDF 표준).
        out_path = self._key_dir / "frar_keys.frarkeys"
        blob = b"FRKB" + salt + token
        self._write_secret(out_path, blob)

        # 백업 수행 마커(is_backed_up 용).
        self._write_secret(self._key_dir / ".backed_up", b"1")
        return out_path

    def recover(self, backup_path: Path, passphrase: str) -> int:
        """봉인 백업에서 키를 복구한다(B3 — integrity_key 포함). 활성 kid 반환.

        Args:
            backup_path: backup() 이 만든 .frarkeys 파일 경로.
            passphrase: 백업 시 사용한 패스프레이즈.

        Returns:
            복구된 활성 kid.
        """
        import base64
        import json

        bp = Path(backup_path)
        if not bp.exists():
            raise FileNotFoundError(f"백업 파일을 찾을 수 없습니다: {bp}")

        blob = bp.read_bytes()
        if len(blob) < 4 + 16 or blob[:4] != b"FRKB":
            raise ValueError("백업 파일 형식이 올바르지 않습니다(손상되었을 수 있습니다).")
        salt = blob[4:20]
        token = blob[20:]

        sealing_key = self._derive_backup_key(passphrase, salt)
        try:
            plaintext = Fernet(sealing_key).decrypt(token)
        except InvalidToken as exc:
            raise ValueError(
                "백업을 열 수 없습니다 — 패스프레이즈가 틀렸거나 백업 파일이 "
                "손상되었습니다."
            ) from exc

        payload = json.loads(plaintext.decode("utf-8"))

        # 전 kid 키 복원.
        for kid_str, key_str in payload.get("keys", {}).items():
            self._write_secret(self._key_path(int(kid_str)), key_str.encode("ascii"))
        # 활성 포인터.
        if payload.get("active_kid") is not None:
            self._write_secret(
                self._active_path(), str(payload["active_kid"]).encode("ascii")
            )
        # 무결성 키(B3).
        if payload.get("integrity_key") is not None:
            self._write_secret(
                self._integrity_path(), payload["integrity_key"].encode("ascii")
            )

        # 캐시 무효화(복원된 키 반영).
        self._cache.clear()
        active_kid, _ = self.load_active()
        return active_kid

    # ── 회전·재암호화·폐기 (D-12 / E5 / ADV-4·RV-2) ───────────────────────
    def rotate(self) -> tuple[int, int]:
        """신규 키를 만들어 활성으로 전환한다. (old_kid, new_kid) 반환.

        회전 직후 구 kid BLOB 은 헤더 kid 라우팅으로 여전히 복호 가능하다(혼재 복호).
        reencrypt_all_stale(old_kid) 로 전 테이블을 신 kid 로 수렴 재암호화한 뒤
        retire_kid 로 구키를 폐기한다(아래 reencrypt_all_stale 가 자동 호출).
        """
        old_kid, _ = self.load_active()
        new_kid = self.generate()
        # 활성 포인터를 신 kid 로 전환.
        self._write_secret(self._active_path(), str(new_kid).encode("ascii"))
        return old_kid, new_kid

    def count_blobs_with_kid(self, kid: int, *, conn) -> int:
        """전 암호화 테이블에서 특정 kid 로 암호화된 잔존 BLOB 수를 집계한다.

        repository(I4) 미완성이므로 DB 연결을 직접 받아, 각 BLOB 헤더를 파싱해 kid
        를 판정한다(E5/RV-2 폐기 전 게이트). NULL BLOB(unknowns 의 선택 컬럼)은 건너뛴다.

        Args:
            kid: 집계 대상 키 ID.
            conn: sqlite3.Connection(키워드 전용 — I4 의존 회피).

        Returns:
            해당 kid 로 암호화된 BLOB 총 건수(전 테이블 전수).
        """
        total = 0
        for table, column, _kind in _ENC_COLUMNS:
            cur = conn.execute(
                f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL"
            )
            for (blob,) in cur:
                try:
                    bk, _dt = _parse_header(blob)
                except ValueError:
                    # 형식 불명 BLOB 은 집계 제외(재암호화 대상으로도 부적합).
                    continue
                if bk == kid:
                    total += 1
        return total

    def count_unparseable_blobs(self, *, conn) -> int:
        """헤더 파싱이 불가능한(형식 불명·손상) 암호화 BLOB 수를 집계한다([C1-5]).

        retire_kid 의 안전 게이트 보강용. count_blobs_with_kid 는 파싱 실패 BLOB 을
        집계에서 *제외* 하므로, 손상되어 kid 를 알 수 없는 구-kid BLOB 이 있으면
        `count==0` 으로 오판되어 구키가 폐기되고 그 손상 BLOB 은 영구 복호 불능이 된다.
        따라서 retire 전에 '파싱 불가 BLOB 이 하나라도 있으면 폐기 거부'로 막는다.
        """
        unparseable = 0
        for table, column, _kind in _ENC_COLUMNS:
            cur = conn.execute(
                f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL"
            )
            for (blob,) in cur:
                try:
                    _parse_header(blob)
                except ValueError:
                    unparseable += 1
        return unparseable

    def retire_kid(self, old_kid: int, *, conn) -> None:
        """전수 잔존 0 을 확인한 뒤에만 구 kid 키를 물리 폐기한다(E5 게이트).

        잔존이 남아 있으면 폐기를 거부한다(친절한 한국어 경고). 활성 kid 는 절대
        폐기하지 않는다(자기 발 쏘기 방지).
        """
        active_kid, _ = self.load_active()
        if old_kid == active_kid:
            raise ValueError(
                f"현재 활성 키(번호 {old_kid})는 폐기할 수 없습니다."
            )
        remaining = self.count_blobs_with_kid(old_kid, conn=conn)
        if remaining != 0:
            raise ValueError(
                f"아직 {remaining}건이 구 키(번호 {old_kid})로 암호화되어 있어 "
                "키를 폐기할 수 없습니다 — 재암호화를 완료하세요."
            )
        # [C1-5] 손상·형식불명 BLOB 이 있으면 폐기 거부 — count_blobs_with_kid 가
        #   파싱 실패분을 제외하므로, 손상된 구-kid BLOB 을 '잔존 0' 으로 오판해 키를
        #   폐기하면 그 BLOB 은 영구 복호 불능이 된다(E5 게이트 전제 보호).
        unparseable = self.count_unparseable_blobs(conn=conn)
        if unparseable != 0:
            raise ValueError(
                f"형식을 알 수 없는 암호화 데이터 {unparseable}건이 있어 구 키"
                f"(번호 {old_kid})를 안전하게 폐기할 수 없습니다 — 데이터 무결성을 "
                "먼저 점검해 주세요(손상된 데이터가 이 키로 암호화돼 있을 수 있습니다)."
            )
        kp = self._key_path(old_kid)
        if kp.exists():
            # 폐기 전 키 바이트를 0 으로 덮어쓴 뒤 삭제(잔존 차단).
            try:
                size = kp.stat().st_size
                with open(kp, "r+b") as f:
                    f.write(b"\x00" * size)
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                pass
            kp.unlink()
        self._cache.pop(old_kid, None)

    def reencrypt_all_stale(self, old_kid: int, *, conn) -> int:
        """전 암호화 테이블을 신 활성 kid 로 수렴 재암호화한다(ADV-4/RV-2).

        멱등·재개 안전: 이미 신 활성 kid 인 행은 건너뛰고 구 kid 행만 복호→신 kid
        재암호화→UPDATE 한다(행 단위, 트랜잭션·WAL 원자). 중단 후 재호출해도 잔존
        구 kid 행만 다시 처리한다. 수렴(전수 0) 시 retire_kid 를 자동 호출한다.

        Args:
            old_kid: 재암호화 대상(구) 키 ID.
            conn: sqlite3.Connection(키워드 전용).

        Returns:
            본 호출에서 신 kid 로 재암호화한 BLOB 수.
        """
        active_kid, _ = self.load_active()
        if old_kid == active_kid:
            # 구 kid 가 곧 활성 kid 면 재암호화할 것이 없다(혼동 방지).
            return 0

        crypto = Crypto(self)
        reencrypted = 0

        # [C1-1] 호출자가 이미 트랜잭션을 열었으면 합류한다(audit.log 과 동일한 ADV-2
        #   정신) — 무조건 BEGIN IMMEDIATE 를 걸면 "cannot start a transaction within a
        #   transaction" 으로 호출자 트랜잭션까지 깨진다. autocommit 연결(직접 호출)일
        #   때만 자체 트랜잭션을 소유한다.
        _owns_tx = not conn.in_transaction
        # BEGIN IMMEDIATE 로 write-lock 선점(체인/행 갱신 직렬화·WAL 원자).
        if _owns_tx:
            conn.execute("BEGIN IMMEDIATE")
        try:
            for table, column, kind in _ENC_COLUMNS:
                cur = conn.execute(
                    f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL"
                )
                rows = cur.fetchall()
                for row_id, blob in rows:
                    try:
                        bk, _dt = _parse_header(blob)
                    except ValueError:
                        continue
                    if bk != old_kid:
                        continue  # 이미 신 kid 등 — 멱등 skip.
                    # 복호 → 신 활성 kid 재암호화.
                    if kind == "emb":
                        vec = crypto.decrypt_embedding(blob)
                        new_blob = crypto.encrypt_embedding(vec)  # kid=None → 활성
                    else:
                        data = crypto.decrypt_image(blob)
                        # dtype 보존(image vs crop) — 원 헤더 dtype 사용.
                        _bk2, dt = _parse_header(blob)
                        new_blob = crypto.encrypt_image(data, dt)
                    conn.execute(
                        f"UPDATE {table} SET {column} = ? WHERE id = ?",
                        (new_blob, row_id),
                    )
                    reencrypted += 1
            if _owns_tx:
                conn.execute("COMMIT")
        except Exception:
            if _owns_tx:
                conn.execute("ROLLBACK")
            raise

        # 수렴 확인 → 자동 retire(E5 게이트 자연 통과). 합류 모드(호출자 tx)에서는
        # 아직 미커밋이지만 같은 연결에서 UPDATE 가 보이므로 count 가 정확하다.
        if self.count_blobs_with_kid(old_kid, conn=conn) == 0:
            self.retire_kid(old_kid, conn=conn)
        return reencrypted


class Crypto:
    """Fernet BLOB 암복호기 — 헤더(kid/dtype) + Fernet 토큰(P2 §3.2 동결).

    키 조회는 KeyManager 에 위임한다(키-DB 분리 책임은 KeyManager 가 보유). 암호화
    시 kid=None 이면 활성 키, 복호 시 항상 blob 헤더의 kid 로 키를 선택한다(회전 중
    혼재 복호 안전).
    """

    def __init__(self, key_manager: KeyManager) -> None:
        """Args: key_manager: 키 조회를 위임할 KeyManager 인스턴스."""
        self._km = key_manager

    # ── 내부 헬퍼 ─────────────────────────────────────────────────────────
    def _resolve_enc_key(self, kid: int | None) -> tuple[int, bytes]:
        """암호화용 (kid, key) 를 정한다. kid=None 이면 활성 키."""
        if kid is None:
            return self._km.load_active()
        return kid, self._km.load_by_kid(kid)

    def _encrypt(self, plaintext: bytes, dtype: int, kid: int | None) -> bytes:
        use_kid, key = self._resolve_enc_key(kid)
        token = Fernet(key).encrypt(plaintext)
        return _pack_header(use_kid, dtype) + token

    def _decrypt(self, blob: bytes, expect_dtype: int | None = None) -> tuple[int, bytes]:
        kid, dtype = _parse_header(blob)
        if expect_dtype is not None and dtype != expect_dtype:
            raise ValueError(
                f"암호화 데이터 종류가 예상과 다릅니다(기대 {expect_dtype:#x}, "
                f"실제 {dtype:#x}) — 잘못된 데이터를 복호하려 했을 수 있습니다."
            )
        key = self._km.load_by_kid(kid)
        token = bytes(blob[HEADER_LEN:])
        try:
            plaintext = Fernet(key).decrypt(token)
        except InvalidToken as exc:
            raise ValueError(
                "암호화 데이터를 복호할 수 없습니다 — 키가 맞지 않거나 데이터가 "
                "변조/손상되었습니다(무결성 검증 실패)."
            ) from exc
        return dtype, plaintext

    # ── 공개 API (P2 §3.2 시그니처) ───────────────────────────────────────
    def encrypt_embedding(self, vec: np.ndarray, kid: int | None = None) -> bytes:
        """임베딩(np.float32 벡터)을 암호화해 vector_enc BLOB 으로 반환한다.

        shape 는 SFace 고정차원이라 저장하지 않는다(C-order tobytes → 1D 복원).
        """
        arr = np.asarray(vec, dtype=_EMB_DTYPE)
        if arr.ndim != 1:
            arr = arr.reshape(-1)  # 안전을 위해 1D 평탄화(복원도 1D).
        plaintext = arr.tobytes(order="C")
        return self._encrypt(plaintext, DTYPE_EMBEDDING, kid)

    def decrypt_embedding(self, blob: bytes) -> np.ndarray:
        """vector_enc BLOB 을 복호해 1D float32 임베딩으로 반환한다(헤더 kid 자동선택)."""
        _dtype, plaintext = self._decrypt(blob, expect_dtype=DTYPE_EMBEDDING)
        return np.frombuffer(plaintext, dtype=_EMB_DTYPE).copy()

    def encrypt_image(self, data: bytes, dtype: int, kid: int | None = None) -> bytes:
        """이미지/ crop 인코딩 바이트(JPEG/PNG)를 암호화한다(dtype=0x02|0x03).

        평문 디스크 파일을 경유하지 않고 메모리 bytes 만 받는다(D-13 일반화).
        """
        if dtype not in (DTYPE_IMAGE, DTYPE_CROP):
            raise ValueError(
                f"이미지 종류 코드가 올바르지 않습니다(image=0x02, crop=0x03, "
                f"받은 값 {dtype:#x})."
            )
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("암호화할 이미지 데이터가 bytes 형식이 아닙니다.")
        return self._encrypt(bytes(data), dtype, kid)

    def decrypt_image(self, blob: bytes) -> bytes:
        """image_enc/crop_enc BLOB 을 복호해 인코딩 바이트로 반환한다(헤더 kid 자동선택)."""
        _dtype, plaintext = self._decrypt(blob)
        return plaintext

    def blob_kid(self, blob: bytes) -> int:
        """BLOB 헤더에서 kid 를 추출한다(회전 진단·집계용)."""
        kid, _dtype = _parse_header(blob)
        return kid
