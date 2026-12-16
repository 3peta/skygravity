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

パフォーマンスベンチマークの実行：
```bash
skygravity bench
```

音声・UI 監視セッションの開始：
```bash
skygravity run
```

MCP サーバーモードの起動：
```bash
skygravity mcp
```
