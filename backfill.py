"""Import past usage into the tokenhub DB from local session logs:
Claude Code (~/.claude/projects/**/*.jsonl), omp and pi (~/.omp|~/.pi/agent/sessions), Codex (~/.codex/sessions)
and Grok Build (~/.grok/sessions/*/usage.json).

Claude: one row per unique requestId (resumed sessions replay old lines, so raw sums overcount).
Nothing newer than the first live hub row is imported, so live traffic is never counted twice.
Safe to rerun: rows already imported are skipped; --rebuild deletes all imported rows first (use after pricing or logic changes).
--gaps also fills requests the live hub missed after it started (it was down, or a session bypassed it); see main().
Usage: python3 backfill.py [--dry-run] [--rebuild] [--gaps]
Another machine's Claude logs: TOKENHUB_CLAUDE_LOGS='/path/copy/**/*.jsonl' python3 backfill.py --gaps"""
import datetime
import glob
import json
import os
import sqlite3
import sys

import hub
from prices import estimate

LOGS = os.path.expanduser(os.environ.get("TOKENHUB_CLAUDE_LOGS", "~/.claude/projects/**/*.jsonl"))  # override: another machine's copied logs
OMP = [os.path.expanduser(f"~/.{n}/agent/sessions/**/*.jsonl") for n in ("omp", "pi")]  # pi and its omp fork share a format
CODEX = os.path.expanduser("~/.codex/sessions/**/rollout-*.jsonl")
GROK = os.path.expanduser("~/.grok/sessions/*/*/usage.json")


def collect():
    last = {}  # requestId -> (ts, model, usage, session); the last line wins, usage grows while streaming
    for f in glob.glob(LOGS, recursive=True):
        for line in open(f, errors="replace"):
            if '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            m = d.get("message")
            if not isinstance(m, dict) or not isinstance(m.get("usage"), dict) or m.get("model") == "<synthetic>":
                continue
            k = d.get("requestId") or m.get("id")
            if k and d.get("timestamp"):
                last[k] = (d["timestamp"], m.get("model"), m["usage"], d.get("sessionId"))
    return last


def num_of(d, k):
    return d[k] if isinstance(d.get(k), (int, float)) else 0


def ts_of(s):
    return s[:19].replace("T", " ")


def omp_rows():
    """(key, ts, source, model, session, in, out, cache_read, cache_write, reasoning, cost)"""
    for f in [x for pat in OMP for x in glob.glob(pat, recursive=True)]:
        for line in open(f, errors="replace"):
            if '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            m = d.get("message")
            u = m.get("usage") if isinstance(m, dict) else None
            if isinstance(u, dict) and d.get("id") and d.get("timestamp"):
                cost = (u.get("cost") or {}).get("total")
                yield (f"omp/{d['id']}", ts_of(d["timestamp"]), m.get("provider") or "omp", m.get("model"), os.path.basename(f),
                       u.get("input") or 0, u.get("output") or 0, u.get("cacheRead") or 0, u.get("cacheWrite") or 0,
                       u.get("reasoningTokens") or 0, cost)


def codex_rows():
    """Per-request deltas from Codex's cumulative token_count events; replayed (forked) events are skipped by (ts, totals)."""
    seen = set()
    for f in sorted(glob.glob(CODEX, recursive=True)):
        model, session, prev = None, None, {}
        for line in open(f, errors="replace"):
            if '"token_count"' not in line and '"session_meta"' not in line and '"turn_context"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
            if d.get("type") == "session_meta":
                session = p.get("id")
            elif d.get("type") == "turn_context":
                model = p.get("model") or model
            elif d.get("type") == "event_msg" and p.get("type") == "token_count":
                tot = (p.get("info") or {}).get("total_token_usage")
                if not isinstance(tot, dict) or not d.get("timestamp"):
                    continue
                keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")
                delta = {x: (tot.get(x) or 0) - (prev.get(x) or 0) for x in keys}
                if any(v < 0 for v in delta.values()):  # counter reset after a compaction
                    delta = {x: tot.get(x) or 0 for x in keys}
                prev = tot
                ident = (d["timestamp"], tot.get("total_tokens"), tot.get("input_tokens"))
                if ident in seen or not any(delta.values()):
                    continue
                seen.add(ident)
                cr, cw = delta["cached_input_tokens"], delta["cache_write_input_tokens"]  # OpenAI-style input includes cached reads
                yield (f"codex/{session}/{d.get('ordinal') or d['timestamp']}", ts_of(d["timestamp"]), "chatgpt", model, session,
                       max(delta["input_tokens"] - cr - cw, 0), delta["output_tokens"], cr, cw, delta["reasoning_output_tokens"], None)


