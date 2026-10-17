"""
把 ECDICT 的 ecdict.csv 导入 SQLite 词典库（data/dict.sqlite）。

用法（服务器上）：
    python3 scripts/import_dict.py data/ecdict.csv data/dict.sqlite

- 流式读取，内存占用恒定，77 万行约 1~2 分钟。
- ECDICT 数据源：github.com/skywind3000/ECDICT（MIT 协议，可商用）。
- 导入完成后可删除 csv 节省磁盘：rm data/ecdict.csv
"""
import csv
import sqlite3
import sys
import time
from pathlib import Path

COLS = ["word", "phonetic", "definition", "translation", "pos",
        "collins", "oxford", "tag", "bnc", "frq", "exchange"]


def _to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def main() -> None:
    csv_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/ecdict.csv")
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("data/dict.sqlite")

    if not csv_path.exists():
        print(f"找不到 {csv_path}，请先下载 ECDICT 的 ecdict.csv")
        sys.exit(1)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()

    conn = sqlite3.connect(str(out_path))
    conn.execute("""
        CREATE TABLE dict (
            word        TEXT PRIMARY KEY,
            phonetic    TEXT,
            definition  TEXT,
            translation TEXT,
            pos         TEXT,
            collins     INTEGER,
            oxford      INTEGER,
            tag         TEXT,
            bnc         INTEGER,
            frq         INTEGER,
            exchange    TEXT
        )
    """)

    batch, total, skipped = [], 0, 0
    started = time.time()

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            word = (row.get("word") or "").strip()
            if not word or len(word) > 64:
                skipped += 1
                continue
            batch.append((
                word,
                row.get("phonetic") or "",
                row.get("definition") or "",
                row.get("translation") or "",
                row.get("pos") or "",
                _to_int(row.get("collins")),
                _to_int(row.get("oxford")),
                row.get("tag") or "",
                _to_int(row.get("bnc")),
                _to_int(row.get("frq")),
                row.get("exchange") or "",
            ))
            total += 1
            if len(batch) >= 5000:
                conn.executemany(
                    f"INSERT OR REPLACE INTO dict ({', '.join(COLS)}) "
                    f"VALUES ({', '.join('?' * len(COLS))})",
                    batch,
                )
                batch = []
                if total % 50000 < 5000:
                    print(f"  已导入 {total} 行... {time.time()-started:.0f}s")

    if batch:
        conn.executemany(
            f"INSERT OR REPLACE INTO dict ({', '.join(COLS)}) "
            f"VALUES ({', '.join('?' * len(COLS))})",
            batch,
        )
    conn.commit()

    count = conn.execute("SELECT COUNT(*) FROM dict").fetchone()[0]
    conn.close()
    print(f"导入完成：{count} 条词条（跳过 {skipped} 行），耗时 {time.time()-started:.0f}s")
    print(f"词典库：{out_path}")


if __name__ == "__main__":
    main()
