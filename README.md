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

MCP ツールには従来の `sky_observe` / `sky_diff` / `sky_act`（背景 CDP タブ指定用の `tab_id` 引数対応）に加え、複数タブの背景ライフサイクル管理および `asyncio` 並列実行を行う **`sky_tabs`**（`list` / `open` / `close` / `batch_parallel`）が含まれます。各タブは独立した `TabSession`（専用 `SceneGraph`・`TargetResolver`・`SafetyGate`・パータブ WebSocket プール）で実行され、OS フォーカスを奪いません。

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

ページプロファイルキャッシュ（`PageProfileStore` — セマンティックアンカー学習・自動自己修復・実行戦略最適化・URL クエリ除外のプライバシー保護）の管理：
```bash
skygravity profiles list --json
skygravity profiles inspect "web:example.com/portal/course/*/top"
skygravity profiles clear --key "web:example.com/portal/course/*/top"
```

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

