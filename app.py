"""
펀치 프리즌 3D — 단일 공용 감옥(MAIN) + 닉네임별 영구 세이브 서버.

- 접속하면 누구나 같은 공용 감옥 하나(MAIN)로 바로 들어간다. 방 코드·초대 링크 없음.
- 월드 상태(부순 벽, 남은 벽 내구도, 획득한 열쇠, 탈출 여부)와
  닉네임별 세이브(색상, 코인, 업그레이드, 탱크, 아이템, 위치, 전적)를
  DATABASE_URL(PostgreSQL)에 영구 저장한다. DATABASE_URL이 없으면 로컬 SQLite.
- Render 무료 웹 서비스가 슬립/재배포되어 로컬 파일이 날아가도,
  DB에 남은 상태를 다음 기동 때 그대로 복원한다.
- 실시간 접속자(최대 5명)는 프로세스 메모리에서 관리한다. 20초 이상 신호가
  없는 플레이어는 맵에서 숨기고, 세이브 데이터는 DB에 그대로 남겨
  같은 닉네임으로 다시 들어오면 이어서 플레이할 수 있게 한다.
"""
import json
import math
import os
import random
import threading
import time

from flask import Flask, jsonify, request, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=None)

MAX_ONLINE = 5            # 동시 접속 정원 (온라인 기준)
PRESENCE_TTL = 20.0       # 이 시간 동안 sync가 없으면 맵에서 숨김
WORLD_ID = "MAIN"
SPAWN_X, SPAWN_Z = 10.5, 10.5
SPAWN_YAW, SPAWN_PITCH = 0.72, -0.02
POS_MIN, POS_MAX = 0.5, 60.0
FLUSH_EVERY = 2.0         # 초: 변경분 주기 플러시 (debounce)
MAX_HP = 8                # 모든 플레이어 체력 8칸
PVP_HIT_CD = 0.45         # 같은 피격자가 연속으로 맞지 않는 쿨타임(초)
PVP_REGEN_DELAY = 10.0    # 비전투 상태가 이만큼 지나면
PVP_REGEN_EVERY = 10.0    # 10초마다 체력 1칸 자연 회복
PVP_INVULN = 1.5          # 부활 직후 무적 시간(초)
UPG_KEYS = ("power", "speed", "suck", "tank", "rage", "auto")
TANK_KEYS = ("c", "s", "g", "m")
ITEM_KEYS = ("dynamite", "key", "chest", "note", "stash", "bombTaken", "keys")
STAT_KEYS = ("broken", "earned", "comboMax", "best")

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
SQLITE_PATH = (os.environ.get("SQLITE_PATH") or os.path.join(BASE, "punch_prison.db")).strip()


# --------------------------------------------------------------------------
# 값 정리 유틸
# --------------------------------------------------------------------------
def _now():
    return time.time()


def _clean_name(name):
    name = (name or "")
    if not isinstance(name, str):
        return ""
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:10].strip()


def _pkey(name):
    return _clean_name(name).casefold()


def _num(v, lo, hi, default=0.0):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return max(lo, min(hi, f))


def _int(v, lo, hi, default=0):
    try:
        f = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, f))


def _clean_color(v):
    return _int(v, 0, 4, 0)


def _json_list(raw):
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except (TypeError, ValueError):
        return []
    if not isinstance(v, list):
        return []
    out = []
    for item in v:
        if isinstance(item, str) and item and len(item) <= 24 and item not in out:
            out.append(item)
    return out[:600]


def _json_dict(raw):
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError):
        return {}
    if not isinstance(v, dict):
        return {}
    out = {}
    for k, val in v.items():
        if not isinstance(k, str) or len(k) > 24:
            continue
        try:
            out[k] = float(val)
        except (TypeError, ValueError):
            continue
        if out[k] != out[k]:
            out.pop(k, None)
    return out


def _clean_save(save, base=None):
    """클라이언트가 보낸 세이브를 안전한 형태로 병합한다."""
    rec = json.loads(json.dumps(base or {}))
    if not isinstance(save, dict):
        return rec

    rec["coins"] = _num(save.get("coins", rec.get("coins", 0)), 0, 1e12, rec.get("coins", 0))

    upg = dict(rec.get("upg") or {})
    src = save.get("upg")
    if isinstance(src, dict):
        for k in UPG_KEYS:
            if k in src:
                upg[k] = _int(src[k], 0, 60, 0)
    rec["upg"] = upg

    tank = dict(rec.get("tank") or {})
    src = save.get("tank")
    if isinstance(src, dict):
        for k in TANK_KEYS:
            if k in src:
                tank[k] = _int(src[k], 0, 99999, 0)
    rec["tank"] = tank

    items = dict(rec.get("items") or {})
    src = save.get("items")
    if isinstance(src, dict):
        for k in ITEM_KEYS:
            if k not in src:
                continue
            v = src[k]
            if isinstance(v, bool):
                items[k] = v
            elif isinstance(v, (int, float)):
                items[k] = _int(v, 0, 9999, 0)
    rec["items"] = items

    stats = dict(rec.get("stats") or {})
    src = save.get("stats")
    if isinstance(src, dict):
        for k in STAT_KEYS:
            if k in src:
                stats[k] = _num(src[k], 0, 1e9, 0)
        if "cleared" in src:
            stats["cleared"] = bool(src["cleared"])
    rec["stats"] = stats
    return rec


