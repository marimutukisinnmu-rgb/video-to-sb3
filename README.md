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

## MP4からPen SB3までを一括生成・途中再開

MP4から本家Scratch PenプレイヤーのSB3までを、1つのコマンドで生成できます。

```powershell
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3
```

既定では `output_pen.sb3.work/` に作業データを保存します。

- `input.txt`: 前回の入力動画の絶対パス
- `output.txt`: 前回の出力SB3の絶対パス
- `intermediate.vtsb3`: 再利用するVTSB3
- `session.json`: 入力ファイル情報・VTSB3生成条件・処理状態

生成したVTSB3は成功後も削除しません。同じコマンドを再実行すると、入力MP4（パス・サイズ・更新日時）とVTSB3生成条件が一致する場合は保存済みVTSB3を再利用し、Pen SB3生成から再開します。**`--scale`、`--every`、`--palette`、`--threshold`、`--loop` の変更ではMP4の再変換は発生しません。** そのため、project.json上限を超えた場合は `--scale 3` を付けて同じコマンドを再実行すればOKです。

```powershell
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3 --scale 3

# project.json上限を5,100,000 bytesに変更して再試行
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3 --scale 2 --every 1 --size 5100000
```

`--size` はproject.jsonの生成上限をバイト単位で変更します。これはツール側の検査上限であり、5,000,000 bytesを超えるファイルがScratch Web版で受け入れられることを保証しません。Scratch Web版向けには既定値を維持してください。オフライン環境で上限を解除する場合は `--no-project-json-limit` を使います。

保存済みVTSB3を明示的に作り直す場合は `--rebuild-vtsb3` を指定します。入力MP4が変更された場合や、幅・高さ・FPS・fit・キーフレーム間隔・圧縮レベルを変更した場合もキャッシュは自動的に無効になります。

作業フォルダーを別ドライブに置く場合は `--work-dir` を指定できます（旧名 `--temp-dir` も互換用に受け付けます）。

```powershell
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3 --work-dir E:\video-to-sb3-work
```

この再開機能は、VTSB3の生成が完了した後のPen生成失敗・中断から再開するものです。MP4からVTSB3を作成している最中にプロセスが強制終了した場合、その変換段階は最初からやり直します。変換解像度・FPS・画面比率・キーフレーム間隔・圧縮レベルと、Pen側の設定およびサイズ上限を指定できます。

## 容量保証モード `--palette fit`

`project.json` が上限(既定5,000,000 bytes)に収まるよう、画質を自動調整するモードです。480×360・30 FPS・9000フレーム(5分)を `--scale 1 --every 1` で収めることを想定しています。NumPyが必要です。

```powershell
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3 --palette fit --scale 1 --every 1
```

- 40×40のタイルを四分木で分割し、変化した部分だけを1トークン1文字で記録します(最小1px、32色)。
- 1フレームあたりの文字数を均等配分し、余った分は後のフレームへ繰り越します(9000フレームなら平均約550文字、1フレーム最大1500文字)。
- 次の4コマも先読みして、長く画面に残る場所を優先して塗ります(再生の重さは変わりません)。
- **非可逆です。** 場面転換や画面全体が動く映像では粗くなり、静止に近い場面は数フレームかけて鮮明になります。小さい文字は読めないことがあります。
- 再生は `timer` 基準です。描画が遅れた場合は、次の画面更新で複数フレーム分をまとめて描き、再生時間を保ちます。
- 解像度は480×360固定で、`--scale` は1のみです。`analyze_pen.py` はこのモードに対応していません。

### 本家Scratchで重いとき

再生は32色の四角いコスチュームをスタンプする方式です。それでもかくつく場合は、`--max-frame-chars 800` のように1フレームの最大文字数を下げてください(既定1500)。場面転換の描画量が減る代わりに、鮮明になるまで少し時間がかかります。

### GPU(CUDA)で圧縮する

`--gpu` を付けると、fitモードの圧縮計算をCuPyでGPU実行します。MP4→VTSB3の変換と書き出しはCPUのままです。GeForce GTX 900番台(Maxwell)はCUDA 12系を使ってください(13系は非対応)。

