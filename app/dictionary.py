"""
本地词典查询模块（ECDICT，MIT 协议）。

为什么不用网上流通的 MDX：
- MDX 词典包（牛津/朗文/柯林斯等）绝大多数是商业词典的盗版提取文件，
  商用平台分发有授权红线。
- ECDICT 是 MIT 协议的开源英汉词典（github.com/skywind3000/ECDICT），
  收录 ~77 万词条，含音标/中英释义/词性/词频/词形变化，且本就是
  为程序化查询设计的 SQLite/CSV 数据，无需 MDX 解析器。

数据文件：data/dict.sqlite（由 scripts/import_dict.py 从 ecdict.csv 导入）。
容器内 data/ 是 volume 挂载，重建镜像不丢。

API：
    from app import dictionary
    dictionary.available()          -> bool
    dictionary.lookup("foot")       -> dict | None
"""
import html as _html
import os
import re as _re
import sqlite3
from pathlib import Path

from app import config

# available() 结果缓存（词典库启动后不会中途消失/出现，除非重新导入）
_available_cache: bool = None

_COLS = ("word", "phonetic", "translation", "definition", "pos",
         "collins", "oxford", "tag", "bnc", "frq", "exchange")


def _db_path() -> Path:
    """词典库路径：与 app.db 同目录（data/dict.sqlite）。"""
    override = os.getenv("DICT_DB_PATH", "").strip()
    if override:
        return Path(override)
    return Path(config.database_path()).resolve().parent / "dict.sqlite"


def available() -> bool:
    """词典库是否已导入可用。"""
    global _available_cache
    if _available_cache is not None:
        return _available_cache
    path = _db_path()
    ok = False
    if path.exists():
        try:
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
                row = conn.execute("SELECT 1 FROM dict LIMIT 1").fetchone()
            ok = row is not None
        except Exception:
            ok = False
    _available_cache = ok
    return ok


