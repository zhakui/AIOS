import hashlib
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


# Physical schema for a fresh or pre-existing database. Kept as data rather than
# inline in __init__ so the store's behaviour (recovery, registration) stays readable.
SCHEMA = """
    PRAGMA journal_mode=WAL;
    PRAGMA foreign_keys=ON;
    PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS apps(
        id TEXT PRIMARY KEY, manifest TEXT NOT NULL, grants TEXT NOT NULL,
        token_hash TEXT UNIQUE NOT NULL, user_id TEXT NOT NULL, state TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS tasks(
        id TEXT PRIMARY KEY, app_id TEXT NOT NULL, user_id TEXT NOT NULL,
        request_key TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
        result TEXT, error TEXT, created REAL NOT NULL, updated REAL NOT NULL,
        UNIQUE(app_id, user_id, request_key));
    CREATE TABLE IF NOT EXISTS objects(
        app_id TEXT NOT NULL, user_id TEXT NOT NULL, key TEXT NOT NULL,
        value TEXT NOT NULL, bytes INTEGER NOT NULL, source_key TEXT,
        PRIMARY KEY(app_id,user_id,key));
    CREATE TABLE IF NOT EXISTS events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, app_id TEXT, user_id TEXT,
        type TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS sessions(
        id TEXT PRIMARY KEY, app_id TEXT NOT NULL, user_id TEXT NOT NULL,
        binding TEXT NOT NULL, messages TEXT NOT NULL, pending TEXT, created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS task_context(
        task_id TEXT PRIMARY KEY, context TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS workflows(
        id TEXT PRIMARY KEY, app_id TEXT NOT NULL, user_id TEXT NOT NULL,
        provider_id TEXT, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
        definition TEXT NOT NULL, inputs TEXT NOT NULL, authority TEXT NOT NULL,
        state TEXT NOT NULL, cursor INTEGER NOT NULL, outputs TEXT NOT NULL,
        pending TEXT, attempt INTEGER NOT NULL, error TEXT, created REAL NOT NULL,
        updated REAL NOT NULL, UNIQUE(app_id,user_id,request_key));
    CREATE TABLE IF NOT EXISTS network_usage(
        app_id TEXT NOT NULL, user_id TEXT NOT NULL, period TEXT NOT NULL,
        bytes INTEGER NOT NULL, requests INTEGER NOT NULL DEFAULT 0,
        failed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(app_id,user_id,period));
    CREATE INDEX IF NOT EXISTS network_usage_period ON network_usage(period);
    CREATE TABLE IF NOT EXISTS media_blobs(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, user_id TEXT NOT NULL,
        name TEXT NOT NULL, mime TEXT NOT NULL, content BLOB NOT NULL,
        bytes INTEGER NOT NULL, digest TEXT NOT NULL,
        lease_id TEXT, generation INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS media_blobs_owner ON media_blobs(owner,user_id,created);
    CREATE TABLE IF NOT EXISTS transfers(
        id TEXT PRIMARY KEY, app_id TEXT NOT NULL, user_id TEXT NOT NULL,
        state TEXT NOT NULL, response TEXT, error TEXT, created REAL NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, expires_at REAL NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS subscriptions(
        app_id TEXT NOT NULL, user_id TEXT NOT NULL, signal TEXT NOT NULL,
        last_value TEXT, PRIMARY KEY(app_id,user_id,signal));
    CREATE TABLE IF NOT EXISTS trust_keys(
        id TEXT PRIMARY KEY, public_key TEXT NOT NULL, app_prefix TEXT NOT NULL, revoked INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS releases(
        digest TEXT PRIMARY KEY, app_id TEXT NOT NULL, version TEXT NOT NULL,
        manifest TEXT NOT NULL, publisher TEXT NOT NULL, path TEXT NOT NULL,
        exports TEXT NOT NULL, created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS release_integrity(digest TEXT PRIMARY KEY, inventory TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS deployments(
        app_id TEXT PRIMARY KEY, active TEXT NOT NULL, previous TEXT, generation INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS snapshots(
        app_id TEXT NOT NULL, generation INTEGER NOT NULL, user_id TEXT NOT NULL,
        key TEXT NOT NULL, value TEXT NOT NULL, bytes INTEGER NOT NULL, source_key TEXT,
        PRIMARY KEY(app_id,generation,user_id,key));
    CREATE TABLE IF NOT EXISTS installations(
        id TEXT PRIMARY KEY,application_id TEXT NOT NULL,user_id TEXT NOT NULL,
        device_id TEXT NOT NULL,created REAL NOT NULL,UNIQUE(application_id,user_id,device_id));
    CREATE TABLE IF NOT EXISTS installation_tombstones(id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS session_state(
        id TEXT PRIMARY KEY,state TEXT NOT NULL,expires REAL NOT NULL,idle_ms INTEGER NOT NULL,
        touched REAL NOT NULL,revision INTEGER NOT NULL,summary TEXT NOT NULL,attachments TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS session_summary_refs(id TEXT PRIMARY KEY,refs TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS platform_assets(
        id TEXT PRIMARY KEY,owner TEXT NOT NULL,user_id TEXT NOT NULL,kind TEXT NOT NULL,
        name TEXT NOT NULL,version TEXT NOT NULL,digest TEXT NOT NULL,definition TEXT NOT NULL,
        acl TEXT NOT NULL,revoked INTEGER NOT NULL,created REAL NOT NULL,
        UNIQUE(owner,user_id,kind,name,version));
    CREATE TABLE IF NOT EXISTS memories(
        id TEXT PRIMARY KEY,owner TEXT NOT NULL,user_id TEXT NOT NULL,session_id TEXT,
        key TEXT NOT NULL,kind TEXT NOT NULL,content TEXT NOT NULL,metadata TEXT NOT NULL,
        provenance TEXT NOT NULL,acl TEXT NOT NULL,revision INTEGER NOT NULL,
        expires REAL,created REAL NOT NULL,updated REAL NOT NULL,UNIQUE(owner,user_id,key));
    CREATE TABLE IF NOT EXISTS collections(
        id TEXT PRIMARY KEY,owner TEXT NOT NULL,user_id TEXT NOT NULL,name TEXT NOT NULL,
        acl TEXT NOT NULL,created REAL NOT NULL,UNIQUE(owner,user_id,name));
    CREATE TABLE IF NOT EXISTS documents(
        id TEXT PRIMARY KEY,collection_id TEXT NOT NULL,owner TEXT NOT NULL,user_id TEXT NOT NULL,
        name TEXT NOT NULL,revision INTEGER NOT NULL,digest TEXT NOT NULL,metadata TEXT NOT NULL,
        created REAL NOT NULL,UNIQUE(collection_id,name));
    CREATE TABLE IF NOT EXISTS chunks(
        id TEXT PRIMARY KEY,document_id TEXT NOT NULL,ordinal INTEGER NOT NULL,content TEXT NOT NULL,
        location TEXT NOT NULL,vector TEXT,embedding_space TEXT);
    CREATE TABLE IF NOT EXISTS runs(
        id TEXT PRIMARY KEY,owner TEXT NOT NULL,user_id TEXT NOT NULL,session_id TEXT,
        parent_id TEXT,root_id TEXT NOT NULL,kind TEXT NOT NULL,request_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,request TEXT NOT NULL,authority TEXT NOT NULL,
        state TEXT NOT NULL,checkpoint TEXT NOT NULL,result TEXT,error TEXT,
        refs TEXT NOT NULL,budget TEXT NOT NULL,usage TEXT NOT NULL,priority TEXT NOT NULL,
        created REAL NOT NULL,updated REAL NOT NULL,deadline REAL NOT NULL,generation INTEGER NOT NULL,
        UNIQUE(owner,user_id,request_key));
    CREATE INDEX IF NOT EXISTS runs_ready ON runs(state,owner,created);
    CREATE INDEX IF NOT EXISTS runs_root ON runs(root_id);
    CREATE TABLE IF NOT EXISTS approvals(
        id TEXT PRIMARY KEY,run_id TEXT NOT NULL,root_id TEXT NOT NULL,owner TEXT NOT NULL,
        subject TEXT NOT NULL,reason TEXT NOT NULL,payload TEXT NOT NULL,
        state TEXT NOT NULL,requested REAL NOT NULL,
        decided_by TEXT,decided_role TEXT,decision TEXT,note TEXT,decided REAL);
    CREATE INDEX IF NOT EXISTS approvals_pending ON approvals(state,run_id);
    CREATE INDEX IF NOT EXISTS approvals_owner ON approvals(owner,state);
    CREATE TABLE IF NOT EXISTS reason_notes(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,root_id TEXT NOT NULL,
        owner TEXT NOT NULL,user_id TEXT NOT NULL,tool_id TEXT NOT NULL,
        payload TEXT NOT NULL,created REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS reason_notes_root ON reason_notes(root_id,seq);
    CREATE TABLE IF NOT EXISTS schedules(
        id TEXT PRIMARY KEY,owner TEXT NOT NULL,user_id TEXT NOT NULL,
        kind TEXT NOT NULL,request TEXT NOT NULL,interval_s REAL NOT NULL,
        next_at REAL NOT NULL,state TEXT NOT NULL,last_run TEXT,
        fired INTEGER NOT NULL DEFAULT 0,missed INTEGER NOT NULL DEFAULT 0,
        created REAL NOT NULL,revision INTEGER NOT NULL DEFAULT 1);
    CREATE INDEX IF NOT EXISTS schedules_due ON schedules(state,next_at);
    CREATE INDEX IF NOT EXISTS schedules_owner ON schedules(owner,state);
    CREATE TABLE IF NOT EXISTS learning_signals(
        owner TEXT NOT NULL,user_id TEXT NOT NULL,signal TEXT NOT NULL,value TEXT NOT NULL,
        samples INTEGER NOT NULL,successes INTEGER NOT NULL,
        run_id TEXT,updated REAL NOT NULL,PRIMARY KEY(owner,user_id,signal,value));
    CREATE INDEX IF NOT EXISTS learning_signals_owner ON learning_signals(owner,user_id,signal);
    CREATE TABLE IF NOT EXISTS eval_results(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,owner TEXT NOT NULL,
        user_id TEXT NOT NULL,agent_id TEXT NOT NULL,agent_digest TEXT NOT NULL,
        dataset_id TEXT,dataset_version TEXT,dataset_digest TEXT,
        total INTEGER NOT NULL,passed INTEGER NOT NULL,assertions INTEGER NOT NULL,
        failed_cases TEXT NOT NULL,pass_rate REAL NOT NULL,
        model_calls INTEGER NOT NULL,tool_calls INTEGER NOT NULL,
        elapsed_ms INTEGER NOT NULL,created REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS eval_results_agent ON eval_results(owner,agent_id,created);
    CREATE INDEX IF NOT EXISTS eval_results_dataset ON eval_results(dataset_id,created);
    CREATE TABLE IF NOT EXISTS run_events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,root_id TEXT NOT NULL,
        owner TEXT NOT NULL,user_id TEXT NOT NULL,type TEXT NOT NULL,data TEXT NOT NULL,created REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS run_events_root ON run_events(root_id,seq);
    CREATE INDEX IF NOT EXISTS run_events_owner ON run_events(owner);
    CREATE TABLE IF NOT EXISTS artifacts(
        id TEXT PRIMARY KEY,run_id TEXT NOT NULL,owner TEXT NOT NULL,user_id TEXT NOT NULL,
        name TEXT NOT NULL,content TEXT NOT NULL,refs TEXT NOT NULL,created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS team_messages(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,owner TEXT NOT NULL,user_id TEXT NOT NULL,
        sender TEXT NOT NULL,recipient TEXT NOT NULL,content TEXT NOT NULL,created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS mcp_servers(id TEXT PRIMARY KEY,config TEXT NOT NULL,revision INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS model_packages(
        digest TEXT PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL,
        manifest TEXT NOT NULL, publisher TEXT NOT NULL, path TEXT NOT NULL,
        blob_bytes INTEGER NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
        UNIQUE(name, version));
    PRAGMA user_version=6;
        """



