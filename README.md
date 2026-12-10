# video-to-sb3

動画をRGB24フレームへ変換し、RLEとXORフレーム差分を使ってVTSB3へ圧縮するPythonツールです。VTSB3の復元に加え、**本家Scratchの標準Pen拡張だけで映像を描画するSB3**を生成できます。

## 必要環境

- Python 3.10以降
- FFmpeg / FFprobe（動画変換・MKV復元に必要）
- NumPy（任意。圧縮とPen画像変換を高速化）
- Node.js 20以降（既存JavaScriptデコーダーのテスト用）

インストール:

```powershell
py -m pip install -r requirements.txt
```

## 動画変換・復元

```powershell
py -m video_to_sb3 input.mp4 -o output.vtsb3
py -m video_to_sb3 restore output.vtsb3 -o restored.mkv
```

変換既定値は480×360、30 FPSです。この既定値は変更していません。VTSB3 v1には音声トラックがないため、復元されるのは映像のみです。

## 本家Scratch Penプレイヤーを生成する

まず動作確認用の小さなデモSB3を生成するには:

```powershell
py tools/build_pen_demo.py
```

`dist\\native_scratch_pen_demo.sb3` が生成されます。本家Scratchに読み込んで、緑の旗で動くPen描画の確認に使えます。


```powershell
py -m video_to_sb3 build-pen output.vtsb3 -o output_pen.sb3
```

生成SB3は本家Scratchのエディターへ読み込んで、緑の旗で再生します。**拡張機能リストは `["pen"]` のみ**です。TurboWarp専用JavaScript拡張、WebGL、Canvas、PenSkin内部APIは使いません。

このSB3には動画フレーム用のコスチュームを作りません。ステージの `video data` リストに1フレームずつPen用RLE文字列を持ち、非表示の描画スプライトが標準Penブロックで線を描きます。描画スプライトには透明な通常コスチュームが1つだけあります。

### 描画方式

- 画像を縮小・階調化し、各行を「色コード1桁 + 横幅3桁」のランレングスで符号化します。
- 色コード `0` は黒、`1` は白、`2` は行ごとに黒白を切り替える中間調です。
- 行末は `///`、行間は空白1文字で区切ります。
- Scratch側は行単位でRLEを読み、色を設定してPenを下ろし、横へ移動してPenを上げます。
- 1フレームを描くカスタムブロックは「画面を再描画せずに実行する（warp）」を有効にしています。待ち時間やフレームタイマーはそのブロックの外側で処理します。
- 再生タイマーをフレームごとにリセットし、描画にかかった時間を差し引いて残り時間だけ待ちます。描画が目標周期を超えた場合は無理に待たず、描画完了後に次のフレームへ進みます。

### 品質・再生設定

既定の `--scale 2` は480×360を240×180に平均縮小し、Penサイズ2でステージ全体に描きます。

| オプション | 既定値 | 動作 |
|---|---:|---|
| `--scale` | 2 | 縮小率。1なら480×360、4なら120×90 |
| `--every` | 1 | 何フレームごとに1枚採用するか |
| `--palette` | three-tone | `bw`、`three-tone`、`ordered` |
| `--threshold` | 128 | `bw` の白黒しきい値（0〜255） |
| `--loop` | off | 最後まで再生したら先頭へ戻る |
| `--max-project-json-mib` | 未指定 | project.jsonのサイズ上限。未指定なら5,000,000 bytes |
| `--no-project-json-limit` | off | project.json上限を解除（オフライン版向け） |

例:

```powershell
# 480x360をそのままPenで描く（データ量・描画量が増える）
py -m video_to_sb3 build-pen output.vtsb3 -o output_pen_full.sb3 --scale 1

# 120x90へ縮小して容量を減らす
py -m video_to_sb3 build-pen output.vtsb3 -o output_pen_small.sb3 --scale 4

# 2フレームごとに1枚採用し、再生FPSも半分にする
py -m video_to_sb3 build-pen output.vtsb3 -o output_pen_half.sb3 --every 2

# 白黒2値で符号化する
py -m video_to_sb3 build-pen output.vtsb3 -o output_pen_bw.sb3 --palette bw --threshold 128
```

`--every` はフレームを間引くので、動画の再生時間は原則維持されますが、動きは粗くなります。30 FPSを超える出力FPSは拒否します。

### 生成前の容量・描画量解析

```powershell
# 既定設定と同じ条件で、約1秒ごとに1フレームをサンプル
py tools/analyze_pen.py output.vtsb3

# 全フレームを調べて、project.jsonサイズをより正確に推定
py tools/analyze_pen.py output.vtsb3 --sample-every 1

# 生成条件を変えて比較
py tools/analyze_pen.py output.vtsb3 --scale 4 --every 1 --palette three-tone
```

解析結果はRLEサイズとPen描画命令数の推定です。Pen命令数は色設定・Pen down/up・移動・カウンター更新などの概算で、レポーターブロックの評価回数は含みません。実際のScratchでのFPSを保証するものではありません。容量の最終判定は `build-pen` が生成時に行います。

### Scratch Web版のサイズ制限

Scratch Web版では `project.json` に5,000,000 bytes（5 MB）の上限があります。ビルダーもこの値を既定にし、超える場合は途中で停止して不完全なSB3を残しません。サンプリング解析は概算なので、境界付近では生成時の正確なサイズ確認が必要です。

Scratch Desktopなどオフライン環境向けには `--no-project-json-limit` で上限を解除できます。ただし、非常に大きいプロジェクトは読み込み時のメモリ使用量も増えます。Web版ではこのオプションを使用しないでください。

VTSB3ファイルをScratchブロックだけでローカルから直接開くことはできないため、Pen専用SB3には動画データをプロジェクト内のリストとして埋め込みます。元のVTSB3を変更することはありません。

## 旧方式

### コスチューム方式（互換・検証用）

`build-scratch` は1フレーム＝1コスチュームの旧方式です。長い動画ではコスチュームが大量になるため、Penプレイヤーの生成には `build-pen` を使用してください。

```powershell
py -m video_to_sb3 build-scratch output.vtsb3 -o output_costumes.sb3
```

### TurboWarp用JavaScriptプレイヤー（別系統の旧試作）

`extensions/vtsb3player.js` はTurboWarp専用の従来試作です。本家Scratch Penプレイヤーの描画経路では使用しません。

## テスト

```powershell
py -m compileall -q video_to_sb3 tools tests
py -m unittest discover -s tests -v
node --check extensions/vtsb3_decoder.js
node --check extensions/vtsb3player.js
node tests/test_player_js_decoder.cjs
```