def _default_player(name, color, now=None):
    now = now or _now()
    return {
        "pkey": (_pkey(name) or "죄수"),
        "name": _clean_name(name) or "죄수",
        "color": _clean_color(color),
        "coins": 0.0,
        "upg": {k: 0 for k in UPG_KEYS},
        "tank": {k: 0 for k in TANK_KEYS},
        "items": {"dynamite": 0, "key": False, "chest": False, "note": False,
                  "stash": False, "bombTaken": False, "keys": 0},
        "stats": {"broken": 0, "earned": 0, "comboMax": 0, "best": 0, "cleared": False},
        "x": SPAWN_X, "z": SPAWN_Z, "yaw": SPAWN_YAW, "pitch": SPAWN_PITCH,
        "last_seen": now, "created_at": now, "plays": 0,
    }


# --------------------------------------------------------------------------
# 저장소: PostgreSQL(DATABASE_URL) 또는 로컬 SQLite
# --------------------------------------------------------------------------
class Store:
    def __init__(self, url=None, sqlite_path=None):
        self.url = DATABASE_URL if url is None else url
        self.sqlite_path = sqlite_path or SQLITE_PATH
        self.lock = threading.RLock()
        self.conn = None
        self.pg = False
        self.mode = "sqlite"
        self.last_error = ""
        self._connect()
        self._init_schema()

    # -- 연결 ------------------------------------------------------------
    def _connect(self):
        self._close()
        if self.url:
            try:
                self._connect_pg(self.url)
                self.mode = "postgres"
                return
            except Exception as exc:      # 드라이버 없음/URL 오류/서버 다운
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                app.logger.warning("PostgreSQL 연결 실패 → SQLite 폴백: %s", exc)
        self._connect_sqlite()
        self.mode = "sqlite"

    def _connect_pg(self, url):
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        try:
            import psycopg2                       # noqa: F401
            conn = psycopg2.connect(url, connect_timeout=10)
        except ImportError:
            import psycopg                        # noqa: F401
            conn = psycopg.connect(url, connect_timeout=10)
        conn.autocommit = True
        self.conn = conn
        self.pg = True

    def _connect_sqlite(self):
        import sqlite3
        conn = sqlite3.connect(self.sqlite_path, timeout=20, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.isolation_level = None               # autocommit
        self.conn = conn
        self.pg = False

    def _close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None

    def _q(self, sql):
        return sql.replace("?", "%s") if self.pg else sql

    def _run(self, sql, params=(), fetch=0):
        with self.lock:
            last = None
            for attempt in (0, 1):
                try:
                    cur = self.conn.cursor()
                    cur.execute(self._q(sql), params)
                    if fetch:
                        try:
                            return cur.fetchall() if fetch == "all" else cur.fetchone()
                        finally:
                            cur.close()
                    cur.close()
                    return None
                except Exception as exc:
                    last = exc
                    self.last_error = "%s: %s" % (type(exc).__name__, exc)
                    self._connect()
            raise last

    # -- 스키마 ----------------------------------------------------------
    def _init_schema(self):
        self._run(
            "CREATE TABLE IF NOT EXISTS pp_world ("
            " id TEXT PRIMARY KEY,"
            " destroyed TEXT NOT NULL DEFAULT '[]',"
            " damage TEXT NOT NULL DEFAULT '{}',"
            " keys TEXT NOT NULL DEFAULT '[]',"
            " escaped INTEGER NOT NULL DEFAULT 0,"
            " escaped_at REAL,"
            " gen INTEGER NOT NULL DEFAULT 1,"
            " updated_at REAL NOT NULL DEFAULT 0)")
        self._run(
            "CREATE TABLE IF NOT EXISTS pp_player ("
            " pkey TEXT PRIMARY KEY,"
            " name TEXT NOT NULL,"
            " color INTEGER NOT NULL DEFAULT 0,"
            " coins REAL NOT NULL DEFAULT 0,"
            " upg TEXT NOT NULL DEFAULT '{}',"
            " tank TEXT NOT NULL DEFAULT '{}',"
            " items TEXT NOT NULL DEFAULT '{}',"
            " stats TEXT NOT NULL DEFAULT '{}',"
            " x REAL NOT NULL DEFAULT 10.5,"
            " z REAL NOT NULL DEFAULT 10.5,"
            " yaw REAL NOT NULL DEFAULT 0.72,"
            " pitch REAL NOT NULL DEFAULT -0.02,"
            " last_seen REAL NOT NULL DEFAULT 0,"
            " created_at REAL NOT NULL DEFAULT 0,"
            " plays INTEGER NOT NULL DEFAULT 0)")

    # -- 월드 ------------------------------------------------------------
    def load_world(self):
        row = self._run(
            "SELECT destroyed, damage, keys, escaped, escaped_at, gen FROM pp_world WHERE id=?",
            (WORLD_ID,), 1)
        if not row:
            return None
        return {
            "destroyed": _json_list(row[0]),
            "damage": _json_dict(row[1]),
            "keys": _json_list(row[2]),
            "escaped": bool(row[3]),
            "escaped_at": row[4],
            "gen": _int(row[5], 1, 10 ** 9, 1),
        }

    def save_world(self, world):
        self._run(
            "INSERT INTO pp_world (id,destroyed,damage,keys,escaped,escaped_at,gen,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT (id) DO UPDATE SET destroyed=EXCLUDED.destroyed,damage=EXCLUDED.damage,"
            " keys=EXCLUDED.keys,escaped=EXCLUDED.escaped,escaped_at=EXCLUDED.escaped_at,"
            " gen=EXCLUDED.gen,updated_at=EXCLUDED.updated_at",
            (WORLD_ID,
             json.dumps(world["destroyed"][-600:], ensure_ascii=False),
             json.dumps({k: round(float(v), 2) for k, v in list(world["damage"].items())[-900:]},
                        ensure_ascii=False),
             json.dumps(world["keys"], ensure_ascii=False),
             1 if world["escaped"] else 0,
             world["escaped_at"],
             int(world["gen"]),
             _now()))

    # -- 플레이어 --------------------------------------------------------
    def _row_to_player(self, row):
        return {
            "pkey": row[0], "name": row[1], "color": _clean_color(row[2]),
            "coins": _num(row[3], 0, 1e12, 0),
            "upg": _json_dict(row[4]), "tank": _json_dict(row[5]),
            "items": _json_dict_bool(row[6]), "stats": _json_dict(row[7]),
            "x": _num(row[8], POS_MIN, POS_MAX, SPAWN_X),
            "z": _num(row[9], POS_MIN, POS_MAX, SPAWN_Z),
            "yaw": _num(row[10], -7, 7, SPAWN_YAW),
            "pitch": _num(row[11], -1.5, 1.5, SPAWN_PITCH),
            "last_seen": _num(row[12], 0, 4e9, 0),
            "created_at": _num(row[13], 0, 4e9, 0),
            "plays": _int(row[14], 0, 10 ** 7, 0),
        }

    def load_players(self):
        rows = self._run(
            "SELECT pkey,name,color,coins,upg,tank,items,stats,x,z,yaw,pitch,last_seen,created_at,plays"
            " FROM pp_player", (), "all") or []
        out = {}
        for row in rows:
            rec = self._row_to_player(row)
            out[rec["pkey"]] = rec
        return out

    def load_player(self, pkey):
        row = self._run(
            "SELECT pkey,name,color,coins,upg,tank,items,stats,x,z,yaw,pitch,last_seen,created_at,plays"
            " FROM pp_player WHERE pkey=?", (pkey,), 1)
        return self._row_to_player(row) if row else None

    def save_player(self, rec):
        self._run(
            "INSERT INTO pp_player (pkey,name,color,coins,upg,tank,items,stats,x,z,yaw,pitch,"
            "last_seen,created_at,plays) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT (pkey) DO UPDATE SET name=EXCLUDED.name,color=EXCLUDED.color,"
            "coins=EXCLUDED.coins,upg=EXCLUDED.upg,tank=EXCLUDED.tank,items=EXCLUDED.items,"
            "stats=EXCLUDED.stats,x=EXCLUDED.x,z=EXCLUDED.z,yaw=EXCLUDED.yaw,pitch=EXCLUDED.pitch,"
            "last_seen=EXCLUDED.last_seen,plays=EXCLUDED.plays",
            (rec["pkey"], rec["name"], _clean_color(rec["color"]),
             float(rec["coins"]),
             json.dumps({k: float(rec["upg"].get(k, 0)) for k in UPG_KEYS}),
             json.dumps({k: float(rec["tank"].get(k, 0)) for k in TANK_KEYS}),
             json.dumps(_items_payload(rec.get("items"))),
             json.dumps({k: float(rec["stats"].get(k, 0)) for k in STAT_KEYS}
                        | {"cleared": bool(rec["stats"].get("cleared"))}),
             _num(rec.get("x"), POS_MIN, POS_MAX, SPAWN_X),
             _num(rec.get("z"), POS_MIN, POS_MAX, SPAWN_Z),
             _num(rec.get("yaw"), -7, 7, SPAWN_YAW),
             _num(rec.get("pitch"), -1.5, 1.5, SPAWN_PITCH),
             _num(rec.get("last_seen"), 0, 4e9, 0),
             _num(rec.get("created_at"), 0, 4e9, 0),
             _int(rec.get("plays"), 0, 10 ** 7, 0)))


def _items_payload(items):
    items = items or {}
    out = {}
    for k in ITEM_KEYS:
        v = items.get(k, False)
        if isinstance(v, bool):
            out[k] = bool(v)
        elif isinstance(v, (int, float)):
            out[k] = int(v)
    return out


def _json_dict_bool(raw):
    """items는 bool과 숫자가 섞여 있다."""
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError):
        return {}
    if not isinstance(v, dict):
        return {}
    out = {}
    for k in ITEM_KEYS:
        if k not in v:
            continue
        val = v[k]
        if isinstance(val, bool):
            out[k] = val
        elif isinstance(val, (int, float)):
            out[k] = int(val)
    return out


