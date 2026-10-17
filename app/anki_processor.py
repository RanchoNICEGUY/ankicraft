"""
老卡包再加工引擎（User Anki Processing Engine）。

核心能力：
1. unpack_apkg: 逆向解析用户的 .apkg 文件（提取内部 SQLite collection.anki2）。
2. retheme_deck: 零算力极速换皮肤。将简陋旧卡批量注入到 15 套高颜值/互动模板中重新打包。
3. enhance_cards_with_mnemonics: AI 智能难点助记强化。为卡片背面自动追加口诀、类比和易混点对比。
"""
import io
import os
import re
import json
import sqlite3
import zipfile
import tempfile
from pathlib import Path
from typing import List, Dict, Tuple, Optional

from app.llm_client import generate
from app.apkg_builder import build_apkg
from app.templates_repo import TEMPLATES


class ApkgProcessError(Exception):
    pass


def _clean_html_tags(text: str) -> str:
    """清理多余的历史旧样式标签，保留核心文字和换行。"""
    if not text:
        return ""
    # 将 <br> 和 <div> 转换为换行
    t = re.sub(r'<(?:br|div)[^>]*>', '\n', text, flags=re.I)
    t = re.sub(r'</(?:p|div)>', '\n', t, flags=re.I)
    # 去除所有其余 html 标签
    t = re.sub(r'<[^>]+>', '', t)
    # 去除多余空行与 HTML 实体
    t = t.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    return "\n".join(lines)


def _compact_field(s: str) -> str:
    """去掉字段名里的分隔符并小写，用于跨语言/跨风格模糊匹配。"""
    return re.sub(r"[\s_\-:：()（）\[\]/]+", "", str(s)).lower()


# 老卡包字段名 → 平台语义键。换肤时按名字对齐，音标/例句/词性才能落进
# 新模板的对应字段（而非全塞进背面）。
_FIELD_NAME_TO_KEY = {
    "front": "front", "question": "front", "q": "front", "prompt": "front",
    "word": "front", "term": "front", "expression": "front", "vocab": "front",
    "正面": "front", "问题": "front", "题目": "front", "单词": "front", "词": "front",
    "back": "back", "answer": "back", "a": "back", "definition": "back",
    "meaning": "back", "translation": "back",
    "背面": "back", "答案": "back", "释义": "back", "解释": "back", "翻译": "back",
    "意思": "back", "含义": "back",
    "phonetic": "phonetic", "pronunciation": "phonetic", "ipa": "phonetic",
    "音标": "phonetic", "发音": "phonetic", "读音": "phonetic",
    "pos": "pos", "partofspeech": "pos", "词性": "pos",
    "example": "example", "examples": "example", "sentence": "example",
    "例句": "example", "例": "example", "例句翻译": "example",
    "hint": "hint", "note": "hint", "notes": "hint", "remark": "hint", "extra": "hint",
    "笔记": "hint", "备注": "hint", "助记": "hint", "提示": "hint",
    "text": "text", "cloze": "text", "填空": "text",
    "root": "root", "etymology": "root", "词根": "root", "词源": "root",
}
# 预处理：把 key 也压成紧凑形式，匹配时无需逐条 compact
_FIELD_NAME_TO_KEY = {_compact_field(k): v for k, v in _FIELD_NAME_TO_KEY.items()}


def _field_name_to_key(name: str) -> Optional[str]:
    """把老卡包字段名归一成平台键；识别不出返回 None。"""
    if not name:
        return None
    return _FIELD_NAME_TO_KEY.get(_compact_field(name))


def _read_model_field_names(conn: sqlite3.Connection) -> Dict[str, List[str]]:
    """读 col 表 models JSON，返回 {model_id: [字段名，按 ord 排序]}。"""
    try:
        row = conn.execute("SELECT models FROM col").fetchone()
    except Exception:
        return {}
    if not row or not row[0]:
        return {}
    try:
        models = json.loads(row[0])
    except Exception:
        return {}
    out: Dict[str, List[str]] = {}
    for mid, m in models.items():
        if not isinstance(m, dict):
            continue
        flds = m.get("flds") or []
        try:
            flds = sorted(flds, key=lambda f: int(f.get("ord", 0)))
        except Exception:
            pass
        out[str(mid)] = [str(f.get("name", "")) for f in flds]
    return out


