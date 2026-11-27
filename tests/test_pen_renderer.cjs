'use strict';

const assert = require('node:assert/strict');
const {
    rgb24ToRgba,
    PenLayerRenderer
} = require('../extensions/vtsb3_pen_renderer.js');

function testRgbConversionAndVerticalFlip() {
    const rgb = new Uint8Array([
        255, 0, 0,    0, 255, 0,
        0, 0, 255,    255, 255, 255
    ]);
    const rgba = new Uint8Array(2 * 2 * 4);
    const returned = rgb24ToRgba(rgb, rgba, 2, 2);

    assert.equal(returned, rgba, 'the output buffer should be reused');
    assert.deepEqual(Array.from(rgba), [
        0, 0, 255, 255, 255, 255, 255, 255,
        255, 0, 0, 255, 0, 255, 0, 255
    ]);
}

function testRejectsInvalidBufferSizes() {
    assert.throws(
        () => rgb24ToRgba(new Uint8Array(5), new Uint8Array(8), 2, 1),
        /RGB24データのサイズ/
    );
    assert.throws(
        () => rgb24ToRgba(new Uint8Array(6), new Uint8Array(7), 2, 1),
        /RGBA出力バッファ/
    );
}

function createFakeRuntime() {
    const calls = [];
    const gl = {
        TEXTURE_2D: 3553,
        UNPACK_ALIGNMENT: 3317,
        UNPACK_FLIP_Y_WEBGL: 37440,
        UNPACK_PREMULTIPLY_ALPHA_WEBGL: 37441,
        RGBA: 6408,
        UNSIGNED_BYTE: 5121,
        bindTexture: (...args) => calls.push(['bindTexture', ...args]),
        pixelStorei: (...args) => calls.push(['pixelStorei', ...args]),
        texSubImage2D: (...args) => calls.push(['texSubImage2D', ...args])
    };
    const skin = {
        _texture: {id: 'pen-texture'},
        _size: [2, 2],
        setRenderQuality: value => calls.push(['setRenderQuality', value])
    };
    const renderer = {
        gl,
        _allSkins: {7: skin},
        dirty: false,
        createPenSkin: () => {
            calls.push(['createPenSkin']);
            return 7;
        },
        createDrawable: type => {
            calls.push(['createDrawable', type]);
            return 9;
        },
        updateDrawableSkinId: (...args) => calls.push(['updateDrawableSkinId', ...args]),
        penClear: id => calls.push(['penClear', id])
    };
    const runtimeCalls = [];
    const runtime = {requestRedraw: () => runtimeCalls.push('redraw')};
    return {calls, renderer, runtime, runtimeCalls};
}

function testPenLayerUploadsOneWholeFrameAndRequestsOneRedraw() {
    const fake = createFakeRuntime();
    const pen = new PenLayerRenderer({renderer: fake.renderer}, fake.runtime, 2, 2);
    const rgb = new Uint8Array([
        255, 0, 0,    0, 255, 0,
        0, 0, 255,    255, 255, 255
    ]);

    pen.drawFrame(rgb);

    const uploads = fake.calls.filter(call => call[0] === 'texSubImage2D');
    assert.equal(uploads.length, 1);
    assert.equal(uploads[0][5], 2);
    assert.equal(uploads[0][6], 2);
    assert.deepEqual(Array.from(uploads[0][9]), [
        0, 0, 255, 255, 255, 255, 255, 255,
        255, 0, 0, 255, 0, 255, 0, 255
    ]);
    assert.equal(fake.renderer.dirty, true);
    assert.deepEqual(fake.runtimeCalls, ['redraw']);
}

function testReusesRgbaBufferAndPenLayerAcrossFrames() {
    const fake = createFakeRuntime();
    const pen = new PenLayerRenderer({renderer: fake.renderer}, fake.runtime, 2, 2);
    const rgb = new Uint8Array(2 * 2 * 3);
    pen.drawFrame(rgb);
    const firstBuffer = pen.rgbaBuffer;
    pen.drawFrame(rgb);

    assert.equal(pen.rgbaBuffer, firstBuffer);
    assert.equal(fake.calls.filter(call => call[0] === 'createPenSkin').length, 1);
    assert.equal(fake.calls.filter(call => call[0] === 'texSubImage2D').length, 2);
    assert.equal(fake.runtimeCalls.length, 2);
}

function testClearClearsPenSkinAndRequestsRedraw() {
    const fake = createFakeRuntime();
    const pen = new PenLayerRenderer({renderer: fake.renderer}, fake.runtime, 2, 2);
    pen.ensureLayer();
    pen.clear();

    assert.deepEqual(fake.calls.filter(call => call[0] === 'penClear'), [['penClear', 7]]);
    assert.deepEqual(fake.runtimeCalls, ['redraw']);
}

testRgbConversionAndVerticalFlip();
testRejectsInvalidBufferSizes();
testPenLayerUploadsOneWholeFrameAndRequestsOneRedraw();
testReusesRgbaBufferAndPenLayerAcrossFrames();
testClearClearsPenSkinAndRequestsRedraw();
console.log('Pen renderer tests passed.');
