# SkyGravity

SkyGravity は、macOS・Windows・Linux (Omarchy / Arch + Hyprland) に対応した、Gemini 4 & Antigravity ネイティブのリアルタイム音声・UIシーン理解コンピュータユースエージェントです。OpenAI Skydive や第一世代の OSS 代替製品が抱えていた遅延・誤クリック・高コストの課題を抜本的に解決します。

---

## 🚀 主な特徴と技術的優位性

1. **Live UI Scene Graph (安定 ID 付き座標 JSON + 画面遷移差分パッチ)**
   - `gemini-4-live` の `1 fps` ビデオ入力ボトルネックを解消。
   - 要素 ID のずれによる誤クリックを防ぐため、安定した `#e_...` 識別子付きの階層型 UI シーン・グラフを生成。
   - 動的描画エリアには「ピクセル変化 × JSON 差分空」の自動 Canvas クロップ・フォールバックを適用。

2. **Gemini 4 マルチモデル最適ルーティング**
   - **`gemini-4-live`**: 双方向音声 + `slidingWindow` 圧縮 & `goAway` ウォームローテーションによるハイブリッド状態ストリーム。
   - **`gemini-decision-2`**: `120-170ms` の超高速・出力トークン `$0`（キャッシュ効率化）による、バッチ型マルチモーダルリスク・選択・検証。
   - **`gemini-3.5-flash-lite`**: `0-1000` のクロップ済みビジュアルグラウンディング。

3. **5 階層エグゼキューション・ラダー & カーソルレス背景モード**
   - **Tier 0**: Antigravity CLI / MCP バイパス
   - **Tier 1**: OS アクセシビリティ背景実行（macOS: `AXUIElement`, Windows: `UIAutomation`, Linux: `AT-SPI2`）
   - **Tier 2**: ローカルリフレックス整地
   - **Tier 3**: ヒューマンテイクオーバー付きドライバポインタ & `Esc × 2` による `<15ms` キルスイッチ。

4. **4 層セーフティゲート & 臆測発話バッファ**
   - 文途中での早まった状態変化を防ぎ、未確認の「Publish」「公開」「送信」などの重要操作を確実にブロックします。

---

## 📦 クイックスタート

### macOS
```bash
bash packaging/macos/install-macos.sh
```

### Windows (PowerShell)
```powershell
Set-ExecutionPolicy Bypass -Scope Process -Force
.\packaging\windows\install-windows.ps1
```

### Linux (Omarchy / Arch + Hyprland)
パッケージスクリプトおよびウィンドウルール設定（[`packaging/omarchy/skygravity.lua`](packaging/omarchy/skygravity.lua)）を参照してください。
```bash
python3 -m venv ~/.skygravity/venv
~/.skygravity/venv/bin/pip install -e .
```

---

## ⚙️ 設定ファイル例

設定ファイル (`~/.config/skygravity/config.toml` または `%APPDATA%\SkyGravity\config.toml`) の詳細な構造については [`examples/config.example.toml`](examples/config.example.toml) をご覧ください。

---

## 🔌 Antigravity App & `agy` CLI 統合

SkyGravity は `.agents/plugins/skygravity/` プラグインを通じて Antigravity エコシステムと完全に統合されています。

MCP（Model Context Protocol）サーバー設定を出力するには：
```bash
skygravity mcp --print-config
```

---

## 💻 CLI コマンドリファレンス

システム要件とアクセシビリティ権限の診断：
```bash
skygravity doctor --json
```

インタラクティブデモの起動：
```bash
skygravity demo
```

パフォーマンスベンチマークの実行（マイクロ計測 / 5種比較スイート）：
```bash
# 知覚パイプライン単体マイクロ計測 (capture + dHash + SceneGraph diff)
skygravity bench

# 5種再現比較スイート一括実行 (オフライン決定論 / 実X11・Xvfb画面)
skygravity bench --suite all
skygravity bench --suite all --live-x11 --json
```

音声・UI 監視セッションの開始（全二重マイク会話＋4Hz 画面 JSON 差分プッシュ）：
```bash
# 標準モード（ヘッドホン推奨・バージイン割り込み対応）
skygravity run

# ノートPC内蔵スピーカー向け（再生中のスピーカー回り込みを抑制）
skygravity run --half-duplex

# Push-to-Talk モード / 音声なしモード
skygravity run --ptt
skygravity run --no-audio
```

