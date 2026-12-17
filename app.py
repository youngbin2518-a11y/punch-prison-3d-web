"""
펀치 프리즌 3D — 협동 탈옥 멀티플레이 서버.

Render 무료 티어(gunicorn -w 1 --threads 16)에서 1~5명이 안정적으로
같은 감옥을 공유하도록, 방 상태를 프로세스 메모리에 두고 락으로 보호한다.
벽 파괴/손상, 열쇠, 탈출 여부 같은 "방 공통 상태"만 서버가 권위를 갖고,
각 클라이언트의 이동/애니메이션은 마지막으로 보고된 값을 중계한다.
"""
import os
import random
import threading
import time

from flask import Flask, jsonify, request, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=None)

ROOMS = {}
LOCK = threading.Lock()

MAX_PLAYERS = 5
ROOM_TTL = 3 * 3600      # 3시간 지나면 방 폐기
PLAYER_TTL = 22.0        # 이 시간 동안 sync 없으면 퇴장 처리
COLORS = ["red", "blue", "green", "yellow", "purple"]
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # 헷갈리는 O/0, I/1 제외


def _now():
    return time.time()


def _new_code():
    for _ in range(200):
        code = "".join(random.choice(CODE_ALPHABET) for _ in range(4))
        if code not in ROOMS:
            return code
    return "".join(random.choice(CODE_ALPHABET) for _ in range(6))


def _prune():
    t = _now()
    for code in list(ROOMS.keys()):
        room = ROOMS.get(code)
        if room is None:
            continue
        if t - room["created"] > ROOM_TTL:
            ROOMS.pop(code, None)
            continue
        for pid, p in list(room["players"].items()):
            if t - p["ts"] > PLAYER_TTL:
                room["players"].pop(pid, None)
        if not room["players"] and t - room["last"] > 900:
            ROOMS.pop(code, None)


def _clean_name(name):
    name = (name or "").strip()
    name = "".join(ch for ch in name if ch.isprintable())[:10]
    return name or "죄수"


def _clean_color(color):
    try:
        c = int(color)
    except (TypeError, ValueError):
        c = 0
    return c if 0 <= c < len(COLORS) else 0


def _new_room():
    return {
        "code": "",
        "created": _now(),
        "last": _now(),
        "players": {},
        "damage": {},      # "i,j" -> 남은 내구도(가장 많이 부서진 값 유지)
        "destroyed": [],   # 부서진 벽 타일 목록
        "keys": [],        # 획득한 열쇠 id 목록 (팀 공유)
        "escaped": False,
        "escaped_at": None,
        "ver": 1,
    }


def _room_public(room):
    return {
        "code": room["code"],
        "players": list(room["players"].values()),
        "damage": room["damage"],
        "destroyed": room["destroyed"],
        "keys": room["keys"],
        "escaped": room["escaped"],
        "escaped_at": room["escaped_at"],
        "ver": room["ver"],
        "max": MAX_PLAYERS,
    }


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "rooms": len(ROOMS), "t": _now()})


