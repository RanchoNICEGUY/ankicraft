"""
用户卡包库：让登录用户保存自己生成的卡包，可回看、可重新导出 .apkg。

设计：
- 保存的是「卡片数组的 JSON」，不是 .apkg 二进制。这样：
  1. 不占磁盘（卡片 JSON 比 apkg 小得多，apkg 里内联了整套 CSS）；
  2. 重新导出时能套用**最新**的模板 CSS，而不是存旧版；
  3. 支持未来「按需重打包」。
- 数量上限：普通用户最多 10 个，VIP 最多 30 个（可配置）。
  达到上限后，保存最旧的一个会被拒绝，提示用户删除或升级。
"""

import json
import sqlite3
import time
from pathlib import Path
from typing import List, Dict, Optional

from app import config  # 统一连接出口（WAL/busy_timeout），见 config.py B-02

BASE_DIR = Path(__file__).resolve().parent.parent
_DB_PATH = BASE_DIR / "data" / "app.db"

# 数量上限
LIMIT_FREE = 10
LIMIT_VIP = 30

# 单个卡包最多保存的卡数（防用户塞超大数据）
MAX_CARDS_PER_DECK = 2000


def _conn() -> sqlite3.Connection:
    return config.connect_db()


def init_db() -> None:
    with _conn() as c:
        c.execute("""
        CREATE TABLE IF NOT EXISTS saved_decks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            email       TEXT NOT NULL,
            title       TEXT NOT NULL,
            cards_json  TEXT NOT NULL,
            card_type   TEXT DEFAULT 'qa',
            template_id TEXT DEFAULT '',
            card_count  INTEGER DEFAULT 0,
            created_at  INTEGER,
            updated_at  INTEGER
        )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_saved_decks_email ON saved_decks(email)"
        )


def limit_for(is_vip: bool) -> int:
    return LIMIT_VIP if is_vip else LIMIT_FREE


def count_for(email: str) -> int:
    with _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM saved_decks WHERE email = ?", (email,)
        ).fetchone()
        return int(row["n"])


def save_deck(email: str, title: str, cards: List[dict], card_type: str,
              template_id: str, is_vip: bool) -> dict:
    """保存一个卡包。超限抛 ValueError。返回保存记录。"""
    title = (title or "未命名卡包").strip()[:100]
    if not cards:
        raise ValueError("卡包为空，无法保存")
    if len(cards) > MAX_CARDS_PER_DECK:
        raise ValueError(f"卡包过大（{len(cards)} 张，上限 {MAX_CARDS_PER_DECK}）")

    if count_for(email) >= limit_for(is_vip):
        raise ValueError(
            f"卡包库已满（{limit_for(is_vip)} 个），请删除旧卡包或升级会员"
        )

    now = int(time.time())
    cards_json = json.dumps(cards, ensure_ascii=False)
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO saved_decks
               (email, title, cards_json, card_type, template_id, card_count, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (email, title, cards_json, card_type, template_id, len(cards), now, now),
        )
        return {"id": cur.lastrowid, "title": title, "card_count": len(cards)}


def list_decks(email: str) -> List[dict]:
    """列出某用户的卡包（不含 cards_json，只给元数据）。"""
    with _conn() as c:
        rows = c.execute(
            """SELECT id, title, card_type, template_id, card_count, created_at, updated_at
               FROM saved_decks WHERE email = ? ORDER BY updated_at DESC""",
            (email,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_deck(email: str, deck_id: int) -> Optional[dict]:
    """取单个卡包（含 cards_json），校验归属。"""
    with _conn() as c:
        row = c.execute(
            "SELECT * FROM saved_decks WHERE id = ? AND email = ?",
            (deck_id, email),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["cards"] = json.loads(d.pop("cards_json"))
        except Exception:
            d["cards"] = []
        return d


def delete_deck(email: str, deck_id: int) -> bool:
    with _conn() as c:
        cur = c.execute(
            "DELETE FROM saved_decks WHERE id = ? AND email = ?", (deck_id, email)
        )
        return cur.rowcount > 0
