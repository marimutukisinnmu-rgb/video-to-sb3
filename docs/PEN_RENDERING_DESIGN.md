# Native Scratch Pen-only rendering design

## Goal

Build an SB3 that draws frames using only the official Scratch Pen extension blocks. The drawing path must not depend on TurboWarp custom JavaScript extensions, PenSkin internals, WebGL, Canvas, or browser APIs.

The existing TurboWarp extension and costume-per-frame builder are legacy paths and are not the implementation target.

## Allowed drawing primitives

- `pen_clear`
- `pen_setPenColorToColor`
- `pen_setPenSizeTo`
- `pen_penDown`
- `pen_penUp`
- Standard motion blocks to position the drawing sprite

A single hidden drawing sprite is sufficient. It does not need one costume per frame; its costume is not used as the video image.

## First candidate: horizontal color spans

1. Decode a VTSB3 frame during the offline build/preprocessing stage.
2. Split each row independently into maximal runs of identical RGB pixels.
3. For each row, position the pen cursor at the first pixel boundary.
4. Set the pen color for a run, keep the pen down while moving across that run, then change color for the next run.
5. Use pen size 1 for native-resolution spans.
6. Wrap the synchronous frame-drawing procedure in a custom block with `warp=true` ("run without screen refresh").
7. Yield between frames, not inside the warp drawing procedure.

The span approach reduces drawing operations in flat regions. It does not guarantee acceptable performance for photographic frames where nearly every pixel has a different color.

## Why the warp setting matters

Warp prevents the Scratch VM from yielding for a screen refresh while the synchronous custom block is executing. It avoids rendering intermediate states of a partially drawn frame. It does not make each Pen operation free and does not remove the cost of setting colors and moving the pen.

Do not put file waits, timers, asynchronous work, or the entire playback loop inside a warp procedure. Keep the warp section limited to drawing one frame.

## Data path and unavoidable constraint

The official Scratch Pen extension does not provide a block to open arbitrary local files. A standard Scratch project cannot directly open an external `.vtsb3` file at runtime.

Therefore the final native-Pen SB3 must contain its video data inside the project (or receive it through a separately designed standard-Scratch-compatible input path). Embedding the current approximately 1.66 GB VTSB3 as-is is not practical.

A separate Pen-oriented data format is required. It should be measured against:

- encoded SB3 size,
- number of horizontal spans per frame,
- number of Pen block executions per frame,
- decompression work required in Scratch blocks,
- image quality after any optional quantization.

The converter's VTSB3 defaults (480×360 at 30 FPS) remain unchanged. Any lossy conversion for the SB3 path must be explicit and separate from the VTSB3 source file.

## Measurement before implementation

Run:

```powershell
py tools/analyze_pen.py output.vtsb3
py tools/analyze_pen.py output.vtsb3 --sample-every 1
```

The tool reports exact RGB horizontal run counts for sampled frames and estimates the minimum block work for the span approach. This is a workload estimate, not a playback benchmark.

## Milestones

1. Validate the serialized SB3 block graph with a tiny Pen-only test pattern.
2. Verify actual Pen drawing and warp behavior in the official Scratch editor.
3. Run the horizontal-span analyzer on real source video.
4. Design and measure a compact Pen-oriented data format.
5. Generate a native Pen-only SB3 and benchmark frame time on the Scratch VM.
6. Optimize only after block counts and real playback timing are known.

30 FPS is a target, not a current guarantee.