# --------------------------------------------------------------------------
# 런타임 상태
# --------------------------------------------------------------------------
LOCK = threading.RLock()
STORE = Store()
WORLD = {
    "destroyed": [], "damage": {}, "keys": [],
    "escaped": False, "escaped_at": None, "gen": 1, "ver": 1,
    "drops": [],      # 사망 드롭(코인·광석): 프로세스 메모리(재시작 시 사라짐)
}
DROP_SEQ = [100]
ONLINE = {}       # pkey -> 접속 세션
SAVES = {}        # pkey -> 플레이어 세이브
DIRTY = {"world": False, "players": set()}
CHAT = []                     # 최근 팀 채팅 (최대 40개)
CHAT_SEQ = [int(time.time())]  # 재시작해도 단조 증가하도록


def _clean_text(text):
    if not isinstance(text, str):
        return ""
    text = "".join(ch for ch in text if ch.isprintable())
    return text.strip()[:90]


def _chat_add(name, color, text, sys_line=False):
    text = _clean_text(text)
    if not text:
        return None
    CHAT_SEQ[0] += 1
    msg = {"seq": CHAT_SEQ[0], "name": _clean_name(name) or "죄수",
           "color": _clean_color(color), "text": text, "t": _now()}
    if sys_line:
        msg["sys"] = True
    CHAT.append(msg)
    del CHAT[:-40]
    return msg


