'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname + '/worklet.js', 'utf8');
for (const rate of [16000, 44100, 48000, 96000]) {
  const frames = [];
  let Processor;
  const context = {
    sampleRate: rate, currentTime: 0,
    AudioWorkletProcessor: class {
      constructor() { this.port = {postMessage: data => frames.push(data)}; }
    },
    registerProcessor: (_name, cls) => { Processor = cls; },
  };
  vm.runInNewContext(source, context);
  const processor = new Processor();
  const inputCount = rate * 2;
  for (let start = 0; start < inputCount; start += 128) {
    const block = new Float32Array(Math.min(128, inputCount - start));
    for (let i = 0; i < block.length; i++) {
      block[i] = 0.5 * Math.sin(2 * Math.PI * 440 * (start + i) / rate);
    }
    processor.process([[block, block]]);
  }
  const samples = frames.flatMap(frame => {
    assert.equal(frame.pcm.byteLength, 1920);
    const view = new DataView(frame.pcm);
    return Array.from({length: 960}, (_, i) => view.getInt16(i * 2, true));
  });
  const expectedCount = rate === 48000 ? inputCount : Math.ceil((inputCount - 1) * 48000 / rate);
  assert.ok(Math.abs(samples.length + processor.offset / 2 - expectedCount) <= 1);
  for (let i = 0; i < samples.length; i++) {
    const expected = 16383.5 * Math.sin(2 * Math.PI * 440 * i / 48000);
    assert.ok(Math.abs(samples[i] - expected) < 70, 'Resampling discontinuity or pitch error');
  }
}
console.log('PASS: worklet framing, stereo downmix, phase continuity and pitch at 16/44.1/48/96 kHz');