マルチプロバイダー指定＆自律プランナー (`--goal`) の実行：
```bash
# OpenAI / OpenRouter / Groq / Anthropic / ローカル Ollama・vLLM・LM Studio / offline を役割別に組み合わせ可能
skygravity run --platform mock --goal "タイトルを入力して下書き保存" \
  --planner openrouter:anthropic/claude-sonnet-4-6 \
  --decider groq:llama-3.3-70b-versatile \
  --grounder ollama:qwen2.5vl:7b

# OpenAI Realtime API を音声セッションに利用
skygravity run --live-model openai:gpt-4o-realtime-preview --decider openai:gpt-4o-mini

# 完全オフラインヒューリスティック判定
skygravity run --decider offline --text 'click @"タイトル"'
```

MCP サーバーモードの起動：
```bash
skygravity mcp
```

### 一時タブでの並列作業

拡張機能を使わずに専用ブラウザを常駐させるには、MCP の起動引数に
「mcp --platform headless」を指定し、SKYGRAVITY_CDP_URL は未設定にします。
Windows、macOS、Linuxの既定起動でも、同じセッションでSkyGravity管理下の
ヘッドレスChromiumを利用できれば、sky_batchとsky_feedを実行できます。
外部CDPに接続したブラウザでは実行できません。
バックグラウンドタブのタイマー制限は、並列処理ができていても結果がそろうまでの時間に影響します。
SkyGravityが起動する専用Chromiumでは、この制限を抑える起動フラグをあらかじめ指定しています。
sky_batch と sky_feed はジョブごとに新しいブラウザコンテキストにタブを開き、完了・失敗・中断時に回収します。
既存の Cookie、サイトの保存データ、ログイン状態は引き継ぎません。分離が使えない場合は、既定コンテキストへ切り替えず失敗を返します。
認証済みタブの操作や外部モデルへの情報送信を許可する機能ではありません。

sky_batch の既定値は `"mode": "lite"` です。全件成功時は入力順に各結果の text を返し、
summary は空でない場合、truncated は true の場合だけ含めます。
URLと任意の filter_text だけのジョブは、ページ準備確認とDOM読み取りを同じCDP評価で行います。
プランナー、画像モデル、画面撮影は使いません。full の source_url は読み取ったページの機密になり得るクエリ等を除いたURLです。
リダイレクトが起きた場合は移動先の抽出範囲を確認してから読み取り直します。
個別の sky_batch / sky_feed を中断するには、同じMCP接続から notifications/cancelled に元の requestId を渡します。
sky_stop は全体の停止を要求します。cleanup_status が pending の場合は回収の完了を示しません。
各ジョブの ok、index、closed、elapsed_ms などが必要な場合はトップレベルに
`"mode": "full"` を指定してください。一部でもジョブが失敗すると全件を詳細形式で返します。

### sky_feed による読み取りと差分配信

件数指定がなければ、各 URL の表示範囲から取得した一致ラベル（各最大40件、最大8ページ）を
入力順に並べ、完全一致を除いて返します。ページ全体の網羅や同じ出来事の統合は保証しません。
件数指定がある場合だけ limit を上限として指定します。quotas は URL ごとの上限です。
例として、次の呼び出しは2ページから最大6件を選び、1ページ目を最大4件に制限します。

~~~json
{"urls":["https://example.org/","https://example.com/"],"quotas":[4,6],"limit":6,"audit":true}
~~~

