"""
文档解析：从上传文件提取正文文本。

支持格式：
  - .txt   ：自动探测 utf-8 / gbk 编码。
  - .docx  ：提取段落 + 表格，保持分段。
  - .pdf   ：逐页提取文字（pdfplumber），保留段落结构。
  - .pptx  ：逐幻灯片提取标题 + 正文文本框内容。
  - .xlsx  ：逐工作表将单元格内容按行拼接为文本。

文件大小限制：默认 15MB（较大 PDF/PPT 常见）。
不支持旧格式 .doc / .ppt / .xls（建议另存为新格式后上传）。
"""
import io
import re
from pathlib import Path

MAX_FILE_SIZE = 15 * 1024 * 1024  # 15MB（PDF/PPT 通常比纯文本大）


class ParseError(Exception):
    pass


# ─── 通用工具 ──────────────────────────────────────────────────────────────────

def _decode_bytes(data: bytes) -> str:
    """按 utf-8 → gbk 顺序探测解码。"""
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="ignore")


# ─── TXT ──────────────────────────────────────────────────────────────────────

def parse_txt(data: bytes) -> str:
    return _decode_bytes(data)


# ─── DOCX ─────────────────────────────────────────────────────────────────────

def _sanitize_docx(data: bytes) -> bytes:
    """
    修复损坏的 docx：清理 .rels 里指向不存在部件（如 Target="...NULL"）的关系。
    WPS 等软件导出的 docx 有时残留 Target="../NULL" 导致 python-docx 抛 KeyError。
    """
    import zipfile

    src = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.namelist():
            content = src.read(item)
            if item.endswith(".rels"):
                text = content.decode("utf-8", errors="ignore")
                text = re.sub(
                    r'<Relationship[^>]*Target="[^"]*NULL"[^>]*/>', "", text,
                )
                content = text.encode("utf-8")
            dst.writestr(item, content)
    return buf.getvalue()


def parse_docx(data: bytes) -> str:
    """提取 docx 段落 + 表格文本，保持分段。"""
    import docx

    doc = docx.Document(io.BytesIO(_sanitize_docx(data)))
    parts = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            parts.append(text)
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            line = " | ".join([c for c in cells if c])
            if line:
                parts.append(line)
    return "\n".join(parts)


# ─── PDF ──────────────────────────────────────────────────────────────────────

MAX_PDF_PAGES = 50
MAX_EXTRACT_CHARS = 25000


def parse_pdf(data: bytes) -> str:
    """
    用 pdfplumber 逐页提取文字，保留段落结构。
    防超时：最多提取前 MAX_PDF_PAGES 页，文字上限 MAX_EXTRACT_CHARS 字符。
    """
    import pdfplumber

    pages_text = []
    total_chars = 0
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        num_pages = len(pdf.pages)
        for i, page in enumerate(pdf.pages[:MAX_PDF_PAGES]):
            text = page.extract_text()
            if text:
                t = text.strip()
                pages_text.append(t)
                total_chars += len(t)
                if total_chars >= MAX_EXTRACT_CHARS:
                    pages_text.append(f"\n[提示：文档较长，已自动截取前 {i+1} 页约 {total_chars} 字核心内容以保证制卡速度]")
                    break

    if not pages_text:
        raise ParseError(
            "PDF 内无可提取的文字（可能是扫描版图片 PDF，请先用 OCR 软件处理后再上传）"
        )
    return "\n\n".join(pages_text)


# ─── PPTX ─────────────────────────────────────────────────────────────────────

MAX_PPT_SLIDES = 60


def parse_pptx(data: bytes) -> str:
    """
    逐幻灯片提取标题 + 所有文本框内容。
    防超时：最多提取前 MAX_PPT_SLIDES 页幻灯片。
    """
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    slides_text = []
    total_chars = 0
    for i, slide in enumerate(prs.slides, 1):
        if i > MAX_PPT_SLIDES:
            break
        parts = []
        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                line = "".join(run.text for run in para.runs).strip()
                if line:
                    parts.append(line)
        if parts:
            block = f"── 第 {i} 页 ──\n" + "\n".join(parts)
            slides_text.append(block)
            total_chars += len(block)
            if total_chars >= MAX_EXTRACT_CHARS:
                slides_text.append(f"\n[提示：PPT 幻灯片较多，已自动截取前 {i} 页核心内容]")
                break

    if not slides_text:
        raise ParseError("PPT 文件内无可提取的文字内容")
    return "\n\n".join(slides_text)


