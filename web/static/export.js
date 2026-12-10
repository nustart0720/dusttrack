// Export: the browser draws every frame exactly as the live map looks, sends the
// JPEGs to the local service, and the service encodes them with ffmpeg.

const toBlob = (canvas) => new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.92));

async function call(url, body) {
  const response = await fetch(url, body);
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      detail = (await response.json()).detail || detail;
    } catch {
      // keep the status text
    }
    throw new Error(detail);
  }
  return response.json();
}

/**
 * Render frames for the hours from `from` to `to` (positions on the hourly
 * timeline) and return the download information of the finished file.
 */
export async function exportAnimation({ renderFrame, from, to, framesPerHour, width, height, fps, format, onProgress, signal }) {
  const job = await call('/api/export/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ format, fps, width, height }),
  });
  const discard = () => fetch(`/api/export/${job.job}`, { method: 'DELETE' });

  const total = Math.max(2, Math.round((to - from) * framesPerHour) + 1);
  const canvas = document.createElement('canvas');
  canvas.width = job.width;
  canvas.height = job.height;

  let sent = 0;
  let batch = [];
  const send = async () => {
    if (!batch.length) return;
    const form = new FormData();
    form.set('start', String(sent));
    for (const blob of batch) form.append('files', blob, 'frame.jpg');
    await call(`/api/export/${job.job}/frames`, { method: 'POST', body: form });
    sent += batch.length;
    batch = [];
  };

  for (let n = 0; n < total; n++) {
    if (signal && signal.aborted) {
      await discard();
      const aborted = new Error('导出已取消');
      aborted.name = 'AbortError';
      throw aborted;
    }
    await renderFrame(canvas, from + n / framesPerHour);
    batch.push(await toBlob(canvas));
    if (batch.length >= job.frames_per_request) await send();
    onProgress(Math.round(((n + 1) / total) * 92));
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  await send();
  onProgress(94);

  const done = await call(`/api/export/${job.job}/finish`, { method: 'POST' });
  onProgress(100);
  return done;
}