@app.get("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.get("/<path:filename>")
def static_files(filename):
    if filename.startswith("api/"):
        return jsonify({"ok": False, "error": "not_found"}), 404
    return send_from_directory(BASE, filename)


@app.post("/api/room/create")
def room_create():
    data = request.get_json(silent=True) or {}
    with LOCK:
        _prune()
        room = _new_room()
        code = _new_code()
        room["code"] = code
        pid = "%06x%s" % (random.randint(0, 0xFFFFFF), int(_now() * 1000) % 1000)
        room["players"][pid] = {
            "id": pid,
            "name": _clean_name(data.get("name")),
            "color": _clean_color(data.get("color")),
            "x": 10.5, "z": 10.5, "yaw": 0.7, "pitch": 0.0,
            "anim": "idle", "punch": 0, "ts": _now(),
        }
        ROOMS[code] = room
        return jsonify({"ok": True, "code": code, "pid": pid, "room": _room_public(room)})


@app.post("/api/room/join")
def room_join():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    with LOCK:
        _prune()
        room = ROOMS.get(code)
        if room is None:
            return jsonify({"ok": False, "error": "no_room", "message": "그 방 코드를 찾을 수 없습니다."}), 404
        if room["escaped"]:
            return jsonify({"ok": False, "error": "escaped", "message": "이미 탈출한 방입니다."}), 409
        if len(room["players"]) >= MAX_PLAYERS:
            return jsonify({"ok": False, "error": "full", "message": "방이 가득 찼습니다 (최대 5명)."}), 409
        pid = "%06x%s" % (random.randint(0, 0xFFFFFF), int(_now() * 1000) % 1000)
        used = {p["color"] for p in room["players"].values()}
        color = _clean_color(data.get("color"))
        if color in used:
            for c in range(len(COLORS)):
                if c not in used:
                    color = c
                    break
        room["players"][pid] = {
            "id": pid,
            "name": _clean_name(data.get("name")),
            "color": color,
            "x": 10.5, "z": 10.5, "yaw": 0.7, "pitch": 0.0,
            "anim": "idle", "punch": 0, "ts": _now(),
        }
        room["ver"] += 1
        room["last"] = _now()
        return jsonify({"ok": True, "code": code, "pid": pid, "room": _room_public(room)})


@app.post("/api/room/sync")
def room_sync():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    pid = data.get("pid") or ""
    with LOCK:
        room = ROOMS.get(code)
        if room is None:
            return jsonify({"ok": False, "error": "no_room", "message": "방이 종료되었습니다."}), 404
        me = room["players"].get(pid)
        if me is None:
            if len(room["players"]) >= MAX_PLAYERS:
                return jsonify({"ok": False, "error": "full", "message": "방이 가득 찼습니다."}), 409
            me = {
                "id": pid, "name": _clean_name(data.get("name")),
                "color": _clean_color(data.get("color")),
                "x": 10.5, "z": 10.5, "yaw": 0.7, "pitch": 0.0,
                "anim": "idle", "punch": 0, "ts": _now(),
            }
            room["players"][pid] = me

        me["name"] = _clean_name(data.get("name"))
        me["color"] = _clean_color(data.get("color"))
        for key in ("x", "z", "yaw", "pitch"):
            v = data.get(key)
            if isinstance(v, (int, float)) and abs(v) < 10000:
                me[key] = float(v)
        anim = data.get("anim")
        if anim in ("idle", "walk", "punch", "vac", "hit"):
            me["anim"] = anim
        me["punch"] = 1 if data.get("punch") else 0
        me["ts"] = _now()
        room["last"] = _now()
        room["ver"] += 1

        # 이번 틱에 보고된 벽 타격 / 파괴
        for hit in data.get("hits") or []:
            try:
                k = "%d,%d" % (int(hit["i"]), int(hit["j"]))
                hp = float(hit["hp"])
            except (KeyError, TypeError, ValueError):
                continue
            cur = room["damage"].get(k)
            room["damage"][k] = hp if cur is None else min(cur, hp)
        for k in data.get("destroy") or []:
            if isinstance(k, str) and k not in room["destroyed"]:
                room["destroyed"].append(k)
            if len(room["destroyed"]) > 400:
                room["destroyed"] = room["destroyed"][-400:]
        for k in data.get("pickup") or []:
            if isinstance(k, str) and k not in room["keys"]:
                room["keys"].append(k)
                room["ver"] += 1
        if data.get("escaped") and not room["escaped"]:
            room["escaped"] = True
            room["escaped_at"] = _now()
            room["ver"] += 1

        return jsonify({"ok": True, "room": _room_public(room), "t": _now()})


@app.get("/api/room/state")
def room_state():
    code = (request.args.get("code") or "").strip().upper()
    with LOCK:
        room = ROOMS.get(code)
        if room is None:
            return jsonify({"ok": False, "error": "no_room"}), 404
        return jsonify({"ok": True, "room": _room_public(room), "t": _now()})


@app.post("/api/room/leave")
def room_leave():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    pid = data.get("pid") or ""
    with LOCK:
        room = ROOMS.get(code)
        if room:
            room["players"].pop(pid, None)
            room["ver"] += 1
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
