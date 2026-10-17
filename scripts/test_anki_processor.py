"""
anki_processor 回归：字段名恢复 + 媒体迁移 + 填空卡识别。

用 genanki 合成一个「词汇卡」源 .apkg（字段名=单词/音标/词性/释义/例句 + 1 张图片），
验证：
1. unpack_apkg 能把「音标/词性/例句」按字段名映射到 phonetic/pos/example（而非塞进背面）。
2. extract_apkg_media + retheme_apkg_cards 能把图片一并带进新卡包。
3. 填空卡（{{c1::...}}）识别为 type=cloze。

隔离：全程用 /tmp，不碰真实库与 data/ 目录的既有产物。
"""
import base64
import json
import os
import sqlite3
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import genanki

from app.anki_processor import unpack_apkg, extract_apkg_media, retheme_apkg_cards

failures = []


def check(name, cond, extra=""):
    if cond:
        print(f"   ✅ {name}")
    else:
        print(f"   ❌ {name}  {extra}")
        failures.append(name)


# 1x1 透明 PNG
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def _build_vocab_apkg(path, img_path):
    model = genanki.Model(
        1607392000, "Vocab",
        fields=[{"name": "单词"}, {"name": "音标"}, {"name": "词性"}, {"name": "释义"}, {"name": "例句"}],
        templates=[{"name": "Card", "qfmt": "{{单词}}", "afmt": "{{释义}}<br>{{例句}}<br><img src=\"_img.png\">"}],
    )
    deck = genanki.Deck(1234567890, "test-vocab")
    deck.add_note(genanki.Note(model=model, fields=["apple", "/aep/", "n.", "苹果", "I ate an apple."]))
    genanki.Package(deck, media_files=[img_path]).write_to_file(path)


def _read_models_notes(path):
    with zipfile.ZipFile(path) as z:
        db = z.read("collection.anki2")
        media = json.loads(z.read("media").decode())
    tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tf.write(db); tf.close()
    conn = sqlite3.connect(tf.name)
    models = json.loads(conn.execute("SELECT models FROM col").fetchone()[0])
    flds = [f["name"] for m in models.values() for f in m["flds"]]
    notes = [r[0].split("\x1f") for r in conn.execute("SELECT flds FROM notes").fetchall()]
    conn.close()
    os.unlink(tf.name)
    return flds, notes, media


def main():
    tmp = tempfile.mkdtemp(prefix="anki_proc_test_")
    img = os.path.join(tmp, "_img.png")
    with open(img, "wb") as f:
        f.write(_PNG)
    src = os.path.join(tmp, "src.apkg")
    _build_vocab_apkg(src, img)

    # 1) 字段名恢复
    cards = unpack_apkg(open(src, "rb").read())
    c = cards[0]
    check("字段名恢复 front==单词", c.get("front") == "apple", repr(c))
    check("字段名恢复 phonetic==音标", c.get("phonetic") == "/aep/", repr(c.get("phonetic")))
    check("字段名恢复 pos==词性", c.get("pos") == "n.", repr(c.get("pos")))
    check("字段名恢复 back==释义", c.get("back") == "苹果", repr(c.get("back")))
    check("字段名恢复 example==例句", c.get("example") == "I ate an apple.", repr(c.get("example")))
    check("非填空卡 type==qa", c.get("type") == "qa")

    # 2) 媒体迁移
    media_out = os.path.join(tmp, "media_out")
    media = extract_apkg_media(open(src, "rb").read(), media_out)
    check("媒体提取 1 张", len(media) == 1 and os.path.basename(media[0]) == "_img.png", str(media))

    out = retheme_apkg_cards(cards, target_template="elegant_vocab", media_files=media)
    flds, notes, media_json = _read_models_notes(out[0])
    check("换肤后字段落位正确", notes[0][0] == "apple" and notes[0][1] == "/aep/" and notes[0][3] == "苹果", str(notes[0]))
    check("媒体已并入新卡包", any(os.path.basename(v) == "_img.png" for v in media_json.values()), str(media_json))

    # 3) 填空卡识别
    cloze_src = os.path.join(tmp, "cloze.apkg")
    cmodel = genanki.Model(
        1607392001, "Cloze",
        fields=[{"name": "Text"}],
        templates=[{"name": "Cloze", "qfmt": "{{cloze:Text}}", "afmt": "{{cloze:Text}}"}],
        model_type=1,  # genanki 的填空模型类型（CLOZE_MODEL 是 Model 对象不是 int）
    )
    cdeck = genanki.Deck(1234567891, "test-cloze")
    cdeck.add_note(genanki.Note(model=cmodel, fields=["深度学习是{{c1::子领域}}"]))
    genanki.Package(cdeck).write_to_file(cloze_src)
    cc = unpack_apkg(open(cloze_src, "rb").read())
    check("填空卡 type==cloze", cc[0].get("type") == "cloze", str(cc[0]))
    check("填空卡正文进 text 字段", cc[0].get("text") and "{{c1::" in cc[0]["text"], repr(cc[0]))

    print()
    if failures:
        print(f"❌ 失败 {len(failures)} 项：{failures}")
        sys.exit(1)
    print("✅ anki_processor 字段名恢复 + 媒体迁移 + 填空识别全部通过")


if __name__ == "__main__":
    main()