def unpack_apkg(data: bytes) -> List[Dict[str, str]]:
    """
    解包用户的 .apkg 文件，提取其全部卡片。

    相比早期版本，这里做两件额外的事：
    1. 字段名恢复：读 col 表的 models JSON，把「音标/例句/词性」等按名字映射到
       平台语义键（phonetic/example/pos…），而不是一律塞进背面。
    2. 字段保全：识别不出的字段、以及第 3 个往后的字段，追加到背面，绝不静默丢。
    填空卡（{{c1::...}}）自动识别为 type=cloze，第 1 字段作挖空正文。
    """
    if not data or len(data) < 32:
        raise ApkgProcessError("上传的 .apkg 文件损坏或为空")

    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:
        raise ApkgProcessError("无法解压该文件，请确认是否为合法的 Anki .apkg 卡包") from e

    # 定位 collection.anki2 或 collection.anki21
    db_filename = None
    for name in ("collection.anki2", "collection.anki21"):
        if name in z.namelist():
            db_filename = name
            break

    if not db_filename:
        raise ApkgProcessError("卡包内未找到 Anki 核心数据库 collection.anki2")

    # 读取数据库内容到临时 SQLite
    db_bytes = z.read(db_filename)
    cards = []

    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        tmp.write(db_bytes)
        tmp.flush()

        conn = sqlite3.connect(tmp.name)
        cursor = conn.cursor()
        try:
            field_names_by_mid = _read_model_field_names(conn)
            cursor.execute("SELECT mid, flds FROM notes ORDER BY id ASC")
            rows = cursor.fetchall()
            for (mid, flds_str) in rows:
                if not flds_str:
                    continue
                parts = flds_str.split("\x1f")
                names = field_names_by_mid.get(str(mid), [])

                _is_cloze = bool(re.search(r"\{\{(?:c\d+|cloze)::", flds_str))

                card: Dict[str, str] = {}
                for i, part in enumerate(parts):
                    if not part or not part.strip():
                        continue
                    cleaned = _clean_html_tags(part)
                    if not cleaned:
                        continue
                    key = _field_name_to_key(names[i]) if i < len(names) else None
                    if _is_cloze and i == 0:
                        key = "text"
                    if key:
                        if key not in card:
                            card[key] = cleaned
                        else:
                            card[key] = (card[key] + "\n" + cleaned).strip()
                    else:
                        # 未识别字段 → 位置兜底：0=front, 1=back, 其余追加背面
                        if i == 0 and not card.get("front") and not card.get("text"):
                            card["front"] = cleaned
                        elif i == 1 and not card.get("back"):
                            card["back"] = cleaned
                        else:
                            if card.get("back"):
                                card["back"] = (card["back"] + "\n" + cleaned).strip()
                            else:
                                card["back"] = cleaned

                # 兜底：models 信息缺失、字段全空时按位置硬拆
                if not card and parts:
                    card["front"] = _clean_html_tags(parts[0]) or "无标题"
                    if len(parts) > 1:
                        card["back"] = "\n".join(
                            _clean_html_tags(p) for p in parts[1:] if p and p.strip()
                        )

                if card.get("front") or card.get("back") or card.get("text"):
                    if not card.get("front") and not card.get("text"):
                        card["front"] = "无标题"
                    card.setdefault("type", "cloze" if _is_cloze else "qa")
                    cards.append(card)
        except Exception as e:
            raise ApkgProcessError(f"读取 Anki 卡片记录失败：{e}") from e
        finally:
            conn.close()

    if not cards:
        raise ApkgProcessError("该卡包内没有提取到任何卡片内容")

    return cards


def extract_apkg_media(data: bytes, out_dir: str) -> List[str]:
    """
    提取 .apkg 内的媒体文件（图片 / 音频）到 out_dir，返回文件路径列表。

    Anki .apkg 的 media 是一个 JSON：{"0": "原文件名.png", ...}，key 是 zip 内的
    存储名（"0"、"1"…），value 是卡片 HTML 里 <img src="原文件名.png"> 引用的名字。
    导出时须按「原文件名」落盘，genanki 打包后 src 才对得上。
    """
    if not data:
        return []
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return []
    try:
        media_json = json.loads(z.read("media").decode("utf-8", "ignore"))
    except Exception:
        return []
    if not isinstance(media_json, dict):
        return []
    paths: List[str] = []
    for idx, orig_name in media_json.items():
        if not orig_name:
            continue
        try:
            content = z.read(str(idx))
        except Exception:
            continue
        safe = os.path.basename(str(orig_name))
        if not safe or safe in (".", ".."):
            continue
        target = out / safe
        target.write_bytes(content)
        paths.append(str(target))
    return paths


