#!/usr/bin/env python3
"""ログの Write/Edit を sample_repo の上で再生し、各実行の「作業量」と「最初からあるテストの成否」を測る。

run.py は作業用の一時フォルダを実行後に消すので、最後のコードはログから作り直す。
再生したコードで全テストを実行した件数が runs.csv の tests_ran と一致すれば、再生は正しいとみなす。

使い方:
    python3 bench/workload.py output/raw/<セッションID>.jsonl

測るもの:
    base_tests_*      sample_repo に最初からあるテスト(tests/ を元に戻して実行)の成否
    added_tests       Claude が追加したテストの数(最後のテスト一覧のうち、最初からあるもの以外)
    lines_added/deleted, files_changed   sample_repo からの変更量(git diff --no-index --numstat)
    replay_tests_ran  再生したコードで全テストを実行した件数(runs.csv の tests_ran との照合用)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BENCH = Path(__file__).resolve().parent
SAMPLE = BENCH / "sample_repo"
TEST_ARGS = ["-m", "unittest", "discover", "-s", "tests", "-t", "."]
EDIT_TOOLS = {"Write", "Edit", "MultiEdit"}


def _env():
    return {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}


def replay(jsonl, dest):
    """sample_repo を dest にコピーし、ログの Write/Edit を順に当てる。失敗した操作の数を返す。"""
    shutil.copytree(SAMPLE, dest, dirs_exist_ok=True)
    calls, ok_ids, cwd = [], set(), None
    seen = set()
    with open(jsonl, encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            cwd = cwd or d.get("cwd")
            msg = d.get("message") or {}
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for b in content:
                if not isinstance(b, dict):
                    continue
                if d.get("type") == "assistant" and b.get("type") == "tool_use" and b.get("name") in EDIT_TOOLS:
                    if b["id"] not in seen:
                        seen.add(b["id"])
                        calls.append(b)
                elif d.get("type") == "user" and b.get("type") == "tool_result" and not b.get("is_error"):
                    ok_ids.add(b.get("tool_use_id"))
    failures = 0
    for b in calls:
        if b["id"] not in ok_ids:
            continue  # 実行時にエラーになった操作は当てない
        inp = b.get("input") or {}
        rel = os.path.relpath(inp.get("file_path", ""), cwd) if cwd else inp.get("file_path", "")
        if rel.startswith("..") or rel == "CLAUDE.md":
            # 作業フォルダの外への書き込みと、CLAUDE.md の編集(条件ごとに中身が違う)は対象外
            continue
        path = Path(dest) / rel
        if b["name"] == "Write":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(inp.get("content", ""), encoding="utf-8")
            continue
        edits = inp.get("edits") if b["name"] == "MultiEdit" else [inp]
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            failures += 1
            continue
        for e in edits:
            old, new = e.get("old_string", ""), e.get("new_string", "")
            if old not in text:
                failures += 1
                continue
            text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
        path.write_text(text, encoding="utf-8")
    return failures


def run_tests(repo):
    r = subprocess.run([sys.executable] + TEST_ARGS, cwd=repo, capture_output=True, text=True,
                       timeout=300, env=_env())
    out = r.stdout + r.stderr
    m = re.search(r"Ran (\d+) tests?", out)
    ran = int(m.group(1)) if m else 0
    failed = 0
    m = re.search(r"FAILED \(([^)]*)\)", out)
    if m:
        failed = sum(int(n) for n in re.findall(r"=(\d+)", m.group(1)))
    return {"ok": r.returncode == 0 and ran > 0, "ran": ran, "failed": failed}


def test_ids(repo):
    code = ("import unittest,json\n"
            "def walk(s):\n"
            "    for t in s:\n"
            "        yield from walk(t) if isinstance(t, unittest.TestSuite) else [t.id()]\n"
            "print(json.dumps(sorted(walk(unittest.defaultTestLoader.discover('tests', top_level_dir='.')))))\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=repo, capture_output=True, text=True, timeout=120, env=_env())
    try:
        return set(json.loads(r.stdout))
    except ValueError:
        return set()


def diff_stat(a, b):
    r = subprocess.run(["git", "diff", "--no-index", "--numstat", str(a), str(b)],
                       capture_output=True, text=True)
    added = deleted = files = 0
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or "__pycache__" in parts[2] or parts[2].endswith("CLAUDE.md"):
            continue
        if parts[0].isdigit():
            added += int(parts[0])
            deleted += int(parts[1])
        files += 1
    return added, deleted, files


def measure(jsonl):
    tmp = Path(tempfile.mkdtemp(prefix="tokbench-replay-"))
    try:
        final = tmp / "final"
        failures = replay(jsonl, final)
        full = run_tests(final)
        # 最初からあるテスト: 再生したコードに、元の tests/ を戻して実行する
        base_dir = tmp / "base"
        shutil.copytree(final, base_dir, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.rmtree(base_dir / "tests")
        shutil.copytree(SAMPLE / "tests", base_dir / "tests")
        base = run_tests(base_dir)
        orig_ids, final_ids = test_ids(SAMPLE), test_ids(final)
        clean = tmp / "clean"
        shutil.copytree(final, clean, ignore=shutil.ignore_patterns("__pycache__"))
        added, deleted, files = diff_stat(SAMPLE, clean)
        return {
            "replay_failures": failures,
            "replay_tests_ran": full["ran"], "replay_tests_ok": full["ok"],
            "base_tests_ok": base["ok"], "base_tests_ran": base["ran"], "base_tests_failed": base["failed"],
            "base_tests_kept": len(orig_ids & final_ids),
            "added_tests": len(final_ids - orig_ids),
            "lines_added": added, "lines_deleted": deleted, "files_changed": files,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    for p in sys.argv[1:]:
        print(p, json.dumps(measure(p), ensure_ascii=False))