class Store:
    """All service operations and worker completions serialize on this lock."""

    def __init__(self, path):
        self.lock = threading.RLock()
        # How deep the *current thread* is inside a `transaction()` block. The connection is
        # shared, so the depth has to be per thread: a second thread that opens a
        # transaction must not be told it is nested, or its COMMIT would end the first
        # thread's transaction and half of that thread's writes would be rolled back.
        self._depth = threading.local()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > 6:
            self.db.close()
            raise RuntimeError("database schema is newer than this AIOS runtime")
        self.db.executescript(SCHEMA)
        self._migrate(version)
        self._recover()

    def _migrate(self, version):
        """Additive, idempotent column upgrades for databases created by an older runtime.

        `CREATE TABLE IF NOT EXISTS` cannot widen a table that already exists, so a new
        column silently has to be absent on upgrade. Each step is guarded by a column probe
        and uses a DEFAULT, which keeps existing rows valid and keeps older rows readable.
        """
        if version >= 4:
            if version < 5:
                self.db.execute("INSERT OR IGNORE INTO meta VALUES('lease.generation','0')")
            return
        for table, column, declaration in (
            ("network_usage", "requests", "INTEGER NOT NULL DEFAULT 0"),
            ("network_usage", "failed", "INTEGER NOT NULL DEFAULT 0"),
            ("transfers", "attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("transfers", "expires_at", "REAL NOT NULL DEFAULT 0"),
        ):
            existing = {row["name"] for row in self.db.execute("PRAGMA table_info(%s)" % table)}
            if column not in existing:
                self.db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, declaration))
        self.db.execute("INSERT OR IGNORE INTO meta VALUES('lease.generation','0')")

    def _recover(self):
        """Bring state left behind by an unclean shutdown back to a startable state."""
        self.db.execute("UPDATE tasks SET state='interrupted',error=?,updated=? "
                        "WHERE state IN ('queued','running')",
                        (encode({"code": "RUNTIME_RESTART", "message": "runtime restarted"}), time.time()))
        self.db.execute("UPDATE apps SET state='stopped' WHERE state != 'installed'")
        self.db.execute("UPDATE transfers SET state='interrupted' WHERE state='running'")
        self.db.execute("UPDATE sessions SET pending=NULL")
        self.db.execute("UPDATE workflows SET state='paused' WHERE state IN ('running','queued')")
        self.db.execute("UPDATE runs SET state='paused' WHERE state IN ('queued','running','waiting','waiting_event','compensating')")
        for row in self.db.execute("SELECT * FROM apps").fetchall():
            self.register_installation(row["id"], json.loads(row["manifest"])["app"]["id"], row["user_id"])
        now = time.time()
        self.db.execute("INSERT OR IGNORE INTO session_state SELECT id,'active',?,3600000,?,0,'','{}' FROM sessions", (now + 86400, now))

    def installation(self, application_id, user_id):
        row = self.db.execute("SELECT id FROM installations WHERE application_id=? AND user_id=? AND device_id='local'", (application_id, user_id)).fetchone()
        return row[0] if row else None

    def choose_installation(self, application_id, user_id):
        existing = self.installation(application_id, user_id)
        if existing:
            return existing
        if not self.db.execute("SELECT 1 FROM apps WHERE id=?", (application_id,)).fetchone() and not self.db.execute("SELECT 1 FROM installation_tombstones WHERE id=?", (application_id,)).fetchone():
            return application_id
        return "inst." + uuid.uuid4().hex

    def register_installation(self, installation_id, application_id, user_id):
        self.db.execute("INSERT OR IGNORE INTO installations VALUES(?,?,?,'local',?)", (installation_id, application_id, user_id, time.time()))

    def event(self, kind, data, app_id=None, user_id=None):
        # The lock is taken here rather than trusted from the caller. `ResourceBroker`
        # emits through this same function from code that does not hold the lock, and an
        # INSERT into `events` that interleaves with another thread's write on the shared
        # connection is how a WAL file ends up inconsistent.
        with self.lock:
            self.db.execute("INSERT INTO events(app_id,user_id,type,data,created) VALUES(?,?,?,?,?)",
                            (app_id, user_id, kind, encode(data), time.time()))
            # Bounded replay log. Consumers detect gaps using oldest_cursor.
            self.db.execute("DELETE FROM events WHERE seq <= (SELECT MAX(seq)-10000 FROM events)")

    @contextmanager
    def transaction(self):
        """Run a block as one atomic unit on the shared connection.

        The platform keeps a single `sqlite3.Connection` and serializes access with one
        lock. A transaction opened by hand - `BEGIN IMMEDIATE` ... `COMMIT` - is only
        atomic if the *whole* block runs under that same lock. Where it did not, two
        threads could have a transaction open at once on one connection, and the second
        `BEGIN` either raised "cannot start a transaction within a transaction" or, worse,
        interleaved its writes into the first thread's transaction and committed them
        together. The database then held half of one operation and half of another, and
        the next `PRAGMA integrity_check` reported a malformed image.

        This context manager owns the transaction so the lock and the transaction are
        always opened and closed together:

        * the lock is held for the whole block, so no other thread can write mid-transaction;
        * the transaction is re-entrant *per thread* - a nested `transaction()` joins the
          outer one instead of issuing a second `BEGIN`, which SQLite would refuse;
        * only the thread that opened the transaction commits or rolls it back, so a
          rollback caused by an inner block cannot discard an outer block's writes;
        * the transaction is `IMMEDIATE`, so the write lock is taken up front rather than
          part way through, which is what makes two concurrent writers fail fast at
          `BEGIN` instead of half way through their statements.

        The lock is an RLock, so a caller that already holds it is unaffected.
        """
        depth = getattr(self._depth, "value", 0)
        with self.lock:
            if depth:
                # Already inside a transaction on this thread: join it. The outermost
                # block owns the COMMIT.
                self._depth.value = depth + 1
                try:
                    yield self.db
                finally:
                    self._depth.value = depth
                return
            self.db.execute("BEGIN IMMEDIATE")
            self._depth.value = 1
            try:
                yield self.db
            except Exception:
                self._depth.value = 0
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    # The transaction was already gone - SQLite rolled it back itself, or
                    # a nested failure ended it. Re-raising the original error is what
                    # matters; a rollback failure must not replace it.
                    pass
                raise
            else:
                self._depth.value = 0
                self.db.execute("COMMIT")

    def close(self):
        self.db.close()