def retheme_apkg_cards(
    cards: List[Dict[str, str]],
    target_template: str = "modern_qa",
    deck_name: str = "翻新卡包",
    media_files: Optional[List[str]] = None,
) -> Tuple[str, int]:
    """
    零算力极速换皮肤：将提取到的老卡片，使用新的模板 ID 重新构建 .apkg 文件。
    media_files：老卡包里带出来的媒体文件路径，原样并入新卡包。
    返回：(导出的 .apkg 绝对路径, 卡片总数)
    """
    if target_template not in TEMPLATES:
        target_template = "modern_qa"

    _keys = ("front", "back", "phonetic", "pos", "example", "hint", "text", "root")
    clean_cards = []
    for c in cards:
        cc: Dict[str, str] = {"type": c.get("type", "qa")}
        for k in _keys:
            v = c.get(k)
            if v is not None and str(v).strip():
                cc[k] = str(v).strip()
        # 填空卡兜底：目标模板若无 Text 字段，把挖空正文也放进 front 保内容
        if cc.get("type") == "cloze" and not cc.get("front") and cc.get("text"):
            cc["front"] = cc["text"]
        if not cc.get("front") and not cc.get("text"):
            cc["front"] = "无标题"
        clean_cards.append(cc)

    apkg_path = build_apkg(
        cards=clean_cards,
        deck_name=deck_name,
        template_id=target_template,
        media_files=media_files,
    )
    return apkg_path, len(clean_cards)


def _enhance_one_batch(cards: List[Dict[str, str]]) -> Tuple[List[Dict[str, str]], int]:
    """对一批卡（建议 ≤15 张）做一次 AI 助记强化，返回 (强化后的卡, 成功数)。"""
    if not cards:
        return [], 0

    items_payload = []
    for i, c in enumerate(cards, 1):
        items_payload.append({
            "id": i,
            "q": c.get("front", "")[:120],
            "a": c.get("back", "")[:180],
        })

    prompt = f"""你是认知记忆与 Anki 助记大师。请为下列卡片逐一设计一句极易记忆的【速记口诀或形象联想】。

输入卡片清单：
{json.dumps(items_payload, ensure_ascii=False, indent=2)}

要求：
1. 每张卡输出一个精炼押韵的口诀（15字以内）或一句话生活形象类比。
2. 严格输出合法的 JSON 数组，格式如下：
[
  {{"id": 1, "mnemonic": "💡【速记口诀】：..."}},
  {{"id": 2, "mnemonic": "💡【速记口诀】：..."}}
]
3. 不要输出任何多余的分析或 markdown 围栏。"""

    mnemonic_map = {}
    try:
        raw = generate([{"role": "user", "content": prompt}], max_tokens=1500, temperature=0.5)
        # 清理提取 json
        cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip())
        cleaned = re.sub(r"\s*```$", "", cleaned)
        s_idx = cleaned.find("[")
        e_idx = cleaned.rfind("]")
        if s_idx != -1 and e_idx > s_idx:
            res_arr = json.loads(cleaned[s_idx:e_idx + 1])
            for item in res_arr:
                if isinstance(item, dict) and "id" in item and "mnemonic" in item:
                    mnemonic_map[item["id"]] = str(item["mnemonic"]).strip()
    except Exception:
        pass

    enhanced_list = []
    enhanced_count = 0
    for i, c in enumerate(cards, 1):
        card_copy = dict(c)
        mn = mnemonic_map.get(i)
        if mn:
            card_copy["back"] = (card_copy.get("back", "").strip() + f"\n\n{mn}").strip()
            enhanced_count += 1
        enhanced_list.append(card_copy)

    return enhanced_list, enhanced_count


def batch_enhance_cards(cards: List[Dict[str, str]], max_enhance: int = 15) -> Tuple[List[Dict[str, str]], int]:
    """
    极速批量 AI 助记强化（单次批处理，杜绝逐张调用的网络等待与超时）。
    对前 max_enhance 张卡片自动注入【💡 速记口诀/巧思联想】。
    返回：(强化后的 cards 列表, 实际强化卡片数)
    """
    if not cards:
        return [], 0

    to_process = cards[:max_enhance]
    rest = cards[max_enhance:]

    enhanced_list, enhanced_count = _enhance_one_batch(to_process)

    return enhanced_list + rest, enhanced_count
