// AudioWorklet 采集器：把麦克风 Float32 帧转成 16kHz Int16 PCM 交给主线程。
// 必须用独立文件（audioWorklet.addModule 只接受脚本 URL），且只在安全上下文
// （https / localhost）可用；不可用时 app-voice.js 会回退到 ScriptProcessor。
//
// 输出：每 frameSize 个样本 postMessage 一个可转移的 ArrayBuffer（Int16）。
// 主线程只做拼接、VAD 断句和上传，采集不会因主线程卡顿而丢帧。
class DsonePcmRecorder extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const size = (options && options.processorOptions
      && options.processorOptions.frameSize) || 1024;
    this.frameSize = Math.max(128, Math.min(16384, size | 0));
    this.buf = new Int16Array(this.frameSize);
    this.n = 0;
  }

  process(inputs) {
    const input = inputs[0];
    const ch = input && input[0];
    if (!ch) return true;   // 没有输入时保持 processor 存活
    for (let i = 0; i < ch.length; i++) {
      let v = ch[i];
      if (v > 1) v = 1;
      else if (v < -1) v = -1;
      this.buf[this.n++] = v < 0 ? Math.round(v * 32768) : Math.round(v * 32767);
      if (this.n >= this.frameSize) {
        const out = this.buf.buffer;
        this.port.postMessage(out, [out]);
        this.buf = new Int16Array(this.frameSize);
        this.n = 0;
      }
    }
    return true;
  }
}

registerProcessor("dsone-pcm16", DsonePcmRecorder);
