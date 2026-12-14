#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""zkqcoc custom import endpoint storage and account progress summaries."""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "coc-progress.sqlite3")
AUTH_PATH = os.path.join(HERE, ".coc-auth.json")
MAX_PAYLOAD = 8 * 1024 * 1024

CATEGORIES = (
    ("主世界建筑", "buildings"),
    ("夜世界建筑", "buildings2"),
    ("主世界英雄", "heroes"),
    ("夜世界英雄", "heroes2"),
    ("主世界兵种", "units"),
    ("夜世界兵种", "units2"),
    ("法术", "spells"),
    ("攻城机器", "siege_machines"),
    ("战宠", "pets"),
    ("主世界陷阱", "traps"),
    ("夜世界陷阱", "traps2"),
    ("守护者", "guardians"),
    ("英雄装备", "equipment"),
    ("助手", "helpers"),
)

# Localized item labels are extracted from user-referenced CocTool naming data;
# keep the source URL and update date in README.md when refreshing the mapping.
with open(os.path.join(HERE, "coc-item-names.json"), encoding="utf-8") as _f:
    ITEM_NAMES = json.load(_f)

CATEGORY_ICONS = {
    "主世界建筑": "🏰", "夜世界建筑": "🌙", "主世界英雄": "🛡️", "夜世界英雄": "🌙",
    "主世界兵种": "⚔️", "夜世界兵种": "🌙", "法术": "✨", "攻城机器": "🛠️",
    "战宠": "🐾", "主世界陷阱": "💣", "夜世界陷阱": "🌙", "守护者": "🛡️",
    "英雄装备": "⚔️", "助手": "🧑‍🔧",
}


