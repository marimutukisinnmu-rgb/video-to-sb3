# video-to-sb3

動画をRGB24フレームへ変換し、RLEとXORフレーム差分を使ってVTSB3へ圧縮するPythonツールです。VTSB3の復元、ネイティブScratch向けの検証、TurboWarp用の旧プレイヤー試作を含みます。

## 必要環境

- Python 3.10以降
- FFmpeg / FFprobe（動画変換・MKV復元に必要）
- NumPy（任意。圧縮・Pen解析を高速化）
- Node.js 20以降（JavaScriptデコーダーのテスト用）

インストール:

```powershell
py -m pip install -r requirements.txt
```

## 動画変換・復元

```powershell
py -m video_to_sb3 input.mp4 -o output.vtsb3
py -m video_to_sb3 restore output.vtsb3 -o restored.mkv
```

変換既定値は480×360、30 FPSです。VTSB3 v1には音声トラックがないため、復元されるのは映像のみです。

## 本家Scratch Pen拡張だけで描画する方式

現在の目標は **Scratch公式のPen拡張ブロックだけで描画するSB3** です。TurboWarpのカスタムJavaScript拡張、PenSkin内部API、WebGL、Canvasは描画経路に使いません。

想定している描画ブロックは次のとおりです。

- `pen_clear`
- `pen_setPenColorToColor`
- `pen_setPenSizeTo`
- `pen_penDown`
- `pen_penUp`
- 標準の `motion_gotoxy` / `motion_changexby`

フレーム描画は「画面を再描画せずに実行する」を有効にしたカスタムブロック内で実行し、1フレーム分の描画が完了してから次のフレームへ進む構成を検討しています。

### なぜ先に描画量を測るのか

480×360は1フレーム172,800ピクセルです。1ピクセルずつPenブロックを実行する方式では負荷が大きすぎるため、横方向に連続する同色ピクセルを1本の線として描く「水平スパン方式」を第一候補にしています。

VTSB3のフレームは差分復元し、Scratch側へ渡す前にPen描画用のデータ形式へ変換する必要があります。実動画で水平スパン数が多すぎる場合は、画質と描画量を別途検討します。

解析コマンド:

```powershell
# 既定では約1秒ごとに1フレームを解析
py tools/analyze_pen.py output.vtsb3

# すべてのフレームを解析
py tools/analyze_pen.py output.vtsb3 --sample-every 1
```

出力される水平スパン数は、描画ブロック数の概算に使います。実際のScratchで30 FPSが出ることを保証する値ではありません。

### データ埋め込みの制約

本家Scratchの標準ブロックだけでは、PC上の任意の `.vtsb3` ファイルを直接開いて読み込めません。そのため、Penだけで動く完成版SB3には動画データをプロジェクト内へ格納する必要があります。

今回の例のような約1.66GBのVTSB3をそのままSB3へ入れる方式は現実的ではありません。動画データをPen描画に適した専用形式へ変換する工程が必要です。現時点ではこの専用形式と完成版Pen SB3は未実装です。

## 旧方式: 本家Scratch用コスチュームSB3

次のコマンドは旧来の検証用です。1フレーム＝1コスチュームになるため、9,321フレームの動画なら9,321コスチュームになります。今回のPen方式の代替ではありません。

```powershell
py -m video_to_sb3 build-scratch output.vtsb3 -o output_scratch.sb3
```

## 旧方式: TurboWarp専用Penプレイヤー

この拡張は既存のTurboWarp専用試作です。本家ScratchのPen拡張だけで描画する新しい方式とは別物であり、新方式の実装には使いません。

ローカル拡張サーバー:

```powershell
py tools/serve_player.py
```

TurboWarp URL:

`https://turbowarp.org/editor?extension=http%3A%2F%2Flocalhost%3A8000%2Fextensions%2Fvtsb3player.js`

## テスト

```powershell
py -m compileall -q video_to_sb3 tools tests
py -m unittest discover -s tests -v
node --check extensions/vtsb3_decoder.js
node --check extensions/vtsb3player.js
node tests/test_player_js_decoder.cjs
```
