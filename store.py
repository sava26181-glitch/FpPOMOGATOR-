import os
import threading
import time
import psycopg

DEFAULTS = {"ai": "1", "greeting": "0", "orders": "1", "review": "1", "login": "1", "knowledge": "", "prompt": "", "raise": "0", "raise_nodes": "", "report": "0", "blacklist": ""}

_lock = threading.RLock()
_conn = None
_cache, _cached_at = None, 0.0
CACHE_SECONDS = 5  # свои изменения видны сразу, правки прямо в Supabase через 5 секунд

def db(sql, args=()):
    """Одно постоянное соединение: подключаться заново на каждый запрос долго."""
    global _conn
    with _lock:
        for attempt in (1, 2):
            try:
                if _conn is None or _conn.closed:
                    # prepare_threshold=None: совместимо с любым пулером Supabase
                    _conn = psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=15,
                                            prepare_threshold=None, autocommit=True,
                                            keepalives=1, keepalives_idle=30)
                cur = _conn.execute(sql, args)
                return cur.fetchall() if cur.description else None
            except psycopg.OperationalError:
                # связь оборвалась: все запросы здесь можно безопасно повторить
                if _conn is not None:
                    _conn.close()
                _conn = None
                if attempt == 2:
                    raise

def init():
    for table, cols in (("templates", "name text primary key, body text not null"),
                        ("settings", "key text primary key, value text not null")):
        db(f"create table if not exists {table} ({cols})")
        db(f"alter table {table} enable row level security")

def templates():
    return dict(db("select name, body from templates order by name"))

def save_template(name, body):
    db("insert into templates values (%s, %s) on conflict (name) do update set body = excluded.body", (name, body))

def delete_template(name):
    db("delete from templates where name = %s", (name,))

def settings():
    global _cache, _cached_at
    with _lock:
        if _cache is None or time.monotonic() - _cached_at > CACHE_SECONDS:
            _cache = dict(db("select key, value from settings"))
            _cached_at = time.monotonic()
        return {**DEFAULTS, **_cache}

def set_setting(key, value):
    with _lock:
        db("insert into settings values (%s, %s) on conflict (key) do update set value = excluded.value", (key, value))
        if _cache is not None:
            _cache[key] = value