def _identity(account):
    tag = account.get("tag") or account.get("playerTag") or account.get("player_tag")
    if isinstance(tag, str) and tag.strip():
        tag = tag.strip()
        name = account.get("name") or account.get("playerName") or account.get("player_name")
        return tag[:128], name.strip()[:128] if isinstance(name, str) and name.strip() else tag
    name = account.get("name") or account.get("playerName") or account.get("player_name")
    if isinstance(name, str) and name.strip():
        name = name.strip()[:128]
        return "name:" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:24], name
    digest = hashlib.sha256(json.dumps(account, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
    return "data:" + digest, "未命名账号"


def _number(value, default=0):
    try:
        n = float(value)
        return n if n >= 0 and n < 10**15 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _iso(ts):
    if not ts:
        return None
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return None


def _format_duration(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}天{hours}小时"
    if hours:
        return f"{hours}小时{minutes}分"
    return f"{minutes}分"


def _item_name(item):
    data_id = str(item.get("data", ""))
    prefix = {"106": "90", "124": "93", "161": "107", "152": "103", "151": "102"}.get(data_id[:3])
    canonical = prefix + data_id[3:] if prefix else data_id
    value = item.get("name") or ITEM_NAMES.get(canonical)
    return str(value)[:100] if value else "待识别项目"


def summarize(tag, name, game_ts, received_at, import_count, account):
    upgrades = []
    category_counts = []
    inventory = []
    total_items = 0
    for label, key in CATEGORIES:
        entries = account.get(key)
        entries = entries if isinstance(entries, list) else []
        present = [item for item in entries if isinstance(item, dict)]
        total_items += sum(max(1, int(_number(item.get("cnt"), 1))) for item in present)
        category_counts.append({"name": label, "count": len(present)})
        category_items = []
        for item in present:
            level = int(_number(item.get("lvl")))
            count = max(1, min(999, int(_number(item.get("cnt"), 1))))
            timer = _number(item.get("timer"))
            category_items.append({
                "name": _item_name(item),
                "level": level if "lvl" in item else None,
                "count": count,
                "upgrading": timer > 0,
            })
            if timer <= 0:
                continue
            data_id = item.get("data")
            finish = game_ts + timer if game_ts else 0
            upgrades.append({
                "category": label,
                "category_icon": CATEGORY_ICONS.get(label, "🎮"),
                "name": _item_name(item),
                "data": data_id,
                "level": level,
                "next_level": level + 1 if level else None,
                "count": count,
                "timer": int(timer),
                "timer_text": _format_duration(timer),
                "finish_at": finish or None,
                "finish_text": _iso(finish),
            })
        inventory.append({
            "name": label,
            "icon": CATEGORY_ICONS.get(label, "🎮"),
            "count": len(category_items),
            "items": category_items,
        })
    upgrades.sort(key=lambda item: item["finish_at"] or (game_ts + item["timer"]))

    town_hall = None
    for item in account.get("buildings", []) if isinstance(account.get("buildings"), list) else []:
        if isinstance(item, dict) and str(item.get("data")) == "1000001":
            town_hall = int(_number(item.get("lvl"))) or None
            break

    clan = account.get("clan") if isinstance(account.get("clan"), dict) else {}
    return {
        "tag": tag,
        "name": _identity(account)[1] if any(account.get(k) for k in ("name", "playerName", "player_name")) else name,
        "player_level": int(_number(account.get("expLevel"))) or None,
        "trophies": int(_number(account.get("trophies"))) if "trophies" in account else None,
        "clan_name": str(clan.get("name"))[:100] if clan.get("name") else None,
        "timestamp": game_ts or None,
        "exported_at": _iso(game_ts),
        "received_at": received_at,
        "received_text": _iso(received_at),
        "import_count": import_count,
        "town_hall": town_hall,
        "server": account.get("_server") if account.get("_server") in ("cn", "intl") else None,
        "category_counts": category_counts,
        "item_count": total_items,
        "inventory": inventory,
        "upgrades": upgrades,
        "upgrade_count": len(upgrades),
    }


class CocProgressStore:
    def __init__(self, db_path=DB_PATH, auth_path=AUTH_PATH):
        self.db_path = db_path
        self.auth_path = auth_path
        self._init_db()

    def _connect(self):
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        with self._connect() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS coc_accounts (
                tag TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                game_timestamp INTEGER NOT NULL DEFAULT 0,
                received_at INTEGER NOT NULL,
                import_count INTEGER NOT NULL DEFAULT 1,
                payload TEXT NOT NULL
            )""")
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def credentials(self):
        try:
            with open(self.auth_path, encoding="utf-8") as f:
                cfg = json.load(f)
            email, password = cfg.get("email"), cfg.get("password")
            if isinstance(email, str) and isinstance(password, str) and email and password:
                return email, password
        except (OSError, ValueError, TypeError):
            pass
        return None, None

    def authenticate(self, email, password):
        want_email, want_password = self.credentials()
        return bool(want_email and want_password and isinstance(email, str) and isinstance(password, str)
                    and hmac.compare_digest(email, want_email)
                    and hmac.compare_digest(password, want_password))

    def import_account(self, account):
        if not isinstance(account, dict):
            raise ValueError("account 必须是 JSON 对象")
        encoded = json.dumps(account, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_PAYLOAD:
            raise ValueError("账号数据超过 8 MB 限制")
        tag, name = _identity(account)
        game_ts = int(_number(account.get("timestamp")))
        received_at = int(time.time())
        with self._connect() as con:
            row = con.execute("SELECT game_timestamp, import_count, payload FROM coc_accounts WHERE tag=?", (tag,)).fetchone()
            if row and game_ts and row["game_timestamp"] > game_ts:
                return {"success": True, "message": "已保留更新的账号快照", "stale": True}
            if row and row["game_timestamp"] == game_ts and row["payload"] == encoded:
                con.execute("UPDATE coc_accounts SET received_at=? WHERE tag=?", (received_at, tag))
                return {"success": True, "message": "账号快照未变化", "duplicate": True}
            count = (row["import_count"] + 1) if row else 1
            con.execute("""INSERT INTO coc_accounts(tag,name,game_timestamp,received_at,import_count,payload)
                VALUES(?,?,?,?,?,?) ON CONFLICT(tag) DO UPDATE SET
                name=excluded.name, game_timestamp=excluded.game_timestamp,
                received_at=excluded.received_at, import_count=excluded.import_count,
                payload=excluded.payload""", (tag, name, game_ts, received_at, count, encoded))
        return {"success": True, "message": "账号数据已保存"}

    def list_accounts(self):
        with self._connect() as con:
            rows = con.execute("SELECT tag,name,game_timestamp,received_at,import_count,payload FROM coc_accounts ORDER BY received_at DESC").fetchall()
        result = []
        for row in rows:
            try:
                account = json.loads(row["payload"])
            except (ValueError, TypeError):
                continue
            result.append(summarize(row["tag"], row["name"], row["game_timestamp"],
                                    row["received_at"], row["import_count"], account))
        return {"ok": True, "accounts": result}


STORE = CocProgressStore()
