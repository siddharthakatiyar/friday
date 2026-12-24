class SpeechFrames extends AudioWorkletProcessor {
  frame = new Float32Array(Math.round(sampleRate * .04));
  offset = 0;
  process(inputs) {
    const data = inputs[0]?.[0];
    if (data) for (const value of data) {
      this.frame[this.offset++] = value;
      if (this.offset === this.frame.length) {
        this.port.postMessage(this.frame);
        this.offset = 0;
      }
    }
    return true;
  }
}
registerProcessor("friday-speech", SpeechFrames);
