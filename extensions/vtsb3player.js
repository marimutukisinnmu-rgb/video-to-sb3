(function (Scratch) {
    'use strict';
    if (!Scratch.extensions.unsandboxed) {
        throw new Error('VTSB3 Player requires an unsandboxed extension. Load it from http://localhost:8000/.');
    }

    const DECODER_URL = 'http://localhost:8000/extensions/vtsb3_decoder.js';
    const PEN_RENDERER_URL = 'http://localhost:8000/extensions/vtsb3_pen_renderer.js';

    const loadDecoder = () => new Promise((resolve, reject) => {
        if (window.VTSB3Decoder) return resolve(window.VTSB3Decoder);
        const existing = document.querySelector('script[data-vtsb3-decoder="1"]');
        if (existing) {
            existing.addEventListener('load', () => resolve(window.VTSB3Decoder), {once: true});
            existing.addEventListener('error', () => reject(new Error('VTSB3デコーダーを読み込めません。')), {once: true});
            return;
        }
        const script = document.createElement('script');
        script.src = DECODER_URL;
        script.async = true;
        script.dataset.vtsb3Decoder = '1';
        script.onload = () => window.VTSB3Decoder ? resolve(window.VTSB3Decoder) : reject(new Error('デコーダーAPIが見つかりません。'));
        script.onerror = () => reject(new Error('VTSB3デコーダーを読み込めません。'));
        document.head.appendChild(script);
    });

    const loadPenRenderer = () => new Promise((resolve, reject) => {
        if (window.VTSB3PenRenderer) return resolve(window.VTSB3PenRenderer);
        const existing = document.querySelector('script[data-vtsb3-pen-renderer="1"]');
        if (existing) {
            existing.addEventListener('load', () => resolve(window.VTSB3PenRenderer), {once: true});
            existing.addEventListener('error', () => reject(new Error('Pen描画エンジンを読み込めません。')), {once: true});
            return;
        }
        const script = document.createElement('script');
        script.src = PEN_RENDERER_URL;
        script.async = true;
        script.dataset.vtsb3PenRenderer = '1';
        script.onload = () => window.VTSB3PenRenderer ? resolve(window.VTSB3PenRenderer) : reject(new Error('Pen描画APIが見つかりません。'));
        script.onerror = () => reject(new Error('Pen描画エンジンを読み込めません。'));
        document.head.appendChild(script);
    });

    class VTSB3Player {
        constructor () {
            this.decoderPromise = loadDecoder();
            this.penRendererPromise = loadPenRenderer().then(api =>
                new api.PenLayerRenderer(Scratch.vm, Scratch.vm.runtime)
            );
            this.penRenderer = null;
            this.file = null;
            this.indexed = null;
            this.currentFrame = -1;
            this.previousFrame = null;
            this.playing = false;
            this.playbackGeneration = 0;
            this.panel = null;
            this.statusElement = null;
            this.fileElement = null;
            this.progressElement = null;
            this.fpsElement = null;
            this._mountPanel();
        }

        getInfo () {
            return {
                id: 'vtsb3player',
                name: 'VTSB3 Player',
                color1: '#4C97FF',
                color2: '#3373CC',
                blocks: [
                    {opcode: 'openFile', blockType: Scratch.BlockType.COMMAND, text: 'VTSB3ファイルを開く'},
                    {opcode: 'play', blockType: Scratch.BlockType.COMMAND, text: '動画を再生'},
                    {opcode: 'pause', blockType: Scratch.BlockType.COMMAND, text: '一時停止'},
                    {opcode: 'stop', blockType: Scratch.BlockType.COMMAND, text: '停止'},
                    {opcode: 'getStatus', blockType: Scratch.BlockType.REPORTER, text: 'プレイヤー状態'},
                    {opcode: 'getFrame', blockType: Scratch.BlockType.REPORTER, text: '現在のフレーム'}
                ]
            };
        }

        _mountPanel () {
            if (typeof document === 'undefined' || document.getElementById('vtsb3-player-panel')) return;
            const panel = document.createElement('section');
            panel.id = 'vtsb3-player-panel';
            panel.style.cssText = 'position:fixed;z-index:2147483000;top:12px;right:12px;width:270px;padding:12px;border:1px solid #64748b;border-radius:10px;background:#111827;color:#f8fafc;font:13px/1.45 system-ui,sans-serif;box-shadow:0 4px 18px #0006;';
            const title = document.createElement('div');
            title.textContent = 'VTSB3 Pen Player';
            title.style.cssText = 'font-weight:700;font-size:15px;margin-bottom:8px;';
            const file = document.createElement('div');
            file.textContent = '動画ファイル未選択';
            file.style.cssText = 'overflow-wrap:anywhere;color:#cbd5e1;margin-bottom:7px;';
            const status = document.createElement('div');
            status.textContent = 'VTSB3ファイルを選択してください';
            status.style.cssText = 'min-height:20px;margin-bottom:8px;';
            const progress = document.createElement('div');
            progress.textContent = '';
            progress.style.cssText = 'color:#93c5fd;min-height:18px;margin-bottom:7px;';
            const fps = document.createElement('div');
            fps.textContent = '';
            fps.style.cssText = 'color:#a7f3d0;min-height:18px;margin-bottom:8px;';
            const row = document.createElement('div');
            row.style.cssText = 'display:flex;gap:6px;flex-wrap:wrap;';
            const makeButton = (label, handler) => {
                const button = document.createElement('button');
                button.type = 'button';
                button.textContent = label;
                button.style.cssText = 'border:0;border-radius:6px;padding:7px 9px;background:#2563eb;color:white;cursor:pointer;font:inherit;';
                button.addEventListener('click', handler);
                row.appendChild(button);
                return button;
            };
            const input = document.createElement('input');
            input.type = 'file';
            input.accept = '.vtsb3,application/octet-stream';
            input.style.display = 'none';
            input.addEventListener('change', async () => {
                const chosen = input.files && input.files[0];
                if (!chosen) return;
                try { await this._loadFile(chosen); }
                catch (error) { this._setStatus('エラー: ' + error.message); }
                input.value = '';
            });
            makeButton('VTSB3を選択', () => input.click());
            makeButton('▶ 再生', () => this.play().catch(error => this._setStatus('エラー: ' + error.message)));
            makeButton('一時停止', () => this.pause());
            makeButton('停止', () => this.stop());
            panel.append(title, file, status, progress, fps, row, input);
            document.body.appendChild(panel);
            this.panel = panel;
            this.fileElement = file;
            this.statusElement = status;
            this.progressElement = progress;
            this.fpsElement = fps;
        }

        _setStatus (message) {
            if (this.statusElement) this.statusElement.textContent = message;
        }

        async _loadFile (file) {
            this.pause();
            const decoder = await this.decoderPromise;
            this._setStatus('ヘッダーを確認中…');
            const indexed = await decoder.indexFile(file, (done, total) => {
                if (this.progressElement) this.progressElement.textContent =
                    'インデックス作成: ' + done.toLocaleString() + ' / ' + total.toLocaleString() + ' フレーム';
            });
            const h = indexed.header;
            if (h.width !== 480 || h.height !== 360) {
                throw new Error('現在は480×360専用です（ファイル: ' + h.width + '×' + h.height + '）。');
            }
            if (h.frameCount > 1000000) throw new Error('フレーム数が大きすぎます。');
            this.file = file;
            this.indexed = indexed;
            this.currentFrame = -1;
            this.previousFrame = null;
            this.fileElement.textContent = file.name + ' (' + (file.size / 1048576).toFixed(1) + ' MiB)';
            this._setStatus(h.width + '×' + h.height + ' / ' +
                (h.fpsNum / h.fpsDen).toFixed(3) + ' FPS / ' +
                h.frameCount.toLocaleString() + ' frames');
            if (this.progressElement) this.progressElement.textContent = '読み込み完了。再生できます。';
            await this._ensurePenLayer();
        }

        async _ensurePenLayer () {
            if (!this.penRenderer) this.penRenderer = await this.penRendererPromise;
            this.penRenderer.ensureLayer();
        }

        _drawFrame (rgb) {
            if (!this.penRenderer) throw new Error('Pen描画エンジンが初期化されていません。');
            this.penRenderer.drawFrame(rgb);
        }

        async _decodeFrame (index, previousFrame, file, indexed) {
            const decoder = await this.decoderPromise;
            const record = indexed.records[index];
            const payload = new Uint8Array(await file.slice(record.offset, record.offset + record.size).arrayBuffer());
            const frame = await decoder.decodePayload(
                record.codec, payload, previousFrame, indexed.header.frameSize
            );
            if (decoder.crc32(frame) !== record.checksum) {
                throw new Error('フレーム' + index + 'のCRC32が一致しません。');
            }
            return frame;
        }

        async play () {
            if (!this.file || !this.indexed) throw new Error('先にVTSB3ファイルを選択してください。');
            if (this.playing) return;

            const file = this.file;
            const indexed = this.indexed;
            const generation = ++this.playbackGeneration;
            const frameCount = indexed.header.frameCount;
            if (this.currentFrame >= frameCount - 1) {
                this.currentFrame = -1;
                this.previousFrame = null;
            }

            this.playing = true;
            const fps = indexed.header.fpsNum / indexed.header.fpsDen;
            const frameDuration = 1000 / fps;
            let nextIndex = this.currentFrame + 1;
            let previousFrame = this.previousFrame;
            let deadline = null;
            let pendingStarted = performance.now();
            let pendingFrame = this._decodeFrame(nextIndex, previousFrame, file, indexed);
            let lastPresentedAt = null;
            const presentIntervals = [];
            let intervalSum = 0;
            this._setStatus('再生中…');

            try {
                while (nextIndex < frameCount) {
                    const frame = await pendingFrame;
                    const decodeTime = performance.now() - pendingStarted;
                    if (deadline === null) deadline = performance.now();

                    if (!this.playing || generation !== this.playbackGeneration ||
                        file !== this.file || indexed !== this.indexed) return;

                    const remaining = deadline - performance.now();
                    if (remaining > 0) {
                        await new Promise(resolve => setTimeout(resolve, remaining));
                    }
                    if (!this.playing || generation !== this.playbackGeneration ||
                        file !== this.file || indexed !== this.indexed) return;

                    const penStarted = performance.now();
                    this._drawFrame(frame);
                    const penTime = performance.now() - penStarted;
                    const presentedAt = performance.now();
                    if (lastPresentedAt !== null) {
                        const interval = presentedAt - lastPresentedAt;
                        presentIntervals.push(interval);
                        intervalSum += interval;
                        if (presentIntervals.length > 30) intervalSum -= presentIntervals.shift();
                    }
                    lastPresentedAt = presentedAt;
                    this.currentFrame = nextIndex;
                    this.previousFrame = frame;
                    previousFrame = frame;

                    if (this.progressElement && (nextIndex % 5 === 0 || nextIndex === frameCount - 1)) {
                        this.progressElement.textContent =
                            'Frame ' + (nextIndex + 1) + ' / ' + frameCount;
                    }
                    if (this.fpsElement && (nextIndex % 5 === 0 || nextIndex === frameCount - 1)) {
                        const transferFps = intervalSum > 0
                            ? (presentIntervals.length * 1000 / intervalSum).toFixed(1)
                            : '計測中';
                        this.fpsElement.textContent =
                            'Decode ' + decodeTime.toFixed(1) + ' ms / Pen変換+転送 ' +
                            penTime.toFixed(1) + ' ms / 転送間隔 ' + transferFps + ' FPS / 目標 ' +
                            fps.toFixed(1) + ' FPS';
                    }

                    nextIndex++;
                    if (nextIndex >= frameCount) {
                        this.playing = false;
                        this._setStatus('再生完了');
                        return;
                    }

                    // Decode the next frame while waiting for its presentation deadline.
                    // XOR frames are dependent, so keep exactly one sequential frame in flight.
                    pendingStarted = performance.now();
                    pendingFrame = this._decodeFrame(nextIndex, previousFrame, file, indexed);
                    deadline += frameDuration;
                }
            } catch (error) {
                if (generation === this.playbackGeneration && file === this.file && indexed === this.indexed) {
                    this.playing = false;
                    this._setStatus('再生エラー: ' + error.message);
                }
            }
        }
        pause () {
            this.playbackGeneration++;
            this.playing = false;
            if (this.file && this.indexed && this.currentFrame >= 0) this._setStatus('一時停止中');
        }

        stop () {
            this.playbackGeneration++;
            this.playing = false;
            this.currentFrame = -1;
            this.previousFrame = null;
            if (this.penRenderer) this.penRenderer.clear();
            if (this.file) this._setStatus('停止中');
        }

        openFile () {
            if (!this.panel) return;
            const input = this.panel.querySelector('input[type="file"]');
            if (input) input.click();
        }

        getStatus () { return this.playing ? 'playing' : (this.file ? 'ready' : 'empty'); }
        getFrame () { return this.currentFrame + 1; }
    }

    Scratch.extensions.register(new VTSB3Player());
}(Scratch));
