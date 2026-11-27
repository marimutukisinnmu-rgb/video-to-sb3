(function (root, factory) {
    'use strict';
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.VTSB3PenRenderer = api;
}(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    const STAGE_WIDTH = 480;
    const STAGE_HEIGHT = 360;
    const LITTLE_ENDIAN = (() => {
        const value = new Uint32Array([0x01020304]);
        return new Uint8Array(value.buffer)[0] === 0x04;
    })();

    function rgb24ToRgba(rgb, output, width = STAGE_WIDTH, height = STAGE_HEIGHT) {
        if (!rgb || typeof rgb.length !== 'number') {
            throw new TypeError('RGB24データはバイト配列で指定してください。');
        }
        if (!Number.isInteger(width) || width < 1 ||
            !Number.isInteger(height) || height < 1) {
            throw new RangeError('幅と高さは1以上の整数で指定してください。');
        }

        const pixelCount = width * height;
        if (rgb.length !== pixelCount * 3) {
            throw new RangeError('RGB24データのサイズが一致しません。');
        }
        if (!(output instanceof Uint8Array) || output.length !== pixelCount * 4) {
            throw new RangeError('RGBA出力バッファのサイズが一致しません。');
        }

        // PenSkin texture coordinates are bottom-up; VTSB3 RGB rows are top-down.
        if (LITTLE_ENDIAN && output.byteOffset % 4 === 0) {
            const words = new Uint32Array(
                output.buffer,
                output.byteOffset,
                pixelCount
            );
            let target = 0;
            for (let y = 0; y < height; y++) {
                const sourceRow = (height - 1 - y) * width * 3;
                for (let x = 0; x < width; x++) {
                    const source = sourceRow + x * 3;
                    // Little-endian memory layout becomes [R, G, B, 255].
                    words[target++] = (
                        rgb[source] |
                        (rgb[source + 1] << 8) |
                        (rgb[source + 2] << 16) |
                        (255 << 24)
                    ) >>> 0;
                }
            }
        } else {
            let target = 0;
            for (let y = 0; y < height; y++) {
                const sourceRow = (height - 1 - y) * width * 3;
                for (let x = 0; x < width; x++) {
                    const source = sourceRow + x * 3;
                    output[target++] = rgb[source];
                    output[target++] = rgb[source + 1];
                    output[target++] = rgb[source + 2];
                    output[target++] = 255;
                }
            }
        }
        return output;
    }

    class PenLayerRenderer {
        constructor(vm, runtime, width = STAGE_WIDTH, height = STAGE_HEIGHT) {
            if (!vm || !vm.renderer) {
                throw new Error('TurboWarp rendererが利用できません。');
            }
            this.vm = vm;
            this.runtime = runtime || vm.runtime;
            this.width = width;
            this.height = height;
            this.rgbaBuffer = new Uint8Array(width * height * 4);
            this.penSkin = null;
            this.penSkinId = -1;
            this.penDrawableId = -1;
            this.layerReady = false;
        }

        ensureLayer() {
            const renderer = this.vm.renderer;
            if (!renderer || !renderer.gl) {
                throw new Error('TurboWarp WebGLレンダラーが利用できません。');
            }
            if (this.layerReady) return;

            if (!this.penSkin) {
                this.penSkinId = renderer.createPenSkin();
                this.penDrawableId = renderer.createDrawable('pen');
                renderer.updateDrawableSkinId(this.penDrawableId, this.penSkinId);
                this.penSkin = renderer._allSkins && renderer._allSkins[this.penSkinId];
            }

            if (!this.penSkin) {
                throw new Error('PenSkinを初期化できません。');
            }
            if (typeof this.penSkin.setRenderQuality === 'function') {
                this.penSkin.setRenderQuality(1);
            }

            const size = this.penSkin._size;
            if (!size || size[0] !== this.width || size[1] !== this.height) {
                throw new Error(
                    'Penレイヤーのサイズが一致しません。TurboWarpの480×360ステージで使用してください。'
                );
            }
            if (!this.penSkin._texture) {
                throw new Error('PenSkinテクスチャを取得できません。');
            }
            this.layerReady = true;
        }

        drawFrame(rgb) {
            this.ensureLayer();
            rgb24ToRgba(rgb, this.rgbaBuffer, this.width, this.height);

            const renderer = this.vm.renderer;
            const gl = renderer.gl;
            gl.bindTexture(gl.TEXTURE_2D, this.penSkin._texture);
            try {
                gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
                gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
                gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
                gl.texSubImage2D(
                    gl.TEXTURE_2D,
                    0,
                    0,
                    0,
                    this.width,
                    this.height,
                    gl.RGBA,
                    gl.UNSIGNED_BYTE,
                    this.rgbaBuffer
                );
            } finally {
                gl.bindTexture(gl.TEXTURE_2D, null);
            }

            renderer.dirty = true;
            if (this.runtime && typeof this.runtime.requestRedraw === 'function') {
                this.runtime.requestRedraw();
            }
        }

        clear() {
            const renderer = this.vm.renderer;
            if (this.penSkinId >= 0 && renderer && typeof renderer.penClear === 'function') {
                renderer.penClear(this.penSkinId);
                renderer.dirty = true;
                if (this.runtime && typeof this.runtime.requestRedraw === 'function') {
                    this.runtime.requestRedraw();
                }
            }
        }
    }

    return {
        STAGE_WIDTH,
        STAGE_HEIGHT,
        rgb24ToRgba,
        PenLayerRenderer
    };
}));