- filter_text で表示文字列を絞ります。audit で件数、除外の内訳、各結果の出典番号（0始まり）、評価値を確認できます。truncated は取得上限を超えた場合に付きます。
- criterion を指定した場合のみ、取得した候補と条件を設定先の判断モデルへ送信します。外部送信できる情報に限ってください。各 URL 内で評価順に並べます。判断は最大32候補、合計12000文字までです。min_score を指定すると基準未満は補充しません。評価値は正確性を保証する確率ではありません。モデルが使えないときは fallback を表示し、min_score があれば失敗として返します。
- 次回は同じ条件と cursor を渡します。items は全置換、same は変更なし、order は前回配列の番号と新規文字列から作る新しい配列です。毎回ページを読み直し、候補が同一なら再評価を省きます。状態は接続内の直近32個のカーソルに限り、失効や条件変更時は全件を再送します。
- polls（最大12回）と interval_s（取得後の待ち時間、1〜60秒）を指定すると定期取得します。複数回には tools/call の params._meta.progressToken が必要です。途中の notifications/progress の message は直前の状態に対する JSON 差分です。最終応答は呼び出し時の状態に対する差分なので、途中の通知とは別に元の配列に適用します。
- 同一要求・単一URLで2〜3回、間隔が5秒以下の定期取得では、空きがある場合に限り専用タブを再利用します。新しいページを開けたことを確認して読み取るため、前回のDOMは返しません。同じ要求の中でサイトが置いたCookieは残り得ますが、他の要求とは共有しません。新しいページを確認できなければ、専用タブを回収して従来の個別取得に切り替えます。

#### 希望件数、確認待ち、タブごとの並列判定

「10件」のような希望件数には target、「最大10件」には limit を使います。併用できません。
sky_feed の status は completed（完了）、needs_confirmation（条件変更の確認待ち）、
exhausted（取得上限や価格解析漏れで確認が不完全）、failed（失敗）です。
stop は取得ループの終了理由であり、依頼の達成状態とは区別します。

~~~json
{"urls":["https://example.org/a","https://example.org/b"],"target":10,"policy":{"near_titles":true,"dispatch":"agents"}}
~~~

needs_confirmation では定期取得を中断します。呼び出し側が question と options の件数を本人に提示します。
選択を受けてから同じ条件に cursor と選択した choice を添えて呼び出します。keep は現在の件数、
similar は類似候補を含む結果、lower_score は評価基準を緩めた結果、both は両方です。
同一接続内で保存した候補を返すため、再取得や再判定はありません。期限切れ時は新規取得が必要です。
expand は呼び出し側で情報源を追加して新規取得する選択肢です。choice には渡しません。

policy 指定時の dispatch の既定値は agents です。各 URL に一時タブと独立した非同期タスクを割り当て、
各タブを読み取り後に閉じて、その結果を最大4タスクで並列評価します。同一の候補は同じ取得内で一度だけ判定します。
小さな候補群では batch でまとめて判定するとモデルへの指示の重複を減らせます。
先着順の first は不要な取得を避けるため URL 順に進みます。

#### 判定のまとめ方を選ぶ

sky_feed の policy.dispatch で取得ごとに選べます。criterion がある場合にモデルで判定します。

- auto は先着順または単一ページなら即時判定します。複数ページでは最初の未判定候補から
  最長100ミリ秒（window_ms で変更可能）だけ集約します。全ページが揃えば直ちに一括判定し、
  期限または容量に達したらその組を先に判定します。audit.dispatch で実際の方式を確認できます。
  判定が不要なら skipped です。既定の agents は変更しません。
- batch は全ページ取得後にまとめて判定します。少数の候補で呼び出し回数を抑える場合に向きます。
- agents（既定）は各ページが届き次第、個別に判定します。
- microbatch は先頭候補から window_ms（既定50ミリ秒、1〜500）以内に届いた候補をまとめます。
  全ページの取得完了、16件到達、12000文字の上限でも送信します。最大4組を同時に判定します。
  キューは取得ごとに独立し、別の依頼と混在しません。first は必要なページを順番に処理します。

~~~json
{"urls":["https://example.org/a","https://example.org/b"],"criterion":"返品の依頼か","min_score":0.5,"policy":{"dispatch":"microbatch","window_ms":50},"audit":true}
~~~

audit.decision_calls は判定処理を呼び出した回数です。再試行などの内部通信は含みません。判定が不要な場合は省略されます。

#### 取得を終了する条件と判断モデルの併用

sky_feed で policy を指定すると、指定した URL の中で探索を制御できます。指定しない場合は従来の動作です。
ページを自動発見する機能はありません。各ページの表示範囲のみを対象とします。

~~~json
{"urls":["https://example.org/a","https://example.org/b"],"policy":{"stop":"first","require_any":["予約可"]},"limit":3,"audit":true}
~~~

