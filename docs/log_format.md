# Claude Code 会話ログ(JSONL)の構造

調査日: 2026-12-09 / Claude Code v2.1.322 のログを実際に読んで確認した内容。
対象: `~/.claude/projects/` 以下のメインセッション 49 ファイル + サブエージェント 123 ファイル。

## ファイルの置き場所

```
~/.claude/projects/
  <作業ディレクトリのパスを - でつないだ名前>/      例: -Users-example-homework
    <セッションID>.jsonl                           メインの会話ログ(1セッション=1ファイル)
    <セッションID>/subagents/
      agent-<agentId>.jsonl                        サブエージェントの会話ログ
      agent-<agentId>.meta.json                    サブエージェントの種類・説明・起動元 toolUseId など
    memory/                                        (メモリ機能のファイル。ログではない)
```

- 1行 = 1つのJSONオブジェクト。全ファイルでJSONとして壊れた行は 0 件だった。
- サブエージェントのログの行は `isSidechain: true` で、`agentId` を持つ。メインログには `isSidechain: true` の行はなかった。
- 呼び出し元のメインログには、Agent ツールの結果(`toolUseResult`)として `agentId`・`totalTokens`・`usage` が残る。

## 行の種類(`type` フィールド)

全ログを数えた結果(メインセッションのみ):

| type | 件数 | 内容 |
|---|---|---|
| `assistant` | 1013 | モデルの応答。**トークン使用量はここにある** |
| `user` | 828 | ユーザーの発言、または**ツール実行結果** |
| `attachment` | 770 | 環境情報・日付・スキル一覧などハーネスが差し込む情報 |
| `api-request` | 501 | APIリクエストのメタ情報(model, max_tokens, cacheControl など) |
| `api-request-blob` / `api-request-shape` | 384 / 52 | リクエスト本文の断片・システムプロンプトとツール定義 |
| `system` | 16 | ローカルコマンドの出力など |
| `cost-state` | 50 | セッション合計のコスト・モデル別トークン合計 |
| その他 | | `queue-operation`, `session-owner`, `last-prompt`, `ai-title`, `file-history-*`, `tools-used`, `mode`, `permission-mode` など。トークン集計には不要 |

## トークン使用量の記録場所

`type: "assistant"` の行の `message.usage`:

```json
"usage": {
  "input_tokens": 2,                     // キャッシュされていない入力
  "cache_creation_input_tokens": 10805,  // キャッシュ書き込み
  "cache_read_input_tokens": 24531,      // キャッシュ読み込み(=前のターンまでの読み返し)
  "output_tokens": 275,                  // 出力(思考を含む)
  "output_tokens_details": {"thinking_tokens": 54},
  "cache_creation": {"ephemeral_1h_input_tokens": 10805, "ephemeral_5m_input_tokens": 0},
  ...
}
```

- そのAPI呼び出しで送ったコンテキストの大きさ = `input_tokens + cache_creation_input_tokens + cache_read_input_tokens`。
- 同じ行に `requestId`(APIリクエストID)、`message.id`、`timestamp`、`message.model` がある。

## 1ターンが何行に分かれるか(重要)

**1回のAPI呼び出しの応答は、content ブロック(thinking / text / tool_use)ごとに別の `assistant` 行に分かれる。**
例: thinking → text → tool_use の応答は `assistant` 3行になる。3行とも `requestId` と `message.id` が同じで、`usage` も同じ。

- 500 リクエストを確認したところ、同じ `requestId` の行で `usage` が食い違うものは 0 件だった。
- **そのまま全行の usage を足すと2〜3倍に数えてしまう。`requestId` ごとに1回だけ数える必要がある。**

ユーザーの1回の指示(1プロンプト)は、次のような行が連なってできている:

```
user(ユーザーの発言, origin.kind="human", turnPosition.promptIndex=N)
attachment ... (環境情報など)
api-request          ← API呼び出し1回目
assistant ×数行      ← 応答(thinking/text/tool_use、requestId 共通)
user(tool_result)    ← ツールの実行結果
api-request          ← API呼び出し2回目(これまでの全部を送り直す)
assistant ×数行
...
```

ツールを使うたびにAPIを呼び直すので、1プロンプトで数回〜数十回のAPI呼び出しが起きる。
本ツールでは **「ターン」= APIリクエスト1回** として扱い、どのプロンプトに属するかを `promptIndex` で併記する。

- `parentUuid` で行がつながっている(会話の木構造)。
- 思考ブロック(`thinking`)の本文は大半(351/377件)が空で、`signature` だけが残る。思考の量は `output_tokens_details.thinking_tokens` でしか分からない。
## コンテキスト圧縮(compact)

コンテキストが上限に近づいて自動圧縮されると、次の行が記録される(最初の grep では見落としていた。analyze.py で見つかった):

- `type: "system"`, `subtype: "compact_boundary"` — `compactMetadata` に `trigger`(auto/manual)、`preTokens`、`postTokens` がある。例: 203,668 → 18,502。
- 直後の `type: "user"` で `isCompactSummary: true` — それまでの会話の要約。
- 続く `attachment`(`file` など) — 作業中だったファイルを再添付したもの。

分析では、`compact_boundary` の行でそれまでのコンテキストを捨てて数え直す。

## attachment(ハーネスが差し込む情報)

`rendered` に中身がある添付だけがモデルに送られる。

- 送られる: `skill_listing`(最大。1回で数万文字)、`agent_listing_delta`、`environment`、`session_context`、`instructions`、`file`、`edited_text_file` など
- 送られない(`rendered` なし): `prompt_snapshot`、`deferred_tools_record`、`credential_org`、`command_permissions`、`thinking_drop`

`file` と `edited_text_file` はファイルの中身なので「ファイル読み込み」に数える。

## ファイル読み込み・コマンド出力の記録

ツールを呼ぶ側は `assistant` 行の `message.content[]` にある `{"type":"tool_use","id":"toolu_...","name":"Read","input":{...}}`。
結果は次の `user` 行に2か所記録される:

1. `message.content[]` の `{"type":"tool_result","tool_use_id":"toolu_...","content":...}`
   — **モデルに実際に送られた中身**。`content` は文字列(612件)か、`text`/`image` ブロックの配列(149件)。
2. `toolUseResult` — UI表示用の構造化データ。ツールごとに形が違う:

| ツール | `toolUseResult` の主なキー |
|---|---|
| Read | `type`, `file: {filePath, content, numLines, startLine, totalLines}` |
| Bash | `stdout`, `stderr`, `interrupted`, `isImage` |
| Write / Edit | `filePath`, `content` / `oldString`, `newString`, `structuredPatch` |
| Agent | `agentId`, `totalTokens`, `usage`, `content` |
| WebSearch / WebFetch | `query`, `results` / `url`, `result` |
| エラー時 | 文字列(例: `"Error: File has not been read yet..."`) |

ツール名は `tool_result` 側にないので、`tool_use_id` を使って `tool_use` の `name` を引く必要がある。

## 分析ツールでの扱い

- トークン量: `assistant` 行を `requestId` でまとめ、1リクエスト1回だけ `usage` を数える。
- 原因の内訳: ログには「どのブロックが何トークンか」は記録されていない。そこで各ブロックの文字数から推定する。
  - ファイル読み込み = Read の tool_result、`file`/`edited_text_file` の添付
  - コマンド出力 = Bash の tool_result
  - 会話 = ユーザーの発言、アシスタントのテキスト、圧縮後の要約
  - その他 = システムプロンプト・ツール定義(`api-request-shape`)、その他の添付、tool_use の入力、思考、その他ツールの結果
- 形式が想定と違う行は、スキップして件数を数える。