def _chat_since(seq):
    try:
        seq = int(seq or 0)
    except (TypeError, ValueError):
        seq = 0
    return [m for m in CHAT if m["seq"] > seq][:24]


def _load_state():
    with LOCK:
        try:
            w = STORE.load_world()
            if w:
                WORLD.update(w)
            SAVES.update(STORE.load_players())
        except Exception as exc:
            app.logger.warning("저장소에서 상태를 읽지 못했습니다: %s", exc)
        WORLD["ver"] = 1


def _flush(force=False):
    """변경분을 DB에 기록한다. 실패해도 다음 주기에 다시 시도한다."""
    with LOCK:
        try:
            if DIRTY["world"] or force:
                STORE.save_world(WORLD)
                DIRTY["world"] = False
            keys = list(DIRTY["players"])
            DIRTY["players"].clear()
            for k in keys:
                rec = SAVES.get(k)
                if rec is not None:
                    STORE.save_player(rec)
        except Exception as exc:
            DIRTY["world"] = True
            DIRTY["players"].update(keys if 'keys' in dir() else [])
            app.logger.warning("DB 플러시 실패: %s", exc)


def _flusher():
    while True:
        time.sleep(FLUSH_EVERY)
        try:
            _flush()
        except Exception:
            pass


def _prune_online(now):
    for pkey, sess in list(ONLINE.items()):
        if now - sess["ts"] > PRESENCE_TTL:
            ONLINE.pop(pkey, None)
            WORLD["ver"] += 1


def _sess_hp(sess):
    return _int(sess.get("hp", MAX_HP), 0, MAX_HP, MAX_HP)


def _new_session(pid, name, color, rec, now):
    return {
        "pid": pid, "name": name, "color": color,
        "x": rec["x"], "z": rec["z"], "yaw": rec["yaw"], "pitch": rec["pitch"],
        "anim": "idle", "punch": 0, "ts": now,
        "hp": MAX_HP, "maxHp": MAX_HP,
        "hitSeq": 0, "deathSeq": 0, "knockSeq": 0, "knockX": 0.0, "knockZ": 0.0,
        "lastHitAt": 0.0, "lastCombatAt": 0.0, "lastRegenAt": now,
        "invulUntil": 0.0,
    }


def _session_public(sess, rec=None, now=None):
    now = _now() if now is None else now
    rec = rec or {}
    stats = rec.get("stats") or {}
    if stats.get("cleared"):
        status = "cleared"
    elif (now - sess.get("lastCombatAt", 0.0)) < 3.0:
        status = "combat"
    else:
        status = "jailed"
    tank = rec.get("tank") or {}
    return {
        "id": sess["pid"], "name": sess["name"], "color": sess["color"],
        "x": round(sess["x"], 2), "z": round(sess["z"], 2),
        "yaw": round(sess["yaw"], 3), "pitch": round(sess["pitch"], 3),
        "anim": sess["anim"], "punch": sess["punch"],
        "hp": _sess_hp(sess), "maxHp": MAX_HP,
        "hitSeq": sess.get("hitSeq", 0), "deathSeq": sess.get("deathSeq", 0),
        "knockSeq": sess.get("knockSeq", 0),
        "knockX": round(sess.get("knockX", 0.0), 3),
        "knockZ": round(sess.get("knockZ", 0.0), 3),
        "coins": round(float(rec.get("coins", 0) or 0), 2),
        "tank": {k: int(tank.get(k, 0) or 0) for k in TANK_KEYS},
        "status": status,
    }


def _drops_public():
    out = []
    for d in (WORLD.get("drops") or [])[-40:]:
        tk = d.get("tank") or {}
        out.append({
            "id": d.get("id", ""),
            "x": round(float(d.get("x", 0)), 2),
            "z": round(float(d.get("z", 0)), 2),
            "coins": round(float(d.get("coins", 0) or 0), 2),
            "tank": {k: int(tk.get(k, 0) or 0) for k in TANK_KEYS},
            "t": d.get("t", 0),
        })
    return out


def _room_public():
    now = _now()
    _prune_online(now)
    players = [_session_public(s, SAVES.get(pk), now) for pk, s in ONLINE.items()]
    return {
        "code": WORLD_ID,
        "players": players,
        "onlineCount": len(players),
        "destroyed": WORLD["destroyed"],
        "damage": WORLD["damage"],
        "keys": WORLD["keys"],
        "drops": _drops_public(),
        "escaped": WORLD["escaped"],
        "escaped_at": WORLD["escaped_at"],
        "gen": WORLD["gen"],
        "ver": WORLD["ver"],
        "max": MAX_ONLINE,
        "serverTime": now,
    }