def grok_rows():
    for f in glob.glob(GROK):
        try:
            d = json.load(open(f))
        except ValueError:
            continue
        for t in d.get("turns") or []:
            for model, u in (t.get("modelUsage") or {}).items():
                cr = u.get("cachedReadTokens") or 0  # Grok inputTokens includes cached reads
                ticks = u.get("costUsdTicks")
                yield (f"grok/{d.get('sessionId')}/{t.get('turnNumber')}/{model}", ts_of(t.get("endedAt") or d["updatedAt"]), "grok",
                       model, d.get("sessionId"), max((u.get("inputTokens") or 0) - cr, 0), u.get("outputTokens") or 0, cr,
                       u.get("cacheCreationTokens") or 0, u.get("reasoningTokens") or 0, ticks / 1e10 if ticks else None)


def main():
    last = collect()
    hub.init_db()
    with sqlite3.connect(hub.DB, timeout=10) as c:
        if "--rebuild" in sys.argv and "--dry-run" not in sys.argv:
            print("rebuild: deleted", c.execute("DELETE FROM usage WHERE client='backfill'").rowcount, "imported rows")
        have = {r[0] for r in c.execute("SELECT path FROM usage WHERE client='backfill'")}
        live = c.execute("SELECT MIN(ts) FROM usage WHERE client!='backfill'").fetchone()[0] or "9999"
        rows = []
        # --gaps: also import Claude requests newer than the first live row when the hub missed them (it was down, or a
        # session started while it was down and never went through it). A live row in the same session with the same four
        # token counts is the same request, so it is skipped; each live row matches at most one logged request.
        gaps = "--gaps" in sys.argv
        settled = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        seen_live = {}
        if gaps:
            for r in c.execute("SELECT session, input, output, cache_read, cache_write FROM usage "
                               "WHERE client!='backfill' AND source='anthropic'"):
                seen_live[r] = seen_live.get(r, 0) + 1
        for k, (ts, model, u, sess) in last.items():
            if f"/backfill/{k}" in have:
                continue
            if ts_of(ts) >= live:
                if not gaps or ts_of(ts) > settled:  # a request still streaming has partial counts and would not match its live row
                    continue
                key = (sess, *(u.get(x) if isinstance(u.get(x), (int, float)) else 0 for x in
                               ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
                if seen_live.get(key):
                    seen_live[key] -= 1
                    continue
            num = lambda key: u[key] if isinstance(u.get(key), (int, float)) else 0
            cd = u.get("output_tokens_details") or {}
            cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
            w1 = min(num_of(cc, "ephemeral_1h_input_tokens"), num("cache_creation_input_tokens"))  # no breakdown means 5m
            est = estimate(model, num("input_tokens"), num("output_tokens"), num("cache_read_input_tokens"),
                           num("cache_creation_input_tokens") - w1, w1)
            rows.append((ts_of(ts), "anthropic", model, 200, 1, num("input_tokens"), num("output_tokens"),
                         num("cache_read_input_tokens"), num("cache_creation_input_tokens"),
                         cd.get("thinking_tokens") or 0, None, "backfill", sess, f"/backfill/{k}", 0, est))
        for k, ts, src, model, sess, i, o, cr, cw, rs, cost in [*omp_rows(), *codex_rows(), *grok_rows()]:
            if f"/backfill/{k}" not in have and ts < live:
                rows.append((ts, src, model, 200, 1, i, o, cr, cw, rs, cost, "backfill", sess, f"/backfill/{k}", 0, None))
        by = {}
        for r in rows:
            b = by.setdefault(r[1], [0, 0, 0, 0, 0])
            b[0] += 1
            for j, i in enumerate((5, 6, 7, 8), 1):
                b[j] += r[i]
        for src, b in sorted(by.items()):
            print(f"{src}: {b[0]:,} new rows; in {b[1]:,} out {b[2]:,} cache_read {b[3]:,} cache_write {b[4]:,}")
        print(f"({len(have)} rows already imported)")
        if "--dry-run" not in sys.argv:
            c.executemany("INSERT INTO usage(ts,source,model,status,stream,input,output,cache_read,cache_write,reasoning,"
                          "cost_usd,client,session,path,ms,est_usd) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            print("imported")


if __name__ == "__main__":
    main()
