#!/usr/bin/env python3
"""Claude Code の会話ログ(JSONL)からトークン消費を分析する。

使い方:
    python analyze.py <JSONLのパス> [--out-dir DIR] [--no-subagents] [--no-raw]

出力:
    <out-dir>/<セッションID>_turns.csv        ターン(APIリクエスト)ごとのトークン量と推定内訳
    <out-dir>/<セッションID>_compactions.csv  圧縮ごとの前後の大きさと、要約の作成に使ったトークン
    <out-dir>/<セッションID>_context.png      コンテキストの大きさの推移と内訳
    <out-dir>/raw/<セッションID>.jsonl         元のログのコピー(後から集計し直すため)
    標準出力                                   原因の内訳・圧縮・サブエージェント・スキップした行の件数

ログ形式の詳細は docs/log_format.md、スプリント2の設計は docs/sprint2_design.md を参照。
"""
import argparse
import csv
import json
import shutil
import sys
import unicodedata
from collections import Counter, OrderedDict
from pathlib import Path

# ---- 分類 -------------------------------------------------------------------
# 細かい分類。fixed: = 毎ターン必ず送られる固定部分(最初の呼び出しの時点ですでにあるもの)、
# acc: = ターンごとに溜まっていく部分(作業の途中で足されたもの)
KEYS = OrderedDict([
    ("fixed:system_prompt", "システムプロンプト"),
    ("fixed:builtin_tools", "組み込みツールの定義"),
    ("fixed:mcp_tools", "MCPツールの定義"),
    ("fixed:attachment", "最初に付く添付(CLAUDE.md・スキル一覧・環境情報など)"),
    ("acc:attachment", "途中で付く添付(ツール一覧の差分・CLAUDE.mdの再添付など)"),
    ("acc:write_edit", "Write/Editの本文"),
    ("acc:tool_input", "その他のツール呼び出しの引数"),
    ("acc:thinking", "思考"),
    ("acc:conversation", "会話"),
    ("acc:file_read", "ファイル読み込み"),
    ("acc:command_output", "コマンド出力"),
    ("acc:tool_result", "その他ツールの結果(Agent/Web/Edit等)"),
    ("acc:meta", "その他のメタ情報"),
])
GROUPS = OrderedDict([("fixed", "固定部分"), ("accumulated", "溜まる部分")])

# スプリント1の4分類(比較のために残す)
CATEGORIES = OrderedDict([
    ("file_read", "ファイル読み込み"),
    ("command_output", "コマンド出力"),
    ("conversation", "会話"),
    ("other", "その他"),
])
SPRINT1_OF = {"acc:file_read": "file_read", "acc:command_output": "command_output",
              "acc:conversation": "conversation"}

# グラフの色分け(8色まで)。(名前, 表示名, 含める細かい分類, 色)
PLOT_GROUPS = [
    ("file_read", "ファイル読み込み", ["acc:file_read"], "#257de0"),
    ("command_output", "コマンド出力", ["acc:command_output"], "#f47230"),
    ("conversation", "会話", ["acc:conversation"], "#00b894"),
    ("system_tools", "システムプロンプト・ツール定義",
     ["fixed:system_prompt", "fixed:builtin_tools", "fixed:mcp_tools"], "#f2a600"),
    ("attachment", "添付(CLAUDE.md・スキル一覧・ツール一覧の差分など)", ["fixed:attachment", "acc:attachment"], "#ee7fac"),
    ("tool_input", "ツール呼び出しの引数(Write/Edit等)", ["acc:write_edit", "acc:tool_input"], "#008a17"),
    ("thinking", "思考", ["acc:thinking"], "#6a4ce2"),
    ("tool_result", "その他ツールの結果・メタ情報", ["acc:tool_result", "acc:meta"], "#ec4647"),
]

FILE_READ_TOOLS = {"Read", "NotebookRead"}
COMMAND_TOOLS = {"Bash", "BashOutput", "PowerShell"}
WRITE_EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
FILE_ATTACHMENTS = {"file", "edited_text_file"}  # ファイル内容を差し込む添付
IMAGE_TOKENS = 1500  # 画像1枚あたりの概算トークン数
USAGE_KEYS = ["input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"]
COST_STATE_KEYS = {"inputTokens": "input_tokens", "cacheCreationInputTokens": "cache_creation_input_tokens",
                   "cacheReadInputTokens": "cache_read_input_tokens", "outputTokens": "output_tokens"}