```powershell
py -m pip install "cupy-cuda12x[ctk]"
py tools\bench_fit.py output_pen.sb3.work\intermediate.vtsb3
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3 --palette fit --gpu
```

`bench_fit.py` は同じ100フレームをCPUとGPUで圧縮して時間を表示します。速い方を使ってください。初回はGPUカーネルのコンパイルで開始が遅くなります。

## 1px精度を維持する16色Penモード `--palette pen-fit16`

`color16` と同じ適応16色パレット・全画素量子化を行い、既存の高効率カラー16色コーデック（RLE・差分・局所ビットパッキング・8×8タイル差分）で保存する1px精度プロファイルです。以前の四分木専用形式より、一般的な動画でデータ量を抑えやすい方式です。

```powershell
python -m video_to_sb3 convert-pen input.mp4 -o output_pen_fit16.sb3 --palette pen-fit16 --scale 1 --every 1 --size 5000000
```

- 入力は480×360固定、`--scale 1` 専用です。各フレームの480×360画素すべてを16色へ量子化します。
- 全フレームを保持するには `--every 1` を指定します。
- 量子化後のピクセルを平均化・間引き・省略しません。差分スキップは直前フレームと完全一致する画素・領域だけに使います。
- 描画は本家Scratch標準Pen拡張のみです。Stamp・動画コスチューム・コスチューム切替は使用しません。
- 既存のcolor16と同じ圧縮・描画プレイヤーを使うため、四分木版より容量を抑えやすくなります。ただし、動画内容によっては5MBを超えることがあります。
- `--gpu` を指定するとCuPyで16色量子化をGPU実行します。`--parallel-workers` でRLE行エンコードのプロセス数を指定でき、省略時（または0）はCPUに応じて最大4プロセスを使います。NumPyが必要です。

```powershell
python -m pip install "cupy-cuda12x[ctk]"
python -m video_to_sb3 convert-pen input.mp4 -o output_pen_fit16.sb3 --palette pen-fit16 --scale 1 --every 1 --size 5000000 --gpu --parallel-workers 4
```

`--gpu` は量子化処理に使い、行エンコードはCPUプロセスへ分散します。GPUが速くなるかは転送時間や動画内容にも左右されるため、CPUのみの実行とも比較してください。

このモードの「1px精度」は、元RGBを完全再現する意味ではなく、適応16色へ量子化した後の各画素を1つも省略せず保持する意味です。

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

このSB3には動画フレーム用のコスチュームを作りません。ステージの `video data` リストにPen用RLE文字列を持ち、非表示の描画スプライトが標準Penブロックで線を描きます。描画スプライトには透明な通常コスチュームが1つだけあります。

`three-tone` / `ordered` は色・差分スキップを2ビット、ラン長を4ビットにまとめた64進トークンで保存します。短いランは1文字、長いランは追加1〜2文字です。Scratch側では差分トークン `3` の範囲を描き直さず、変化した区間だけをPenで上書きします。差分の方が大きくなるフレームは自動的にフルフレームへ切り替え、一定間隔でもフルキーフレームを挿入して画面をクリアします。行区切りも保存せず、幅に達したら次の行へ進みます。

`bw` はさらに容量を削る専用形式です。白黒画像では横方向のランごとに色が交互になる性質を利用し、色コードを毎回保存せず、最初のランだけに開始色を含めます。ラン長は1文字（64進）で表し、長いランだけ追加2文字を使います。行区切りも保存せず、幅に達したら次の行へ進みます。この形式はフレーム差分を使わず、各フレームを独立して格納します。写真や細かいノイズが多い映像では効果が小さいことがありますが、アニメ・図形・字幕など横方向の同色領域が多い映像では大幅に小さくなります。VTSB3 v1の形式自体は変更せず、従来のVTSB3ファイルをそのまま読み込めます。

### 自動16色カラー圧縮

通常の既定値は `color16` です。動画の複数フレームをサンプリングして代表色16色を自動生成するため、白黒ではなくカラーのまま圧縮できます。

```powershell
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3 --palette color16 --scale 2 --every 1 --size 5000000
```

16色への量子化なので元動画と完全一致する色数ではありませんが、固定の白黒・灰色パレットではありません。

