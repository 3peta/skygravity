# SkyGravityOverlay (macOS 14+)

タイル表示した実ウィンドウ（Chrome/Chromium 等）の上に、**透明・クリックスルー・画面キャプチャ非写り込み (`sharingType = .none`)** のオーバーレイを重ねて、複数 AI カーソル＋タチコマ風 `thought_line` 吹き出しを 60fps 表示する軽量 SwiftPM アプリです。

外部依存ゼロ（AppKit / SwiftUI / Carbon / ApplicationServices / CoreGraphics のみ）で、Xcode 本体なし・Command Line Tools だけでビルドできます。

## 必要環境

- macOS 14.0+ (Sonoma 以降)
- Swift 5.9+ (Xcode Command Line Tools: `xcode-select --install`)
- 実ウィンドウの整列（AXUIElement）を使う場合: **システム設定 > プライバシーとセキュリティ > アクセシビリティ** で `SkyGravityOverlay.app` を許可（未許可時は仮想タイル座標に自動フォールバック）

## ビルド・テスト

```bash
# コアロジック単体テスト
swift test --package-path macos

# リリースビルド & .app バンドル作成（アドホック署名）
bash packaging/macos/build-overlay-macos.sh
# 署名IDを指定する場合:
# SIGN_IDENTITY="Developer ID Application: ..." bash packaging/macos/build-overlay-macos.sh
```

## 起動手順

1. Python 側ボードサーバーを起動（API キー不要でデモ可能）:

   ```bash
   skygravity board serve --port 8787
   ```

2. オーバーレイを起動:

   ```bash
   open macos/build/SkyGravityOverlay.app
   ```

   接続先を変える場合:

   ```bash
   SKYGRAVITY_BOARD_URL=http://127.0.0.1:8787 open macos/build/SkyGravityOverlay.app
   ```

3. メニューバーのアイコンから操作:
   - **入力ポップアップ (`⌃Space`)**: 日本語コマンドを入力（定型表現は 0ms 即応文法で判定）
   - **Chromeウィンドウを右半分にタイル配置 / 全画面にタイル配置**: 最大 6 ウィンドウを整列して座標を `/api/tiles` へ送信
   - **デモ再生（6カーソル＋吹き出し）**: `POST /api/demo` を呼び、実ブラウザや API キーなしで動作確認
   - **緊急停止 (`Esc×2`)**: どこからでも 0.65s 以内の `Esc` 2連打で `/api/stop` を送信

## 信楽（Shigaraki）音声入力との疎結合連携

音声認識側からは `POST http://127.0.0.1:8787/api/prompt` へ 1 行投げるだけで連携できます。

```bash
curl -sS -X POST http://127.0.0.1:8787/api/prompt \
  -H 'Content-Type: application/json' \
  -d '{"text":"もう少し下に","source":"shigaraki","platform":"macos"}'
```

レスポンス例（定型日本語コマンドの場合）:

```json
{
  "ok": true,
  "seq": 1,
  "source": "shigaraki",
  "text": "もう少し下に",
  "matched_instant": true,
  "kind": "dsl",
  "intent": "scroll_down",
  "commands": ["scroll 0 -3"],
  "needs_confirmation": false,
  "thought_line": "ちょっと下に動かすね",
  "latency_ms": 0.08
}
```
