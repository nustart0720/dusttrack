// Export on a page that has no service behind it: the browser draws every
// frame as the live map would and records the canvas while it does, so a
// recording takes as long as the animation it shows.

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** The first kind of video this browser can record: MP4 where it can, WebM elsewhere. */
function recordable() {
  if (!('MediaRecorder' in window)) return null;
  return [
    'video/mp4;codecs=avc1.42E01E', 'video/mp4',
    'video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm',
  ].find((type) => MediaRecorder.isTypeSupported(type)) || null;
}

/**
 * Record the hours from `from` to `to` (positions on the hourly timeline) and
 * return the finished file: { blob, mime, extension, frames }.
 */
export async function recordAnimation({ renderFrame, from, to, framesPerHour, width, height, fps, onProgress, signal }) {
  const mime = recordable();
  if (!mime) throw new Error('这个浏览器不支持录制视频，请用 Chrome、Edge 或 Safari');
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
