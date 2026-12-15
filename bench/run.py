#!/usr/bin/env python3
"""ベンチマークの作業手順(tasks.yaml)を、条件(conditions.yaml)ごとに claude -p で順に実行する。

使い方:
    python3 bench/run.py A0                 # 条件 A0 を1回実行
    python3 bench/run.py B2 --repeat 2      # 条件 B2 を2回実行
    python3 bench/run.py A1 --dry-run       # 実行するコマンドを表示するだけ

1回の実行の流れ:
    1. bench/sample_repo/ を一時フォルダにコピーし、条件の CLAUDE.md を置く
    2. tasks.yaml のステップを claude -p で順に実行する(2ステップ目以降は --resume)
    3. 条件が compact_at_breaks なら、compact_after のステップの後で /compact を実行する
    4. 最後に sample_repo のテストを実行する(claude ではなくこのスクリプトが実行する)
    5. ログを output/raw/ にコピーし、bench/results/runs.csv に1行追記する

親の Claude Code から引き継いだ CLAUDE* の環境変数は外してから実行する(条件が混ざらないように)。
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench"
sys.path.insert(0, str(ROOT))
import analyze  # noqa: E402

RUNS_CSV = BENCH / "results" / "runs.csv"
RAW_DIR = ROOT / "output" / "raw"
RUN_LOG_DIR = ROOT / "output" / "bench"
RUNS_FIELDS = ["run_id", "condition", "session_id", "started_at", "finished_at", "duration_s",
               "steps", "steps_failed", "compacts_requested", "tests_ok", "tests_ran", "tests_failed",
               "model", "effort", "env", "args", "raw_log"]
TEST_CMD = ["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
STEP_TIMEOUT = 1800


def load_condition(name, path):
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    if name not in cfg["conditions"]:
        raise SystemExit("条件 {} は {} にありません".format(name, path))
    cond = dict(cfg["defaults"])
    cond.update(cfg["conditions"][name] or {})
    cond["name"] = name
    for k, v in (cond.get("env") or {}).items():
        if str(v).upper() == "TBD":
            raise SystemExit("条件 {} の環境変数 {} が未設定(TBD)です。conditions.yaml を更新してください".format(name, k))
    return cond


def clean_env(extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
    env.update({k: str(v) for k, v in (extra or {}).items()})
    return env


def claude_cmd(cond, prompt, session_id, first):
    cmd = ["claude", "-p", prompt, "--model", cond["model"], "--effort", cond["effort"],
           "--output-format", "json", "--max-turns", str(cond["max_turns"]),
           "--permission-mode", cond["permission_mode"],
           "--allowedTools", ",".join(cond["allowed_tools"])]
    cmd += ["--session-id", session_id] if first else ["--resume", session_id]
    cmd += [str(a) for a in cond.get("args") or []]
    return cmd


def run_claude(cmd, cwd, env, log):
    t0 = time.time()
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=STEP_TIMEOUT)
    rec = {"cmd": cmd[:3] + ["..."], "exit": r.returncode, "seconds": round(time.time() - t0, 1)}
    try:
        d = json.loads(r.stdout)
        rec.update({k: d.get(k) for k in ("is_error", "subtype", "num_turns", "total_cost_usd", "session_id")})
        rec["result"] = (d.get("result") or "")[:500]
    except ValueError:
        rec["is_error"] = True
        rec["stdout"] = r.stdout[-1000:]
    if r.stderr.strip():
        rec["stderr"] = r.stderr[-1000:]
    log.write(json.dumps(rec, ensure_ascii=False) + "\n")
    log.flush()
    return rec


def run_tests(work):
    r = subprocess.run(TEST_CMD, cwd=work, capture_output=True, text=True, timeout=300,
                       env=clean_env({}))
    out = r.stdout + r.stderr
    m = re.search(r"Ran (\d+) tests?", out)
    ran = int(m.group(1)) if m else 0
    failed = 0
    m = re.search(r"FAILED \(([^)]*)\)", out)
    if m:
        failed = sum(int(n) for n in re.findall(r"=(\d+)", m.group(1)))
    return r.returncode == 0 and ran > 0, ran, failed, out


def find_log(session_id):
    hits = sorted((Path.home() / ".claude" / "projects").glob("*/{}.jsonl".format(session_id)))
    return hits[0] if hits else None


def append_run(row):
    RUNS_CSV.parent.mkdir(parents=True, exist_ok=True)
    new = not RUNS_CSV.exists()
    with open(RUNS_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RUNS_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def run_once(cond, tasks, keep_work=False, dry_run=False):
    started = dt.datetime.now()
    run_id = "{}_{}".format(cond["name"], started.strftime("%Y%m%d-%H%M%S"))
    session_id = str(uuid.uuid4())
    env = clean_env(cond.get("env"))
    work = Path(tempfile.mkdtemp(prefix="tokbench-{}-".format(cond["name"])))
    shutil.copytree(BENCH / "sample_repo", work, dirs_exist_ok=True)
    shutil.copy(BENCH / cond["claude_md"], work / "CLAUDE.md")
    RUN_LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = RUN_LOG_DIR / "{}.steps.jsonl".format(run_id)
    print("[{}] session {}  work {}".format(run_id, session_id, work), flush=True)

    failed = compacts = 0
    steps = tasks["steps"]
    with open(log_path, "w", encoding="utf-8") as log:
        for i, step in enumerate(steps):
            cmd = claude_cmd(cond, step["prompt"], session_id, first=(i == 0))
            if dry_run:
                print("  ", " ".join(cmd))
                continue
            rec = run_claude(cmd, work, env, log)
            ok = not rec.get("is_error") and rec["exit"] == 0
            failed += 0 if ok else 1
            print("  step {:>2}: {}  {:>5.0f}s  turns={}  cost=${}".format(
                step["id"], "ok " if ok else "NG ", rec["seconds"], rec.get("num_turns"),
                rec.get("total_cost_usd")), flush=True)
            if cond.get("compact_at_breaks") and step.get("compact_after"):
                cmd = claude_cmd(cond, "/compact", session_id, first=False)
                rec = run_claude(cmd, work, env, log)
                compacts += 1
                print("  /compact : {}  {:>5.0f}s".format(
                    "ok " if not rec.get("is_error") and rec["exit"] == 0 else "NG ", rec["seconds"]), flush=True)
    if dry_run:
        shutil.rmtree(work, ignore_errors=True)
        return None

    tests_ok, ran, tfailed, out = run_tests(work)
    (RUN_LOG_DIR / "{}.tests.txt".format(run_id)).write_text(out, encoding="utf-8")
    print("  tests: {}  ran={} failed={}".format("OK" if tests_ok else "FAILED", ran, tfailed), flush=True)

    src = find_log(session_id)
    raw = analyze.copy_raw(src, RAW_DIR) if src else None
    finished = dt.datetime.now()
    row = {
        "run_id": run_id, "condition": cond["name"], "session_id": session_id,
        "started_at": started.isoformat(timespec="seconds"), "finished_at": finished.isoformat(timespec="seconds"),
        "duration_s": round((finished - started).total_seconds()),
        "steps": len(steps), "steps_failed": failed, "compacts_requested": compacts,
        "tests_ok": tests_ok, "tests_ran": ran, "tests_failed": tfailed,
        "model": cond["model"], "effort": cond["effort"],
        "env": json.dumps(cond.get("env") or {}, ensure_ascii=False),
        "args": " ".join(str(a) for a in cond.get("args") or []),
        "raw_log": raw.name if raw else "",  # output/raw/ の中のファイル名だけを記録する
    }
    append_run(row)
    if not keep_work:
        shutil.rmtree(work, ignore_errors=True)
    print("  log: {}".format(row["raw_log"] or "見つからない"), flush=True)
    return row


def main(argv=None):
    ap = argparse.ArgumentParser(description="claude -p でベンチマークの作業手順を実行する")
    ap.add_argument("condition", help="conditions.yaml の条件名(A0, A1, B1, B2)")
    ap.add_argument("--repeat", type=int, default=1, help="実行回数(既定: 1)")
    ap.add_argument("--tasks", type=Path, default=BENCH / "tasks.yaml")
    ap.add_argument("--conditions", type=Path, default=BENCH / "conditions.yaml")
    ap.add_argument("--keep-work", action="store_true", help="作業用の一時フォルダを消さない")
    ap.add_argument("--dry-run", action="store_true", help="コマンドを表示するだけで実行しない")
    args = ap.parse_args(argv)

    cond = load_condition(args.condition, args.conditions)
    tasks = yaml.safe_load(args.tasks.read_text(encoding="utf-8"))
    for _ in range(args.repeat):
        run_once(cond, tasks, keep_work=args.keep_work, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
