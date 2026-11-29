"""Where jobs, reputation and demo usage live.

DATABASE_URL set   -> Postgres (Cloud SQL in production)
DATABASE_URL unset -> in memory (local development only; lost on restart)

Each job row keeps the private task (with acceptance criteria) separate from
the public job view, so the API can never leak hidden tests by accident.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import date


class MemoryStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}
        self.created: dict[str, float] = {}
        self.tasks: dict[str, dict] = {}
        self.records: dict[str, dict] = {}
        self.usage: dict[tuple, int] = {}

    def create_job(self, job_id: str, task: dict, public: dict):
        with self.lock:
            self.tasks[job_id] = task
            self.jobs[job_id] = public
            self.created[job_id] = time.time()

    def claim_job(self, job_id: str) -> dict | None:
        """Mark a queued job as running exactly once; returns its private task."""
        with self.lock:
            j = self.jobs.get(job_id)
            if not j or j["state"] != "queued":
                return None
            j["state"] = "running"
            return self.tasks[job_id]

    def save_job(self, job_id: str, public: dict):
        with self.lock:
            self.jobs[job_id] = public

    def get_job(self, job_id: str) -> dict | None:
        return self.jobs.get(job_id)

    def jobs_since(self, since_epoch: float, limit: int = 5000) -> list[tuple[float, dict]]:
        """(created_epoch, public job) for jobs created at or after since_epoch, newest first."""
        rows = [(t, self.jobs[j]) for j, t in self.created.items() if t >= since_epoch]
        return sorted(rows, key=lambda r: -r[0])[:limit]

    def record(self, agent_id: str) -> dict:
        return dict(self.records.get(agent_id, {"pass": 0, "fail": 0}))

    def add_result(self, agent_id: str, passed: bool):
        with self.lock:
            r = self.records.setdefault(agent_id, {"pass": 0, "fail": 0})
            r["pass" if passed else "fail"] += 1

    def bump_usage(self, client: str) -> tuple[int, int]:
        """Count one demo run; returns (runs today by this client, runs today in total)."""
        with self.lock:
            d = date.today().isoformat()
            self.usage[(d, client)] = self.usage.get((d, client), 0) + 1
            total = sum(v for (day, _), v in self.usage.items() if day == d)
            return self.usage[(d, client)], total


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  task JSONB NOT NULL,          -- private: includes acceptance criteria
  public JSONB NOT NULL,        -- what the API returns
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_record (
  agent_id TEXT PRIMARY KEY,
  passes INT NOT NULL DEFAULT 0,
  fails INT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS demo_usage (
  day DATE NOT NULL,
  client TEXT NOT NULL,
  runs INT NOT NULL DEFAULT 0,
  PRIMARY KEY (day, client)
);
"""


class PostgresStore:
    def __init__(self, url: str):
        from psycopg_pool import ConnectionPool
        self.pool = ConnectionPool(url, min_size=1, max_size=5, open=True)
        with self.pool.connection() as c:
            c.execute(SCHEMA)

    def create_job(self, job_id, task, public):
        with self.pool.connection() as c:
            c.execute("INSERT INTO jobs (id, state, task, public) VALUES (%s, %s, %s, %s)",
                      (job_id, public["state"], json.dumps(task, default=str), json.dumps(public, default=str)))

    def claim_job(self, job_id):
        with self.pool.connection() as c:
            row = c.execute("UPDATE jobs SET state = 'running', updated_at = now() "
                            "WHERE id = %s AND state = 'queued' RETURNING task", (job_id,)).fetchone()
        return row[0] if row else None

    def save_job(self, job_id, public):
        with self.pool.connection() as c:
            c.execute("UPDATE jobs SET state = %s, public = %s, updated_at = now() WHERE id = %s",
                      (public["state"], json.dumps(public, default=str), job_id))

    def get_job(self, job_id):
        with self.pool.connection() as c:
            row = c.execute("SELECT public FROM jobs WHERE id = %s", (job_id,)).fetchone()
        return row[0] if row else None

    def jobs_since(self, since_epoch, limit=5000):
        with self.pool.connection() as c:
            rows = c.execute("SELECT extract(epoch FROM created_at), public FROM jobs "
                             "WHERE created_at >= to_timestamp(%s) ORDER BY created_at DESC LIMIT %s",
                             (since_epoch, limit)).fetchall()
        return [(float(r[0]), r[1]) for r in rows]

    def record(self, agent_id):
        with self.pool.connection() as c:
            row = c.execute("SELECT passes, fails FROM agent_record WHERE agent_id = %s", (agent_id,)).fetchone()
        return {"pass": row[0], "fail": row[1]} if row else {"pass": 0, "fail": 0}

    def add_result(self, agent_id, passed):
        col = "passes" if passed else "fails"
        with self.pool.connection() as c:
            c.execute(f"INSERT INTO agent_record (agent_id, {col}) VALUES (%s, 1) "
                      f"ON CONFLICT (agent_id) DO UPDATE SET {col} = agent_record.{col} + 1", (agent_id,))

    def bump_usage(self, client):
        with self.pool.connection() as c:
            mine = c.execute("INSERT INTO demo_usage (day, client, runs) VALUES (CURRENT_DATE, %s, 1) "
                             "ON CONFLICT (day, client) DO UPDATE SET runs = demo_usage.runs + 1 "
                             "RETURNING runs", (client,)).fetchone()[0]
            total = c.execute("SELECT COALESCE(SUM(runs), 0) FROM demo_usage WHERE day = CURRENT_DATE").fetchone()[0]
        return mine, int(total)


def make_store():
    url = os.environ.get("DATABASE_URL")
    return PostgresStore(url) if url else MemoryStore()