# ─── XLSX ─────────────────────────────────────────────────────────────────────

MAX_EXCEL_SHEETS = 5
MAX_EXCEL_ROWS_PER_SHEET = 600


def parse_xlsx(data: bytes) -> str:
    """
    用 openpyxl 读取 .xlsx，将每个工作表的非空行拼接为文本。
    防超时：最多读取前 MAX_EXCEL_SHEETS 个表，每表最多 MAX_EXCEL_ROWS_PER_SHEET 行。
    """
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    sheets_text = []
    total_chars = 0
    for s_idx, ws in enumerate(wb.worksheets[:MAX_EXCEL_SHEETS]):
        rows_text = []
        for r_idx, row in enumerate(ws.iter_rows()):
            if r_idx >= MAX_EXCEL_ROWS_PER_SHEET:
                rows_text.append(f"[已截取该表前 {MAX_EXCEL_ROWS_PER_SHEET} 行]")
                break
            cells = [str(cell.value).strip() for cell in row if cell.value is not None]
            if cells:
                rows_text.append(" | ".join(cells))
        if rows_text:
            # 每 25 行为一个自然段落块，保证下游 plan_document_workers 能平滑分给多个并发 Worker
            chunked_rows = []
            for i in range(0, len(rows_text), 25):
                chunked_rows.append("\n".join(rows_text[i:i + 25]))
            block = f"=== {ws.title} ===\n\n" + "\n\n".join(chunked_rows)
            sheets_text.append(block)
            total_chars += len(block)
            if total_chars >= MAX_EXTRACT_CHARS:
                break
    wb.close()

    if not sheets_text:
        raise ParseError("Excel 文件内无可提取的内容（所有单元格为空）")
    return "\n\n".join(sheets_text)


# ─── 分发入口 ─────────────────────────────────────────────────────────────────

_PARSERS = {
    ".txt":      parse_txt,
    ".md":       parse_txt,
    ".markdown": parse_txt,
    ".csv":      parse_txt,
    ".docx":     parse_docx,
    ".pdf":      parse_pdf,
    ".pptx":     parse_pptx,
    ".xlsx":     parse_xlsx,
}

_UNSUPPORTED_MSG = {
    ".doc":  "旧版 Word (.doc) 请在 Word 中另存为 .docx 后再上传",
    ".ppt":  "旧版 PowerPoint (.ppt) 请另存为 .pptx 后再上传",
    ".xls":  "旧版 Excel (.xls) 请另存为 .xlsx 后再上传",
    ".pps":  "旧版演示文稿请另存为 .pptx 后再上传",
}


def parse_file(filename: str, data: bytes) -> str:
    """
    根据扩展名解析文件，返回正文文本。

    抛出 ParseError 当：文件过大 / 类型不支持 / 内容为空 / 解析失败。
    支持：.txt .docx .pdf .pptx .xlsx
    """
    if len(data) > MAX_FILE_SIZE:
        raise ParseError(f"文件超过 {MAX_FILE_SIZE // 1024 // 1024}MB 限制")

    suffix = Path(filename).suffix.lower()

    if suffix in _UNSUPPORTED_MSG:
        raise ParseError(_UNSUPPORTED_MSG[suffix])

    parser = _PARSERS.get(suffix)
    if parser is None:
        supported = "、".join(sorted(_PARSERS.keys()))
        raise ParseError(f"不支持该文件格式，目前支持：{supported}")

    try:
        text = parser(data)
    except ParseError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ParseError(f"解析 {suffix} 文件失败：{e}") from e

    text = text.strip()
    if not text:
        raise ParseError("文件内容为空，无法提取文字")

    return text
