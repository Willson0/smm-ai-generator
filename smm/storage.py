import json
import sqlite3
import time
import uuid
from contextlib import contextmanager


WAITING = {"pick_idea", "pick_prompt", "pick_model", "pick_edit", "confirm", "media_confirm"}
STEPS = ("research", "prompts", "revise", "generate", "repair", "poll", "collect", "assemble", "check_story",
         "story_voice", "finish", "media_submit", "media_poll", "media_collect", "montage")


class Storage:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, chat INTEGER NOT NULL, owner INTEGER NOT NULL,
                mode TEXT NOT NULL, stage TEXT NOT NULL, data TEXT NOT NULL,
                ready_at REAL NOT NULL, created_at REAL NOT NULL,
                notify INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS job_queue ON jobs(stage, ready_at);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)

    @staticmethod
    def decode(row):
        return {**dict(row), "data": json.loads(row["data"])} if row else None

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def setting(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def put(self, key, value):
        with self.db:
            self.set(key, value)

    def get(self, job_id):
        return self.decode(self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def completed(self, prefix, chat, owner, thread):
        rows = self.db.execute(
            "SELECT * FROM jobs WHERE chat=? AND owner=? AND stage='done' "
            "AND json_extract(data, '$.thread') IS ? AND id LIKE ? LIMIT 2",
            (chat, owner, thread, f"{prefix}%"),
        ).fetchall()
        return self.decode(rows[0]) if len(rows) == 1 else None

    def recent(self, chat, owner, thread=None):
        rows = self.db.execute(
            "SELECT * FROM jobs WHERE chat=? AND owner=? AND json_extract(data, '$.thread') IS ? "
            "ORDER BY created_at DESC LIMIT 8", (chat, owner, thread),
        )
        return [self.decode(row) for row in rows]

    def insert(self, chat, owner, mode, brief, update_id=None):
        now = time.time()
        job_id = uuid.uuid4().hex
        stage = {"audio": "media_confirm", "video": "media_confirm", "montage": "montage"}.get(mode)
        if stage is None:
            stage = "revise" if brief.get("parent_id") else "research"
        self.db.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?)",
            (job_id, chat, owner, mode, stage, json.dumps(brief, ensure_ascii=False), now, now, 0),
        )
        if update_id is not None:
            self.set("offset", update_id + 1)
        return self.get(job_id)

    def create(self, chat, owner, mode, brief, update_id=None):
        with self.db:
            return self.insert(chat, owner, mode, brief, update_id)

    def update_job(self, job, stage, *, delay=0, notify=False, **values):
        changed = self.db.execute(
            "UPDATE jobs SET stage=?, data=?, ready_at=?, notify=COALESCE(?, notify) WHERE id=? AND stage=?",
            (stage, json.dumps({**job["data"], **values}, ensure_ascii=False),
             time.time() + delay, None if notify is None else int(notify), job["id"], job["stage"]),
        )
        return changed.rowcount == 1

    def move(self, job, stage, **options):
        with self.db:
            return self.update_job(job, stage, **options)

    def next_job(self):
        slots = ",".join("?" for _ in STEPS)
        row = self.db.execute(
            f"SELECT * FROM jobs WHERE stage IN ({slots}) AND ready_at<=? ORDER BY ready_at LIMIT 1",
            (*STEPS, time.time()),
        ).fetchone()
        return self.decode(row)

    def notification(self):
        return self.decode(self.db.execute("SELECT * FROM jobs WHERE notify=1 ORDER BY ready_at LIMIT 1").fetchone())

    def notified(self, job):
        with self.db:
            self.db.execute("UPDATE jobs SET notify=0 WHERE id=? AND stage=?", (job["id"], job["stage"]))

    def recover(self):
        rows = self.db.execute("SELECT * FROM jobs WHERE stage='submitting'").fetchall()
        for row in rows:
            self.move(self.decode(row), "failed", notify=True, error=(
                "Запуск прервался при отправке запроса в Kie. Проверьте историю заданий Kie перед повторным запуском."
            ))

    def due(self, permitted):
        with self.transaction():
            schedules = self.setting("schedules", {})
            now = time.time()
            for key, entry in schedules.items():
                if entry["owner"] not in permitted or entry["next"] > now:
                    continue
                active = self.db.execute(
                    "SELECT 1 FROM jobs WHERE chat=? AND owner=? AND mode='auto' "
                    "AND stage NOT IN ('done','cancelled','failed') AND json_extract(data, '$.thread') IS ? LIMIT 1",
                    (entry["chat"], entry["owner"], entry.get("thread")),
                ).fetchone()
                entry["next"] = now + entry["hours"] * 3600
                self.set("schedules", schedules)
                if not active:
                    brief = entry["brief"]
                    if isinstance(brief, str):
                        brief = {"text": brief, "thread": entry.get("thread")}
                    self.insert(entry["chat"], entry["owner"], "auto", {**brief, "scheduled": True})
