#!/usr/bin/env python3
"""bench/results/runs.csv の実行結果を分析し、条件ごとの比較表・グラフ・圧縮の損益分岐を出す。

使い方:
    python3 bench/compare.py

出力(bench/results/):
    comparison.csv / comparison.md    条件ごとの比較表
    breakeven.csv / breakeven.md      圧縮ごとの損益分岐(理論値と実測値)
    context_overlay.png               コンテキストの大きさと累計トークンの推移(条件を重ねる)

A0 は B0(圧縮しない)を兼ねる。削減率と損益分岐は A0 を基準にする。
同じ条件を複数回実行したときは平均を出し、最小〜最大を併記する。
"""
import csv
import sys
from collections import OrderedDict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bench"))
import analyze  # noqa: E402
import workload  # noqa: E402

RESULTS = ROOT / "bench" / "results"
ORDER = ["A0", "A1", "B1", "B2"]
LABELS = {"A0": "A0(標準 = B0)", "A1": "A1(固定部分を削減)", "B1": "B1(区切りで圧縮)", "B2": "B2(早めに自動圧縮)"}
COLORS = {"A0": "#257de0", "A1": "#f47230", "B1": "#00b894", "B2": "#f2a600"}  # 分類色の 1〜4 番(固定順)

# (列名, 表示名, 値の取り方)
METRICS = [
    ("api_calls", "APIの呼び出し回数", lambda t: t["api_calls"]),
    ("total_tokens", "合計トークン", lambda t: t["total_tokens"]),
    ("tokens_per_call", "1回あたり", lambda t: t["total_tokens"] / t["api_calls"] if t["api_calls"] else 0),
    ("first_turn_fixed", "ターン1の固定部分", lambda t: t["first_turn_fixed"]),
    ("fixed", "固定部分(累計)", lambda t: t["est_fixed"]),
    ("accumulated", "溜まる部分(累計)", lambda t: t["est_accumulated"]),
    ("thinking", "思考", lambda t: t[analyze.col("acc:thinking")]),
    ("write_edit", "Write/Editの本文", lambda t: t[analyze.col("acc:write_edit")]),
    ("summary", "要約の作成", lambda t: t["summary_total"]),
    ("max_context", "最大コンテキスト", lambda t: t["max_context"]),
    ("compactions", "圧縮の回数", lambda t: t["compactions"]),
    ("cost_usd", "参考料金(USD)", lambda t: t["cost_usd"] or 0.0),
    ("added_tests", "Claudeが追加したテスト", lambda t: t["added_tests"]),
    ("lines_changed", "変更した行数(追加+削除)", lambda t: t["lines_added"] + t["lines_deleted"]),
    ("tokens_per_line", "変更1行あたりのトークン",
     lambda t: t["total_tokens"] / (t["lines_added"] + t["lines_deleted"]) if t["lines_added"] + t["lines_deleted"] else 0),
]


