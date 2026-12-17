# 🥊 펀치 프리즌 3D (Punch Prison 3D)

어몽어스 × 탈옥수 3D 1인칭 감옥 탈출 — **상시 공용 감옥 1개 + 닉네임별 영구 세이브**.

- 순수 WebGL 1.0 / 절차적 텍스처 / Web Audio — 외부 CDN·라이브러리 없음
- 접속하면 누구나 같은 감옥(`MAIN`)으로 바로 입장 (방 코드·초대 링크 없음, 동시 5명)
- 닉네임으로 코인·업그레이드·탱크·아이템·위치가 DB에 저장 → 다음 날 다시 들어와도 이어서 플레이
- 월드 상태(부순 벽·남은 벽 HP·열쇠·탈출 여부)도 DB에 저장 → Render가 슬립해도 유지
- `DATABASE_URL`이 있으면 PostgreSQL, 없으면 로컬 SQLite로 폴백

## 로컬 실행

```bash
pip install -r requirements.txt
python app.py            # http://127.0.0.1:5000
```

## 데이터 저장

| 환경변수 | 설명 |
| --- | --- |
| `DATABASE_URL` | PostgreSQL 접속 URL. 있으면 `pp_world` / `pp_player` 테이블에 영구 저장 |
| `SQLITE_PATH` | `DATABASE_URL`이 없을 때 쓸 SQLite 파일 경로 (기본: `punch_prison.db`) |

- 변경분은 2초 주기로 플러시(debounce)되고, 벽 파괴·열쇠·탈출·입장·퇴장·새 감옥 같은 중요 이벤트는 즉시 커밋됩니다.
- 접속자 정원(5명)은 현재 온라인 기준입니다. 20초 이상 신호가 없는 플레이어는 맵에서 숨기고, 세이브는 DB에 남겨 같은 닉네임으로 재입장하면 복원합니다.

## API

| method | path | 설명 |
| --- | --- | --- |
| GET | `/api/world` | 로비 미리보기: 접속 인원·열쇠 진행도·등록된 닉네임 |
| POST | `/api/enter` | 닉네임으로 입장/이어하기 (`{name, color}`) |
| POST | `/api/sync` | 위치·애니·벽 타격/파괴·열쇠·탈출·내 세이브 동기화 (`chatSeq`로 채팅 수신) |
| POST | `/api/chat` | 팀 채팅 한 줄 (`{name, color, text}`) |
| POST | `/api/leave` | 나가기 |
| POST | `/api/world/reset` | 새 감옥 시작(벽·열쇠·탈출 초기화, 세이브는 유지) |
| POST | `/api/player/reset` | 내 세이브만 초기화 |
| GET | `/healthz` | 헬스체크 (DB 모드·접속자·세대 포함) |

## 조작

- **모바일**: 왼쪽 스틱 이동 · 화면 드래그 시점 · 핫바(1/2/3)로 맨손·진공청소기·다이너마이트 전환 · 우측 펀치/청소기/강타/폭파 버튼
- **PC**: `WASD` 이동 · 마우스 시점(클릭으로 포인터 락, `ESC` 해제) · `좌클릭` 도구 사용 · `우클릭/E` 청소기 · `Q` 강타 · `R` 폭파 · `1/2/3` 도구 · `Tab/B` 상점 · `Enter` 채팅

## 배포 (Render)

`render.yaml` 블루프린트가 포함되어 있습니다. New → Blueprint → 이 저장소 선택 → Free 플랜으로 배포.

- 시작 명령: `gunicorn -w 1 --threads 16 -b 0.0.0.0:$PORT app:app`
- 1 worker 구성이라 모든 스레드가 같은 메모리 상태를 보고, 영속 데이터는 DB에 남습니다.
- 무료 웹 서비스는 15분 미사용 시 슬립하지만, DB에 저장된 월드/세이브는 다음 기동 때 복원됩니다.
