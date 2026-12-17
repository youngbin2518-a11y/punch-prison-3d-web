# 🥊 펀치 프리즌 3D (Punch Prison 3D)

어몽어스 × 탈옥수 콜라보 3D 1인칭 감옥 탈출 — **싱글 + 최대 5인 협동 멀티플레이**.

- 순수 WebGL 1.0 / 절차적 텍스처 / Web Audio — 외부 CDN·라이브러리 없음
- Flask + gunicorn(1 worker, 16 threads) — Render 무료 티어에서 1~5명 동기화
- 모바일 세로 화면 우선, 데스크톱(WASD + 마우스) 지원

## 로컬 실행

```bash
pip install -r requirements.txt
python app.py            # http://127.0.0.1:5000
```

## API

| method | path | 설명 |
| --- | --- | --- |
| POST | `/api/room/create` | 방 생성 (최대 5명) |
| POST | `/api/room/join` | 코드로 참가 |
| POST | `/api/room/sync` | 위치·타격·열쇠·탈출 상태 동기화 |
| GET | `/api/room/state?code=XXXX` | 방 상태 조회 |
| POST | `/api/room/leave` | 나가기 |
| GET | `/healthz` | 헬스체크 |

## 배포 (Render)

`render.yaml` 블루프린트가 포함되어 있습니다. New → Blueprint → 이 저장소 선택 → Free 플랜으로 배포.

- 시작 명령: `gunicorn -w 1 --threads 16 -b 0.0.0.0:$PORT app:app`
- 방 상태는 프로세스 메모리에 저장되며(락 보호), 1 worker 구성이라 모든 스레드가 같은 상태를 봅니다.
