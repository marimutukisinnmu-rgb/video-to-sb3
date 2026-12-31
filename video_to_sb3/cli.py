"""Command-line interface for VTSB3 conversion, restoration, and SB3 building."""
from __future__ import annotations
import argparse
import sys
from fractions import Fraction
from pathlib import Path
from .converter import ConversionError, convert_video, probe_video
from .restore import RestorationError, restore_to_mkv, restore_to_raw
from .scratch_sb3 import ScratchSB3Error, build_native_scratch_sb3
from .pen_sb3 import DEFAULT_PROJECT_JSON_LIMIT, PenSB3Error, build_pen_sb3
from .pipeline import convert_video_to_pen_sb3


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("整数を指定してください。") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("1以上の値を指定してください。")
    return number


def _check_fit_options(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Fail before the long MP4 conversion, not after it."""
    if args.palette not in {"fit", "pen-fit16"}:
        if args.gpu or args.max_frame_chars is not None:
            parser.error("--gpuは--palette pen-fit16 / fit専用、--max-frame-charsはfit専用です。")
        return
    if args.palette == "pen-fit16" and args.max_frame_chars is not None:
        parser.error("--max-frame-charsは--palette fit専用です。")
    if args.gpu:
        from .fit_sb3 import load_cupy

        try:
            load_cupy()
        except PenSB3Error as exc:
            parser.error(str(exc))

def _add_project_json_limit_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--size", type=_positive_int, metavar="BYTES",
        help="project.jsonのサイズ上限をバイト単位で指定（既定: 5,000,000）",
    )
    parser.add_argument("--max-project-json-mib", type=_positive_int,
                        help="project.jsonのサイズ上限（MiB。--sizeとは併用不可）")
    parser.add_argument("--no-project-json-limit", action="store_true",
                        help="project.jsonの上限を解除する（Scratchオフライン版向け。--sizeとは併用不可）")


def _resolve_project_json_limit(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int | None:
    if args.size is not None:
        if args.max_project_json_mib is not None or args.no_project_json_limit:
            parser.error("--sizeは--max-project-json-mib / --no-project-json-limitと併用できません。")
        return args.size
    if args.no_project_json_limit:
        return None
    if args.max_project_json_mib is not None:
        return args.max_project_json_mib * 1024 * 1024
    return DEFAULT_PROJECT_JSON_LIMIT

def _fps_value(value: str) -> Fraction:
    try:
        fps = Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise argparse.ArgumentTypeError("FPSは30、29.97、30000/1001のように指定してください。") from exc
    if fps <= 0:
        raise argparse.ArgumentTypeError("FPSは0より大きい値を指定してください。")
    return fps


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-to-sb3",
        description="動画をRGB24フレームへ変換し、RLE・XOR差分圧縮したVTSB3データを生成します。",
    )
    parser.add_argument("input", type=Path, help="入力動画（MP4 / MOV / WebMなど）")
    parser.add_argument("-o", "--output", type=Path, help="出力ファイル（例: output.vtsb3）")
    parser.add_argument("--width", type=_positive_int, default=480, help="出力幅（既定: 480）")
    parser.add_argument("--height", type=_positive_int, default=360, help="出力高さ（既定: 360）")
    parser.add_argument("--fps", type=_fps_value, default=Fraction(30, 1), help="出力FPS（既定: 30）")
    parser.add_argument("--fit", choices=("contain", "cover", "stretch"), default="contain",
                        help="画面比率: contain=黒帯 / cover=中央クロップ / stretch=引き伸ばし")
    parser.add_argument("--keyframe-interval", type=_positive_int, default=30,
                        help="最大キーフレーム間隔（既定: 30フレーム）")
    parser.add_argument("--compression-level", type=int, choices=range(0, 10), default=1,
                        metavar="0-9", help="zlib圧縮レベル（既定: 1。高速寄り）")
    parser.add_argument("--ffmpeg", help="FFmpeg実行ファイルのパス")
    parser.add_argument("--ffprobe", help="FFprobe実行ファイルのパス")
    parser.add_argument("--overwrite", action="store_true", help="既存の出力ファイルを上書きする")
    parser.add_argument("--no-manifest", action="store_true", help="JSONマニフェストを生成しない")
    parser.add_argument("--info", action="store_true", help="変換せずに入力動画の情報だけを表示する")
    return parser


def _count_sb3_costumes(path: Path) -> int:
    import json
    import zipfile
    with zipfile.ZipFile(path, "r") as archive:
        project = json.loads(archive.read("project.json").decode("utf-8"))
    return len(project["targets"][1]["costumes"])


def build_scratch_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="video-to-sb3 build-scratch",
        description="VTSB3から標準Scratchブロックだけで動くSB3を生成します。",
    )
    parser.add_argument("input", type=Path, help="入力VTSB3ファイル")
    parser.add_argument("-o", "--output", type=Path, required=True, help="出力SB3ファイル")
    parser.add_argument("--every", type=_positive_int, default=1,
                        help="何フレームごとに1枚をSB3へ含めるか（既定: 1、間引きなし）")
    parser.add_argument("--loop", action="store_true", help="動画を最後まで再生した後、先頭に戻って繰り返す")
    parser.add_argument("--overwrite", action="store_true", help="既存の出力ファイルを上書きする")
    parser.add_argument("--max-size-mib", type=_positive_int,
                        help="出力サイズ上限（MiB）。超えた場合は途中で中止する")
    args = parser.parse_args(argv)

    output = args.output.expanduser().resolve()
    max_size = args.max_size_mib * 1024 * 1024 if args.max_size_mib else None
    last_printed = -1

    def progress(decoded: int, total: int, included: int) -> None:
        nonlocal last_printed
        if decoded == total or decoded - last_printed >= 30:
            print(f"\rSB3生成中: {decoded:,}/{total:,} frames | コスチューム {included:,}",
                  end="", file=sys.stderr, flush=True)
            last_printed = decoded

    try:
        result = build_native_scratch_sb3(
            args.input,
            output,
            every=args.every,
            loop=args.loop,
            overwrite=args.overwrite,
            max_size_bytes=max_size,
            progress_callback=progress,
        )
        print("\n生成完了")
        print(f"SB3: {result}")
        print(f"サイズ: {result.stat().st_size:,} bytes ({result.stat().st_size / 1048576:.2f} MiB)")
        print(f"コスチューム数: {_count_sb3_costumes(result):,}")
        print("拡張機能: なし（標準Scratchブロックのみ）")
        print("再生: 緑の旗")
        return 0
    except (ScratchSB3Error, OSError, ValueError) as exc:
        print(f"\nエラー: {exc}", file=sys.stderr)
        return 2



def build_pen_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="video-to-sb3 build-pen",
        description="VTSB3から本家ScratchのPen拡張だけで動くSB3を生成します。",
    )
    parser.add_argument("input", type=Path, help="入力VTSB3ファイル")
    parser.add_argument("-o", "--output", type=Path, required=True, help="出力SB3ファイル")
    parser.add_argument("--scale", type=_positive_int, default=None,
                        help="縮小率（既定: 2、fit/pen-fit16は1。pen-fit16は480x360固定）")
    parser.add_argument("--every", type=_positive_int, default=1,
                        help="何フレームごとに1枚採用するか（既定: 1）")
    parser.add_argument("--palette", choices=("color16", "bw", "three-tone", "ordered", "fit", "pen-fit16"),
                        default="color16", help="Pen用の自動16色カラー/白黒/3階調/ディザ/ロスレス四分木16色方式")
    parser.add_argument("--threshold", type=int, default=128,
                        help="bwパレットの白黒しきい値（0〜255、既定: 128）")
    parser.add_argument("--loop", action="store_true", help="最後まで再生したら先頭に戻る")
    parser.add_argument("--gpu", action="store_true", help="CUDA(CuPy)で16色量子化する（pen-fit16 / fit）")
    parser.add_argument("--parallel-workers", type=int, default=0, help="RLE行エンコードのプロセス数（既定: CPUに応じて自動、0=自動）")
    parser.add_argument("--max-frame-chars", type=_positive_int, help="fitの1フレーム最大文字数（既定: 1500。小さいほど軽い）")
    parser.add_argument("--overwrite", action="store_true", help="既存の出力を上書きする")
    parser.add_argument("--max-size-mib", type=_positive_int,
                        help="SB3全体のサイズ上限（MiB）")
    _add_project_json_limit_arguments(parser)
    args = parser.parse_args(argv)
    _check_fit_options(parser, args)
    if args.scale is None:
        args.scale = 1 if args.palette in {"fit", "pen-fit16"} else 2

    if not 0 <= args.threshold <= 255:
        parser.error("--thresholdは0〜255で指定してください。")

    output = args.output.expanduser().resolve()
    max_size = args.max_size_mib * 1024 * 1024 if args.max_size_mib else None
    project_limit = _resolve_project_json_limit(parser, args)
    last_printed = -1

    def progress(decoded: int, total: int, encoded_bytes: int) -> None:
        nonlocal last_printed
        if decoded == total or decoded - last_printed >= 30:
            print(
                f"\rPen用データ生成中: {decoded:,}/{total:,} source frames"
                f" | 圧縮データ {encoded_bytes:,} bytes",
                end="", file=sys.stderr, flush=True,
            )
            last_printed = decoded

    try:
        result = build_pen_sb3(
            args.input,
            output,
            palette=args.palette,
            threshold=args.threshold,
            scale=args.scale,
            every=args.every,
            loop=args.loop,
            gpu=args.gpu,
            max_frame_chars=args.max_frame_chars,
            parallel_workers=args.parallel_workers,
            overwrite=args.overwrite,
            max_size_bytes=max_size,
            max_project_json_bytes=project_limit,
            progress_callback=progress,
            parallel_workers=args.parallel_workers,
        )
        print("\n生成完了")
        print(f"SB3: {result.output_path}")
        print(f"サイズ: {result.output_bytes:,} bytes ({result.output_bytes / 1048576:.2f} MiB)")
        print(f"project.json: {result.project_json_bytes:,} bytes")
        print(f"動画データ: {result.encoded_data_bytes:,} bytes")
        print(f"フレーム数: {result.frame_count:,}")
        print(f"描画解像度: {result.width} x {result.height}")
        print(f"Penサイズ: {result.pixel_size}")
        print(f"再生FPS: {float(result.fps):.3f}")
        print(f"パレット: {result.palette}")
        print("拡張機能: Penのみ")
        print("動画フレーム用コスチューム: 0")
        print("再生: 緑の旗")
        if args.no_project_json_limit:
            print("注意: project.json上限は解除されています。Scratch Web版では読み込めない可能性があります。")
        return 0
    except (PenSB3Error, OSError, ValueError) as exc:
        print(f"\nエラー: {exc}", file=sys.stderr)
        return 2



def convert_pen_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="video-to-sb3 convert-pen",
        description=(
            "入力動画から一時VTSB3を経由して、本家Scratch Pen SB3まで一括生成します。"
        ),
    )
    parser.add_argument("input", type=Path, help="入力動画（MP4 / MOV / WebMなど）")
    parser.add_argument("-o", "--output", type=Path, required=True, help="出力SB3ファイル")
    parser.add_argument("--width", type=_positive_int, default=480, help="VTSB3の幅（既定: 480）")
    parser.add_argument("--height", type=_positive_int, default=360, help="VTSB3の高さ（既定: 360）")
    parser.add_argument("--fps", type=_fps_value, default=Fraction(30, 1), help="VTSB3のFPS（既定: 30）")
    parser.add_argument("--fit", choices=("contain", "cover", "stretch"), default="contain",
                        help="画面比率（既定: contain）")
    parser.add_argument("--keyframe-interval", type=_positive_int, default=30,
                        help="VTSB3の最大キーフレーム間隔（既定: 30）")
    parser.add_argument("--compression-level", type=int, choices=range(0, 10), default=1,
                        metavar="0-9", help="VTSB3のzlib圧縮レベル（既定: 1）")
    parser.add_argument("--ffmpeg", help="FFmpeg実行ファイルのパス")
    parser.add_argument("--ffprobe", help="FFprobe実行ファイルのパス")
    parser.add_argument("--work-dir", "--temp-dir", dest="work_dir", type=Path,
                        help="再開用ファイルとVTSB3を保存するフォルダー（既定: 出力名.sb3.work）")
    parser.add_argument("--rebuild-vtsb3", action="store_true",
                        help="保存済みVTSB3を使わず、MP4から作り直す")
    parser.add_argument("--scale", type=_positive_int, default=None,
                        help="Pen描画用の縮小率（既定: 2、fit/pen-fit16は1。pen-fit16は480x360固定）")
    parser.add_argument("--every", type=_positive_int, default=1,
                        help="何フレームごとに1枚採用するか（既定: 1）")
    parser.add_argument("--palette", choices=("color16", "bw", "three-tone", "ordered", "fit", "pen-fit16"),
                        default="color16", help="Pen用パレット")
    parser.add_argument("--threshold", type=int, default=128,
                        help="bwパレットのしきい値（0〜255、既定: 128）")
    parser.add_argument("--loop", action="store_true", help="最後まで再生したら先頭へ戻る")
    parser.add_argument("--gpu", action="store_true", help="CUDA(CuPy)で16色量子化する（pen-fit16 / fit）")
    parser.add_argument("--parallel-workers", type=int, default=0, help="RLE行エンコードのプロセス数（既定: CPUに応じて自動、0=自動）")
    parser.add_argument("--max-frame-chars", type=_positive_int, help="fitの1フレーム最大文字数（既定: 1500。小さいほど軽い）")
    parser.add_argument("--overwrite", action="store_true", help="既存の出力SB3を上書きする")
    parser.add_argument("--max-size-mib", type=_positive_int,
                        help="出力SB3全体のサイズ上限（MiB）")
    _add_project_json_limit_arguments(parser)
    args = parser.parse_args(argv)
    _check_fit_options(parser, args)
    if args.scale is None:
        args.scale = 1 if args.palette in {"fit", "pen-fit16"} else 2

    if not 0 <= args.threshold <= 255:
        parser.error("--thresholdは0〜255で指定してください。")

    max_size = args.max_size_mib * 1024 * 1024 if args.max_size_mib else None
    project_limit = _resolve_project_json_limit(parser, args)

    last_conversion_report = -1
    pen_started = False

    def conversion_progress(decoded: int, total: int | None, elapsed: float) -> None:
        nonlocal last_conversion_report
        if decoded - last_conversion_report >= 30:
            label = f"{decoded:,}/{total:,}" if total else f"{decoded:,}"
            rate = decoded / max(elapsed, 0.001)
            print(
                f"\rMP4 -> VTSB3: {label} frames | {rate:.1f} frame/s",
                end="", file=sys.stderr, flush=True,
            )
            last_conversion_report = decoded

    def pen_progress(decoded: int, total: int, encoded_bytes: int) -> None:
        nonlocal pen_started
        if not pen_started:
            print("\nPen SB3データ生成中:", end=" ", file=sys.stderr, flush=True)
            pen_started = True
        if decoded == total or decoded % 30 == 0:
            print(
                f"\rPen SB3データ生成中: {decoded:,}/{total:,} frames"
                f" | 圧縮データ {encoded_bytes:,} bytes",
                end="", file=sys.stderr, flush=True,
            )

    try:
        print("MP4 -> 保存VTSB3 -> SB3 を一括生成します。", file=sys.stderr)
        result = convert_video_to_pen_sb3(
            args.input,
            args.output,
            width=args.width,
            height=args.height,
            fps=args.fps,
            fit=args.fit,
            keyframe_interval=args.keyframe_interval,
            compression_level=args.compression_level,
            palette=args.palette,
            threshold=args.threshold,
            scale=args.scale,
            every=args.every,
            loop=args.loop,
            gpu=args.gpu,
            max_frame_chars=args.max_frame_chars,
            overwrite=args.overwrite,
            max_size_bytes=max_size,
            max_project_json_bytes=project_limit,
            ffmpeg_path=args.ffmpeg,
            ffprobe_path=args.ffprobe,
            work_dir=args.work_dir,
            rebuild_vtsb3=args.rebuild_vtsb3,
            conversion_progress_callback=conversion_progress,
            pen_progress_callback=pen_progress,
            status_callback=lambda message: print(f"\n{message}", file=sys.stderr, flush=True),
        )
        pen = result.pen
        print("\n生成完了")
        print(f"SB3: {pen.output_path}")
        print(f"SB3サイズ: {pen.output_bytes:,} bytes ({pen.output_bytes / 1048576:.2f} MiB)")
        print(f"project.json: {pen.project_json_bytes:,} bytes")
        cache_action = "再利用" if result.reused_vtsb3 else "新規生成"
        print(f"VTSB3: {result.vtsb3_path}（{cache_action}、{result.vtsb3_size_bytes:,} bytes）")
        print(f"再開情報: {result.work_dir}")
        print(f"入力記録: {result.work_dir / 'input.txt'}")
        print(f"出力記録: {result.work_dir / 'output.txt'}")
        print(f"フレーム数: {result.frame_count:,}")
        print(f"再生時間: {result.duration_seconds:.3f} 秒")
        print(f"Pen描画解像度: {pen.width} x {pen.height}")
        print(f"再生FPS: {float(pen.fps):.3f}")
        print(f"パレット: {pen.palette}")
        print("拡張機能: Penのみ")
        print("動画フレーム用コスチューム: 0")
        print("再生: 緑の旗")
        if args.no_project_json_limit:
            print("注意: project.json上限は解除されています。Scratch Web版では読み込めない可能性があります。")
        return 0
    except KeyboardInterrupt:
        print("\n中断しました。", file=sys.stderr)
        return 130
    except (ConversionError, PenSB3Error, OSError, ValueError) as exc:
        print(f"\nエラー: {exc}", file=sys.stderr)
        return 2

def restore_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="video-to-sb3 restore",
        description="VTSB3をRGB24データまたは可逆FFV1/MKV動画に復元します。",
    )
    parser.add_argument("input", type=Path, help="入力VTSB3ファイル")
    parser.add_argument("-o", "--output", type=Path, required=True,
                        help="出力先（.mkv または .rgb24）")
    parser.add_argument("--ffmpeg", help="FFmpeg実行ファイルのパス（.mkv出力時）")
    parser.add_argument("--overwrite", action="store_true", help="既存の出力ファイルを上書きする")
    args = parser.parse_args(argv)

    try:
        suffix = args.output.suffix.lower()
        if suffix == ".mkv":
            result = restore_to_mkv(
                args.input, args.output, ffmpeg_path=args.ffmpeg,
                overwrite=args.overwrite,
            )
        elif suffix in {".rgb24", ".rgb"}:
            result = restore_to_raw(
                args.input, args.output, overwrite=args.overwrite,
            )
        else:
            parser.error("出力拡張子は .mkv または .rgb24 を指定してください。")
            return 2

        print("復元完了")
        print(f"出力: {result.output_path}")
        print(f"形式: {result.output_format}")
        print(f"解像度: {result.width} x {result.height}")
        print(f"FPS: {result.fps_num}/{result.fps_den}")
        print(f"フレーム数: {result.frame_count:,}")
        print(f"サイズ: {result.bytes_written:,} bytes")
        if result.output_format == "Matroska / FFV1":
            print("音声: VTSB3には含まれていないため復元されません。")
        return 0
    except (RestorationError, OSError, ValueError) as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "convert-pen":
        return convert_pen_main(argv[1:])
    if argv and argv[0] == "restore":
        return restore_main(argv[1:])
    if argv and argv[0] == "build-scratch":
        return build_scratch_main(argv[1:])
    if argv and argv[0] == "build-pen":
        return build_pen_main(argv[1:])

    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.info and args.output is None:
        parser.error("--output を指定してください。")
    try:
        if args.info:
            info = probe_video(args.input, ffprobe_path=args.ffprobe)
            print(f"ファイル: {Path(info.path).name}")
            print(f"解像度: {info.width} x {info.height}")
            print(f"FPS: {info.fps:g}")
            print(f"フレーム数: {info.frame_count:,}" if info.frame_count else "フレーム数: 不明")
            print(f"長さ: {info.duration:.3f} 秒")
            print(f"映像Codec: {info.codec}")
            print(f"Pixel Format: {info.pixel_format}")
            return 0
        result = convert_video(
            args.input, args.output, width=args.width, height=args.height, fps=args.fps,
            fit=args.fit, keyframe_interval=args.keyframe_interval,
            compression_level=args.compression_level, ffmpeg_path=args.ffmpeg,
            ffprobe_path=args.ffprobe, overwrite=args.overwrite,
            write_manifest=not args.no_manifest,
        )
        print("\n変換結果")
        print(f"出力: {result.output_path}")
        if result.manifest_path:
            print(f"Manifest: {result.manifest_path}")
        print(f"フレーム数: {result.frame_count:,}")
        print(f"再生時間: {result.duration_seconds:.3f} 秒")
        print(f"キーフレーム: {result.compression['keyframes']:,}")
        print(f"差分フレーム: {result.compression['delta_frames']:,}")
        print(f"圧縮前RGB: {result.compression['raw_rgb_bytes']:,} bytes")
        print(f"出力サイズ: {result.compression['output_file_bytes']:,} bytes")
        print(f"圧縮率: {result.compression['compression_ratio']:.3f}x")
        print(f"サイズ削減率: {result.compression['percent_saved']:.2f}%")
        return 0
    except KeyboardInterrupt:
        print("\n中断しました。", file=sys.stderr)
        return 130
    except (ConversionError, OSError, ValueError) as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
