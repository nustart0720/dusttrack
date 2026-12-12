// Export on a page that has no service behind it: the browser draws every
// frame as the live map would, then either records the canvas (MP4/WebM) or
// encodes the frames into an animated GIF — whichever format was asked for.

import { GIFEncoder, quantize, applyPalette } from './vendor/gifenc.esm.js';

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** The frames of the hours from `from` to `to`, each drawn on a fresh canvas. */
async function drawFrames({ renderFrame, from, to, framesPerHour, width, height, onProgress, signal }) {
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext('2d', { willReadFrequently: true });
  const total = Math.max(2, Math.round((to - from) * framesPerHour) + 1);
  for (let n = 0; n < total; n++) {
    if (signal && signal.aborted) {
      const aborted = new Error('导出已取消');
      aborted.name = 'AbortError';
      throw aborted;
    }
    await renderFrame(canvas, from + n / framesPerHour);
    onProgress(Math.round(((n + 1) / total) * 92));
  }
  return { canvas, context, total };
}

/** An animated GIF: every frame is reduced to its own 256-colour palette. */
async function recordGif({ renderFrame, from, to, framesPerHour, width, height, fps, onProgress, signal }) {
  const { canvas, context, total } = await drawFrames({
    renderFrame, from, to, framesPerHour, width, height, onProgress, signal,
  });
  const encoder = GIFEncoder();
  const delay = Math.round(1000 / fps);
  for (let n = 0; n < total; n++) {
    const image = context.getImageData(0, 0, width, height);
    const palette = quantize(image.data, 256);
    encoder.writeFrame(applyPalette(image.data, palette), width, height, { palette, delay });
    onProgress(92 + Math.round(((n + 1) / total) * 6));
    if (n % 8 === 7) await pause(0);  // 让界面喘口气
  }
  encoder.finish();
  const blob = new Blob([encoder.bytesView()], { type: 'image/gif' });
  onProgress(100);
  return { blob, mime: 'image/gif', extension: 'gif', frames: total };
}

/** An MP4 (or WebM) recording of the canvas while the frames are drawn. */
async function recordVideo({ renderFrame, from, to, framesPerHour, width, height, fps, onProgress, signal }) {
  const mime = recordable();
  if (!mime) throw new Error('这个浏览器不支持录制视频，请换 GIF 格式，或用 Chrome、Edge、Safari');
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const recorder = new MediaRecorder(canvas.captureStream(fps), {
    mimeType: mime,
    videoBitsPerSecond: Math.max(1e6, Math.min(2e7, Math.round(width * height * fps * 0.2))),
  });
  const chunks = [];
  recorder.ondataavailable = (event) => {
    if (event.data.size) chunks.push(event.data);
  };
  const stopped = new Promise((resolve) => { recorder.onstop = resolve; });
  const total = Math.max(2, Math.round((to - from) * framesPerHour) + 1);
  const frameMs = 1000 / fps;
  renderFrame(canvas, from);  // the first picture is there before the recording starts
  recorder.start(1000);
  const started = performance.now();
  try {
    for (let n = 0; n < total; n++) {
      if (signal && signal.aborted) {
        const aborted = new Error('导出已取消');
        aborted.name = 'AbortError';
        throw aborted;
      }
      const due = started + n * frameMs;
      if (due > performance.now()) await pause(due - performance.now());
      renderFrame(canvas, from + n / framesPerHour);
      onProgress(Math.round(((n + 1) / total) * 96));
    }
    await pause(Math.max(0, started + total * frameMs - performance.now()));  // the last picture gets its time on screen
  } finally {
    if (recorder.state !== 'inactive') recorder.stop();
  }
  await stopped;
  const type = mime.split(';')[0];
  const blob = new Blob(chunks, { type });
  onProgress(100);
  return { blob, mime: type, extension: type.includes('mp4') ? 'mp4' : 'webm', frames: total };
}

/** The first kind of video this browser can record: MP4 where it can, WebM elsewhere. */
function recordable() {
  if (!('MediaRecorder' in window)) return null;
  return [
    'video/mp4;codecs=avc1.42E01E', 'video/mp4',
    'video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm',
  ].find((type) => MediaRecorder.isTypeSupported(type)) || null;
}

/**
 * Record the hours from `from` to `to` (positions on the hourly timeline) in
 * `format` ('gif' or 'mp4') and return the finished file:
 * { blob, mime, extension, frames }.
 */
export async function recordAnimation(options) {
  return options.format === 'gif' ? await recordGif(options) : await recordVideo(options);
}