def _player_public(rec, pid=None):
    return {
        "pid": pid or "",
        "name": rec["name"], "color": rec["color"], "coins": rec["coins"],
        "upg": dict(rec["upg"]), "tank": dict(rec["tank"]),
        "items": _items_payload(rec.get("items")),
        "stats": {k: rec["stats"].get(k, 0) for k in STAT_KEYS} |
                 {"cleared": bool(rec["stats"].get("cleared"))},
        "x": rec["x"], "z": rec["z"], "yaw": rec["yaw"], "pitch": rec["pitch"],
        "plays": rec.get("plays", 0), "lastSeen": rec.get("last_seen", 0),
    }


def _new_pid():
    return "%08x%04x" % (random.randint(0, 0xFFFFFFFF), int(_now() * 1000) % 0xFFFF)


# --------------------------------------------------------------------------
# PvP(체력 8칸) · 사망 드롭
# --------------------------------------------------------------------------
def _find_sess_by_pid(pid):
    for pk, s in ONLINE.items():
        if s.get("pid") == pid:
            return pk, s
    return None, None


def _pvp_kill(att_sess, ts, tpk, now):
    """HP 0: 보유 코인·탱크 광석의 절반을 사망 위치에 드롭하고 감방 입구에서 HP 8로 부활."""
    rec = SAVES.get(tpk)
    if rec is None:
        rec = _default_player(ts.get("name") or "죄수", ts.get("color", 0), now)
        rec["pkey"] = tpk
        SAVES[tpk] = rec
    coins = float(rec.get("coins", 0) or 0)
    drop_coins = coins * 0.5
    if drop_coins > 0:
        rec["coins"] = coins - drop_coins
    tank = dict(rec.get("tank") or {})
    drop_tank = {}
    for k in TANK_KEYS:
        cnt = int(tank.get(k, 0) or 0)
        if cnt >= 2:
            drop_tank[k] = cnt // 2
            tank[k] = cnt - drop_tank[k]
    rec["tank"] = tank
    if drop_coins > 0 or drop_tank:
        DROP_SEQ[0] += 1
        drops = WORLD.setdefault("drops", [])
        drops.append({
            "id": "d%05d" % DROP_SEQ[0],
            "x": round(float(ts["x"]), 2), "z": round(float(ts["z"]), 2),
            "coins": round(drop_coins, 2), "tank": drop_tank,
            "t": now, "by": att_sess.get("name", ""),
        })
        del drops[:-30]
    # 부활: 감방 시작 위치, HP 8/8
    rec["x"], rec["z"] = SPAWN_X, SPAWN_Z
    rec["yaw"], rec["pitch"] = SPAWN_YAW, SPAWN_PITCH
    rec["last_seen"] = now
    DIRTY["players"].add(tpk)
    ts["x"], ts["z"] = SPAWN_X, SPAWN_Z
    ts["yaw"], ts["pitch"] = SPAWN_YAW, SPAWN_PITCH
    ts["hp"] = MAX_HP
    ts["deathSeq"] = ts.get("deathSeq", 0) + 1
    ts["invulUntil"] = now + PVP_INVULN
    ts["lastHitAt"] = now
    ts["lastCombatAt"] = now
    ts["lastRegenAt"] = now
    ts["knockX"] = 0.0
    ts["knockZ"] = 0.0
    ts["anim"] = "idle"
    _chat_add(att_sess.get("name", "누군가"), att_sess.get("color", 0),
              "💀 %s님이 %s님을 쓰러뜨렸습니다 · 돈·광석 절반 드롭" %
              (att_sess.get("name", "?"), ts.get("name", "?")), True)
    WORLD["ver"] += 1


def _pvp_apply(att_pkey, att_sess, attacks, now):
    """attacks: [{to: 피격자 pid, dmg: 1|2, power: 0|1}] → 하나라도 적용되면 True."""
    if not isinstance(attacks, list):
        return False
    applied = False
    for at in attacks[:8]:
        if not isinstance(at, dict):
            continue
        tpid = at.get("to")
        if not isinstance(tpid, str) or not tpid or tpid == att_sess.get("pid"):
            continue
        tpk, ts = _find_sess_by_pid(tpid)
        if ts is None:
            continue
        if now < ts.get("invulUntil", 0.0):
            continue
        if now - ts.get("lastHitAt", 0.0) < PVP_HIT_CD:
            continue
        dx = ts["x"] - att_sess["x"]
        dz = ts["z"] - att_sess["z"]
        dist = math.sqrt(dx * dx + dz * dz)
        if dist > 6.0:                      # 서버 쪽 관대한 사거리 검증
            continue
        dmg = _int(at.get("dmg", 1), 1, 2, 1)
        power = bool(at.get("power"))
        nx = 0.0
        nz = 0.0
        if dist > 0.05:
            nx, nz = dx / dist, dz / dist
        if nx or nz:
            kick = 10.5 if power else 7.5   # 넉백 속도 임펄스(클라이언트가 충돌 검사 후 적용)
            ts["knockX"] = round(nx * kick, 3)
            ts["knockZ"] = round(nz * kick, 3)
            ts["knockSeq"] = ts.get("knockSeq", 0) + 1
        ts["hitSeq"] = ts.get("hitSeq", 0) + 1
        ts["lastHitAt"] = now
        ts["lastCombatAt"] = now
        att_sess["lastCombatAt"] = now
        ts["hp"] = max(0, _sess_hp(ts) - dmg)
        ts["anim"] = "hit"
        applied = True
        WORLD["ver"] += 1
        if ts["hp"] <= 0:
            _pvp_kill(att_sess, ts, tpk, now)
    return applied


