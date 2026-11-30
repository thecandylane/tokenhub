"""Self-check for backfill --gaps: a request the live hub saw is skipped, one it missed is imported. Run: python3 test_backfill.py"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile

d = tempfile.mkdtemp()
db = os.path.join(d, "usage.db")


def line(rid, ts, out):
    u = {"input_tokens": 2, "output_tokens": out, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5}
    return json.dumps({"requestId": rid, "timestamp": ts, "sessionId": "s1", "message": {"model": "claude-opus-5-5", "usage": u}})


with open(os.path.join(d, "a.jsonl"), "w") as f:
    f.write("\n".join([line("old", "2026-01-01T00:00:00Z", 1), line("seen", "2026-01-03T00:00:00Z", 7),
                       line("missed", "2026-01-04T00:00:00Z", 9)]) + "\n")
env = {**os.environ, "TOKENHUB_DB": db, "TOKENHUB_CLAUDE_LOGS": os.path.join(d, "*.jsonl"), "HOME": d}
import hub  # noqa: E402

hub.DB = db
hub.init_db()
with sqlite3.connect(db) as c:  # the live hub logged "seen" (same session and token counts) on day 2 and 3
    c.execute("INSERT INTO usage(ts,source,model,status,stream,input,output,cache_read,cache_write,reasoning,client,session,path,ms) "
              "VALUES('2026-01-02 00:00:00','anthropic','m',200,1,1,1,1,1,0,'claude-cli/1','s0','/v1/messages',1)")
    c.execute("INSERT INTO usage(ts,source,model,status,stream,input,output,cache_read,cache_write,reasoning,client,session,path,ms) "
              "VALUES('2026-01-03 00:00:01','anthropic','m',200,1,2,7,100,5,0,'claude-cli/1','s1','/v1/messages',1)")


def run(*a):
    subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backfill.py"), *a], env=env, check=True,
                   stdout=subprocess.DEVNULL)
    with sqlite3.connect(db) as c:
        return sorted(r[0] for r in c.execute("SELECT path FROM usage WHERE client='backfill'"))


assert run() == ["/backfill/old"], "without --gaps only rows before the first live row"
assert run("--gaps") == ["/backfill/missed", "/backfill/old"], "--gaps adds the missed request, not the one the hub saw"
assert run("--gaps") == ["/backfill/missed", "/backfill/old"], "rerun adds nothing"
print("ok")
