'use strict';

class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frame = new DataView(new ArrayBuffer(1920));
    this.offset = 0;
    this.peak = 0;
    this.previous = null;
    this.position = 0;
    this.step = sampleRate / 48000;
  }

  emit(sample) {
    const clipped = Math.max(-1, Math.min(1, sample));
    this.peak = Math.max(this.peak, Math.abs(clipped));
    this.frame.setInt16(this.offset, clipped * (clipped < 0 ? 32768 : 32767), true);
    this.offset += 2;
    if (this.offset === 1920) {
      const pcm = this.frame.buffer;
      this.port.postMessage({pcm, peak: this.peak, time: currentTime}, [pcm]);
      this.frame = new DataView(new ArrayBuffer(1920));
      this.offset = 0;
      this.peak = 0;
    }
  }

  process(inputs) {
    const channels = inputs[0];
    if (!channels?.length) return true;
    for (let i = 0; i < channels[0].length; i++) {
      let sample = 0;
      for (const channel of channels) sample += channel[i] / channels.length;
      if (!Number.isFinite(sample)) sample = 0;
      if (sampleRate === 48000) {
        this.emit(sample);
        continue;
      }
      if (this.previous !== null) {
        // Carry fractional phase and the preceding sample across render quanta.
        while (this.position < 1) {
          this.emit(this.previous + (sample - this.previous) * this.position);
          this.position += this.step;
        }
        this.position -= 1;
      }
      this.previous = sample;
    }
    return true;
  }
}
registerProcessor('pcm-capture', PcmCapture);