def _apply_drop_pickups(pkey, rec, ids, sess):
    """떨어진 코인·광석 드롭 줍기. 실제로 받은 것만 [{id, coins, tank}]로 돌려준다."""
    if not isinstance(ids, list):
        return []
    out = []
    drops = WORLD.get("drops") or []
    for did in ids[:8]:
        if not isinstance(did, str) or not did:
            continue
        found = None
        for d in drops:
            if d.get("id") == did:
                found = d
                break
        if found is None:
            continue
        dx = float(found.get("x", 0)) - float(sess.get("x", 0))
        dz = float(found.get("z", 0)) - float(sess.get("z", 0))
        if dx * dx + dz * dz > 4.5 * 4.5:     # 너무 멀면 거부
            continue
        drops.remove(found)
        gc = round(float(found.get("coins", 0) or 0), 2)
        rec["coins"] = float(rec.get("coins", 0) or 0) + gc
        tank = dict(rec.get("tank") or {})
        upg = rec.get("upg") or {}
        tmax = 30 + 18 * int(upg.get("tank", 0) or 0)
        cur = sum(int(tank.get(k, 0) or 0) for k in TANK_KEYS)
        took = {}
        ft = found.get("tank") or {}
        for k in TANK_KEYS:
            n = int(ft.get(k, 0) or 0)
            if n <= 0:
                continue
            room_n = max(0, min(n, tmax - cur))
            cur += room_n
            if room_n > 0:
                tank[k] = int(tank.get(k, 0) or 0) + room_n
                took[k] = room_n
        rec["tank"] = tank
        DIRTY["players"].add(pkey)
        WORLD["ver"] += 1
        out.append({"id": did, "coins": gc, "tank": took})
    return out


# --------------------------------------------------------------------------
# 라우트
# --------------------------------------------------------------------------
@app.get("/healthz")
def healthz():
    with LOCK:
        return jsonify({
            "ok": True, "db": STORE.mode, "pg": STORE.pg,
            "dbError": STORE.last_error,
            "online": len(ONLINE), "players": len(SAVES),
            "gen": WORLD["gen"], "escaped": WORLD["escaped"],
            "keys": len(WORLD["keys"]), "destroyed": len(WORLD["destroyed"]),
            "drops": len(WORLD.get("drops") or []),
            "t": _now(),
        })


@app.get("/")
def index():
    resp = send_from_directory(BASE, "index.html")
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.get("/<path:filename>")
def static_files(filename):
    if filename.startswith("api/"):
        return jsonify({"ok": False, "error": "not_found"}), 404
    return send_from_directory(BASE, filename)


@app.get("/api/world")
def world_info():
    """로비 미리보기: 지금 몇 명, 열쇠 진행도, 등록된 닉네임(이어하기)."""
    with LOCK:
        now = _now()
        _prune_online(now)
        online = [{"name": s["name"], "color": s["color"]} for s in ONLINE.values()]
        regs = sorted(SAVES.values(), key=lambda r: r.get("last_seen", 0), reverse=True)
        registered = [{
            "name": r["name"], "color": r["color"], "coins": round(r["coins"]),
            "cleared": bool(r["stats"].get("cleared")),
            "lastSeen": r.get("last_seen", 0),
            "online": r["pkey"] in ONLINE,
        } for r in regs[:12]]
        return jsonify({
            "ok": True, "max": MAX_ONLINE, "onlineCount": len(online), "online": online,
            "keys": WORLD["keys"], "keyCount": len(WORLD["keys"]),
            "escaped": WORLD["escaped"], "gen": WORLD["gen"],
            "destroyedCount": len(WORLD["destroyed"]),
            "registered": registered, "playerCount": len(SAVES),
            "serverTime": now,
        })


@app.post("/api/enter")
def enter():
    """닉네임으로 공용 감옥에 입장(또는 이어하기)."""
    data = request.get_json(silent=True) or {}
    name = _clean_name(data.get("name"))
    if not name:
        return jsonify({"ok": False, "error": "no_name", "message": "닉네임을 입력하세요."}), 400
    pkey = _pkey(name)
    color = _clean_color(data.get("color"))
    now = _now()
    with LOCK:
        _prune_online(now)
        fresh_player = pkey not in SAVES
        if pkey not in ONLINE and len(ONLINE) >= MAX_ONLINE:
            return jsonify({
                "ok": False, "error": "full",
                "message": "감옥이 가득 찼습니다 (최대 %d명). 잠시 후 다시 시도하세요." % MAX_ONLINE,
                "online": [{"name": s["name"], "color": s["color"]} for s in ONLINE.values()],
            }), 409
        rec = SAVES.get(pkey)
        if rec is None:
            rec = _default_player(name, color, now)
            rec["pkey"] = pkey
            SAVES[pkey] = rec
        rec["name"] = name
        rec["color"] = color
        rec["last_seen"] = now
        rec["plays"] = _int(rec.get("plays", 0), 0, 10 ** 7, 0) + 1
        pid = _new_pid()
        ONLINE[pkey] = _new_session(pid, name, color, rec, now)
        WORLD["ver"] += 1
        try:
            STORE.save_player(rec)
        except Exception as exc:
            DIRTY["players"].add(pkey)
            app.logger.warning("입장 세이브 기록 실패: %s", exc)
        return jsonify({
            "ok": True, "pid": pid, "name": name, "isNew": fresh_player,
            "player": _player_public(rec, pid),
            "room": _room_public(),
            "max": MAX_ONLINE,
        })