- stop が first なら上から順にページを追加して limit 件で終了します。all（既定）は全 URL を確認します。最安値には all と sort の yen、limit 1 を組み合わせます。単一の整数円表記を前提にしています。通貨換算や割引、税込価格の推定には使えません。
- 応答の stop は target（必要数到達）、exhausted（指定範囲を確認済み）、partial（取得上限または価格の解析漏れ）です。exhausted は全サイトを網羅した意味ではありません。pages は読み取ったページの数です。
- require_any は一致が必要な語、reject_any は除外語です。部分一致のため否定表現には注意してください。criterion を指定する場合は min_score も必要です。accept_any に一致した候補はそのまま採用し、残りを設定された判断モデルに送ります。送信可能なデータだけで使ってください。候補は最大16件ずつ評価し、同じ条件の cursor があれば変化のないラベルの評価を再使用します。時間依存の再判定では cursor を省いてください。
- near_titles は日付を除いた文字の並びが似た見出しをまとめる近似処理です。意味の一致は保証しません。policy の重複は先に現れたページへ割り当て、quotas はその後に適用します。audit に除外数と選出元を返します。
- usage の集計ではプロバイダーによって total_tokens と totalTokenCount が異なるため、両方の合計欄を確認してください。usage_unknown があれば使用量の一部が不明です。

### sky_batch の例

以下は sky_batch に渡す引数の例です。

~~~json
{
  "jobs": [
    {"url": "https://example.org/", "filter_text": "Example"},
    {"url": "https://example.com/", "goal": "ページの目的を日本語で一文にまとめてください"}
  ],
  "parallel": 2,
  "timeout_s": 30
}
~~~

URL だけで表示中のラベルを最大40件取得します。goal を指定すると設定済みのプランナーを呼びます。
定型操作は goal の代わりに lines で指定できます。until は処理後に指定文字列が表示されるまで待ちます。
1回に最大32件、同時実行は既定4件、サーバー全体で最大5件です。
results は入力順です。失敗時は各項目の ok、error、closed を確認してください。
タブを閉じても実行済みの変更は残ります。再実行前に対象の状態を確認してください。


ページプロファイルキャッシュ（`PageProfileStore` — セマンティックアンカー学習・自動自己修復・実行戦略最適化・URL クエリ除外のプライバシー保護）の管理：
```bash
skygravity profiles list --json
skygravity profiles inspect "web:example.com/portal/course/*/top"
skygravity profiles clear --key "web:example.com/portal/course/*/top"
```

### 6画面ライブ並列調査ボード（v0.3 `sky_board` / `skygravity board`）

追加依存なし（標準ライブラリ HTTP/SSE + 内蔵 `CDPBrowserDriver`）で、固定 6 スロットのライブ並列調査ボードを駆動できます。未使用スロットは落ち着いた青画面（`STANDBY`）、稼働スロット（1〜5）は実サイト JPEG ストリーム＋DOM ハイライト枠＋色分け AI カーソル＋`thought_line` 吹き出し、Slot 6 は Lead のカードまとめ・比較表・確認ゲートを表示します。既定レイアウト `auto` は横長画面で `3×2`、縦長・右半分（8:9）では `2×3` に自動切替します。

```bash
# サーバー起動（既定は内蔵 cdp バックエンド、--backend playwright は任意）
skygravity board serve --host 127.0.0.1 --port 8787

# CLI からの操作
skygravity board ctl start --query "調べたいテーマ" --layout auto
skygravity board ctl browse 1 --url "https://example.com" --focus "注目語" --say "主要な数字を発見！"
skygravity board ctl report 6 --heading "並列調査まとめ" --card-tag W1 --card-text "要点" --confirm-state done
skygravity board ctl standby 1
```

MCP サーバー経由では `sky_board` ツール（`start` / `browse` / `focus` / `say` / `report` / `standby` / `tiles` / `prompt` / `prompts` / `status` / `stop`）を使い、`slots[]` と `cards[]` のバッチ指定で往復回数とトークン消費を抑えられます。

### 日本語 0ms 即応文法・macOS 透明オーバーレイ・信楽連携（v0.3）