def load_runs():
    runs = OrderedDict((c, []) for c in ORDER)
    with open(RESULTS / "runs.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            # raw_log は output/raw/ の中のファイル名(古い形式のパスでも、ファイル名だけを使う)
            path = ROOT / "output" / "raw" / Path(row["raw_log"]).name if row["raw_log"] else None
            if not path or not path.is_file():
                print("ログが見つからないので飛ばす: {} {}".format(row["run_id"], row["raw_log"]), file=sys.stderr)
                continue
            p = analyze.SessionParser().parse(path)
            row["parser"] = p
            row["totals"] = p.totals()
            work = workload.measure(path)
            if str(work["replay_tests_ran"]) != row["tests_ran"]:
                print("注意: {} の再生したテスト数 {} が runs.csv の {} と合わない".format(
                    row["run_id"], work["replay_tests_ran"], row["tests_ran"]), file=sys.stderr)
            row["work"] = work
            row["totals"].update(work)
            runs.setdefault(row["condition"], []).append(row)
    return OrderedDict((c, rs) for c, rs in runs.items() if rs)


def fmt_num(v, digits=0):
    if isinstance(v, float) and digits:
        return "{:,.{}f}".format(v, digits)
    return "{:,}".format(int(round(v)))


def summarize(runs):
    """条件ごとに平均・最小・最大をまとめる。"""
    rows = []
    base = None
    for cond, rs in runs.items():
        r = OrderedDict([("condition", cond), ("label", LABELS.get(cond, cond)), ("runs", len(rs))])
        for key, _, get in METRICS:
            vals = [float(get(x["totals"])) for x in rs]
            r[key] = sum(vals) / len(vals)
            r[key + "_min"] = min(vals)
            r[key + "_max"] = max(vals)
        r["base_tests"] = ", ".join("{}/{} 成功".format(x["work"]["base_tests_ran"] - x["work"]["base_tests_failed"],
                                                       x["work"]["base_tests_ran"]) for x in rs)
        r["tests"] = ", ".join("{}/{} 成功".format(int(x["tests_ran"]) - int(x["tests_failed"]), x["tests_ran"]) for x in rs)
        r["lines_detail"] = ", ".join("+{} −{}".format(x["work"]["lines_added"], x["work"]["lines_deleted"]) for x in rs)
        if cond == "A0":
            base = r
        rows.append(r)
    for r in rows:
        r["reduction_vs_A0"] = (1 - r["total_tokens"] / base["total_tokens"]) if base and base["total_tokens"] else None
        r["reduction_per_call_vs_A0"] = (1 - r["tokens_per_call"] / base["tokens_per_call"]) \
            if base and base["tokens_per_call"] else None
    return rows


def cell(r, key, digits=0):
    s = fmt_num(r[key], digits)
    if r["runs"] > 1 and r[key + "_min"] != r[key + "_max"]:
        s += "<br>({}〜{})".format(fmt_num(r[key + "_min"], digits), fmt_num(r[key + "_max"], digits))
    return s


def pct(v):
    """削減率。プラスは A0 より少ない、マイナスは A0 より多い。"""
    return "—" if v is None else "{:.1f}%".format(100 * v)


def write_comparison(rows):
    keys = (["condition", "runs", "base_tests"] + [k for k, _, _ in METRICS]
            + ["reduction_vs_A0", "reduction_per_call_vs_A0", "tests", "lines_detail"])
    with open(RESULTS / "comparison.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(keys)
        for r in rows:
            w.writerow([round(r[k], 6) if isinstance(r[k], float) else r[k] for k in keys])

    # 表は横に長いので、条件を列にして縦に並べる
    items = [("最初からあるテスト(成功の基準)", lambda r: r["base_tests"])]
    for key, name, _ in METRICS:
        items.append((name, lambda r, key=key: cell(r, key, 4 if key == "cost_usd" else 0)))
        if key == "total_tokens":
            items.append(("A0に対する削減率(合計)",
                          lambda r: "基準" if r["condition"] == "A0" else pct(r["reduction_vs_A0"])))
        if key == "tokens_per_call":
            items.append(("A0に対する削減率(1回あたり)",
                          lambda r: "基準" if r["condition"] == "A0" else pct(r["reduction_per_call_vs_A0"])))
        if key == "lines_changed":
            items.append(("(内訳)追加 / 削除", lambda r: r["lines_detail"]))
    items.append(("全テスト(Claudeが書いたものを含む)", lambda r: r["tests"]))
    lines = ["| 項目 | " + " | ".join(r["label"] for r in rows) + " |",
             "|---|" + "---:|" * len(rows)]
    for name, get in items:
        lines.append("| " + name + " | " + " | ".join(get(r) for r in rows) + " |")
    (RESULTS / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return "\n".join(lines)


def breakeven(runs):
    """B1・B2 の圧縮ごとに、損益分岐の理論値と実測値を出す。基準は A0 の1回目の実行。"""
    if "A0" not in runs:
        return []
    base = runs["A0"][0]["parser"].cumulative()
    out = []
    for cond in ("B1", "B2"):
        for run in runs.get(cond, []):
            p = run["parser"]
            cum = p.cumulative()
            for c in p.compactions:
                pre, post = c["pre_tokens"] or 0, c["post_tokens"] or 0
                k = c["after_turn"]
                theory = pre / (pre - post) if pre > post else None
                gap_before = (cum[k - 1] - base[k - 1]) if 0 < k <= min(len(cum), len(base)) else None
                measured, note = None, ""
                limit = min(len(cum), len(base))
                for n in range(1, limit - k + 1):
                    i = k + n - 1  # 圧縮後 n 回目の呼び出し(0始まりの添字)
                    if cum[i] < base[i]:
                        measured = n
                        break
                # 実測値2: A0 との差が、圧縮の直前の差まで戻った(要約の作成分を取り返した)回数
                recovered = None
                if gap_before is not None:
                    for n in range(1, limit - k + 1):
                        i = k + n - 1
                        if cum[i] - base[i] <= gap_before:
                            recovered = n
                            break
                if measured is None:
                    if len(cum) <= len(base):
                        note = "未達(この実行の呼び出しが終わった。圧縮後 {} 回)".format(len(cum) - k)
                    else:
                        note = "判定不能(A0 の呼び出し {} 回を超えた)".format(len(base))
                elif gap_before is not None and gap_before < 0:
                    note = "圧縮の前から A0 を下回っていた"
                out.append(OrderedDict([
                    ("condition", cond), ("run_id", run["run_id"]), ("index", c["index"]),
                    ("trigger", c["trigger"]), ("after_turn", k), ("step", c["step"]),
                    ("pre_tokens", pre), ("post_tokens", post),
                    ("summary_tokens", c["summary_total"] if c["summary_known"] else None),
                    ("theory_calls", theory), ("measured_calls", measured), ("recovered_calls", recovered),
                    ("gap_before_vs_A0", gap_before), ("note", note),
                ]))
    return out


def write_breakeven(rows):
    if not rows:
        return ""
    keys = list(rows[0].keys())
    with open(RESULTS / "breakeven.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()})
    head = ["条件", "#", "種類", "位置(呼び出し/指示)", "圧縮前", "圧縮後", "要約の作成",
            "理論値(回)", "実測値: A0を下回った(回)", "実測値: 圧縮直前の差に戻った(回)", "圧縮直前のA0との差", "備考"]
    lines = ["| " + " | ".join(head) + " |", "|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for r in rows:
        lines.append("| " + " | ".join([
            r["condition"], str(r["index"]), "手動" if r["trigger"] == "manual" else "自動",
            "{}回目の後 / 指示{}".format(r["after_turn"], r["step"]),
            fmt_num(r["pre_tokens"]), fmt_num(r["post_tokens"]),
            "不明" if r["summary_tokens"] is None else fmt_num(r["summary_tokens"]),
            "—" if r["theory_calls"] is None else "{:.2f}".format(r["theory_calls"]),
            "—" if r["measured_calls"] is None else str(r["measured_calls"]),
            "—" if r["recovered_calls"] is None else str(r["recovered_calls"]),
            "—" if r["gap_before_vs_A0"] is None else "{:+,}".format(int(r["gap_before_vs_A0"])),
            r["note"] or "",
        ]) + " |")
    (RESULTS / "breakeven.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return "\n".join(lines)


# ---- 料金の内訳 ------------------------------------------------------------
PRICE_LABELS = OrderedDict([("input_tokens", "入力(キャッシュなし)"), ("cache_write_5m", "キャッシュ書き込み(5分)"),
                            ("cache_write_1h", "キャッシュ書き込み(1時間)"),
                            ("cache_read_input_tokens", "キャッシュ読み込み"), ("output_tokens", "出力")])


def unit_prices(runs):
    """全実行の cost-state(累計の料金と累計のトークン)から、トークンの種類ごとの単価を回帰で求める。"""
    import numpy as np
    X, y = [], []
    for rs in runs.values():
        for run in rs:
            for snap in run["parser"].cost_snapshots:
                X.append([snap["usage"].get(k, 0) for k in analyze.PRICE_KEYS])
                y.append(snap["cost_usd"])
    X, y = np.array(X, dtype=float), np.array(y)
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    err = float(np.max(np.abs(X @ coef - y))) if len(y) else 0.0
    return dict(zip(analyze.PRICE_KEYS, coef.tolist())), err, len(y)


def call_cost(turn, prices):
    return {k: turn[k] * prices[k] for k in analyze.PRICE_KEYS}


def compaction_costs(parser, prices):
    """圧縮ごとの要約の作成の料金 = cost-state の区間の増加 − その区間の呼び出しの料金(圧縮前の大きさの比で分ける)。"""
    out = {}
    prev_cost, prev_turn, prev_comp = 0.0, 0, 0
    for snap in parser.cost_snapshots:
        calls = parser.turns[prev_turn:snap["after_turn"]]
        hidden = snap["cost_usd"] - prev_cost - sum(sum(call_cost(t, prices).values()) for t in calls)
        comps = parser.compactions[prev_comp:snap["compactions"]]
        tw = sum(max(1, c["pre_tokens"] or 0) for c in comps)
        for c in comps:
            out[c["index"]] = hidden * max(1, c["pre_tokens"] or 0) / tw
        prev_cost, prev_turn, prev_comp = snap["cost_usd"], snap["after_turn"], snap["compactions"]
    return out


def step_cost(parser, step, prices, from_turn=0):
    """指定した指示(ステップ)の呼び出しの料金を、トークンの種類ごとに合計する。"""
    tot = OrderedDict((k, 0.0) for k in analyze.PRICE_KEYS)
    n = 0
    for t in parser.turns[from_turn:]:
        if t["step"] == step:
            n += 1
            for k, v in call_cost(t, prices).items():
                tot[k] += v
    return tot, n


def cost_jumps(runs, prices):
    """B1・B2 の圧縮ごとに、圧縮の直後の料金の増え方を「要約の作成」「キャッシュの作り直し」などに分ける。"""
    if "A0" not in runs:
        return ""
    base = runs["A0"][0]["parser"]
    blocks = []
    for cond in ("B1", "B2"):
        for run in runs.get(cond, []):
            p = run["parser"]
            summ = compaction_costs(p, prices)
            for c in p.compactions:
                nxt = next((t for t in p.turns[c["after_turn"]:]), None)
                if nxt is None:
                    continue
                step = nxt["step"]
                b, nb = step_cost(p, step, prices, from_turn=c["after_turn"])
                a, na = step_cost(base, step, prices)
                if c["after_turn"] and p.turns[c["after_turn"] - 1]["step"] == step:
                    a_note = "(指示{}の途中で圧縮。A0 は指示{}全体)".format(step, step)
                else:
                    a_note = ""
                cw_b = b["cache_write_5m"] + b["cache_write_1h"]
                cw_a = a["cache_write_5m"] + a["cache_write_1h"]
                rest_b = sum(b.values()) - cw_b
                rest_a = sum(a.values()) - cw_a
                rows = [
                    ("要約の作成(圧縮そのもの)", summ.get(c["index"], 0.0), None),
                    ("指示{}: キャッシュ書き込み(作り直し)".format(step), cw_b, cw_a),
                    ("指示{}: キャッシュ読み込み".format(step), b["cache_read_input_tokens"], a["cache_read_input_tokens"]),
                    ("指示{}: 入力・出力".format(step), b["input_tokens"] + b["output_tokens"],
                     a["input_tokens"] + a["output_tokens"]),
                ]
                total_b = summ.get(c["index"], 0.0) + sum(b.values())
                lines = ["**{} 圧縮{}**({}、{}回目の呼び出しの後、圧縮前 {:,} → 圧縮後 {:,} トークン){}".format(
                    cond, c["index"], "手動" if c["trigger"] == "manual" else "自動", c["after_turn"],
                    c["pre_tokens"] or 0, c["post_tokens"] or 0, a_note), "",
                    "| 内訳 | {} | A0(同じ指示) | 差 |".format(cond), "|---|---:|---:|---:|"]
                for name, vb, va in rows:
                    lines.append("| {} | ${:.4f} | {} | {} |".format(
                        name, vb, "—" if va is None else "${:.4f}".format(va),
                        "${:+.4f}".format(vb - (va or 0.0))))
                lines.append("| 合計(圧縮〜指示{}の終わり、呼び出し {} 回 / A0 {} 回) | ${:.4f} | ${:.4f} | ${:+.4f} |".format(
                    step, nb, na, total_b, rest_a + cw_a, total_b - (rest_a + cw_a)))
                lines.append("")
                lines.append("※キャッシュ書き込みのうち、作り直しの分(A0 との差): ${:+.4f}。"
                             "キャッシュ書き込み以外(読み込み・入力・出力)の差: ${:+.4f}".format(cw_b - cw_a, rest_b - rest_a))
                blocks.append("\n".join(lines))
    text = "\n\n".join(blocks)
    (RESULTS / "cost_jumps.md").write_text(text + "\n", encoding="utf-8")
    return text


def prices_md(prices, err, n):
    lines = ["| トークンの種類 | 単価(100万トークンあたり、USD) |", "|---|---:|"]
    for k, name in PRICE_LABELS.items():
        lines.append("| {} | ${:.2f} |".format(name, prices[k] * 1e6))
    lines.append("")
    lines.append("ログの cost-state {} 件から回帰で求めた値(当てはめの最大誤差 ${:.6f})。料金は参考値。".format(n, err))
    text = "\n".join(lines)
    (RESULTS / "unit_prices.md").write_text(text + "\n", encoding="utf-8")
    return text


def plot(runs, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    analyze.setup_japanese_font(plt)
    fmt = analyze.token_formatter()
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 8.5), sharex=True)
    fig.suptitle("条件ごとのコンテキストの推移(同じ作業手順・{})".format("Sonnet"), fontsize=13, x=0.06, ha="left")
    max_x = 1
    for cond, rs in runs.items():
        for j, run in enumerate(rs):
            p = run["parser"]
            x = [t["turn"] for t in p.turns]
            if not x:
                continue
            max_x = max(max_x, x[-1])
            ctx = [t["context_tokens"] for t in p.turns]
            cum = p.cumulative()
            style = dict(color=COLORS.get(cond, "#888888"), linewidth=2 if j == 0 else 1,
                         linestyle="-" if j == 0 else "--", alpha=1 if j == 0 else 0.6)
            label = LABELS.get(cond, cond) if j == 0 else None
            ax1.plot(x, ctx, label=label, **style)
            ax2.plot(x, cum, label=label, **style)
            # 線の右端に条件名を直接書く(色だけに頼らない)
            if j == 0:
                ax2.annotate(cond, (x[-1], cum[-1]), xytext=(4, 0), textcoords="offset points",
                             fontsize=9, color="#333333", va="center")
                ax1.annotate(cond, (x[-1], ctx[-1]), xytext=(4, 0), textcoords="offset points",
                             fontsize=9, color="#333333", va="center")
            # 圧縮した位置に印(圧縮前の大きさの位置に ▼)
            for c in p.compactions:
                k = c["after_turn"]
                if 0 < k <= len(ctx):
                    ax1.plot([k + 0.5], [c["pre_tokens"] or ctx[k - 1]], marker="v", markersize=9,
                             color=COLORS.get(cond, "#888888"), markeredgecolor="white", markeredgewidth=1.5,
                             linestyle="none", zorder=5)
    ax1.set_ylabel("トークン / 呼び出し")
    ax1.set_title("1回の呼び出しで送ったコンテキストの大きさ(▼ = 圧縮した位置)", fontsize=11, loc="left",
                  color=analyze.TEXT_SECONDARY)
    ax2.set_ylabel("累計トークン")
    ax2.set_xlabel("APIの呼び出し回数")
    ax2.set_title("累計トークン(入力+出力+要約の作成)", fontsize=11, loc="left", color=analyze.TEXT_SECONDARY)
    for ax in (ax1, ax2):
        analyze.style_axes(ax, fmt)
        ax.set_xlim(1, max_x + max(2, max_x * 0.06))
    ax1.legend(frameon=False, fontsize=9, loc="upper left")
    fig.text(0.06, 0.005, "実線 = 各条件の1回目の実行、破線 = 2回目以降", fontsize=8, color=analyze.TEXT_SECONDARY)
    fig.tight_layout(rect=(0, 0.02, 1, 0.96))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main():
    runs = load_runs()
    if not runs:
        print("runs.csv に分析できる実行がありません", file=sys.stderr)
        return 1
    rows = summarize(runs)
    print("[比較表]")
    print(write_comparison(rows))
    be = breakeven(runs)
    if be:
        print()
        print("[圧縮の損益分岐] 理論値 = 圧縮前 ÷(圧縮前 − 圧縮後)、実測値 = 圧縮後に累計トークンが A0 を下回った呼び出しの回数")
        print(write_breakeven(be))
    prices, err, n = unit_prices(runs)
    print()
    print("[単価(ログから推定)]")
    print(prices_md(prices, err, n))
    jumps = cost_jumps(runs, prices)
    if jumps:
        print()
        print("[圧縮の直後の料金の内訳]")
        print(jumps)
    plot(runs, RESULTS / "context_overlay.png")
    print()
    print("出力: {}".format(RESULTS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