@app.post("/api/sync")
def sync():
    """0.3초 폴링: 내 위치/애니 + 벽 타격·파괴·열쇠 + 내 세이브를 올리고 월드를 받는다."""
    data = request.get_json(silent=True) or {}
    name = _clean_name(data.get("name"))
    if not name:
        return jsonify({"ok": False, "error": "no_name", "message": "닉네임이 없습니다."}), 400
    pkey = _pkey(name)
    now = _now()
    important = False
    with LOCK:
        _prune_online(now)
        rec = SAVES.get(pkey)
        if rec is None:
            rec = _default_player(name, _clean_color(data.get("color")), now)
            rec["pkey"] = pkey
            SAVES[pkey] = rec
        sess = ONLINE.get(pkey)
        if sess is None:
            if len(ONLINE) >= MAX_ONLINE:
                return jsonify({"ok": False, "error": "full",
                                "message": "감옥이 가득 찼습니다 (최대 %d명)." % MAX_ONLINE}), 409
            sess = _new_session(data.get("pid") or _new_pid(), name,
                                rec["color"], rec, now)
            ONLINE[pkey] = sess
            WORLD["ver"] += 1

        # 클라이언트 세대(gen) 확인: 월드 초기화 전에 출발한 늦은 sync 요청이
        # 새 감옥의 벽·열쇠·내 세이브를 되돌리지 못하게 막는다.
        try:
            cgen = int(data.get("gen")) if data.get("gen") is not None else WORLD["gen"]
        except (TypeError, ValueError):
            cgen = WORLD["gen"]
        stale = (cgen != WORLD["gen"])

        color = _clean_color(data.get("color", rec["color"]))
        sess["name"] = name
        sess["color"] = color
        sess["x"] = _num(data.get("x", sess["x"]), POS_MIN, POS_MAX, sess["x"])
        sess["z"] = _num(data.get("z", sess["z"]), POS_MIN, POS_MAX, sess["z"])
        sess["yaw"] = _num(data.get("yaw", sess["yaw"]), -7, 7, sess["yaw"])
        sess["pitch"] = _num(data.get("pitch", sess["pitch"]), -1.5, 1.5, sess["pitch"])
        anim = data.get("anim")
        if anim in ("idle", "walk", "punch", "vac", "hit"):
            sess["anim"] = anim
        sess["punch"] = 1 if data.get("punch") else 0
        sess["ts"] = now

        # ---- 월드: 벽 타격 / 파괴 / 열쇠 / 탈출 (현재 세대 클라이언트만) ----
        if not stale:
            hits = data.get("hits") or []
            if isinstance(hits, list):
                for hit in hits[:40]:
                    if not isinstance(hit, dict):
                        continue
                    try:
                        k = "%d,%d" % (int(hit["i"]), int(hit["j"]))
                        hp = float(hit["hp"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if hp != hp:
                        continue
                    cur = WORLD["damage"].get(k)
                    WORLD["damage"][k] = hp if cur is None else min(cur, hp)
                    important = True
            des = data.get("destroy") or []
            if isinstance(des, list):
                for k in des[:40]:
                    if isinstance(k, str) and k and k not in WORLD["destroyed"]:
                        WORLD["destroyed"].append(k)
                        important = True
                if len(WORLD["destroyed"]) > 600:
                    WORLD["destroyed"] = WORLD["destroyed"][-600:]
            pick = data.get("pickup") or []
            if isinstance(pick, list):
                for k in pick[:10]:
                    if isinstance(k, str) and k and k not in WORLD["keys"]:
                        WORLD["keys"].append(k)
                        WORLD["ver"] += 1
                        important = True
            if data.get("escaped") and not WORLD["escaped"]:
                WORLD["escaped"] = True
                WORLD["escaped_at"] = now
                WORLD["ver"] += 1
                important = True
                _chat_add(name, sess["color"], "감옥 탈출 성공! 모두 수고했어요 🎉", True)
            if important:
                WORLD["ver"] += 1

        # ---- 내 세이브 ----
        save = data.get("save")
        if isinstance(save, dict) and not stale:
            merged = _clean_save(save, rec)
            merged["pkey"] = pkey
            merged["name"] = name
            merged["color"] = color
            merged["x"], merged["z"] = sess["x"], sess["z"]
            merged["yaw"], merged["pitch"] = sess["yaw"], sess["pitch"]
            merged["last_seen"] = now
            merged["created_at"] = rec.get("created_at", now)
            merged["plays"] = rec.get("plays", 0)
            SAVES[pkey] = merged
            rec = merged
        else:
            rec["x"], rec["z"] = sess["x"], sess["z"]
            rec["yaw"], rec["pitch"] = sess["yaw"], sess["pitch"]
            rec["last_seen"] = now
        DIRTY["players"].add(pkey)

        # ---- PvP 피격 전달 + 사망 드롭 + 드롭 줍기 ----
        pickups = []
        if not stale:
            if _pvp_apply(pkey, sess, data.get("pvp"), now):
                important = True
            pickups = _apply_drop_pickups(pkey, rec, data.get("pickupDrops"), sess)
            if pickups:
                important = True

        # ---- 비전투 10초마다 체력 1칸 자연 회복 ----
        if (_sess_hp(sess) < MAX_HP
                and now - sess.get("lastCombatAt", 0.0) >= PVP_REGEN_DELAY
                and now - sess.get("lastRegenAt", 0.0) >= PVP_REGEN_EVERY):
            sess["hp"] = _sess_hp(sess) + 1
            sess["lastRegenAt"] = now

        if important:
            DIRTY["world"] = True
            try:
                STORE.save_world(WORLD)
                DIRTY["world"] = False
            except Exception:
                pass

        room = _room_public()
        chat = _chat_since(data.get("chatSeq"))
    return jsonify({"ok": True, "room": room, "t": now, "pid": sess["pid"],
                    "onlineCount": room["onlineCount"], "max": MAX_ONLINE,
                    "chat": chat, "pickups": pickups})


@app.post("/api/leave")
def leave():
    data = request.get_json(silent=True) or {}
    pkey = _pkey(data.get("name"))
    now = _now()
    with LOCK:
        if pkey in ONLINE:
            ONLINE.pop(pkey, None)
            WORLD["ver"] += 1
        rec = SAVES.get(pkey)
        if rec is not None:
            rec["last_seen"] = now
            DIRTY["players"].add(pkey)
    try:
        _flush()
    except Exception:
        pass
    return jsonify({"ok": True})


@app.post("/api/chat")
def chat_post():
    """팀 채팅 한 줄 보내기 (같은 감옥에 있는 모두에게)."""
    data = request.get_json(silent=True) or {}
    name = _clean_name(data.get("name"))
    if not name:
        return jsonify({"ok": False, "error": "no_name"}), 400
    text = _clean_text(data.get("text"))
    if not text:
        return jsonify({"ok": False, "error": "empty", "message": "메시지가 비어 있습니다."}), 400
    with LOCK:
        msg = _chat_add(name, data.get("color"), text)
    return jsonify({"ok": True, "msgs": [msg] if msg else []})


@app.post("/api/world/reset")
def world_reset():
    """새 감옥 시작: 벽·열쇠·탈출 상태를 초기화하고 모두 입구로."""
    data = request.get_json(silent=True) or {}
    name = _clean_name(data.get("name")) or "누군가"
    now = _now()
    with LOCK:
        WORLD["gen"] = _int(WORLD.get("gen", 1), 1, 10 ** 9, 1) + 1
        WORLD["destroyed"] = []
        WORLD["damage"] = {}
        WORLD["keys"] = []
        WORLD["drops"] = []
        WORLD["escaped"] = False
        WORLD["escaped_at"] = None
        WORLD["ver"] += 1
        for rec in SAVES.values():
            rec["x"], rec["z"] = SPAWN_X, SPAWN_Z
            rec["yaw"], rec["pitch"] = SPAWN_YAW, SPAWN_PITCH
            items = dict(rec.get("items") or {})
            items["chest"] = False
            items["bombTaken"] = False
            items["stash"] = False
            items["keys"] = 0
            rec["items"] = items
            stats = dict(rec.get("stats") or {})
            stats["cleared"] = False
            rec["stats"] = stats
            rec["last_seen"] = now
            DIRTY["players"].add(rec["pkey"])
        for sess in ONLINE.values():
            sess["x"], sess["z"] = SPAWN_X, SPAWN_Z
            sess["yaw"], sess["pitch"] = SPAWN_YAW, SPAWN_PITCH
            sess["hp"] = MAX_HP
            sess["lastHitAt"] = 0.0
            sess["lastCombatAt"] = 0.0
            sess["lastRegenAt"] = now
            sess["invulUntil"] = now + 1.0
            sess["knockX"] = 0.0
            sess["knockZ"] = 0.0
            sess["anim"] = "idle"
        _chat_add(name, 0, "새 감옥 %d호를 열었습니다. 모두 입구로!" % WORLD["gen"], True)
        DIRTY["world"] = True
        try:
            _flush(force=True)
        except Exception:
            pass
        return jsonify({"ok": True, "room": _room_public(), "gen": WORLD["gen"],
                        "resetBy": name})


@app.post("/api/player/reset")
def player_reset():
    """한 플레이어의 세이브만 처음 상태로 되돌린다."""
    data = request.get_json(silent=True) or {}
    name = _clean_name(data.get("name"))
    if not name:
        return jsonify({"ok": False, "error": "no_name"}), 400
    pkey = _pkey(name)
    now = _now()
    with LOCK:
        old = SAVES.get(pkey) or {}
        rec = _default_player(name, _clean_color(data.get("color", old.get("color", 0))), now)
        rec["pkey"] = pkey
        rec["created_at"] = old.get("created_at", now)
        SAVES[pkey] = rec
        sess = ONLINE.get(pkey)
        if sess:
            sess["x"], sess["z"] = SPAWN_X, SPAWN_Z
            sess["yaw"], sess["pitch"] = SPAWN_YAW, SPAWN_PITCH
            sess["hp"] = MAX_HP
            sess["knockX"] = 0.0
            sess["knockZ"] = 0.0
            sess["lastHitAt"] = 0.0
            sess["lastCombatAt"] = 0.0
        try:
            STORE.save_player(rec)
        except Exception:
            DIRTY["players"].add(pkey)
        return jsonify({"ok": True, "player": _player_public(rec, sess["pid"] if sess else ""),
                        "room": _room_public()})


# 시작 시 DB에서 상태 복원 + 주기적 플러시 스레드
_load_state()
threading.Thread(target=_flusher, name="pp-flusher", daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