def lookup(word: str):
    """
    查一个单词。返回字段字典或 None。

    返回结构：
    {"word", "phonetic", "translation", "definition", "pos",
     "collins", "oxford", "tag", "frq", "exchange"}
    - phonetic: 音标（不带斜杠），如 ˈfʊt
    - translation: 中文释义（\n 分隔多条）
    - definition: 英文释义（\n 分隔多条）
    - pos: 词性字符串（可能为空）
    - frq: 语料库词频排名（越小越常用，0 为超出统计）
    """
    if not available():
        return None
    w = (word or "").strip().lower()
    if not w or len(w) > 64:
        return None

    path = _db_path()
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            # 先精确匹配小写；再大小写不敏感兜底（ECDICT 部分词条以大写开头存储）
            row = conn.execute(
                f"SELECT {', '.join(_COLS)} FROM dict WHERE word = ? LIMIT 1", (w,)
            ).fetchone()
            if row is None:
                row = conn.execute(
                    f"SELECT {', '.join(_COLS)} FROM dict WHERE word = ? COLLATE NOCASE LIMIT 1",
                    (w,),
                ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    return {
        "word": row["word"],
        "phonetic": row["phonetic"] or "",
        "translation": row["translation"] or "",
        "definition": row["definition"] or "",
        "pos": _main_pos(row["pos"] or ""),
        "collins": row["collins"] or 0,
        "oxford": row["oxford"] or 0,
        "tag": row["tag"] or "",
        "frq": row["frq"] or 0,
        "exchange": row["exchange"] or "",
    }


def _main_pos(pos_field: str) -> str:
    """
    从 ECDICT 的 pos 字段提取主要词性。
    原始格式是带词频的：如 "n:58/v:12" → 取词频最高的 → "n."
    """
    if not pos_field:
        return ""
    best, best_n = "", -1
    for part in pos_field.split("/"):
        if ":" in part:
            p, n = part.split(":", 1)
            try:
                n = int(n)
            except ValueError:
                n = 0
        else:
            p, n = part, 1
        if n > best_n:
            best, best_n = p, n
    if not best:
        return ""
    # 走统一规范化，避免出现 "a." 这类旧式缩写
    return normalize_pos(best)


# ==========================================================================
# 词典条目渲染
# --------------------------------------------------------------------------
# 设计说明：为什么由后端渲染 HTML，而不是把原始字段丢给前端/模板各渲染一遍
#   渲染逻辑（多义项拆分、词形变化解析、标签映射）只写一次，不重复。
#   产物是**纯语义化 HTML + 类名**，样式由两边各自定义：
#     · Anki 卡片模板侧  → templates_repo.py 的 _BASE_CSS
#     · 站内预览侧        → static/style.css
#   同一份类名，两套样式表。避免了「预览好看但导出到 Anki 变样」这类漂移。
# ==========================================================================

# ECDICT 的 tag 字段是空格分隔的缩写，映射成中文考试标签
_TAG_LABELS = {
    "zk": "中考", "gk": "高考", "cet4": "四级", "cet6": "六级",
    "ky": "考研", "toefl": "托福", "ielts": "雅思", "gre": "GRE",
}

# ECDICT 的 exchange 字段键位含义（见 ECDICT 官方字段说明）
_EXCHANGE_LABELS = {
    "p": "过去式", "d": "过去分词", "i": "现在分词", "3": "第三人称单数",
    "r": "比较级", "t": "最高级", "s": "复数", "0": "原形", "1": "变换",
}


# ECDICT 的 translation / definition 前缀用的是旧式缩写，与国内用户习惯的
# 词典标注不一致。实测（2026-09-23，线上真实库取样本）：
#   ubiquitous  'a. 无所不在的...'
#   meticulous  's. marked by precise accordance with details'（英英释义）
#   regardless  'r. in spite of everything...'（英英释义）
#   foot        'n. ... / vt. ... / vi. ...'（这套是对的）
# `a.` `s.` 都是形容词、`r.` 是副词。普通用户看到 `a.` 会以为是冠词或直接懵。
# 显示层统一规范成 adj./adv.，属于**呈现规范化**，不改动词库原始数据。
_POS_NORMALIZE = {
    "a": "adj.", "adj": "adj.", "s": "adj.",
    "r": "adv.", "ad": "adv.", "adv": "adv.",
    "n": "n.", "v": "v.", "vt": "vt.", "vi": "vi.",
    "prep": "prep.", "conj": "conj.", "pron": "pron.",
    "art": "art.", "num": "num.", "int": "interj.", "interj": "interj.",
    "aux": "aux.", "abbr": "abbr.", "pl": "pl.", "u": "不可数", "c": "可数",
}


def normalize_pos(raw: str) -> str:
    """把 ECDICT 的词性缩写规范化成通用词典标注。输入可带可不带尾点。"""
    k = (raw or "").strip().rstrip(".").lower()
    if not k:
        return ""
    if k in _POS_NORMALIZE:
        return _POS_NORMALIZE[k]
    return k + "."


def first_pos_hint(entry: dict) -> str:
    """从中文释义首条的词性前缀里兜底提取词性（形如 "adj. 普遍存在的" → "adj."）。

    为什么需要这个兜底：
      🔴 实测线上 dict.sqlite（ECDICT 导入版）的 **pos 列对所有词都是空的**，
      即 lookup() 里那条「取词频最高词性」的逻辑在实际数据上从未生效过。
      但 translation 字段几乎每条都带词性前缀，是唯一可用的词性来源。
      若不兜底，卡片正面就只剩「核心考频释义」这种没有信息量的占位文案——
      而用户抱怨的正是「不专业」。
    """
    for line in (entry.get("translation") or "").split("\n"):
        m = _re.match(r"^\s*([a-zA-Z]{1,6})\.\s+\S", line)
        if m:
            return normalize_pos(m.group(1))
    return ""


def _split_senses(blob: str, limit: int) -> list:
    """把 ECDICT 的 \\n 分隔释义拆成 [{pos, text}, ...]。

    每条形如 "n. 脚；英尺" 或 "vt. 支付；给…换底"，开头的词性缩写单独拎出来，
    好让前端渲染成徽标——这是「像词典」的关键细节之一。
    """
    out = []
    for line in (blob or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        pos, text = "", line
        # 词性前缀形如 "n." "vt." "adj." "prep." —— 字母 + 点 + 空格
        m = _re.match(r"^([a-zA-Z]{1,6})\.\s+(.*)$", line)
        if m:
            # 规范成通用词典标注（a./s. → adj.，r./ad. → adv.）
            pos, text = normalize_pos(m.group(1)), m.group(2).strip()
        if text:
            out.append({"pos": pos, "text": text})
        if len(out) >= limit:
            break
    return out


def _parse_exchange(field: str) -> list:
    """解析词形变化字段。格式：'p:feet/d:feet/i:footing/3:foots'"""
    out = []
    for part in (field or "").split("/"):
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        k, v = k.strip(), v.strip()
        label = _EXCHANGE_LABELS.get(k)
        # 跳过 "0:原形" 这类无信息量的项（值等于词条本身）
        if not label or not v or k in ("0", "1"):
            continue
        out.append({"label": label, "value": v})
    return out


def render_entry_html(entry: dict, max_senses: int = 6,
                      max_defs: int = 3) -> str:
    """把 lookup() 的结果渲染成一份词典条目式 HTML。

    所有取值都经过 html.escape，避免词条里的尖括号破坏页面结构
    （ECDICT 的词条文本虽为本地数据，但没有理由不做转义）。

    信息取舍：优先中文多义项，其次英文释义，再补词形变化/标签/星级/词频。
    目标是「点开一个词典」的密度，而不是把库里所有字段倾倒出来。
    """
    if not entry:
        return ""

    e = _html.escape

    parts = []

    # ---- 星级（柯林斯）与牛津标记 ----
    collins = int(entry.get("collins") or 0)
    oxford = int(entry.get("oxford") or 0)
    badges = []
    if collins:
        stars = "★" * min(collins, 5) + "☆" * max(0, 5 - collins)
        badges.append(
            f'<span class="de-star" title="柯林斯词典星级">{stars}</span>'
        )
    if oxford:
        badges.append('<span class="de-oxford" title="牛津核心词表">牛津核心</span>')
    if badges:
        parts.append('<div class="de-badges">' + "".join(badges) + "</div>")

    # ---- 中文多义项 ----
    senses = _split_senses(entry.get("translation", ""), max_senses)
    if senses:
        rows = []
        for s in senses:
            pos_html = (
                f'<span class="de-pos">{e(s["pos"])}</span>' if s["pos"] else ""
            )
            rows.append(
                f'<li class="de-sense">{pos_html}'
                f'<span class="de-zh">{e(s["text"])}</span></li>'
            )
        parts.append('<ol class="de-senses">' + "".join(rows) + "</ol>")

    # ---- 英文释义 ----
    defs = _split_senses(entry.get("definition", ""), max_defs)
    if defs and senses:
        # 只在中文义项存在时附加英英释义：纯英文卡片里英英释义会喧宾夺主。
        rows = []
        for d in defs:
            pos_html = (
                f'<span class="de-pos de-pos-en">{e(d["pos"])}</span>'
                if d["pos"] else ""
            )
            rows.append(
                f'<li class="de-def">{pos_html}{e(d["text"])}</li>'
            )
        parts.append(
            '<div class="de-section">'
            '<div class="de-section-label">English</div>'
            '<ol class="de-defs">' + "".join(rows) + "</ol></div>"
        )

    # ---- 词形变化 ----
    forms = _parse_exchange(entry.get("exchange", ""))
    if forms:
        chips = "".join(
            f'<span class="de-form"><i>{e(f["label"])}</i>{e(f["value"])}</span>'
            for f in forms[:6]
        )
        parts.append(
            '<div class="de-section">'
            '<div class="de-section-label">词形变化</div>'
            f'<div class="de-forms">{chips}</div></div>'
        )

    # ---- 考试标签 ----
    tags = [
        _TAG_LABELS[t] for t in (entry.get("tag") or "").split()
        if t in _TAG_LABELS
    ]
    if tags:
        chips = "".join(f'<span class="de-tag">{e(t)}</span>' for t in tags)
        parts.append(f'<div class="de-tags">{chips}</div>')

    # ---- 词频 ----
    frq = int(entry.get("frq") or 0)
    bnc = int(entry.get("bnc") or 0)
    if frq or bnc:
        bits = []
        if frq:
            bits.append(f"COCA {frq:,}")
        if bnc:
            bits.append(f"BNC {bnc:,}")
        parts.append(
            '<div class="de-freq">语料库词频 · ' + e(" · ".join(bits)) + "</div>"
        )

    if not parts:
        return ""

    return (
        '<div class="dict-entry">'
        '<div class="de-head"><span class="de-source">ECDICT 权威词库</span></div>'
        + "".join(parts) +
        "</div>"
    )
