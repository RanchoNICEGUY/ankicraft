"""单卡重修的事务回归。直接运行本文件即可，只使用标准库和临时数据库。"""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import time
from types import ModuleType
import unittest


def accounting(connect):
    # 不启动应用，不加载运行配置。只从实际源文件取记账定义与费率。
    source = Path(__file__).resolve().parents[1] / "app" / "auth.py"
    wanted = {
        "InsufficientQuota", "RegenPriceChanged", "_regen_change", "claim_regen",
        "release_paid_regen", "regen_used", "FREE_REGEN_LIMIT", "REGEN_PRICE",
    }
    selected = []
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        name = getattr(node, "name", None)
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            name = getattr(node.targets[0], "id", None)
        if name in wanted:
            selected.append(node)
            wanted.remove(name)
    if wanted:
        raise AssertionError(sorted(wanted))
    api = ModuleType("accounting")
    api._conn = connect
    api.time = time
    code = compile(ast.Module(body=selected, type_ignores=[]), str(source), "exec")
    exec(code, vars(api))
    return api


class AccountingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.api = accounting(self.connect)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE users(email TEXT PRIMARY KEY, quota REAL);
                CREATE TABLE regen_log(id INTEGER PRIMARY KEY AUTOINCREMENT,
                                       email TEXT, charged REAL DEFAULT 0, created_at INTEGER);
                INSERT INTO users VALUES ('A', 1), ('B', 1);
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def state(self, name="A"):
        with self.connect() as db:
            quota = db.execute("SELECT quota FROM users WHERE email=?", (name,)).fetchone()[0]
            log = db.execute("SELECT charged FROM regen_log WHERE email=? ORDER BY id", (name,))
            return quota, [row[0] for row in log]

    def free(self, count):
        for _ in range(count):
            self.api.claim_regen("A", commit_free=True)

    def test_two_decks_share_the_same_account_allowance(self):
        for _deck in ("animals", "plants"):
            for _ in range(3):
                row, price, left = self.api.claim_regen("A")
                if row is None:
                    self.assertEqual(price, 0)
                    self.api.claim_regen("A", commit_free=True)
        self.assertEqual(self.state(), (0, [0, 0, 0, 0, 0, 1]))
        self.assertEqual(self.api.regen_used("A"), 5)
        self.assertEqual(self.api.regen_used("B"), 0)
        self.assertEqual(self.state("B"), (1, []))

    def test_free_failure_and_explicit_limit_do_not_charge(self):
        self.assertEqual(self.api.claim_regen("A"), (None, 0, 5))
        self.assertEqual(self.state(), (1, []))
        self.free(5)
        with self.assertRaises(self.api.RegenPriceChanged):
            self.api.claim_regen("A", max_charge=0)
        self.assertEqual(self.state(), (1, [0] * 5))

    def test_last_free_use_is_committed_once(self):
        self.free(4)
        barrier = Barrier(8, timeout=15)

        def finish(_):
            self.assertEqual(self.api.claim_regen("A", max_charge=0), (None, 0, 1))
            barrier.wait()
            try:
                self.api.claim_regen("A", commit_free=True)
                return 1
            except self.api.RegenPriceChanged:
                return 0

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(finish, range(8))), 1)
        self.assertEqual(self.state(), (1, [0] * 5))

    def test_last_credit_cannot_be_spent_twice(self):
        self.free(5)
        gate = Barrier(8, timeout=15)

        def pay(_):
            gate.wait()
            try:
                return self.api.claim_regen("A", max_charge=1)[1]
            except self.api.InsufficientQuota:
                return 0

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(pay, range(8))), 1)
        self.assertEqual(self.state(), (0, [0] * 5 + [1]))

    def test_refund_is_bound_to_the_original_reservation(self):
        self.free(5)
        row, amount, _ = self.api.claim_regen("A")
        for owner, price in (("B", amount), ("A", amount + 1)):
            with self.assertRaises(RuntimeError):
                self.api.release_paid_regen(owner, row, price)
        self.assertEqual(self.state(), (0, [0] * 5 + [1]))
        self.api.release_paid_regen("A", row, amount)
        with self.assertRaises(RuntimeError):
            self.api.release_paid_regen("A", row, amount)
        self.assertEqual(self.state(), (1, [0] * 5))
        self.assertEqual(self.state("B"), (1, []))

    def test_failed_ledger_write_rolls_back_debit(self):
        self.free(5)
        with self.connect() as db:
            db.execute("""CREATE TRIGGER stop_insert BEFORE INSERT ON regen_log
                          BEGIN SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.api.claim_regen("A")
        self.assertEqual(self.state(), (1, [0] * 5))

    def test_failed_refund_preserves_the_record(self):
        self.free(5)
        row, amount, _ = self.api.claim_regen("A")
        with self.connect() as db:
            db.execute("""CREATE TRIGGER stop_update BEFORE UPDATE ON users
                          BEGIN SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.api.release_paid_regen("A", row, amount)
        self.assertEqual(self.state(), (0, [0] * 5 + [1]))


if __name__ == "__main__":
    unittest.main()
