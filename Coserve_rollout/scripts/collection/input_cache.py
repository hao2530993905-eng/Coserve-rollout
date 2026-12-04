"""保存已校验输入和断点索引，续采只读取新增配套文件；完整校验可清空并重建。"""
from collections import Counter
import json
import sqlite3
import zlib


SCHEMA_VERSION = 1


class InputCache:
    """一个持有输出目录锁的采集进程拥有连接，已校验部分默认保持不变。"""

    def __init__(self, path, *, clear=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS datasets (
                path TEXT PRIMARY KEY, identity TEXT NOT NULL,
                valid INTEGER NOT NULL DEFAULT 0, csv_signature TEXT
            );
            CREATE TABLE IF NOT EXISTS records (
                path TEXT NOT NULL, offset INTEGER NOT NULL, split TEXT NOT NULL,
                source_row INTEGER NOT NULL, task_sha TEXT NOT NULL, record_id TEXT NOT NULL,
                entry BLOB NOT NULL, package BLOB NOT NULL, PRIMARY KEY (path, offset)
            );
            CREATE INDEX IF NOT EXISTS record_state
            ON records(path, offset, split, source_row, task_sha, record_id);
        """)
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        if clear:
            self.db.execute("DELETE FROM records")
            self.db.execute("DELETE FROM datasets")
        self.writes = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            self.db.commit()
        finally:
            self.db.close()

    def prepare(self, checkpoint, fingerprint, previous_fingerprints=()):
        """追加及已声明兼容的配置保留校验前缀；文件替换、截短或不兼容配置才重建。"""
        stat = checkpoint.stat()
        identity = json.dumps([stat.st_dev, stat.st_ino, fingerprint])
        saved = self.db.execute("SELECT identity FROM datasets WHERE path=?", (checkpoint.name,)).fetchone()
        compatible = {json.dumps([stat.st_dev, stat.st_ino, value]) for value in previous_fingerprints}
        if (saved != (identity,) and (saved is None or saved[0] not in compatible)) or self.offset(checkpoint) > stat.st_size:
            self.db.execute("DELETE FROM records WHERE path=?", (checkpoint.name,))
            self.db.execute("INSERT OR REPLACE INTO datasets(path, identity) VALUES (?, ?)", (checkpoint.name, identity))
        elif saved != (identity,):
            self.db.execute("UPDATE datasets SET identity=? WHERE path=?", (identity, checkpoint.name))

    def offset(self, checkpoint):
        return self.db.execute("SELECT COALESCE(MAX(offset), 0) FROM records WHERE path=?", (checkpoint.name,)).fetchone()[0]

    def entries(self, checkpoint):
        """顺序读取集中缓存，避免逐个打开原始 JSON 文件。"""
        for position, entry, package in self.db.execute(
                "SELECT offset, entry, package FROM records WHERE path=? ORDER BY offset", (checkpoint.name,)):
            yield json.loads(zlib.decompress(entry)), json.loads(zlib.decompress(package)), position

    def store(self, checkpoint, position, entry, package, *, validated=False):
        source = entry["source"]
        encode = lambda value: zlib.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 1)
        self.db.execute("INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
            checkpoint.name, position, source["split"], source["row_number"], package["task_sha256"],
            json.dumps(source.get("record_id", "")), encode(entry), encode(package)))
        self.db.execute("UPDATE datasets SET valid=? WHERE path=?", (int(validated), checkpoint.name))
        self.writes += 1
        if self.writes % 100 == 0:
            self.db.commit()

    def complete(self, checkpoint):
        self.db.execute("UPDATE datasets SET valid=1 WHERE path=?", (checkpoint.name,))
        self.db.commit()

    def csv_signature(self, checkpoint, csv_path):
        if not csv_path.exists():
            return None
        stat = csv_path.stat()
        return json.dumps([self.offset(checkpoint), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns])

    def csv_matches(self, checkpoint, csv_path):
        signature = self.csv_signature(checkpoint, csv_path)
        saved = self.db.execute("SELECT csv_signature FROM datasets WHERE path=?", (checkpoint.name,)).fetchone()
        return signature is not None and saved == (signature,)

    def mark_csv(self, checkpoint, csv_path):
        self.db.execute("UPDATE datasets SET csv_signature=? WHERE path=?",
                        (self.csv_signature(checkpoint, csv_path), checkpoint.name))
        self.db.commit()

    def state(self, checkpoint, csv_path, splits, *, verify_csv):
        """从轻量索引恢复计数、去重集合和源行号；有新增未校验记录时返回 None。"""
        ready = self.db.execute("SELECT valid FROM datasets WHERE path=?", (checkpoint.name,)).fetchone()
        if ready != (1,) or self.offset(checkpoint) != checkpoint.stat().st_size:
            return None
        if verify_csv and not self.csv_matches(checkpoint, csv_path):
            return None
        counts, last_rows, seen = Counter(), Counter(), set()
        anchors = {split: {"row": 0, "task_sha256": "", "record_id": ""} for split in splits}
        for split, row, digest, record_id in self.db.execute(
                "SELECT split, source_row, task_sha, record_id FROM records WHERE path=? ORDER BY offset", (checkpoint.name,)):
            counts[split] += 1
            last_rows[split] = row
            seen.add(digest)
            anchors[split] = {"row": row, "task_sha256": digest, "record_id": json.loads(record_id)}
        return {"seen": seen, "counts": counts, "last_rows": last_rows, "anchors": anchors}
