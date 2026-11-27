const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const zlib = require('node:zlib');

const source = fs.readFileSync(path.join(__dirname, '..', 'extensions', 'vtsb3_decoder.js'), 'utf8');
const sandbox = {module: {exports: {}}, globalThis: {}, Blob, DecompressionStream};
vm.runInNewContext(source, sandbox, {filename: 'vtsb3_decoder.js'});
const decoder = sandbox.module.exports;
const inflate = async payload => new Uint8Array(zlib.inflateSync(Buffer.from(payload)));

function makeIndexedContainer(frameCount, payloadSize) {
    const header = Buffer.alloc(decoder.HEADER_SIZE);
    Buffer.from([0x56, 0x54, 0x53, 0x42, 0x33, 0x0d, 0x0a, 0x1a]).copy(header, 0);
    header.writeUInt16LE(1, 8);
    header.writeUInt16LE(0, 10);
    header.writeUInt32LE(1, 12);
    header.writeUInt32LE(1, 16);
    header.writeUInt32LE(30, 20);
    header.writeUInt32LE(1, 24);
    header.writeUInt32LE(30, 28);
    header.writeBigUInt64LE(BigInt(frameCount), 32);

    const recordSize = decoder.RECORD_SIZE;
    const output = Buffer.alloc(decoder.HEADER_SIZE + frameCount * (recordSize + payloadSize));
    header.copy(output, 0);
    let offset = decoder.HEADER_SIZE;
    for (let i = 0; i < frameCount; i++) {
        output.writeUInt32LE(i, offset);
        output.writeUInt8(0, offset + 4);
        output.writeUInt8(0, offset + 5);
        output.writeUInt32LE(payloadSize, offset + 6);
        output.writeUInt32LE(0, offset + 10);
        offset += recordSize + payloadSize;
    }
    return output;
}

function makeRle(rgb) {
    const parts = [];
    for (let i = 0; i < rgb.length; i += 3) {
        let run = 1;
        while (
            i + run * 3 < rgb.length &&
            run < 0xffffffff &&
            rgb[i] === rgb[i + run * 3] &&
            rgb[i + 1] === rgb[i + run * 3 + 1] &&
            rgb[i + 2] === rgb[i + run * 3 + 2]
        ) run++;
        const head = Buffer.alloc(4);
        head.writeUInt32LE(run);
        parts.push(head, Buffer.from(rgb.subarray(i, i + 3)));
        i += (run - 1) * 3;
    }
    return Buffer.concat(parts);
}

(async () => {
    const frame0 = Buffer.from([10, 20, 30, 10, 20, 30, 10, 20, 30]);
    const frame1 = Buffer.from([10, 20, 30, 90, 80, 70, 10, 20, 30]);
    const delta = Buffer.alloc(frame0.length);
    for (let i = 0; i < delta.length; i++) delta[i] = frame0[i] ^ frame1[i];

    const cases = [
        [0, frame0, null, frame0],
        [1, makeRle(frame0), null, frame0],
        [2, delta, frame0, frame1],
        [3, makeRle(delta), frame0, frame1]
    ];
    for (const [codec, raw, previous, expected] of cases) {
        const packed = zlib.deflateSync(raw);
        const decoded = await decoder.decodePayload(
            codec,
            new Uint8Array(packed),
            previous && new Uint8Array(previous),
            expected.length,
            inflate
        );
        assert.deepEqual(Buffer.from(decoded), expected);
    }

    assert.equal(
        decoder.crc32(new Uint8Array(Buffer.from('123456789'))),
        0xcbf43926
    );

    if (typeof DecompressionStream !== 'undefined') {
        const packed = new Uint8Array(zlib.deflateSync(frame0));
        const nativeDecoded = await decoder.decodePayload(0, packed, null, frame0.length);
        assert.deepEqual(Buffer.from(nativeDecoded), frame0);
    }

    // More than one index chunk: verifies that records spanning chunk boundaries
    // are indexed without reading every frame header in a separate File operation.
    const indexedBytes = makeIndexedContainer(1100, 1024);
    const indexedBlob = new Blob([indexedBytes]);
    const progressUpdates = [];
    const indexed = await decoder.indexFile(indexedBlob, (done, total) => {
        progressUpdates.push([done, total]);
    });
    assert.equal(indexed.records.length, 1100);
    assert.equal(indexed.records[0].offset, decoder.HEADER_SIZE + decoder.RECORD_SIZE);
    assert.equal(
        indexed.records[1099].offset,
        decoder.HEADER_SIZE + 1099 * (decoder.RECORD_SIZE + 1024) + decoder.RECORD_SIZE
    );
    assert.deepEqual(progressUpdates.at(-1), [1100, 1100]);

    const truncated = new Blob([indexedBytes.subarray(0, indexedBytes.length - 1)]);
    await assert.rejects(() => decoder.indexFile(truncated), /途中で終了/);

    const withTrailingData = new Blob([indexedBytes, Buffer.from([0])]);
    await assert.rejects(() => decoder.indexFile(withTrailingData), /余分なデータ/);

    const excessiveHeader = Buffer.alloc(decoder.HEADER_SIZE);
    Buffer.from([0x56, 0x54, 0x53, 0x42, 0x33, 0x0d, 0x0a, 0x1a]).copy(excessiveHeader, 0);
    excessiveHeader.writeUInt16LE(1, 8);
    excessiveHeader.writeUInt32LE(1, 12);
    excessiveHeader.writeUInt32LE(1, 16);
    excessiveHeader.writeUInt32LE(30, 20);
    excessiveHeader.writeUInt32LE(1, 24);
    excessiveHeader.writeUInt32LE(30, 28);
    excessiveHeader.writeBigUInt64LE(1000001n, 32);
    await assert.rejects(
        () => decoder.indexFile(new Blob([excessiveHeader])),
        /上限を超えています/
    );

    const sourceVideo = process.env.VTSB3_TEST_FILE;
    if (sourceVideo) {
        const blob = new Blob([fs.readFileSync(sourceVideo)]);
        const indexed = await decoder.indexFile(blob);
        let previous = null;
        for (let i = 0; i < indexed.records.length; i++) {
            const record = indexed.records[i];
            const payload = new Uint8Array(
                await blob.slice(record.offset, record.offset + record.size).arrayBuffer()
            );
            const frame = await decoder.decodePayload(
                record.codec, payload, previous, indexed.header.frameSize, inflate
            );
            assert.equal(decoder.crc32(frame), record.checksum, 'CRC frame ' + i);
            previous = frame;
        }
        console.log('Decoded and CRC-checked ' + indexed.header.frameCount + ' real VTSB3 frames.');
    }

    console.log('JavaScript VTSB3 codec tests passed.');
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