### 超圧縮の白黒モード

Scratch Web版の5,000,000 bytes制限を狙う場合は、まず次を試してください。

```powershell
py -m video_to_sb3 convert-pen input.mp4 -o output_pen.sb3 --palette bw --scale 2 --every 1 --size 5000000
```

白黒モードはさらにランの色が交互になる性質を使って色コード自体を省略します。白黒モードはラン長を64進の1文字（長い場合のみ追加2文字）で保存します。文字表はScratchリストに保持し、標準Scratchブロックの `item # of` で復号します。画像の色数を白黒に限定する代わりに、通常のRLEより大きく削減できます。`--palette three-tone` は階調を維持した従来の差分RLEを使います。

### 描画方式

- 既定の `color16` は、動画内の代表色をサンプリングして16色の適応パレットを生成します。RGBをパレット番号へ変換してから圧縮するため、白黒ではなくカラーで描画します。
- カラー16色圧縮はRLE・Delta Skip・可変ビット幅パッキングに加え、前フレームと完全一致する8×8タイルを検出するTile-based Deltaを自動併用します。変更のないタイルは専用1文字を各走査行に置き、Scratch側は前フレームのPen描画を残したまま8ピクセル分をスキップします。横に3タイル以上連続する場合は通常のDelta Skipの方が短いため、自動的にそちらを選びます。
- カラー16色圧縮はRLE・Delta Skip・可変ビット幅パッキングを自動併用します。同色の連続部分はRLE、前フレームと同じ部分はDelta Skipを使います。前フレームと完全一致するフレームは4文字のR017、前フレームと一致する行は1文字の行スキップトークンで参照します。変更された区間は局所パレットの色数を調べ、2色なら1bit、4色なら2bit、8色なら3bit、16色なら4bitで詰める候補を作り、RLEと実際のシンボル数を比較して最小の方式を選びます。低ビット幅モードは局所パレット表を記録し、RLEの方が小さい区間は従来どおりRLEにします。ラン長は65ピクセルまでは1文字、66以上は5bit単位の継続ビット付きVarintで必要な分だけ保存します。新形式はC017/E017で、旧C016/E016もPythonデコーダーで読み取れます。
- ネイティブPen SB3は先頭フレームだけをキーフレームとして保存し、以降は動画データの順番どおりに差分を適用します。VTSB3の定期キーフレーム位置でもPen側の差分をリセットせず、前フレームと同じ画像・行の参照を優先します。
- パレット色はSB3内の `color palette` リストに保存します。Scratch標準Penブロックがリストから色を読み出して描画します。
- `three-tone` と `ordered` は従来どおり白黒・灰色の階調モードです。`bw` は白黒専用の最小容量モードです。
- 1フレームを描くカスタムブロックは「画面を再描画せずに実行する（warp）」を有効にしています。待ち時間やフレームタイマーはそのブロックの外側で処理します。
- 再生開始時にScratchの `timer` 値を `start time` に保存し、再生中は `timer` 自体をリセットしません。各フレームの期限を `deadline = start time + frame × (1 / FPS)` で計算し、期限より早い場合だけ差分を待ちます。描画が期限を超えた場合は余分に待たず、遅れを次のフレームへ積み増さない方式です。ループ再生では周回ごとに `start time` を更新します。

### 品質・再生設定

既定の `--scale 2` は480×360を240×180に平均縮小し、Penサイズ2でステージ全体に描きます。

| オプション | 既定値 | 動作 |
|---|---:|---|
| `--scale` | 2 | 縮小率。1なら480×360、4なら120×90 |
| `--every` | 1 | 何フレームごとに1枚採用するか |
| `--palette` | color16 | `color16`、`bw`、`three-tone`、`ordered`、`fit`、`pen-fit16` |
| `--threshold` | 128 | `bw` の白黒しきい値（0〜255） |
| `--loop` | off | 最後まで再生したら先頭へ戻る |
| `--size` | 5,000,000 | project.jsonのサイズ上限をバイト単位で指定 |
| `--max-project-json-mib` | 未指定 | project.jsonのサイズ上限をMiB単位で指定（旧オプション） |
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
