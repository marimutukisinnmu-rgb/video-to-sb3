"""Rate-controlled quadtree delta codec that keeps project.json within a limit.

The 480x360 frame is split into 12x9 root tiles of 40x40 pixels. Each frame
only describes what changes on the (persistent) Pen layer, one ASCII character
per token:

    0..31   fill the node with palette color N
    32..46  split the node; mask N-31 tells which of the 4 children follow
    47..62  (root level only) leave the next N-46 root tiles unchanged

An empty string means "nothing changed". For every frame the encoder picks the
tree that minimises  error + lambda * characters  and binary-searches lambda so
the frame fits its share of the total budget. It is lossy by design.
"""
from __future__ import annotations

import numpy as np

from .pen_sb3 import BW_COMPACT_ALPHABET as ALPHABET

WIDTH, HEIGHT, ROOT = 480, 360, 40
COLS, ROWS = WIDTH // ROOT, HEIGHT // ROOT
ROOTS = COLS * ROWS
LEVELS = 7  # node sizes: 40, 20, 10, 5, 2-3, 1-2, 0-1
COLORS = 32
SPLIT_BASE = 31
SKIP_BASE = 46
MAX_SKIP = 16
MIN_LAMBDA = 600.0
# Lookahead: a painted block stays on screen, so pixels that barely change in
# the next frames count for more (encoder only; playback cost is unchanged).
LOOKAHEAD = 4
DECAY = 0.8
GATE = 48  # a pixel stops counting once any channel moves this much
# Approximate perceptual weighting of R, G, B.
WEIGHT = np.array([1.4, 2.0, 1.7], dtype=np.float32)


