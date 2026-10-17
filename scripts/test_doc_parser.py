#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档解析冒烟测试：覆盖全部支持的文件类型 + 边界情况。

为什么单独写这条：
  上传解析是「材料 → 卡片」的第一道关，任何类型解析失败/截断，
  都会让后续制卡拿到残缺或空白的材料，且失败往往静默（生成照样跑，只是内容错）。
  这里对五种类型各造一份内存测试文件，逐一断言 parse_file 能提取出
  预期的关键文本，再补边界用例（旧格式拒绝、空文件、超大文件、未知后缀）。

跑法（容器内有全部解析库）：
  docker exec anki-card-platform python -c "import sys;sys.path.insert(0,'/app');exec(open('/app/scripts/test_doc_parser.py').read())"
或本机（已装 python-docx/pptx/openpyxl/pdfplumber）：
  .venv/bin/python scripts/test_doc_parser.py
"""
import io
import os
import sys

# 兼容三种运行环境：
#   · 本机 scripts/ 下（父目录即项目根，app 可被 import）
#   · 从别处调用（用绝对路径跑时 sys.path[0] 是 scripts/ 而非项目根 → 必须显式补）
#   · 容器内（base64 exec 跑时无 __file__，需显式把 /app 加入 sys.path）
try:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
except NameError:
    pass  # exec 环境无 __file__

try:
    from app import doc_parser  # type: ignore
except ImportError:
    sys.path.insert(0, "/app")
    from app import doc_parser  # type: ignore

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    pad = " " * max(1, 58 - len(name))
    print("  %s%s%s%s" % (name, pad, "PASS" if ok else "FAIL",
                          ("  " + str(detail)) if detail else ""))


# ─── 测试文件生成器 ──────────────────────────────────────────────────────────

def _make_txt_utf8() -> bytes:
    return "光合作用是绿色植物利用光能合成有机物的过程。\n叶绿体是光合作用的场所。".encode("utf-8")


def _make_txt_gbk() -> bytes:
    return "这是一段 GBK 编码的中文文本，用于验证自动编码探测。".encode("gbk")


def _make_docx() -> bytes:
    import docx
    d = docx.Document()
    d.add_heading("词汇清单", level=1)
    d.add_paragraph("abandon 抛弃，放弃")
    d.add_paragraph("ability 能力，才能")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "单词"
    t.cell(0, 1).text = "释义"
    t.cell(1, 0).text = "absent"
    t.cell(1, 1).text = "缺席的"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _make_pptx() -> bytes:
    from pptx import Presentation
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "光合作用"
    slide.placeholders[1].text = "绿色植物利用光能，把二氧化碳和水转化为有机物并释放氧气。"
    slide2 = prs.slides.add_slide(prs.slide_layouts[1])
    slide2.shapes.title.text = "叶绿体"
    slide2.placeholders[1].text = "叶绿体是进行光合作用的场所。"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_xlsx() -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "词汇"
    ws.append(["单词", "释义"])
    ws.append(["abandon", "抛弃"])
    ws.append(["ability", "能力"])
    ws2 = wb.create_sheet("短语")
    ws2.append(["短语", "释义"])
    ws2.append(["give up", "放弃"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_minimal_pdf(text: str) -> bytes:
    """手工构造一个含文本的单页 PDF（零第三方依赖，pdfplumber 可读）。

    不用 reportlab/fpdf（容器没装），直接按 PDF 语法拼字节，
    动态计算 xref 偏移量。文本仅支持 latin-1 字符（PDF 默认编码），
    故测试用英文，中文 PDF 的编码路径不在此处覆盖。
    """
    content = f"BT /F1 14 Tf 72 720 Td ({text}) Tj ET"
    cbytes = content.encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
         b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"),
        b"<< /Length " + str(len(cbytes)).encode() + b" >>\nstream\n" + cbytes + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{i} 0 obj\n".encode()
        pdf += obj + b"\nendobj\n"
    xref_pos = len(pdf)
    pdf += f"xref\n0 {len(objects) + 1}\n".encode()
    pdf += b"0000000000 65535 f \n"
    for off in offsets:
        pdf += f"{off:010d} 00000 n \n".encode()
    pdf += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n").encode()
    return bytes(pdf)


def _expect_error(fn, name):
    try:
        fn()
        check(name, False, "未抛出 ParseError")
    except doc_parser.ParseError:
        check(name, True)
    except Exception as e:  # noqa: BLE001
        check(name, False, "抛的是 %s: %s" % (type(e).__name__, str(e)[:60]))


# ─── 用例 ─────────────────────────────────────────────────────────────────────

def main():
    print("== 1. TXT / MD / CSV（utf-8 / gbk 自动探测）==")
    t1 = doc_parser.parse_file("test.txt", _make_txt_utf8())
    check("utf-8 文本提取", "光合作用" in t1 and "叶绿体" in t1, t1[:30])
    t2 = doc_parser.parse_file("test.txt", _make_txt_gbk())
    check("gbk 文本自动探测", "GBK 编码" in t2, t2[:30])
    t_md = doc_parser.parse_file("notes.md", "# 细胞生物学\n\n- 线粒体：动力车间".encode("utf-8"))
    check("markdown (.md) 文本提取", "细胞生物学" in t_md and "线粒体" in t_md)
    t_csv = doc_parser.parse_file("vocab.csv", "word,meaning\napple,苹果\nbanana,香蕉".encode("utf-8"))
    check("csv (.csv) 文本提取", "apple" in t_csv and "香蕉" in t_csv)

    print("== 2. DOCX（段落 + 表格）==")
    d = doc_parser.parse_file("test.docx", _make_docx())
    check("docx 段落提取", "abandon" in d and "词汇清单" in d)
    check("docx 表格提取", "absent" in d and "释义" in d)

    print("== 3. PPTX（标题 + 正文，含分页标记）==")
    p = doc_parser.parse_file("test.pptx", _make_pptx())
    check("pptx 标题提取", "光合作用" in p)
    check("pptx 正文提取", "有机物并释放氧气" in p)
    check("pptx 分页标记", "── 第 2 页 ──" in p)

    print("== 4. XLSX（多 sheet）==")
    x = doc_parser.parse_file("test.xlsx", _make_xlsx())
    check("xlsx 首 sheet 内容", "abandon" in x and "词汇" in x)
    check("xlsx 多 sheet 标记", "=== 短语 ===" in x and "give up" in x)

    print("== 5. PDF（手工构造，含文本）==")
    pdf = _make_minimal_pdf("Photosynthesis converts light energy into chemical energy.")
    r = doc_parser.parse_file("test.pdf", pdf)
    check("pdf 文本提取", "Photosynthesis" in r, r[:40])

    print("== 6. 边界情况 ==")
    _expect_error(lambda: doc_parser.parse_file("old.doc", b"x"),
                  "旧版 .doc 拒绝并提示另存")
    _expect_error(lambda: doc_parser.parse_file("x.xyz", b"x"),
                  "未知后缀拒绝")
    _expect_error(lambda: doc_parser.parse_file("empty.txt", b""),
                  "空文件拒绝")
    _expect_error(lambda: doc_parser.parse_file("big.txt", b"a" * (doc_parser.MAX_FILE_SIZE + 1)),
                  "超大文件拒绝（>15MB）")
    _expect_error(lambda: doc_parser.parse_file("bad.pdf", b"%PDF-1.4 not really a pdf"),
                  "损坏 PDF 报 ParseError 而非崩溃")

    print("-" * 70)
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
    sys.exit(0 if not FAIL else 1)


if __name__ == "__main__":
    main()
