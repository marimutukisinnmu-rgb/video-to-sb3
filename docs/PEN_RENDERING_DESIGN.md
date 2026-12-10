# Native Scratch Pen-only video player

## Objective

Generate an SB3 that renders each frame using the built-in Scratch Pen extension. The rendering path must not depend on TurboWarp custom JavaScript extensions, PenSkin internals, WebGL, Canvas, or browser APIs.

The current implementation is `py -m video_to_sb3 build-pen`. The costume-per-frame builder and the former TurboWarp JavaScript player remain separate legacy paths.

## Reference format

The supplied 100% Pen sample stores each frame as one string in a Stage list.

Each row consists of repeated four-character tokens:

- First character: palette index (`0`, `1`, or `2`).
- Remaining three characters: zero-padded horizontal run length (001–999).
- Row terminator: `///`.
- A single space follows each row terminator, so each delimiter occupies one four-character slot.

This exact layout allows the Scratch loop to calculate token positions with `progress * 4 + offset`.

## Offline encoding pipeline

```text
VTSB3Reader
  └─ Decode frames in order (including XOR dependencies)
       └─ Keep only every Nth frame if requested
            └─ Average-downsample by --scale
                 └─ Convert RGB to a Pen palette
                      └─ Encode horizontal runs into one RLE string
                           └─ Add RLE frame strings to Stage video data list
```

The source VTSB3 file is read but never changed.

### Palettes

- `three-tone` (default): dark pixels become black, bright pixels become white, middle values become palette index 2. Index 2 is rendered as alternating black/white horizontal rows to approximate gray.
- `bw`: a configurable luminance threshold selects black or white.
- `ordered`: 4×4 Bayer ordered dithering produces a monochrome texture.

Downsampling is lossy. The VTSB3 source keeps its original 480×360 RGB data; only the generated Pen SB3 uses the reduced palette image.

## SB3 structure

- `extensions` is exactly `["pen"]`.
- One Stage holds a list named `video data`; each item is the encoded RLE string for one selected frame.
- One invisible drawing sprite has one transparent placeholder costume. It has no per-frame costumes.
- Stage variables track the frame number, RLE token position, and row index.
- The generated custom block is declared with `warp=true` ("run without screen refresh").

The drawing sprite uses the built-in Pen and normal Scratch motion, control, operator, data, and sensing blocks. Those core blocks are not additional extensions.

## One-frame drawing procedure

The custom procedure receives output width, output height, pixel size, and the frame's RLE string.

1. Clear the old Pen image.
2. Set Pen size to the pixel size.
3. Move to the center of the first pixel cell in the top row.
4. Repeat once per row:
   - Read the color code at `progress * 4 + 1`.
   - Select black, white, or the alternating-row middle tone.
   - Lower the Pen, read the three run-length digits, move horizontally by `(run length - 1) × pixel size`, and raise the Pen. While the Pen is up, advance one pixel cell to the next run's center.
   - Increment the token position after each run.
   - When the next slot begins with `/`, skip the four-character row separator, reset X, move Y down by one pixel row, and increment the row index.
5. Return to the outer playback script after the complete frame has been drawn.

The row-separator handling is inside the outer row loop. This matters: moving to the next row must happen after every row, not after the entire frame. Each run is drawn center-to-center: a length-1 run stamps one point, and adjacent runs never connect in the previous color because X advances with Pen up.

## Warp and frame pacing

The warp custom block contains only synchronous drawing work for one frame. It does not contain `wait`, file I/O, or the playback loop. This prevents the renderer from displaying intermediate partially drawn rows.

Outside the warp block, the player resets Scratch's timer before drawing, then waits only for the remaining part of the target frame period. If drawing already took longer than the target period, the player proceeds immediately. This is frame pacing, not a guarantee of 30 FPS: actual speed depends on the Scratch VM, the number of RLE spans, and the device.

## Resolution and frame rate

The VTSB3 converter remains 480×360 at 30 FPS by default.

The Pen builder's default `--scale 2` maps 480×360 to 240×180 and uses Pen size 2 to fill the 480×360 stage. `--scale 1` draws 480×360 one-to-one; `--scale 4` maps to 120×90. The chosen scale must divide both source dimensions and fit the 4:3 Scratch stage at an integer Pen size.

The output FPS is source FPS divided by `--every`. Output above 30 FPS is rejected. Frame skipping reduces motion smoothness but does not change the original VTSB3 file.

## Project size constraint

The standard Scratch Pen extension cannot open an arbitrary local `.vtsb3` file. For a self-contained SB3, frame data must be embedded in the project list.

Scratch Web limits the uncompressed `project.json` to 5 MB (5,000,000 bytes). The builder uses this exact default limit and writes to a temporary file, so a size-limit failure does not leave a partial output. `--no-project-json-limit` is available for offline-editor experiments only; large projects still require sufficient memory.

Use `tools/analyze_pen.py` to estimate RLE bytes, row spans, Pen command blocks, and `project.json` size before generating. Its result is sampled and approximate unless `--sample-every 1` is selected. The command-block count excludes reporter evaluations and is not a VM performance benchmark.

## Validation and remaining work

Automated tests validate RLE round trips, palette/downsample behavior, SB3 ZIP integrity, the Pen-only extension list, VM metadata, one placeholder costume, a warp-enabled draw procedure, block graph parent ownership, loop mode, timer pacing blocks, and atomic size-limit failure.

The GitHub Actions suite can verify structural generation, but it cannot prove that the project imports and plays correctly in a live Scratch editor. Manual Scratch Web/Desktop validation and timing on the target machine are still required. 30 FPS remains a target rather than a measured guarantee.

VTSB3 v1 contains no audio. This Pen player therefore renders video only.