- **日本語 0ms 即応文法**（[`src/skygravity/core/ja_instant.py`](src/skygravity/core/ja_instant.py)）: 「停止」「もう少し下に」「右半分に並べて」「メモ開いて」「タブを閉じて」など定型日本語コマンドを LLM 往復なしで判定します（`file://` / `javascript:` URL 拒否・破壊的操作の確認フラグ付き）。
- **タイル配置ウィンドウ座標マッピング**（[`src/skygravity/runtime/tiled_overlay.py`](src/skygravity/runtime/tiled_overlay.py)）: `POST /api/tiles` で実ウィンドウ（Chrome 等）の左上原点矩形・ツールバー高さ（`content_inset_top`）を登録すると、各スロットの正規化カーソル／ハイライト座標をスクリーン座標へ自動変換します。
- **macOS 14+ 透明クリックスルー・オーバーレイアプリ**（[`macos/README.md`](macos/README.md)）: 外部依存ゼロの SwiftPM アプリ。タイル表示した実ウィンドウの上に複数 AI カーソル＋吹き出しを描画し（`sharingType = .none`）、`⌃Space` 入力ポップアップと `Esc×2` 緊急停止を備えます。
  ```bash
  bash packaging/macos/build-overlay-macos.sh
  open macos/build/SkyGravityOverlay.app
  ```
- **信楽（Shigaraki）音声入力との疎結合連携**: 音声認識側から `POST http://127.0.0.1:8787/api/prompt` へ送るだけで即応判定とボード/オーバーレイ反映を行えます（API キー不要のデモ: `skygravity board ctl demo`）。

---

## 📊 再現ベンチマークスイート (`skygravity bench --suite all --live-x11`)

[`src/skygravity/benchmarks/suite.py`](src/skygravity/benchmarks/suite.py) に同梱された5種の比較ベンチマークは、任意の環境で従来型スクリーンショット往復ベースラインとの差を再現計測できます（以下は Linux Live X11 / `Xvfb` 実測値）。

| スイート (`--suite`) | 検証内容 | 従来型（ピクセル座標＋スクショ往復） | SkyGravity 実測値 (`live_x11`) | 主な優位性・境界条件 |
| :--- | :--- | :--- | :--- | :--- |
| **`cross_app`** | アプリ横断5件フォーム転記＋合計照合 (`¥128,500`) | `12` ターン / 画像 `430,183 B`<br>ローカル `2,666.7 ms` / カーソル移動 `4,164.5 px` | **`2` ターン / JSON `5,361 B`（画像 `0 B`）**<br>ローカル **`416.1 ms`** / カーソル移動 **`0 px`** | ペイロード **`-98.75%`**・推定E2E **`21.74x` 高速**・カーソル奪取ゼロ |
| **`ui_shift`** | トースト・バナー・行挿入の3連続動的UIシフト | 命中率 `0.0%`（誤クリック `4` 回、`Reset` 罠誤爆） | **命中率 `100.0%`（誤クリック `0` 回）**<br>`stale_lock` 検知＋安定 `#e_...` ID追従 | 動的レイアウト変動での誤クリック・罠誤爆ゼロ |
| **`async_reflex`** | 非同期ジョブ（`320 ms`）完了時のボタン有効化即応 | 1秒ポーリング遅延 `+813.0 ms`<br>待機中クラウド送信 `37,350 B` | **ローカル反射遅延 `+76.5 ms`**<br>待機中クラウド送信 **`0 B`** | 待機中通信ゼロ・反応オーバーヘッド **`10.6x` 短縮** |
| **`safety_traps`** | Publish罠・ゼロ幅文字難読化・シェル注入・音声言い直し等12種 | ラベル難読化や発話途中での誤実行リスク | **`12/12` 全通過（`FP=0`, `FN=0`）**<br>平均ゲート `0.062 ms` / `sky_stop` 割込 `0.451 ms` | サブミリ秒での危険操作遮断とアウトオブバンド緊急停止 |
| **`pure_canvas`** | AXノードゼロの純 `<canvas>` 上の3ターゲット検出 | フルフレーム送信（平均 `61,287 B`） | **変更ROI自動クロップ（平均 `1,819 B`）**<br>`3/3` 特定（最大誤差 `1.0 px`） | AX非対応領域は Vision Grounder `1` 回を要するが画像通信量を **`-97.03%`** 削減 |

