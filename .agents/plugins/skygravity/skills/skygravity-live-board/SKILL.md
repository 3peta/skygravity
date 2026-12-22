---
name: skygravity-live-board
description: SkyGravity v0.3 の「6画面ライブ並列調査ボード（固定6スロット：未使用は青画面待機・稼働スロット1〜5は実サイト表示＋色分けAIカーソル＋groundedなthought_line吹き出し・スロット6はLead統合ボード）」を sky_board MCP または skygravity board CLI で操作するスキル。
---

# SkyGravity 6-Pane Live Research Board (v0.3)

固定 6 スロット（既定 `auto`：横長では `3×2`、縦長・右半分 8:9 では `2×3`、手動切替可）のライブ並列調査ボードを、追加依存なし（標準 HTTP/SSE + 内蔵 `CDPBrowserDriver`）で駆動します。

- **未使用スロット**: 落ち着いた青画面（`SLOT 0X · STANDBY`）のまま待機します。
- **稼働スロット（1〜5）**: 実サイト JPEG ストリーム＋DOM ハイライト枠＋AI カーソル＋`thought_line` 吹き出しを表示します。
- **統合スロット（通常 Slot 6）**: Lead のカードまとめ・比較表・確認ゲートを表示します。

## 1. MCP ツール `sky_board`（推奨・最小トークン）

サーバー起動・並列サイト表示・Slot 6 まとめをバッチ呼び出しで最小往復に抑えます（`status` / `stop` ではサーバーを自動起動しません）。

### 開始＋並列 browse を 1 回で実行
```json
{
  "action": "start",
  "query": "調べたいテーマ",
  "layout": "auto",
  "slots": [
    {
      "slot": 1,
      "url": "https://example.com/a",
      "label": "Worker-1 · 公式",
      "focus_text": "注目フレーズ",
      "thought_line": "おっ、公式の主要数値発見！",
      "status": "完了 ✓"
    },
    {
      "slot": 2,
      "url": "https://example.com/b",
      "label": "Worker-2 · 解説",
      "focus_text": "比較ポイント",
      "thought_line": "こっちの比較表も揃ってるよ",
      "status": "完了 ✓"
    }
  ]
}
```
返り値の `board_url`（例 `http://127.0.0.1:8787/`）をブラウザ枠で開けば、SSE で自動更新されます。使わないスロット（例 3〜5）は指定せず青画面のまま残します。

### Slot 6（Lead 統合ボード）へ一括まとめ
```json
{
  "action": "report",
  "slot": 6,
  "heading": "並列調査まとめ",
  "cards": [
    {"tag": "W1", "color": "#38bdf8", "text": "要点 1"},
    {"tag": "W2", "color": "#22c55e", "text": "要点 2"}
  ],
  "table_headers": ["項目", "A", "B"],
  "table_rows": [["価格", "100", "200"]],
  "hint": "2サイト並列調査完了",
  "confirm_label": "レポート確定",
  "confirm_state": "done",
  "thought_line": "ぜんぶ揃ったよ！確認してね"
}
```

### その他アクション
- `focus`: 同じスロットで別箇所にスクロール＆ハイライト（`slots[]` バッチ可）
- `say`: `thought_line`・`status`・カーソル座標のみ更新（`slots[]` バッチ可）
- `standby`: `slot` 指定で単枠、省略で全枠を青画面待機へリセット
- `tiles`: タイル配置した実ウィンドウの座標・`region`（`right_half` / `left_half` / `right_two_thirds` / `full`）・`content_inset_top` を設定（`clear: true` で解除）
- `prompt`: 日本語コマンドを `ja_instant`（0ms 即応文法）で判定して投入（`text`, `source`, `platform`）
- `prompts`: 受信済みプロンプト履歴を取得（`since_seq` で差分取得）
- `status`: 稼働中ボードの軽量サマリー取得（未起動なら `running: false`）
- `stop`: 内蔵 HTTP/SSE サーバーとヘッドレス Chromium を停止

## 2. CLI フォールバック（`skygravity board`）

```bash
# サーバー起動（既定 cdp バックエンド、必要なら --backend playwright）
skygravity board serve --host 127.0.0.1 --port 8787

# 操作
skygravity board ctl start --query "調べたいテーマ" --layout auto
skygravity board ctl browse 1 --url "https://example.com" --focus "注目語" --say "見つけたよ！"
skygravity board ctl report 6 --heading "まとめ" --card-tag W1 --card-text "要点" --confirm-state done
skygravity board ctl tiles --display '{"x":0,"y":0,"w":1440,"h":900}' --region right_half --content-inset-top 78
skygravity board ctl prompt "もう少し下に" --source shigaraki --platform macos
skygravity board ctl prompts --since-seq 0
skygravity board ctl demo --step-delay 0.35
skygravity board ctl stop --reason manual
skygravity board ctl standby 1
skygravity board ctl state
```

## 3. `thought_line`（独り言吹き出し）の原則

- **28 文字以内の自然な日本語**にする（機械的なログ文言は避ける）。
- **必ず実際に読んだページ上の事実・数値・発見だけに基づく**（推測や創作は禁止）。
- サブエージェント並列調査時は、出力 JSON に `thought_line` を 1 行含めて返させ、追加往復ゼロでそのまま流します。