# 料金の計算用: キャッシュ書き込みは保持時間(5分/1時間)で単価が違うので分けて持つ
PRICE_KEYS = ["input_tokens", "cache_write_5m", "cache_write_1h", "cache_read_input_tokens", "output_tokens"]
COST_STATE_PRICE_KEYS = {"inputTokens": "input_tokens", "cacheCreationEphemeral5mInputTokens": "cache_write_5m",
                         "cacheCreationEphemeral1hInputTokens": "cache_write_1h",
                         "cacheReadInputTokens": "cache_read_input_tokens", "outputTokens": "output_tokens"}


def estimate_tokens(text):
    """文字種からおおまかなトークン数を出す(比率を取るためだけに使う)。

    ASCII は約4文字で1トークン、日本語などは約1文字で1トークンとみなす。
    """
    if not text:
        return 0.0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return ascii_chars / 4 + (len(text) - ascii_chars)


def json_tokens(obj):
    return estimate_tokens(json.dumps(obj, ensure_ascii=False))


def block_weight(content):
    """tool_result の content(文字列 or ブロック配列)の重みを返す。"""
    if isinstance(content, str):
        return estimate_tokens(content)
    if isinstance(content, list):
        total = 0.0
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                total += estimate_tokens(b.get("text", ""))
            elif b.get("type") == "image":
                total += IMAGE_TOKENS
            else:
                total += json_tokens(b)
        return total
    return 0.0


def tool_result_key(tool_name):
    if tool_name in FILE_READ_TOOLS:
        return "acc:file_read"
    if tool_name in COMMAND_TOOLS:
        return "acc:command_output"
    return "acc:tool_result"


def col(key):
    """細かい分類の CSV 列名。例: "acc:file_read" -> "est_acc_file_read"(スプリント1の列名と重ならない)"""
    return "est_" + key.replace(":", "_")


def group_of(key):
    return "fixed" if key.startswith("fixed:") else "accumulated"


def is_command_record(text):
    """/compact などのローカルコマンドの記録か(ユーザーの指示ではない)。"""
    t = text.lstrip()
    return t.startswith("<command-") or t.startswith("<local-command")


