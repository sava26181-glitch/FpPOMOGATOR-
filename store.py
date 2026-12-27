import os
import psycopg

DEFAULTS = {"ai": "1", "greeting": "0", "orders": "1", "review": "1", "login": "1", "knowledge": "", "prompt": "", "raise": "0", "raise_nodes": "", "report": "0", "blacklist": ""}

def db(sql, args=()):
    # prepare_threshold=None: совместимо с любым пулером Supabase
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=15, prepare_threshold=None) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else None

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
    return {**DEFAULTS, **dict(db("select key, value from settings"))}

def set_setting(key, value):
    db("insert into settings values (%s, %s) on conflict (key) do update set value = excluded.value", (key, value))