def _bounds(level: int) -> list[int]:
    """Node boundaries inside one root; same floor(size / 2) rule as Scratch."""
    edges = [0, ROOT]
    for _ in range(level):
        out = [0]
        for a, b in zip(edges, edges[1:]):
            out += [a + (b - a) // 2, b]
        edges = out
    return edges


BOUNDS = [_bounds(level) for level in range(LEVELS)]


def _quad_sum(a: np.ndarray) -> np.ndarray:
    """Sum each 2x2 block of children (axes 1 and 2)."""
    a = a[:, 0::2] + a[:, 1::2]
    return a[:, :, 0::2] + a[:, :, 1::2]


# The finest level holds single pixels; some slots are empty (size 0).
_LEAF = np.array(BOUNDS[-1][:-1]).clip(0, ROOT - 1)
_USED = np.diff(BOUNDS[-1]).astype(np.float32)


def _tiles(image: np.ndarray) -> np.ndarray:
    """(360, 480, ...) -> (ROOTS, 40, 40, ...)."""
    t = image.reshape((ROWS, ROOT, COLS, ROOT) + image.shape[2:]).swapaxes(1, 2)
    return t.reshape((ROOTS, ROOT, ROOT) + image.shape[2:])


def _pyramid(tiles, index, mask) -> list:
    """Per-node sums for every level, coarsest first (NumPy or CuPy)."""
    leaf = tiles[:, index[:, None], index[None, :]]
    leaf = leaf * mask.reshape(mask.shape + (1,) * (leaf.ndim - 3))
    out = [leaf]
    for _ in range(LEVELS - 1):
        out.append(_quad_sum(out[-1]))
    return out[::-1]


def build_palette(samples: np.ndarray, iterations: int = 12) -> np.ndarray:
    """Deterministic k-means over RGB samples (N, 3) -> (32, 3) uint8."""
    colors, counts = np.unique((samples >> 2).astype(np.uint8), axis=0, return_counts=True)
    points = (colors.astype(np.float32) * 4 + 2) * WEIGHT
    # Farthest-point initialisation keeps small but distinct colors.
    centers = [points[counts.argmax()]]
    distance = ((points - centers[0]) ** 2).sum(1)
    while len(centers) < COLORS:
        centers.append(points[(distance * np.sqrt(counts)).argmax()])
        distance = np.minimum(distance, ((points - centers[-1]) ** 2).sum(1))
    centers = np.array(centers)
    for _ in range(iterations):
        label = ((points[:, None] - centers[None]) ** 2).sum(2).argmin(1)
        total = np.bincount(label, weights=counts, minlength=COLORS)
        for channel in range(3):
            mean = np.bincount(label, weights=counts * points[:, channel], minlength=COLORS)
            centers[:, channel] = np.where(total > 0, mean / np.maximum(total, 1), centers[:, channel])
    rgb = np.clip(np.rint(centers / WEIGHT), 0, 255).astype(np.uint8)
    # Snap near-black / near-white so flat backgrounds stay clean.
    rgb[(rgb <= 6).all(1)] = 0
    rgb[(rgb >= 249).all(1)] = 255
    return rgb


class FitEncoder:
    """Closed-loop encoder: it tracks exactly what the Pen layer shows."""

    def __init__(self, palette: np.ndarray, xp=np) -> None:
        # xp is numpy (CPU) or cupy (CUDA). Heavy per-frame math runs on xp;
        # the palette setup, canvas and serialization stay on the CPU.
        self.xp = xp
        self.to_cpu = getattr(xp, "asnumpy", np.asarray)
        self.palette = palette.astype(np.uint8)
        self.weighted = self.palette.astype(np.float32) * WEIGHT
        grid = np.arange(64, dtype=np.float32) * 4 + 2
        self.lut = np.empty((64, 64, 64), dtype=np.uint8)
        for r in range(64):
            g, b = np.meshgrid(grid, grid, indexing="ij")
            cube = np.stack([np.full_like(g, grid[r]), g, b], -1) * WEIGHT
            self.lut[r] = ((cube[:, :, None] - self.weighted) ** 2).sum(-1).argmin(-1)
        self.lam = MIN_LAMBDA
        self.x_weight = xp.asarray(WEIGHT)
        self.x_weighted = xp.asarray(self.weighted)
        self.x_lut = xp.asarray(self.lut)
        self.x_leaf = xp.asarray(_LEAF)
        used = xp.asarray(_USED)
        self.x_mask = used[:, None] * used[None, :]
        # The cleared stage is white.
        self.canvas = np.full((HEIGHT, WIDTH, 3), 255, dtype=np.float32) * WEIGHT

    def _upload(self, rgb: bytes):
        pixels = np.frombuffer(rgb, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
        return self.xp.asarray(pixels)

    def _look_ahead(self, rgb: bytes, future):
        """Blend each pixel with the frames it persists in -> (target, weight)."""
        xp = self.xp
        now = self._upload(rgb)
        # Integer arithmetic (weights in tenths) is several times faster here.
        total = now.astype(xp.uint16) * 10
        count = xp.full((HEIGHT, WIDTH), 10, dtype=xp.uint16)
        alive = xp.ones((HEIGHT, WIDTH), dtype=bool)
        for step, later_rgb in enumerate(future[:LOOKAHEAD], 1):
            later = self._upload(later_rgb)
            near = (xp.maximum(later, now) - xp.minimum(later, now)) < GATE
            alive &= near[..., 0] & near[..., 1] & near[..., 2]
            weight = alive.astype(xp.uint16) * int(10 * DECAY ** step + 0.5)
            total += later * weight[..., None]
            count += weight
        count = count.astype(xp.float32)
        return total.astype(xp.float32) / count[..., None], count / 10

    def encode(self, rgb: bytes, limit: int, future=()) -> str:
        xp = self.xp
        target, importance = self._look_ahead(rgb, future)
        target = target * self.x_weight
        error = ((xp.asarray(self.canvas) - target) ** 2).sum(2) * importance
        error_tiles = _tiles(error)
        cur0 = error_tiles.sum((1, 2))
        active = xp.nonzero(cur0 > MIN_LAMBDA)[0]
        if not len(active) or limit < 2:
            return ""

        target_tiles = _tiles(target)[active]
        leaf, mask = self.x_leaf, self.x_mask
        weights = _tiles(importance)[active]
        areas = _pyramid(weights, leaf, mask)  # weighted pixel counts
        sums = _pyramid(target_tiles * weights[..., None], leaf, mask)
        squares = _pyramid((target_tiles * target_tiles).sum(3) * weights, leaf, mask)
        errors = _pyramid(error_tiles[active], leaf, mask)
        active_cpu = self.to_cpu(active)
        current, fill, color = [], [], []
        # 1px nodes only matter when the picture is calm enough to afford them.
        depth = LEVELS if self.lam < 5000 else LEVELS - 1
        for level in range(depth):
            area = areas[level]
            total = sums[level]
            square = squares[level]
            mean = total / xp.maximum(area, 1)[..., None]
            q = xp.clip(mean / self.x_weight / 4, 0, 63).astype(xp.intp)
            index = self.x_lut[q[..., 0], q[..., 1], q[..., 2]]
            c = self.x_weighted[index]
            c0, c1, c2 = c[..., 0], c[..., 1], c[..., 2]
            d = (square - 2 * (c0 * total[..., 0] + c1 * total[..., 1] + c2 * total[..., 2])
                 + area * (c0 * c0 + c1 * c1 + c2 * c2))
            d[area == 0] = xp.inf
            current.append(errors[level])
            fill.append(d.astype(xp.float32))
            color.append(index)

        def solve(lam: float):
            choices = [None] * depth
            cost = chars = None
            for level in range(depth - 1, -1, -1):
                best = current[level]
                choice = xp.zeros(best.shape, dtype=xp.uint8)
                length = xp.zeros(best.shape, dtype=xp.int16)
                filled = fill[level] + lam
                use = filled < best
                best = xp.where(use, filled, best)
                choice[use] = 1
                length[use] = 1
                if cost is not None:
                    split = _quad_sum(cost) + lam
                    inner = _quad_sum(chars)
                    use = (inner > 0) & (split < best)
                    best = xp.where(use, split, best)
                    choice[use] = 2
                    length = xp.where(use, inner + 1, length)
                cost, chars = best, length
                choices[level] = choice
            # The only GPU -> CPU sync per lambda trial: 108 numbers at most.
            roots = self.to_cpu(chars[:, 0, 0])
            coded = active_cpu[roots > 0]
            gaps = np.diff(np.concatenate(([-1], coded))) - 1
            total = int(roots.sum()) + int(((gaps + MAX_SKIP - 1) // MAX_SKIP).sum())
            return total, choices

        # Search lambda around the previous frame's value: fewer iterations.
        low, high = np.log(MIN_LAMBDA), np.log(float(cur0.max()) + 1)
        probe = min(max(np.log(self.lam), low), high)
        step, best, over, fits = 0.7, None, None, None
        for _ in range(16):
            total, trial = solve(float(np.exp(probe)))
            if total <= limit:
                fits, best = probe, trial
                if total >= 0.9 * limit or probe <= low:
                    break
            else:
                over = probe
            if over is not None and fits is not None:
                if fits - over < 0.1:
                    break
                probe = (over + fits) / 2
            elif fits is None:
                probe += step
                step *= 2
            else:
                probe = max(low, probe - step)
                step *= 2
        if best is None:
            return ""  # Not even the coarsest update fits; wait for credit.
        self.lam = float(np.exp(fits))
        choices = best
        return self._serialize(
            active_cpu,
            [self.to_cpu(a) for a in choices],
            [self.to_cpu(a) for a in color[:depth]],
        )

    def _serialize(self, active, choices, color) -> str:
        out: list[str] = []
        previous = -1
        for slot, root in enumerate(active):
            if not choices[0][slot, 0, 0]:
                continue
            gap = int(root) - previous - 1
            while gap > 0:
                run = min(gap, MAX_SKIP)
                out.append(ALPHABET[SKIP_BASE + run])
                gap -= run
            previous = int(root)
            ox, oy = (int(root) % COLS) * ROOT, (int(root) // COLS) * ROOT

            def emit(level: int, i: int, j: int) -> None:
                if choices[level][slot, i, j] == 1:
                    index = int(color[level][slot, i, j])
                    out.append(ALPHABET[index])
                    e = BOUNDS[level]
                    self.canvas[oy + e[i]:oy + e[i + 1], ox + e[j]:ox + e[j + 1]] = self.weighted[index]
                    return
                children = [
                    (2 * i + dy, 2 * j + dx) for dy in (0, 1) for dx in (0, 1)
                ]
                used = [bool(choices[level + 1][slot, y, x]) for y, x in children]
                out.append(ALPHABET[SPLIT_BASE + sum(1 << k for k, u in enumerate(used) if u)])
                for (y, x), u in zip(children, used):
                    if u:
                        emit(level + 1, y, x)

            emit(0, 0, 0)
        return "".join(out)


def decode_into(code: str, canvas: np.ndarray, palette: np.ndarray) -> None:
    """Apply one frame to a (360, 480, 3) canvas, mirroring the Scratch blocks."""
    values = [ALPHABET.index(ch) for ch in code]
    pointer = root = 0

    def node(x: int, y: int, w: int, h: int) -> None:
        nonlocal pointer
        value = values[pointer]
        pointer += 1
        if value < COLORS:
            canvas[y:y + h, x:x + w] = palette[value]
            return
        mask = value - SPLIT_BASE
        a, c = w // 2, h // 2
        for k, child in enumerate(
            ((x, y, a, c), (x + a, y, w - a, c), (x, y + c, a, h - c), (x + a, y + c, w - a, h - c))
        ):
            if mask >> k & 1:
                node(*child)

    while pointer < len(values):
        if values[pointer] > SKIP_BASE:
            root += values[pointer] - SKIP_BASE
            pointer += 1
        else:
            node((root % COLS) * ROOT, (root // COLS) * ROOT, ROOT, ROOT)
            root += 1