class SessionParser:
    """1つの JSONL を読み、APIリクエストごとのトークン量と推定内訳を作る。"""

    def __init__(self):
        self.turns = []              # APIリクエストごとの dict
        self.compactions = []        # 圧縮ごとの dict
        self.skipped = Counter()     # スキップ理由 -> 件数
        self.ignored_types = Counter()
        self.lines = 0
        # 内訳の推定に使う状態(docs/sprint2_design.md の6章を参照)
        self.items = Counter()       # 今のコンテキストの中身の推定トークン数(細かい分類別。合計 = 実測値)
        self.pending = Counter()     # 前回の呼び出しの後に足された中身の重み(文字数からの見積もり)
        self.shape_in_context = Counter()  # すでに items に入れたシステムプロンプト・ツール定義の重み
        self.calls_since_reset = 0   # セッション開始(または圧縮)の後の API 呼び出しの回数
        self.tool_names = {}         # tool_use_id -> ツール名
        self.shapes = {}             # shapeHash -> Counter(システムプロンプト・ツール定義の重み)
        self.current_shape = Counter()
        self.seen_requests = set()
        self.req_thinking = {}       # requestId -> thinking_tokens
        self.prompt_index = 0
        self.step = 0                # ユーザーの指示の通し番号(-p では promptIndex が増えないため自前で数える)
        self.cost_usd = None         # 最後の cost-state のセッション合計(参考料金)
        self.cost_models = set()
        # 要約の作成に使ったトークンを cost-state の差分から求めるための状態
        self._last_cost = Counter()
        self._interval_usage = Counter()
        self._interval_compactions = []
        self.hidden_unattributed = Counter()  # 圧縮のない区間で出た、ログにない呼び出しのトークン
        self.cost_snapshots = []     # cost-state ごとの {after_turn, cost_usd, usage(PRICE_KEYS)}

    # ---- 行の種類ごとの処理 -------------------------------------------
    def handle_api_request_shape(self, d):
        shape = d["shape"]
        w = Counter()
        if isinstance(shape, dict):
            w["fixed:system_prompt"] += json_tokens(shape.get("system") or [])
            for t in shape.get("tools") or []:
                name = str(t.get("name", "")) if isinstance(t, dict) else ""
                key = "fixed:mcp_tools" if name.startswith("mcp__") else "fixed:builtin_tools"
                w[key] += json_tokens(t)
        else:
            w["fixed:system_prompt"] += json_tokens(shape)
        self.shapes[d["shapeHash"]] = w

    def handle_api_request(self, d):
        h = d.get("shapeHash")
        if h in self.shapes:
            self.current_shape = self.shapes[h]
            self._sync_shape()

    def _sync_shape(self):
        """システムプロンプト・ツール定義が増えた分を、次の呼び出しで足される中身に入れる。"""
        for k, v in self.current_shape.items():
            diff = v - self.shape_in_context[k]
            if diff > 0:
                self.pending[k] += diff
        self.shape_in_context = Counter(self.current_shape)

    def handle_user(self, d):
        msg = d["message"]
        content = msg["content"]
        pos = d.get("turnPosition") or {}
        if isinstance(pos, dict) and isinstance(pos.get("promptIndex"), int):
            self.prompt_index = pos["promptIndex"]
        elif (d.get("origin") or {}).get("kind") == "human":
            self.prompt_index += 1

        meta = bool(d.get("isMeta"))
        summary = bool(d.get("isCompactSummary"))
        if isinstance(content, str):
            if is_command_record(content):
                self.pending["acc:meta"] += estimate_tokens(content)
                return
            if pos and not summary and not meta:
                self.step += 1
            self.pending["acc:meta" if meta else "acc:conversation"] += estimate_tokens(content)
            return
        if not isinstance(content, list):
            raise ValueError("user の message.content が文字列でも配列でもない")
        has_text = False
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                name = self.tool_names.get(b.get("tool_use_id"), "?")
                self.pending[tool_result_key(name)] += block_weight(b.get("content"))
            elif b.get("type") == "text":
                has_text = True
                self.pending["acc:meta" if meta else "acc:conversation"] += estimate_tokens(b.get("text", ""))
            else:
                self.pending["acc:meta"] += block_weight([b])
        if has_text and pos and not summary and not meta:
            self.step += 1

    def handle_attachment(self, d):
        # モデルに送られるのは rendered を持つ添付だけ(prompt_snapshot などは送られない)
        kind = (d.get("attachment") or {}).get("type")
        if kind in FILE_ATTACHMENTS:
            key = "acc:file_read"
        elif self.calls_since_reset == 0:
            key = "fixed:attachment"   # 最初の呼び出しの前に付いた添付(CLAUDE.md・スキル一覧・環境情報など)
        else:
            key = "acc:attachment"     # 作業の途中で付いた添付(ツール一覧の差分・CLAUDE.md の再添付など)
        rendered = d.get("rendered")
        if isinstance(rendered, list):
            for r in rendered:
                if isinstance(r, dict) and isinstance(r.get("content"), str):
                    self.pending[key] += estimate_tokens(r["content"])

    def handle_assistant(self, d):
        msg = d["message"]
        usage = msg["usage"]
        if msg.get("model") == "<synthetic>":
            # Claude Code が作ったメッセージ(エラー表示など)。API は呼ばれていない
            self.skipped["API を呼んでいない assistant 行(<synthetic>)"] += 1
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text":
                    self.pending["acc:meta"] += estimate_tokens(b.get("text", ""))
            return
        req = d.get("requestId") or msg.get("id")
        if not req:
            raise ValueError("assistant に requestId も message.id もない")

        if req not in self.seen_requests:
            # このリクエストで最初の行: 送られたコンテキストを記録する
            self.seen_requests.add(req)
            u = {k: int(usage.get(k) or 0) for k in USAGE_KEYS}
            cc = usage.get("cache_creation") or {}
            w5, w1 = int(cc.get("ephemeral_5m_input_tokens") or 0), int(cc.get("ephemeral_1h_input_tokens") or 0)
            if w5 + w1 != u["cache_creation_input_tokens"]:
                w1 = u["cache_creation_input_tokens"] - w5   # 内訳がないときは 1時間 とみなす
            self._interval_usage.update(u)
            context_tokens = u["input_tokens"] + u["cache_creation_input_tokens"] + u["cache_read_input_tokens"]

            self._allocate(context_tokens)
            est = Counter(self.items)

            row = {
                "turn": len(self.turns) + 1,
                "step": self.step,
                "prompt_index": self.prompt_index,
                "timestamp": d.get("timestamp", ""),
                "model": msg.get("model", ""),
                "request_id": req,
                **u,
                "cache_write_5m": w5,
                "cache_write_1h": w1,
                "context_tokens": context_tokens,
            }
            for c in CATEGORIES:
                row["est_" + c] = 0.0
            for key in KEYS:
                row[col(key)] = est[key]
                row["est_" + SPRINT1_OF.get(key, "other")] += est[key]
            for g in GROUPS:
                row["est_" + g] = sum(est[k] for k in KEYS if group_of(k) == g)
            self.turns.append(row)

            thinking = int((usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
            self.req_thinking[req] = thinking
            self.calls_since_reset += 1
            # 思考の量は usage の値を使う(本文は大半が空で、ログに残らないため)
            self.pending["acc:thinking"] += thinking

        # この行の content を以降のコンテキストに積む
        for b in msg.get("content") or []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                self.pending["acc:conversation"] += estimate_tokens(b.get("text", ""))
            elif t == "tool_use":
                name = b.get("name", "?")
                self.tool_names[b.get("id")] = name
                key = "acc:write_edit" if name in WRITE_EDIT_TOOLS else "acc:tool_input"
                self.pending[key] += json_tokens(b.get("input", {}))
            elif t == "thinking" and not self.req_thinking.get(req):
                # usage に思考の量がないときだけ、本文から見積もる(二重に数えない)
                self.pending["acc:thinking"] += estimate_tokens(b.get("thinking", ""))

    def handle_system(self, d):
        if d.get("subtype") == "compact_boundary":
            # 会話が圧縮されたら、それまでのコンテキストは消える
            meta = d.get("compactMetadata") or {}
            comp = {
                "index": len(self.compactions) + 1,
                "after_turn": len(self.turns),   # この回数の API 呼び出しの後で圧縮された
                "step": self.step,
                "trigger": meta.get("trigger", ""),
                "pre_tokens": meta.get("preTokens"),
                "post_tokens": meta.get("postTokens"),
                "summary_known": False,
            }
            for k in USAGE_KEYS:
                comp["summary_" + k] = 0
            comp["summary_total"] = 0
            self.compactions.append(comp)
            self._interval_compactions.append(comp)
            self.items = Counter()
            self.pending = Counter()
            self.shape_in_context = Counter()
            self.calls_since_reset = 0
            self._sync_shape()

    def handle_cost_state(self, d):
        """cost-state はその時点のセッション合計。前回との差 − assistant 行の合計 = ログにない呼び出し。"""
        mu = d.get("modelUsage") or {}
        now = Counter()
        price_usage = Counter()
        for model, m in mu.items():
            if not isinstance(m, dict):
                continue
            self.cost_models.add(model)
            for src, dst in COST_STATE_KEYS.items():
                now[dst] += int(m.get(src) or 0)
            for src, dst in COST_STATE_PRICE_KEYS.items():
                price_usage[dst] += int(m.get(src) or 0)
        if isinstance(d.get("totalCostUSD"), (int, float)):
            self.cost_usd = float(d["totalCostUSD"])
            self.cost_snapshots.append({"after_turn": len(self.turns), "cost_usd": self.cost_usd,
                                        "usage": dict(price_usage), "compactions": len(self.compactions)})
        delta = {k: now[k] - self._last_cost[k] for k in USAGE_KEYS}
        if any(v < 0 for v in delta.values()):
            # 合計が減った = 数え直しが起きた。この区間は使わない
            self._last_cost = now
            self._interval_usage = Counter()
            self._interval_compactions = []
            return
        hidden = {k: max(0, delta[k] - self._interval_usage[k]) for k in USAGE_KEYS}
        comps = self._interval_compactions
        if comps:
            # 1区間に複数回の圧縮があるときは、圧縮前の大きさの比で分ける
            weights = [max(1, int(c["pre_tokens"] or 0)) for c in comps]
            tw = sum(weights)
            for c, w in zip(comps, weights):
                for k in USAGE_KEYS:
                    c["summary_" + k] += round(hidden[k] * w / tw)
                c["summary_total"] = sum(c["summary_" + k] for k in USAGE_KEYS)
                c["summary_known"] = True
                c["summary_shared"] = len(comps) > 1
        else:
            self.hidden_unattributed.update(hidden)
        self._last_cost = now
        self._interval_usage = Counter()
        self._interval_compactions = []

    def _allocate(self, context_tokens):
        """実測のコンテキストの大きさを、中身の分類に割り振る。

        前回の呼び出しから増えた分(実測)だけを、その間に足された中身に文字数の比で割り振る。
        すでに割り振った分は変えない。こうすると、文字数の見積もりの誤差がターンをまたいで広がらない。
        最初の呼び出し(と圧縮の直後)は、そのときの中身全体に割り振る = 固定部分は実測値になる。
        """
        known = sum(self.items.values())
        delta = context_tokens - known
        total_w = sum(v for v in self.pending.values() if v > 0)
        if delta >= 0:
            if total_w:
                for k, w in self.pending.items():
                    if w > 0:
                        self.items[k] += delta * w / total_w
            elif delta:
                self.items["acc:meta"] += delta
        elif known:
            # 実測が前回より小さい(中身が一部外された)。全体を同じ比率で縮める
            scale = context_tokens / known
            for k in list(self.items):
                self.items[k] *= scale
        self.pending = Counter()

    HANDLERS = {
        "assistant": handle_assistant,
        "user": handle_user,
        "attachment": handle_attachment,
        "api-request": handle_api_request,
        "api-request-shape": handle_api_request_shape,
        "system": handle_system,
        "cost-state": handle_cost_state,
    }

    # ---- 読み込み -----------------------------------------------------
    def parse(self, path):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                self.lines += 1
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    self.skipped["JSONとして読めない"] += 1
                    continue
                if not isinstance(d, dict):
                    self.skipped["JSONオブジェクトではない"] += 1
                    continue
                t = d.get("type")
                handler = self.HANDLERS.get(t)
                if handler is None:
                    self.ignored_types[t] += 1
                    continue
                try:
                    handler(self, d)
                except (KeyError, TypeError, ValueError, AttributeError) as e:
                    self.skipped["{} 行の形式が想定外 ({}: {})".format(t, type(e).__name__, e)] += 1
        return self

    # ---- 集計 ---------------------------------------------------------
    def totals(self):
        """セッション全体の合計。compare.py からも使う。"""
        turns = self.turns
        tot = {k: sum(t[k] for t in turns) for k in USAGE_KEYS}
        assistant_total = sum(tot.values())
        summary_total = sum(c["summary_total"] for c in self.compactions)
        hidden = sum(self.hidden_unattributed.values())
        res = {
            "api_calls": len(turns),
            "steps": max([t["step"] for t in turns] or [0]),
            **tot,
            "context_total": tot["input_tokens"] + tot["cache_creation_input_tokens"] + tot["cache_read_input_tokens"],
            "assistant_total": assistant_total,
            "summary_total": summary_total,
            "hidden_unattributed": hidden,
            "total_tokens": assistant_total + summary_total + hidden,
            "max_context": max([t["context_tokens"] for t in turns] or [0]),
            "first_turn_fixed": turns[0]["est_fixed"] if turns else 0,
            "compactions": len(self.compactions),
            "cost_usd": self.cost_usd,
        }
        for key in KEYS:
            res[col(key)] = sum(t[col(key)] for t in turns)
        for g in GROUPS:
            res["est_" + g] = sum(t["est_" + g] for t in turns)
        return res

    def cumulative(self):
        """API 呼び出しごとの累計トークン(要約の作成分は、圧縮した位置で足す)。

        戻り値の i 番目 = 1〜(i+1) 回目の呼び出しまでの累計。
        """
        extra = Counter()
        for c in self.compactions:
            extra[c["after_turn"]] += c["summary_total"]
        out, s = [], 0
        for i, t in enumerate(self.turns):
            s += extra.get(i, 0)  # i 回の呼び出しの後で起きた圧縮の要約
            s += sum(t[k] for k in USAGE_KEYS)
            out.append(s)
        return out


# ---- 元ログの保存 ---------------------------------------------------------
def copy_raw(jsonl_path, raw_dir):
    """元の JSONL(とサブエージェントのログ)を raw_dir にコピーする。コピー先のパスを返す。"""
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    dst = raw_dir / jsonl_path.name
    if dst.resolve() != jsonl_path.resolve():
        shutil.copy2(jsonl_path, dst)
    sub_src = jsonl_path.with_suffix("") / "subagents"
    if sub_src.is_dir():
        sub_dst = raw_dir / jsonl_path.stem / "subagents"
        if sub_dst.resolve() != sub_src.resolve():
            shutil.copytree(sub_src, sub_dst, dirs_exist_ok=True)
    return dst


# ---- 出力 ---------------------------------------------------------------
def turn_fields():
    return (["turn", "step", "prompt_index", "timestamp", "model", "request_id"] + USAGE_KEYS
            + ["context_tokens"] + ["est_" + c for c in CATEGORIES] + ["est_" + g for g in GROUPS]
            + [col(k) for k in KEYS])


def write_csv(turns, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=turn_fields(), extrasaction="ignore")
        w.writeheader()
        for t in turns:
            w.writerow({k: (round(v) if isinstance(v, float) else v) for k, v in t.items()})


COMPACTION_FIELDS = (["index", "after_turn", "step", "trigger", "pre_tokens", "post_tokens", "summary_known"]
                     + ["summary_" + k for k in USAGE_KEYS] + ["summary_total"])


def write_compactions_csv(compactions, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COMPACTION_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(compactions)


def setup_japanese_font(plt):
    import logging
    from matplotlib import font_manager
    logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
    installed = {f.name for f in font_manager.fontManager.ttflist}
    for name in ["Hiragino Sans", "Hiragino Kaku Gothic Pro", "Hiragino Kaku Gothic ProN",
                 "Noto Sans CJK JP", "Noto Sans JP", "IPAexGothic", "Yu Gothic", "Meiryo"]:
        if name in installed:
            plt.rcParams["font.family"] = name
            return


TEXT_SECONDARY = "#666666"


def style_axes(ax, fmt):
    ax.yaxis.set_major_formatter(fmt)
    ax.grid(axis="y", color="#eeeeee", linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#bbbbbb")
    ax.tick_params(colors=TEXT_SECONDARY)
    ax.set_ylim(bottom=0)


def token_formatter():
    from matplotlib.ticker import FuncFormatter
    return FuncFormatter(lambda v, _: "{:,.0f}k".format(v / 1000) if v >= 1000 else "{:,.0f}".format(v))


def plot(parser, path, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    turns = parser.turns
    setup_japanese_font(plt)
    x = [t["turn"] for t in turns]
    fmt = token_formatter()

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 8), sharex=True,
                                   gridspec_kw={"height_ratios": [1, 1.2]})
    fig.suptitle(title, fontsize=13, x=0.06, ha="left")

    # 上段: コンテキストの大きさ
    ax1.plot(x, [t["context_tokens"] for t in turns], color="#257de0", linewidth=2,
             label="コンテキスト(入力+キャッシュ書込+キャッシュ読込)")
    ax1.plot(x, [t["cache_read_input_tokens"] for t in turns], color="#6a4ce2", linewidth=1.5,
             linestyle="--", label="うちキャッシュ読込(読み返し)")
    ax1.set_ylabel("トークン / リクエスト")
    ax1.set_title("コンテキストの大きさの推移", fontsize=11, loc="left", color=TEXT_SECONDARY)
    ax1.legend(frameon=False, fontsize=9, loc="upper left")

    # 下段: 推定内訳(積み上げ)
    ys = [[sum(t[col(k)] for k in keys) for t in turns] for _, _, keys, _ in PLOT_GROUPS]
    ax2.stackplot(x, *ys, colors=[c for *_, c in PLOT_GROUPS], labels=[n for _, n, _, _ in PLOT_GROUPS],
                  edgecolor="white", linewidth=0.5)
    ax2.set_ylabel("トークン / リクエスト(推定)")
    ax2.set_xlabel("ターン(APIリクエスト番号)")
    ax2.set_title("コンテキストの内訳(文字数からの推定)", fontsize=11, loc="left", color=TEXT_SECONDARY)
    ax2.legend(frameon=False, fontsize=8, loc="upper center", ncol=4, bbox_to_anchor=(0.5, -0.18))

    # ユーザーの指示が変わった位置に薄い縦線、圧縮した位置に破線
    prev = None
    for t in turns:
        if prev is not None and t["step"] != prev:
            for ax in (ax1, ax2):
                ax.axvline(t["turn"] - 0.5, color="#dddddd", linewidth=0.8, zorder=0)
        prev = t["step"]
    for c in parser.compactions:
        for ax in (ax1, ax2):
            ax.axvline(c["after_turn"] + 0.5, color="#333333", linewidth=1, linestyle=(0, (4, 3)), zorder=3)
        ax1.annotate("圧縮({})".format("手動" if c["trigger"] == "manual" else "自動"),
                     (c["after_turn"] + 0.5, ax1.get_ylim()[1]), fontsize=8, color=TEXT_SECONDARY,
                     ha="left", va="top", xytext=(3, 0), textcoords="offset points")

    for ax in (ax1, ax2):
        style_axes(ax, fmt)
        ax.set_xlim(x[0], x[-1] if len(x) > 1 else x[0] + 1)
    fig.text(0.06, 0.005, "薄い縦線 = ユーザーの新しい指示   破線 = 圧縮", fontsize=8, color=TEXT_SECONDARY)
    fig.tight_layout(rect=(0, 0.02, 1, 0.96))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def pad(text, width):
    """全角文字を2桁として左寄せで幅をそろえる。"""
    w = sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)
    return text + " " * max(0, width - w)


def fmt_int(n):
    return "{:,}".format(int(round(n)))


def print_summary(parser, label):
    turns = parser.turns
    print("== {} ==".format(label))
    print("読み込んだ行: {}  APIリクエスト(ターン): {}  ユーザーの指示: {}".format(
        fmt_int(parser.lines), len(turns), max([t["step"] for t in turns] or [0])))
    if not turns:
        print("トークン使用量の記録が見つかりませんでした。")
        return
    tot = parser.totals()
    print()
    print("[トークン合計]")
    rows = [("入力(キャッシュなし)", tot["input_tokens"]),
            ("キャッシュ書き込み", tot["cache_creation_input_tokens"]),
            ("キャッシュ読み込み", tot["cache_read_input_tokens"]),
            ("出力", tot["output_tokens"])]
    if tot["summary_total"]:
        rows.append(("要約の作成(圧縮)", tot["summary_total"]))
    if tot["hidden_unattributed"]:
        rows.append(("ログにないその他の呼び出し", tot["hidden_unattributed"]))
    grand = tot["total_tokens"]
    for name, v in rows:
        print("  {}{:>14}  {:>5.1f}%".format(pad(name, 26), fmt_int(v), 100 * v / grand if grand else 0))
    print("  {}{:>14}".format(pad("合計", 26), fmt_int(grand)))
    if tot["context_total"]:
        print("  → 入力側のうち {:.1f}% がキャッシュ読み込み(過去の会話の読み返し)".format(
            100 * tot["cache_read_input_tokens"] / tot["context_total"]))
    print("  最大コンテキスト: {} トークン(ターン {})".format(
        fmt_int(tot["max_context"]), max(turns, key=lambda t: t["context_tokens"])["turn"]))
    if tot["cost_usd"] is not None:
        print("  参考料金(ログの cost-state): ${:.4f}".format(tot["cost_usd"]))

    print()
    print("[入力トークンの原因の内訳(推定)]")
    print("  ※各ターンで送ったコンテキストを、中身の文字数の比率で分けて全ターン分合計したもの")
    s = tot["context_total"]
    for g, gname in GROUPS.items():
        v = tot["est_" + g]
        pct = 100 * v / s if s else 0
        print("  {}{:>14}  {:>5.1f}%  {}".format(pad(gname, 44), fmt_int(v), pct, "#" * int(round(pct / 2))))
        for key, name in KEYS.items():
            if group_of(key) != g:
                continue
            v = tot[col(key)]
            if v >= 0.5:
                print("    {}{:>12}  {:>5.1f}%".format(pad(name, 42), fmt_int(v), 100 * v / s if s else 0))
    print("  ターン1の固定部分: {} トークン".format(fmt_int(tot["first_turn_fixed"])))
    print("  出力トークン {} は上の内訳に含まない".format(fmt_int(tot["output_tokens"])))

    if parser.compactions:
        print()
        print("[圧縮] {} 回".format(len(parser.compactions)))
        print("  {:>3} {:>6} {:>5} {:<7}{:>10}{:>10}{:>14}".format("#", "後ターン", "指示", "種類", "圧縮前", "圧縮後", "要約の作成"))
        for c in parser.compactions:
            print("  {:>3} {:>9} {:>7} {:<9}{:>10}{:>10}{:>16}".format(
                c["index"], c["after_turn"], c["step"], c["trigger"], fmt_int(c["pre_tokens"] or 0),
                fmt_int(c["post_tokens"] or 0),
                fmt_int(c["summary_total"]) if c["summary_known"] else "不明"))


def print_skips(parser):
    n = sum(parser.skipped.values())
    print()
    print("[スキップした行] {} 件".format(n))
    for reason, c in parser.skipped.most_common():
        print("  {:>6}  {}".format(c, reason))
    if parser.ignored_types:
        print("  (集計に使わない type の行 {} 件は読み飛ばし: {})".format(
            sum(parser.ignored_types.values()),
            ", ".join("{}={}".format(k, v) for k, v in parser.ignored_types.most_common())))


def summarize_subagents(jsonl_path):
    sub_dir = jsonl_path.with_suffix("") / "subagents"
    files = sorted(sub_dir.glob("agent-*.jsonl")) if sub_dir.is_dir() else []
    if not files:
        return
    print()
    print("[サブエージェント] {} 件  ({})".format(len(files), sub_dir))
    print("  {}{}{:>6}{:>14}{:>12}".format(pad("agent", 26), pad("種類", 20), "turns", "入力合計", "出力合計"))
    g_in = g_out = g_skip = 0
    for f in files:
        p = SessionParser().parse(f)
        meta = {}
        meta_path = f.with_suffix(".meta.json")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        tin = sum(t["context_tokens"] for t in p.turns)
        tout = sum(t["output_tokens"] for t in p.turns)
        g_in += tin
        g_out += tout
        g_skip += sum(p.skipped.values())
        print("  {}{}{:>6}{:>14}{:>12}".format(
            pad(f.stem[:25], 26), pad(str(meta.get("agentType", "?"))[:19], 20), len(p.turns), fmt_int(tin), fmt_int(tout)))
    print("  {}{}{:>6}{:>14}{:>12}".format(pad("合計", 26), pad("", 20), "", fmt_int(g_in), fmt_int(g_out)))
    if g_skip:
        print("  サブエージェントのログでスキップした行: {} 件".format(g_skip))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Claude Code の会話ログからトークン消費を分析する")
    ap.add_argument("jsonl", type=Path, help="~/.claude/projects/<project>/<session>.jsonl")
    ap.add_argument("--out-dir", type=Path, default=Path("output"), help="出力先(既定: output)")
    ap.add_argument("--no-subagents", action="store_true", help="サブエージェントの集計をしない")
    ap.add_argument("--no-raw", action="store_true", help="元のログを <out-dir>/raw/ にコピーしない")
    args = ap.parse_args(argv)

    path = args.jsonl.expanduser()
    if not path.is_file():
        print("ファイルが見つかりません: {}".format(path), file=sys.stderr)
        return 1

    parser = SessionParser().parse(path)
    print_summary(parser, path.name)
    print_skips(parser)
    if not args.no_subagents:
        summarize_subagents(path)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    if not args.no_raw:
        raw = copy_raw(path, args.out_dir / "raw")
        print()
        print("元ログ: {}".format(raw))
    if parser.turns:
        csv_path = args.out_dir / "{}_turns.csv".format(path.stem)
        png_path = args.out_dir / "{}_context.png".format(path.stem)
        write_csv(parser.turns, csv_path)
        plot(parser, png_path, "Claude Code セッション {}".format(path.stem[:8]))
        print("CSV : {}".format(csv_path))
        if parser.compactions:
            comp_path = args.out_dir / "{}_compactions.csv".format(path.stem)
            write_compactions_csv(parser.compactions, comp_path)
            print("圧縮: {}".format(comp_path))
        print("グラフ: {}".format(png_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
