"""SQLite is canonical; JSONL is a recoverable, redacted event mirror."""
from __future__ import annotations
import json
import os
from pathlib import Path
import sqlite3
import time


class Store:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        db_path = Path(os.environ.get("PORTLAB_STATE_DB", directory / "state.sqlite3")).expanduser()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, state TEXT, metadata TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT, payload TEXT, at REAL);
          CREATE TABLE IF NOT EXISTS calls(run_id TEXT, session TEXT, tool_id TEXT, name TEXT, input TEXT, state TEXT, result TEXT,
            PRIMARY KEY(run_id, session, tool_id));
        """)
        self.db.commit()

    def _json(self, value):
        text = json.dumps(value, sort_keys=True)
        secret = os.environ.get("DEEPSEEK_API_KEY")
        if secret:
            text = text.replace(secret, "[REDACTED]")
        return text

    def create(self, run_id, metadata):
        with self.db:
            self.db.execute("INSERT INTO runs VALUES(?,?,?,?)", (run_id, "created", self._json(metadata), time.time()))
        self.event(run_id, "created", metadata)

    def run(self, run_id):
        row = self.db.execute("SELECT state, metadata, created FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise ValueError(f"unknown run: {run_id}")
        return {"id": run_id, "state": row[0], "metadata": json.loads(row[1]), "created": row[2]}

    def runs(self):
        return [self.run(r[0]) for r in self.db.execute("SELECT id FROM runs ORDER BY created")]

    def state(self, run_id, state):
        with self.db:
            self.db.execute("UPDATE runs SET state=? WHERE id=?", (state, run_id))
        self.event(run_id, "state", {"state": state})

    def event(self, run_id, kind, payload, *, at=None):
        encoded = self._json(payload)
        at = time.time() if at is None else float(at)
        with self.db:
            cursor = self.db.execute("INSERT INTO events(run_id,kind,payload,at) VALUES(?,?,?,?)", (run_id, kind, encoded, at))
        seq = cursor.lastrowid
        folder = self.directory / run_id
        folder.mkdir(exist_ok=True)
        with (folder / "transcript.jsonl").open("a") as log:
            log.write(json.dumps({"seq": seq, "kind": kind, "at": at, "payload": json.loads(encoded)}) + "\n")
        return seq

    def event_once(self, run_id, kind, dedupe_key, payload):
        """Append only when ``(kind, payload[dedupe_key])`` is not recorded."""
        if not isinstance(dedupe_key, str) or dedupe_key not in payload:
            raise ValueError("idempotent events need a dedupe key present in the payload")
        value = payload[dedupe_key]
        for row in self.db.execute("SELECT payload FROM events WHERE run_id=? AND kind=?",
                                   (run_id, kind)):
            try:
                existing = json.loads(row[0])
            except ValueError:
                continue
            if existing.get(dedupe_key) == value:
                return None
        return self.event(run_id, kind, payload)

    def event_telemetry(self, run_id, kind, payload):
        """Best-effort append for heartbeat/tool_started/artifact_index only."""
        if kind not in {"heartbeat", "tool_started", "artifact_index"}:
            raise ValueError("event_telemetry only accepts telemetry event kinds")
        try:
            return self.event(run_id, kind, payload)
        except Exception as error:  # noqa: BLE001 - telemetry must not break a run
            try:
                import sys
                print(json.dumps({"telemetry_event_failed": kind,
                                  "error": type(error).__name__}), file=sys.stderr)
            except Exception:
                pass
            return None

    def events(self, run_id, kind=None):
        query = "SELECT seq,kind,payload,at FROM events WHERE run_id=?"
        arguments = [run_id]
        if kind is not None:
            kinds = [kind] if isinstance(kind, str) else list(kind)
            if not kinds:
                return []
            query += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
            arguments.extend(kinds)
        rows = self.db.execute(query + " ORDER BY seq", arguments)
        return [{"seq": r[0], "kind": r[1], "payload": json.loads(r[2]), "at": r[3]} for r in rows]

    def session_events(self, run_id, session):
        # Research plans can be hundreds of MB. Do not materialize those
        # unrelated objects in every live worker's transcript and budget.
        kinds = ("agent_end", "reservation", "usage", "abandoned_request",
                 "context_checkpoint", "message", "tool_result", "tool_retry_state", "writer_baseline",
                 "api_pause", "response_limit", "api_error", "response",
                 "checkpoint", "verification_receipt", "review_receipt", "agent_progress")
        query = ("SELECT seq,kind,payload,at FROM events WHERE run_id=? AND kind IN (" +
                 ",".join("?" for _ in kinds) + ") AND json_extract(payload, '$.session')=? ORDER BY seq")
        rows = self.db.execute(query, [run_id, *kinds, session])
        return [{"seq": r[0], "kind": r[1], "payload": json.loads(r[2]), "at": r[3]} for r in rows]

    def budget_events(self, run_id):
        return self.events(run_id, ("reservation", "usage", "abandoned_request"))

    def repair_transcript(self, run_id):
        folder = self.directory / run_id
        folder.mkdir(exist_ok=True)
        (folder / "transcript.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events(run_id)))

    def begin_call(self, run_id, session, tool_id, name, arguments):
        encoded = self._json(arguments)
        row = self.db.execute("SELECT name,input,state,result FROM calls WHERE run_id=? AND session=? AND tool_id=?",
                              (run_id, session, tool_id)).fetchone()
        if row:
            if row[0] != name or row[1] != encoded:
                raise ValueError("tool ID reused with different input")
            if row[2] == "done":
                return json.loads(row[3])
            # A process may have died after a side effect but before its receipt.
            # Fail closed instead of silently repeating an uncertain mutation.
            raise RuntimeError("interrupted tool call needs inspection; refusing automatic replay")
        with self.db:
            self.db.execute("INSERT INTO calls VALUES(?,?,?,?,?,'pending',NULL)", (run_id, session, tool_id, name, encoded))
        return None

    def finish_call(self, run_id, session, tool_id, result):
        with self.db:
            self.db.execute("UPDATE calls SET state='done',result=? WHERE run_id=? AND session=? AND tool_id=?",
                            (self._json(result), run_id, session, tool_id))

    def close(self):
        self.db.close()

    def abandon_request(self, run_id, reservation, reason):
        """Controller-only recovery; keep the uncertain bill in the budget ledger."""
        events = self.budget_events(run_id)
        found = next((e["payload"] for e in events if e["kind"] == "reservation" and e["payload"]["id"] == reservation), None)
        if not found or not reason.strip():
            raise ValueError("known reservation and recovery reason required")
        if any(e["kind"] == "usage" and e["payload"]["reservation"] == reservation for e in events):
            raise ValueError("cannot abandon a settled request")
        if self.db.execute("SELECT count(*) FROM calls WHERE run_id=? AND state='pending'", (run_id,)).fetchone()[0]:
            raise RuntimeError("inspect pending tool mutations before request recovery")
        if not any(e["kind"] == "abandoned_request" and e["payload"]["reservation"] == reservation for e in events):
            self.event(run_id, "abandoned_request", {"session": found["session"], "reservation": reservation, "reason": reason})
