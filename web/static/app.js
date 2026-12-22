// The page: reads local data, draws the map layers, drives the timeline and the export.
import { KINDS, categoryColours, colourAtIndex, gradient, lutOffset, toIndex } from './color.js';
import { Field } from './field.js';
import { MapView } from './mapview.js';
import { Wind } from './wind.js';
import { exportAnimation } from './export.js';
import { currentTheme } from './theme.js';
import { recordAnimation } from './record.js';

const UI_FONT = '"PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans SC", system-ui, sans-serif';
const NUM_FONT = '"DIN Alternate", "Avenir Next Condensed", "Bahnschrift", "Roboto Condensed", "Helvetica Neue", sans-serif';
const CREDIT = '实测站点：在意空气 air-quality.com　·　风场：Open-Meteo 气象模式数据（基于实测观测）';
const TOOLTIP_ROWS = [['pm25', 'PM2.5 μg/m³'], ['pm10', 'PM10 μg/m³'], ['aqi_cn', 'AQI 国标'], ['aqi_us', 'AQI 美标']];
const FPS_OPTIONS = { mp4: [12, 24, 30], gif: [10, 15, 20] };
let exportLength = 10;  // 视频的目标时长（秒）：每小时帧数由它倒算，不用理解换算
const HOME = [73.4, 17.9, 135.3, 53.8];  // west, south, east, north: the whole country, Hainan included
const KM_FADE_FROM = 33;  // km from the nearest station with a reading where the estimate starts to thin out
const KM_FADE_OUT = 100;  // ... and is gone after this much more
const KM_SMOOTHING = 27;  // keeps a lone station from making a sharp peak
const KM_SCALE_FLOOR = 0.2;  // px per km; with the whole country in view the reach stays wide enough to join the stations of the east
const MISSING = -32768;  // how a frame marks a point without a value at an hour
const FRAME_INTERVAL = 30;  // milliseconds between two drawings of another hour
const WIDE = () => window.innerWidth > 960;
// Where the page reads its data. Behind it a service: from that service's API.
// On a static site: from files that a scheduled job wrote next to the page
// (app/hosted.py), which `static/hosted.js` says is the case.
const HOSTED = window.DUSTTRACK_HOSTED || null;
const BASE = new URL('../', import.meta.url);  // the folder of the page: the site may live under a path, so nothing is absolute
let fileVersion = '';  // the hour the files were written for
function file(path, fresh = false) {
  const url = new URL(path, BASE);
  if (fresh) url.searchParams.set('t', String(Date.now()));  // never from a cache
  else if (HOSTED) url.searchParams.set('v', fileVersion);  // so that every file is of the same hour
  return url.href;
}

const $ = (selector) => document.querySelector(selector);
const pad = (value) => String(value).padStart(2, '0');
const hourKey = (date) => date.toISOString().slice(0, 13) + ':00Z';
const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
const clock = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const calendar = new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', weekday: 'short' });
const dayOnly = new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit' });
const showClock = (date) => clock.format(date).replace(/\s/g, '');
const showDay = (date) => dayOnly.format(date).replace(/\//g, '-');
const escapeHtml = (text) => String(text).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

const layers = $('#layers');
const control = $('#control');
const controlToggle = $('#control-toggle');
const canvases = {
  base: $('#layer-base'), field: $('#layer-field'), labels: $('#layer-labels'), wind: $('#layer-wind'), points: $('#layer-points'),
};
const contexts = Object.fromEntries(Object.entries(canvases).map(([name, canvas]) => [name, canvas.getContext('2d')]));

// How much has to be drawn: nothing, the stations, another hour, or the view.
const NONE = 0, POINTS = 1, TIME = 2, VIEW = 3;

const state = {
  kind: 'aqi_us', field: true, wind: '10m',  // 打开先看美标 AQI
  t: 0, playing: true, speed: 2, loop: true, days: 7,
  hover: -1, scrubbing: false,
};
let model = null;  // { hours, places, series, wind }
let live = null;  // the on-screen layers prepared for the view they were drawn for
let exportScene = null;
let values = new Float32Array(0);  // station values of the hour on screen
let knownCount = 0;  // places whose value on screen is a reading
let readings = new Uint8Array(0);  // for each place whether its value on screen is a reading
let dirty = VIEW;
const NAMES_ABOVE_DOTS = 5.6;  // 缩放低于它是在看全国：地名压在站点上面，不被密密的圆点盖住
let home = null;
let knownHour = null;
let knownField = null;
let knownRun = null;  // 托管站上一轮写文件的时刻，status.json 里的 now
let wasWide = WIDE();
let reloadedAt = 0;
let shownError = null;
let exportFormat = 'mp4';  // 默认 MP4 竖版：更小更清晰，小红书视频笔记直接发
let exportController = null;
const stats = { view: 0, time: 0 };  // milliseconds of the last drawing of each kind, for diagnosing

const map = new MapView(layers, canvases);
map.onChange = () => { dirty = VIEW; };

// -- data -----------------------------------------------------------------

/** 读取 JSON；.gz 结尾且浏览器支持时自己解压（托管站把数据包 gzip 了）。 */
async function getJsonMaybeGz(url) {
  const target = new URL(url, window.location.href);
  if (target.pathname.endsWith('.gz') && 'DecompressionStream' in window) {
    const response = await fetch(target);
    if (!response.ok) throw new Error(`读取失败：HTTP ${response.status}`);
    const stream = response.body.pipeThrough(new DecompressionStream('gzip'));
    return new Response(stream).json();
  }
  return getJson(target.href);
}

async function getJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`读取失败：HTTP ${response.status}`);
  return response.json();
}

/** A frame: one line of JSON that says what follows, then 16-bit numbers. On a
 *  static site the frames are gzipped, and the page unpacks them itself. */
async function fetchFrames(url) {
  const target = new URL(url, window.location.href);
  const gzipped = target.pathname.endsWith('.gz');
  let response = await fetch(target);
  if (!response.ok) throw new Error(`读取失败：HTTP ${response.status}`);
  let buffer;
  if (!gzipped) {
    buffer = await response.arrayBuffer();
  } else if (!('DecompressionStream' in window)) {  // an older browser reads the plain file instead
    target.pathname = target.pathname.slice(0, -3);
    response = await fetch(target);
    if (!response.ok) throw new Error(`读取失败：HTTP ${response.status}`);
    buffer = await response.arrayBuffer();
  } else {
    buffer = await response.arrayBuffer();
    const magic = new Uint8Array(buffer, 0, 2);  // a server may have unpacked it on the way
    if (magic[0] === 0x1f && magic[1] === 0x8b) {
      buffer = await new Response(new Blob([buffer]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
    }
  }
  const end = new Uint8Array(buffer).indexOf(10);
  const header = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, 0, end)));
  const at = end + 1;
  // The numbers start at an even byte; if they did not, they are moved so they do.
  return at % 2 ? { header, body: buffer.slice(at), at: 0 } : { header, body: buffer, at };
}

/** The values of one kind in units, NaN where there is none, and which of them
 *  are readings. A gap of at most three hours between two readings of a place
 *  is bridged in between for the sake of the estimate between the stations;
 *  such a value is not a reading, and no station shows it. */
function unpack(ints, hours, count) {
  const out = new Float32Array(hours * count);
  const read = new Uint8Array(hours * count);
  const last = new Int32Array(count).fill(-1);
  for (let h = 0; h < hours; h++) {
    for (let i = 0; i < count; i++) {
      const at = h * count + i;
      const raw = ints[at];
      if (raw === MISSING) {
        out[at] = NaN;
        continue;
      }
      const value = raw / 10;
      out[at] = value;
      read[at] = 1;
      const previous = last[i];
      if (previous >= 0 && h - previous <= 4) {
        const from = out[previous * count + i];
        for (let g = previous + 1; g < h; g++) out[g * count + i] = from + ((value - from) * (g - previous)) / (h - previous);
      }
      last[i] = h;
    }
  }
  return [out, read];
}

const clampIndex = (t) => clamp(Math.round(t), 0, model.hours.length - 1);

/** Read the hours of the window again. What was loaded is loaded again; the
 *  wind and the other kinds follow on their own. */
async function load() {
  if (HOSTED) {
    await loadFromFiles();
    return;
  }
  const kinds = model ? Object.keys(model.series) : [state.kind];
  const [placesBody, frames] = await Promise.all([
    getJson('/api/places'),
    fetchFrames(`/api/series?${new URLSearchParams({ days: String(state.days), kinds: kinds.join(',') })}`),
  ]);
  map.setPlaceLabels((placesBody.districts || []).map((d) => ({ text: d.name, at: [d.lon, d.lat] })));
  const byId = new Map(placesBody.places.map((place) => [place.place_id, place]));
  const { header, body, at } = frames;
  const hours = header.hours;
  const count = header.ids.length;
  const size = hours.length * count;
  const series = {};
  const measured = {};
  header.kinds.forEach((kind, i) => {
    [series[kind], measured[kind]] = unpack(new Int16Array(body, at + i * size * 2, size), hours.length, count);
  });
  model = {
    hours,
    places: header.ids.map((id) => byId.get(id) || { place_id: id, name: '', level: 'other', lat: NaN, lon: NaN }),
    series,
    measured,
    wind: model ? model.wind : null,
    first: firstHour(measured[header.kinds[0]], hours.length, count),  // where the playback starts over
  };
  values = new Float32Array(count);
  readings = new Uint8Array(count);
}

/** The data of a static site: what the last run of the job wrote. The status
 *  file says which hour the files are of; they are asked for with that, so a
 *  new hour is never mixed with files a cache still holds from the hour before. */
async function loadFromFiles() {
  const had = model ? Object.keys(model.series) : [];
  const hadWind = Boolean(model && model.wind);
  const status = await getJson(file('data/status.json', true));
  if (!status.latest_hour) throw new Error('还没有读数，等第一次采集结束');
  fileVersion = status.latest_hour;
  const [placesBody, frames] = await Promise.all([
    getJson(file('data/places.json')),
    fetchFrames(file(`data/${HOSTED.first}.bin.gz`)),
  ]);
  map.setPlaceLabels((placesBody.districts || []).map((d) => ({ text: d.name, at: [d.lon, d.lat] })));
  const byId = new Map(placesBody.places.map((place) => [place.place_id, place]));
  const { header, body, at } = frames;
  const hours = header.hours;
  const count = header.ids.length;
  const [kind] = header.kinds;
  const series = {};
  const measured = {};
  [series[kind], measured[kind]] = unpack(new Int16Array(body, at, hours.length * count), hours.length, count);
  model = {
    hours,
    places: header.ids.map((id) => byId.get(id) || { place_id: id, name: '', level: 'other', lat: NaN, lon: NaN }),
    series,
    measured,
    wind: model ? model.wind : null,
    first: firstHour(measured[kind], hours.length, count),
  };
  values = new Float32Array(count);
  readings = new Uint8Array(count);
  await ensureKinds(had);  // what was loaded is loaded again
  if (hadWind) await loadWind();
}

/** Position of the first hour that was read for: the playback starts over there,
 *  not in the days before anything was collected. */
function firstHour(read, hours, count) {
  const threshold = count * 0.03;
  for (let h = 0; h < hours; h++) {
    let known = 0;
    for (let j = h * count; j < (h + 1) * count; j++) known += read[j];
    if (known >= threshold) return h;
  }
  return 0;
}

/** The wind of the hours on the timeline. */
async function loadWind() {
  if (!model || !model.hours.length) return;
  if (HOSTED && !HOSTED.wind) return;
  const first = model.hours[0];
  const last = model.hours[model.hours.length - 1];
  const { header, body, at } = await fetchFrames(
    HOSTED ? file('data/wind.bin.gz') : `/api/wind?${new URLSearchParams({ start: first, end: last })}`,
  );
  const points = header.lat.length;
  const size = header.hours.length * points;
  const [u10, v10, u100, v100] = [0, 1, 2, 3].map((i) => new Int16Array(body, at + i * size * 2, size));
  model.wind = new Wind(header.lat, header.lon, header.coarse, header.hours, [u10, v10, u100, v100]);
}

async function ensureKinds(kinds) {
  const missing = kinds.filter((kind) => !model.series[kind]);
  if (!missing.length || !model.hours.length) return;
  if (HOSTED) {  // one file per kind
    const ids = model.places.map((place) => place.place_id).join();
    for (const kind of missing) {
      const { header, body, at } = await fetchFrames(file(`data/${kind}.bin.gz`));
      if (header.ids.join() !== ids) continue;  // written for other points: the next status has the page read everything again
      const size = header.hours.length * header.ids.length;
      [model.series[kind], model.measured[kind]] = unpack(new Int16Array(body, at, size), header.hours.length, header.ids.length);
    }
    return;
  }
  const query = new URLSearchParams({
    start: model.hours[0], end: model.hours[model.hours.length - 1], kinds: missing.join(','),
  });
  const { header, body, at } = await fetchFrames(`/api/series?${query}`);
  if (header.ids.join() !== model.places.map((place) => place.place_id).join()) {
    await loadWindow();  // the points changed in between: read everything again
    return;
  }
  const size = header.hours.length * header.ids.length;
  header.kinds.forEach((kind, i) => {
    [model.series[kind], model.measured[kind]] = unpack(new Int16Array(body, at + i * size * 2, size), header.hours.length, header.ids.length);
  });
}

/** A station's reading of a kind at time t, blended between two hours when the
 *  station has readings for both; NaN where it has none for the hour at t. */
const valueAt = (kind, index, t) => {
  const rows = model.series[kind];
  const read = model.measured[kind];
  if (!rows) return NaN;
  const count = model.places.length;
  const i0 = clampIndex(Math.floor(t));
  const i1 = Math.min(model.hours.length - 1, i0 + 1);
  const a = rows[i0 * count + index];
  const b = rows[i1 * count + index];
  if (!read[i0 * count + index]) return NaN;
  return read[i1 * count + index] ? a + (b - a) * (t - i0) : a;
};

/** Station values of the selected kind at time t, linearly blended between
 *  hours, for the estimate between the stations; `readings` says for each
 *  place whether it has a reading for the hour at t. */
function readValues(kind, t) {
  const rows = model.series[kind];
  const read = model.measured[kind];
  const count = model.places.length;
  const i0 = clampIndex(Math.floor(t));
  const i1 = Math.min(model.hours.length - 1, i0 + 1);
  const share = t - i0;
  const a0 = i0 * count;
  const b0 = i1 * count;
  let known = 0;
  for (let i = 0; i < count; i++) {
    if (!rows) {
      values[i] = NaN;
      readings[i] = 0;
      continue;
    }
    const a = rows[a0 + i];
    const b = rows[b0 + i];
    values[i] = a === a ? (b === b ? a + (b - a) * share : a) : b;
    readings[i] = 0;
    if (!read[a0 + i]) continue;  // no reading of this place for this hour
    readings[i] = 1;
    known++;
    if (!read[b0 + i]) values[i] = a;  // and none for the next: it keeps this one instead of drifting towards a bridged value
  }
  knownCount = known;
}

// -- scenes ---------------------------------------------------------------
// A scene is what a drawing needs for one view: where the stations are on the
// picture, the grid of the estimate, and how far a station's reach is there.

function prepare(width, height, center, zoom, ratio) {
  const project = MapView.projection(width, height, center, zoom);
  const count = model ? model.places.length : 0;
  const xs = new Float32Array(count);
  const ys = new Float32Array(count);
  for (let i = 0; i < count; i++) {
    [xs[i], ys[i]] = project(model.places[i].lon, model.places[i].lat);
  }
  const field = new Field();
  field.fit(width, height);
  const pxPerKm = Math.max(MapView.pixelsPerKm(zoom, center[1]), KM_SCALE_FLOOR);
  const [west, south, east, north] = MapView.bounds(width, height, center, zoom);
  return {
    width, height, ratio, project, xs, ys, field, center, zoom, west, south, east, north,
    reach: KM_FADE_OUT * pxPerKm, smoothing: KM_SMOOTHING * pxPerKm,
    fadeFrom: KM_FADE_FROM * pxPerKm, fadeOut: KM_FADE_OUT * pxPerKm,
  };
}

/** Land as an opaque silhouette, to cut the estimate to the land with. */
function landFor(scene) {
  const canvas = scene.landCanvas || (scene.landCanvas = document.createElement('canvas'));
  canvas.width = Math.max(1, Math.round(scene.width * scene.ratio));
  canvas.height = Math.max(1, Math.round(scene.height * scene.ratio));
  map.paintLand(canvas.getContext('2d'), scene.width, scene.height, scene.center, scene.zoom, scene.ratio);
  return canvas;
}

// -- layers ---------------------------------------------------------------

/** The estimate between the stations, drawn into the scene's own canvas and
 *  cut to the land; empty when the layer is off. */
function paintField(scene) {
  const context = scene.fieldContext;
  const { field } = scene;
  context.setTransform(1, 0, 0, 1, 0, 0);
  context.globalCompositeOperation = 'source-over';
  context.clearRect(0, 0, scene.fieldCanvas.width, scene.fieldCanvas.height);
  if (!state.field) return;
  field.compute(scene.xs, scene.ys, values, scene.reach, scene.smoothing, scene.fadeFrom, scene.fadeOut);
  const data = field.image.data;
  const lut = KINDS[state.kind].lut;
  const { grid, fade } = field;
  for (let cell = 0, at = 0; cell < grid.length; cell++, at += 4) {
    const value = grid[cell];
    const offset = lutOffset(state.kind, value);
    if (offset < 0 || fade[cell] <= 0) {
      data[at + 3] = 0;
      continue;
    }
    data[at] = lut[offset];
    data[at + 1] = lut[offset + 1];
    data[at + 2] = lut[offset + 2];
    // clean air is a light tint, pollution is laid on thick
    const level = Math.min(1, toIndex(state.kind, value) / 220);
    data[at + 3] = (58 + 120 * Math.sqrt(level)) * fade[cell];
  }
  field.context.putImageData(field.image, 0, 0);
  context.imageSmoothingEnabled = true;
  context.imageSmoothingQuality = 'medium';
  context.drawImage(
    field.canvas, 0, 0,
    field.cols * field.cell * scene.ratio, field.rows * field.cell * scene.ratio,
  );
  if (scene.land) {
    context.globalCompositeOperation = 'destination-in';
    context.drawImage(scene.land, 0, 0);
    context.globalCompositeOperation = 'source-over';
  }
}

/** The hour index the wind is drawn for: the hour on screen, or the newest one
 *  the wind has when it lags behind. null when the wind starts only later. */
function windHourAt(t) {
  const wind = model.wind;
  const i0 = clampIndex(Math.floor(t));
  const i1 = Math.min(model.hours.length - 1, i0 + 1);
  const a = wind.index.get(model.hours[i0]);
  const b = wind.index.get(model.hours[i1]);
  if (a !== undefined) return { a, b: b === undefined ? a : b, share: t - i0 };
  if (b !== undefined) return { a: b, b, share: 0 };
  let only = -1;
  for (let i = wind.hours.length - 1; i >= 0; i--) {
    if (wind.hours[i] <= model.hours[i0]) { only = i; break; }
  }
  return only < 0 ? null : { a: only, b: only, share: 0 };
}

/** Degrees a metre-per-second wind covers in a second on the picture: several
 *  times the physical pace, so the movement reads at map scale. */
const WIND_SPEED_FACTOR = 0.09;
const windSample = [0, 0];

const exportWind = { parts: [], t: null };

/** The wind for one recorded frame: the same drifting particles as on the
 *  live page, advanced one frame of the video each time a frame is drawn, so
 *  the exported video shows them moving just like the screen does. */
function drawWindStreaks(context, scene, t, scale) {
  const wind = model.wind;
  context.setTransform(scene.ratio, 0, 0, scene.ratio, 0, 0);
  if (!wind || state.wind === 'off') { exportWind.t = null; return; }
  const when = windHourAt(t);
  if (!when) { exportWind.t = null; return; }
  if (exportWind.t === null || t < exportWind.t || t - exportWind.t > 2) {  // 新一段导出：粒子重新撒
    exportWind.parts = [];
    exportWind.t = t;
  }
  exportWind.t = t;
  const stepSeconds = 1 / 12;  // 一帧视频里粒子走的秒数，和页面上的节奏一致
  const target = Math.max(220, Math.min(700, Math.round((scene.width * scene.height) / 4600)));
  const parts = exportWind.parts;
  for (const part of parts) {
    if (wind.sample(part.lng, part.lat, state.wind, when.a, windSample)) {
      const [u, v] = windSample;
      const stretch = Math.max(0.35, Math.cos((part.lat * Math.PI) / 180));
      part.lng += (u * WIND_SPEED_FACTOR * stepSeconds) / stretch;
      part.lat += v * WIND_SPEED_FACTOR * stepSeconds;
      part.hist.unshift(scene.project(part.lng, part.lat));
      if (part.hist.length > 12) part.hist.pop();
    } else {
      part.hist = [];
    }
    if (part.hist[0] && (part.hist[0][0] < -30 || part.hist[0][0] > scene.width + 30 || part.hist[0][1] < -30 || part.hist[0][1] > scene.height + 30)) {
      part.lng = scene.west + Math.random() * (scene.east - scene.west);
      part.lat = scene.south + Math.random() * (scene.north - scene.south);
      part.hist = [];
    }
  }
  while (parts.length < target) {
    parts.push({
      lng: scene.west + Math.random() * (scene.east - scene.west),
      lat: scene.south + Math.random() * (scene.north - scene.south),
      hist: [],
    });
  }
  // 痕迹的头亮、尾淡（网页上是靠逐帧淡出，这里按段直接给出深浅）
  const c = currentTheme();
  const shades = [
    [0, 4, 0.95], [4, 8, 0.6], [8, 12, 0.3],
  ];
  context.lineCap = 'round';
  context.lineJoin = 'round';
  context.lineWidth = Math.max(1, 1.4 * scale);
  for (const [from, to, alpha] of shades) {
    context.beginPath();
    context.globalAlpha = alpha;
    context.strokeStyle = c.windExport;
    for (const part of parts) {
      const h = part.hist;
      for (let k = from; k < Math.min(to, h.length - 1); k++) {
        context.moveTo(h[k + 1][0], h[k + 1][1]);
        context.lineTo(h[k][0], h[k][1]);
      }
    }
    context.stroke();
  }
  context.globalAlpha = 1;
}

const windTrail = { parts: [], last: 0 };
const WIND_LIFE = 240;  // ticks a particle lives before it is sown somewhere else
const WIND_TRAIL = 9;  // ticks of its own track a particle keeps, drawn as its tail

/** The live wind: particles that drift with it, leaving short white traces
 *  that fade (the trail of the frame before is thinned, then the move of this
 *  frame is drawn over it). */
function tickWind(now) {
  const scene = live;
  if (!model || !model.wind || state.wind === 'off' || !scene) {
    if (windTrail.parts.length) {
      contexts.wind.setTransform(1, 0, 0, 1, 0, 0);
      contexts.wind.clearRect(0, 0, canvases.wind.width, canvases.wind.height);
      windTrail.parts = [];
    }
    return;
  }
  const wind = model.wind;
  const { width, height, ratio, project } = scene;
  const context = contexts.wind;
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  const when = windHourAt(state.t);
  if (!when) {  // 屏幕上的小时比风场还早（预报期外）：这一阵没有风可画
    context.clearRect(0, 0, width, height);
    windTrail.parts = [];
    return;
  }
  // 换小时不清屏：粒子原地继续飘，只是采样的风换成了新一小时（两小时之间做插值），
  // 这样播放、拖动时间轴时痕迹是连续的，不会一闪一闪。
  context.globalCompositeOperation = 'destination-in';
  context.fillStyle = 'rgba(4, 8, 15, 0.93)';
  context.fillRect(0, 0, width, height);
  context.globalCompositeOperation = 'source-over';
  const dt = Math.min(0.06, Math.max(0.008, (now - windTrail.last) / 1000 || 0.016));
  windTrail.last = now;
  windTrail.ticks = (windTrail.ticks || 0) + 1;
  const parts = windTrail.parts;
  const target = Math.max(300, Math.min(1500, Math.round((width * height) / 3300)));
  context.beginPath();
  for (const part of parts) {
    if (!wind.sample(part.lng, part.lat, state.wind, when.a, windSample)) {
      part.age = WIND_LIFE;  // outside every grid: sow it again
    } else {
      let u = windSample[0];
      let v = windSample[1];
      if (when.b !== when.a && wind.sample(part.lng, part.lat, state.wind, when.b, windSample)) {
        u += (windSample[0] - u) * when.share;  // 两个小时的风做插值，矢量不跳变
        v += (windSample[1] - v) * when.share;
      }
      const stretch = Math.max(0.35, Math.cos((part.lat * Math.PI) / 180));
      part.lng += (u * WIND_SPEED_FACTOR * dt) / stretch;
      part.lat += v * WIND_SPEED_FACTOR * dt;
      part.hist.unshift([part.lng, part.lat]);  // 痕迹存地理坐标：缩放拖动之后照样接得上
      if (part.hist.length > WIND_TRAIL) part.hist.pop();
      part.age += 1;
      const fade = Math.min(1, part.age / 14, (WIND_LIFE - part.age) / 30);
      if (fade > 0.05 && part.hist.length > 1) {
        const tail = project(part.hist[part.hist.length - 1][0], part.hist[part.hist.length - 1][1]);
        context.moveTo(tail[0], tail[1]);
        for (let k = part.hist.length - 2; k >= 0; k--) {
          const [x, y] = project(part.hist[k][0], part.hist[k][1]);
          context.lineTo(x, y);
        }
      }
    }
    const head = part.hist.length ? project(part.lng, part.lat) : null;
    if (part.age >= WIND_LIFE || (head && (head[0] < -30 || head[0] > width + 30 || head[1] < -30 || head[1] > height + 30))) {
      part.lng = scene.west + Math.random() * (scene.east - scene.west);
      part.lat = scene.south + Math.random() * (scene.north - scene.south);
      part.age = Math.floor(Math.random() * WIND_LIFE * 0.7);
      part.hist = [];
    }
  }
  while (parts.length < target) {
    parts.push({
      lng: scene.west + Math.random() * (scene.east - scene.west),
      lat: scene.south + Math.random() * (scene.north - scene.south),
      age: Math.floor(Math.random() * WIND_LIFE * 0.7),
      hist: [],
    });
  }
  context.lineCap = 'round';
  context.lineJoin = 'round';
  const theme = currentTheme();
  if (theme.windUnder && scene.zoom >= NAMES_ABOVE_DOTS) {  // 日间放大看时，深色细线下面铺一层更宽更淡的底衬，读起来是流动的空气而不是划痕
    context.strokeStyle = theme.windUnder;
    context.lineWidth = 3.6;
    context.stroke();
  }
  context.strokeStyle = theme.wind;
  context.lineWidth = theme.windUnder ? 1.3 : 1.7;
  context.stroke();
}

let taken = new Int32Array(0);  // which patches of the picture a station is already drawn in
let stamp = 1;

/** A dot per station, coloured by its reading. Where the whole country is in
 *  view the stations crowd: then one dot stands for every patch of the picture.
 *  Dots of one colour are drawn together, which is what keeps this quick. */
function drawPoints(context, scene, scale, interactive, clear = false) {
  const { xs, ys, width, height, ratio, zoom } = scene;
  const places = model.places;
  const lut = KINDS[state.kind].lut;
  const radius = (zoom < 5.2 ? 1.5 : zoom < 6.5 ? 2.3 : 3.1) * scale;
  const thin = zoom < 6.8;
  const gap = 7 * scale;
  const columns = thin ? Math.ceil(width / gap) + 2 : 0;
  if (thin && taken.length < columns * (Math.ceil(height / gap) + 2)) {
    taken = new Int32Array(columns * (Math.ceil(height / gap) + 2));
  }
  stamp = (stamp + 1) | 0 || 1;
  const groups = new Map();
  const hollow = [];
  for (let i = 0; i < places.length; i++) {
    const px = xs[i];
    const py = ys[i];
    if (!(px >= -20 && py >= -20 && px <= width + 20 && py <= height + 20)) continue;
    const hovered = interactive && i === state.hover;
    if (thin && !hovered) {
      const key = Math.floor(py / gap) * columns + Math.floor(px / gap);
      if (taken[key] === stamp) continue;
      taken[key] = stamp;
    }
    if (!readings[i]) {  // no reading here for this hour: none at all, or only what was bridged from the hours around it
      if (!thin || zoom >= 5.2) hollow.push(i);
      continue;
    }
    const value = values[i];
    const offset = lutOffset(state.kind, value);
    const group = groups.get(offset);
    if (group) group.push(i);
    else groups.set(offset, [i]);
  }
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  if (clear) context.clearRect(0, 0, width, height);
  const dots = [];
  const outline = new Path2D();
  for (const [offset, list] of groups) {
    const path = new Path2D();
    for (const i of list) {
      path.moveTo(xs[i] + radius, ys[i]);  // each dot starts where its circle starts, so they are not joined up
      path.arc(xs[i], ys[i], radius, 0, Math.PI * 2);
    }
    dots.push([offset, path]);
    outline.addPath(path);
  }
  context.lineJoin = 'round';
  const theme = currentTheme();
  if (dots.length) {
    context.strokeStyle = theme.dotHalo;
    context.lineWidth = scale;
    context.stroke(outline);
    for (const [offset, path] of dots) {
      context.fillStyle = `rgb(${lut[offset]},${lut[offset + 1]},${lut[offset + 2]})`;
      context.fill(path);
    }
  }
  if (hollow.length) {
    context.beginPath();
    for (const i of hollow) {
      context.moveTo(xs[i] + radius * 0.7, ys[i]);
      context.arc(xs[i], ys[i], radius * 0.7, 0, Math.PI * 2);
    }
    context.strokeStyle = theme.hollow;
    context.lineWidth = 1;
    context.stroke();
  }
  if (zoom >= 9.2) {
    const labels = new Set([...groups.values()].flat());
    if (interactive && state.hover >= 0) labels.add(state.hover);
    context.font = `600 11px ${NUM_FONT}`;
    context.textAlign = 'left';
    context.textBaseline = 'middle';
    context.lineJoin = 'round';
    for (const i of labels) {
      const text = String(Math.round(values[i]));
      if (text === 'NaN') continue;
      const x = xs[i] + radius + 4 * scale;
      context.lineWidth = 3 * scale;
      context.strokeStyle = theme.labelHalo;
      context.strokeText(text, x, ys[i]);
      context.fillStyle = theme.valueText;
      context.fillText(text, x, ys[i]);
    }
  }
  if (interactive && state.hover >= 0) {
    context.beginPath();
    context.arc(xs[state.hover], ys[state.hover], radius + 6 * scale, 0, Math.PI * 2);
    context.strokeStyle = theme.hoverRing;
    context.lineWidth = 1.4;
    context.stroke();
  }
}

// -- drawing --------------------------------------------------------------

/** Where the clock and the credit are on the page: the arrows keep clear of them. */
function hudPlates() {
  if (!WIDE()) return [];
  return [$('#hud-clock'), $('#hud-credit')]
    .map((element) => element.getBoundingClientRect())
    .map(({ left, top, width, height }) => [left, top, width, height]);
}

function setText(selector, text) {
  const element = $(selector);
  if (element.textContent !== text) element.textContent = text;
}

/** The clock and the credit over the map, as text on the page. */
function updateHud() {
  if (!model.hours.length) return;
  const date = new Date(model.hours[clampIndex(state.t)]);
  const kind = KINDS[state.kind];
  setText('#hud-time', showClock(date));
  setText('#hud-date', calendar.format(date).replace(/\//g, '-'));
  setText('#hud-kind', `${kind.label}  ${kind.unit}`);
  // An hour hardly anybody was read for is said to be that, rather than shown as a clean map.
  const share = coverage();
  const note = $('#hud-part');
  if (share < 0.03) {
    note.hidden = false;
    note.firstElementChild.textContent = '这一小时没有实测数据';
    note.lastElementChild.textContent = '采集器当时没有运行，或者来源方尚未发布；历史数据到达后会补上';
  } else if (share < 0.4) {
    note.hidden = false;
    note.firstElementChild.textContent = partialNote(share);
    note.lastElementChild.textContent = '全国的历史数据正在加载，读到的部分会随时补上';
  } else {
    note.hidden = true;
  }
}

function renderView() {
  if (!model || !model.hours.length || !model.series[state.kind]) {  // 还没读到当前这一项时，只画底图
    map.paintBase(contexts.base, map.width, map.height, map.center, map.zoom, map.dpr);
    for (const name of ['field', 'labels', 'wind', 'points']) {
      contexts[name].setTransform(1, 0, 0, 1, 0, 0);
      contexts[name].clearRect(0, 0, canvases[name].width, canvases[name].height);
    }
    live = null;
    map.present();
    return;
  }
  live = prepare(map.width, map.height, map.center, map.zoom, map.dpr);
  live.land = landFor(live);
  live.fieldContext = contexts.field;
  live.fieldCanvas = canvases.field;
  map.paintBase(contexts.base, map.width, map.height, map.center, map.zoom, map.dpr);
  contexts.labels.setTransform(map.dpr, 0, 0, map.dpr, 0, 0);
  contexts.labels.clearRect(0, 0, map.width, map.height);
  map.paintLabels(contexts.labels, live.project, map.zoom, [live.west, live.south, live.east, live.north]);
  canvases.labels.style.zIndex = map.zoom < NAMES_ABOVE_DOTS ? '6' : '';
  renderTime();
  map.present();
}

function renderTime() {
  if (!live) return;
  readValues(state.kind, state.t);
  paintField(live);
  drawPoints(contexts.points, live, 1, true, true);
  updateHud();
}

// -- the picture of an export frame ---------------------------------------

/** The share of the places that have a reading in the hour on screen. */
function coverage() {
  return values.length ? knownCount / values.length : 0;
}

/** An hour some of the places were read for: not the whole picture, and not none. */
function partlyRead() {
  const share = coverage();
  return share >= 0.03 && share < 0.4;
}

function partialNote(share) {
  return `这一小时只有 ${Math.round(share * 100)}% 的点位有读数`;
}

function platesOnCanvas(context, width, height, scale, bottomInset, date, kindText) {
  context.textBaseline = 'alphabetic';
  context.font = `700 ${46 * scale}px ${NUM_FONT}`;
  const clockWidth = context.measureText(showClock(date)).width;
  context.font = `700 ${14 * scale}px ${NUM_FONT}`;
  const kindWidth = context.measureText(kindText).width;
  // The clock gets a third line when only some of the places were read for this hour.
  const partial = partlyRead();
  context.font = `600 ${12.5 * scale}px ${UI_FONT}`;
  const noteWidth = partial ? context.measureText(partialNote(coverage())).width + 10 * scale : 0;
  const right = width - 16 * scale;
  const left = right - Math.max(clockWidth, kindWidth, noteWidth) - 14 * scale;
  context.font = `400 ${11.5 * scale}px ${UI_FONT}`;
  const creditWidth = context.measureText(CREDIT).width + 20 * scale;
  const top = 28 * scale;
  return [
    [left, top - 12 * scale, right - left, (partial ? 146 : 118) * scale],
    [16 * scale, height - bottomInset * scale - 14 * scale, creditWidth, 23 * scale],
  ];
}

function drawPlates(context, plates, scale) {
  context.fillStyle = 'rgba(7,11,18,.6)';
  context.beginPath();
  for (const [x, y, width, height] of plates) context.roundRect(x, y, width, height, 11 * scale);
  context.fill();
}

function drawHud(context, width, height, t, scale, bottomInset) {
  const date = new Date(model.hours[clampIndex(t)]);
  const kind = KINDS[state.kind];
  const x = width - 26 * scale;
  const top = 28 * scale;
  context.textAlign = 'right';
  context.textBaseline = 'alphabetic';
  context.font = `700 ${46 * scale}px ${NUM_FONT}`;
  context.fillStyle = 'rgba(233,238,247,.96)';
  context.fillText(showClock(date), x, top + 40 * scale);
  context.font = `400 ${14 * scale}px ${UI_FONT}`;
  context.fillStyle = 'rgba(233,238,247,.7)';
  context.fillText(calendar.format(date).replace(/\//g, '-'), x, top + 64 * scale);
  context.font = `700 ${14 * scale}px ${NUM_FONT}`;
  context.fillStyle = 'rgba(233,238,247,.9)';
  context.fillText(`${kind.label}  ${kind.unit}`, x, top + 92 * scale);
  if (partlyRead()) {  // said in a picture too, not only on the page
    context.font = `600 ${12.5 * scale}px ${UI_FONT}`;
    context.fillStyle = 'rgba(255,205,112,.96)';
    context.fillText(partialNote(coverage()), x, top + 116 * scale);
  }

  context.textAlign = 'left';
  context.font = `400 ${11.5 * scale}px ${UI_FONT}`;
  context.fillStyle = 'rgba(151,166,189,.95)';
  context.fillText(CREDIT, 26 * scale, height - bottomInset * scale);
}

function drawEmptyNotice(context, width, height, scale) {
  scale = width < 700 ? 0.78 : scale;
  if (!values.length || knownCount >= values.length * 0.03) return;
  const title = '这一小时没有实测数据';
  const note = '采集器当时没有运行，或者来源方尚未发布；历史数据到达后会补上';
  const titleFont = `600 ${20 * scale}px ${UI_FONT}`;
  const noteFont = `400 ${13 * scale}px ${UI_FONT}`;
  context.font = titleFont;
  const titleWidth = context.measureText(title).width;
  context.font = noteFont;
  const noteWidth = context.measureText(note).width;
  const plateWidth = Math.max(titleWidth, noteWidth) + 52 * scale;
  const x = width / 2;
  const top = height / 2 - 54 * scale;
  // a dark plate, so the text stays legible over place names and wind arrows
  context.fillStyle = 'rgba(7,11,18,.74)';
  context.beginPath();
  context.roundRect(x - plateWidth / 2, top, plateWidth, 76 * scale, 12 * scale);
  context.fill();
  context.textAlign = 'center';
  context.textBaseline = 'alphabetic';
  context.font = titleFont;
  context.fillStyle = 'rgba(233,238,247,.94)';
  context.fillText(title, x, top + 31 * scale);
  context.font = noteFont;
  context.fillStyle = 'rgba(160,174,196,.95)';
  context.fillText(note, x, top + 56 * scale);
  context.textAlign = 'left';
}

/** One frame of an export: the map as the user sees it, with the text drawn on it. */
function renderFrame(target, t) {
  const context = target.getContext('2d');
  const view = map.getView();
  // The picture has no panels, so it is centred on what they leave free on
  // screen, not on the window: that is the map the user was looking at.
  const free = freeArea();
  const centre = map.unproject(
    free.left + (map.width - free.left - free.right) / 2,
    free.top + (map.height - free.top - free.bottom) / 2,
  );
  const key = `${target.width}x${target.height}|${view.zoom.toFixed(3)}|${centre[0].toFixed(3)}|${centre[1].toFixed(3)}`;
  if (!exportScene || exportScene.key !== key) {
    exportScene = prepare(target.width, target.height, centre, view.zoom, 1);
    exportScene.key = key;
    exportScene.fieldCanvas = document.createElement('canvas');
    exportScene.fieldCanvas.width = target.width;
    exportScene.fieldCanvas.height = target.height;
    exportScene.fieldContext = exportScene.fieldCanvas.getContext('2d');
    exportScene.land = landFor(exportScene);
  }
  readValues(state.kind, t);
  const scale = Math.max(0.9, target.height / 720);
  map.paintBase(context, target.width, target.height, centre, view.zoom, 1);
  paintField(exportScene);
  context.drawImage(exportScene.fieldCanvas, 0, 0);
  const names = () => map.paintLabels(context, exportScene.project, view.zoom, [exportScene.west, exportScene.south, exportScene.east, exportScene.north]);
  if (view.zoom >= NAMES_ABOVE_DOTS) names();
  const date = new Date(model.hours[clampIndex(t)]);
  const kindText = `${KINDS[state.kind].label}  ${KINDS[state.kind].unit}`;
  const plates = target.width < 700 ? [] : platesOnCanvas(context, target.width, target.height, scale, 22, date, kindText);
  drawWindStreaks(context, exportScene, t, scale);
  drawPoints(context, exportScene, scale, false);
  if (view.zoom < NAMES_ABOVE_DOTS) names();
  if (plates.length) {
    drawPlates(context, plates, scale);
    drawHud(context, target.width, target.height, t, scale, 22);
  }
  drawEmptyNotice(context, target.width, target.height, scale);
}

// -- animation loop -------------------------------------------------------

const scrub = $('#scrub');
let lastFrame = performance.now();
let lastDraw = 0;
let frameRequest = 0;
let frameWatchdog = 0;

function updateReadout() {
  const last = Math.max(1, model.hours.length - 1);
  if (!state.scrubbing && Math.abs(Number(scrub.value) - state.t) > 0.02) scrub.value = String(state.t);
  scrub.style.setProperty('--fill', `${Math.min(100, (state.t / last) * 100)}%`);
  const date = new Date(model.hours[clampIndex(state.t)]);
  setText('#readout-time', showClock(date));
  setText('#readout-date', calendar.format(date).replace(/\//g, '-'));
}

/** One step of the loop. `byTimer` is set when a timer had to step in because
 *  animation frames were not arriving, as happens in some embedded browsers. */
function frame(now, byTimer) {
  clearTimeout(frameWatchdog);
  // come what may, the next step is asked for: one bad frame must not stop the page
  frameRequest = requestAnimationFrame(frame);
  try {
    step(now, byTimer);
  } catch (error) {
    reportError(error.message || String(error));
  }
  if (!document.hidden) {
    frameWatchdog = setTimeout(() => {
      cancelAnimationFrame(frameRequest);
      frame(performance.now(), true);
    }, 150);
  }
}

function step(now, byTimer) {
  if (!byTimer) document.body.classList.add('motion');
  const delta = Math.min(0.1, (now - lastFrame) / 1000);
  lastFrame = now;
  if (model && model.hours.length > 1) {
    const last = model.hours.length - 1;
    if (state.playing && !state.scrubbing && !exportController) {
      state.t += state.speed * delta;
      if (state.t > last) {
        if (state.loop) state.t = model.first;
        else {
          state.t = last;
          setPlaying(false);
        }
      }
      dirty = Math.max(dirty, TIME);
    }
    updateReadout();
  }
  // While a drag or a zoom is under way the layers are only moved and scaled;
  // they are drawn again when it settles.
  const still = map.settled && !map.gliding;
  if (dirty === VIEW) {
    dirty = NONE;
    lastDraw = now;
    const started = performance.now();
    renderView();
    stats.view = performance.now() - started;
  } else if (still && dirty === TIME && now - lastDraw >= FRAME_INTERVAL) {
    dirty = NONE;
    lastDraw = now;
    const started = performance.now();
    renderTime();
    stats.time = performance.now() - started;
  } else if (still && dirty === POINTS) {
    dirty = NONE;
    if (live) drawPoints(contexts.points, live, 1, true, true);
  }
  if (still) tickWind(now);
}

function setPlaying(playing) {
  state.playing = playing;
  $('#play').classList.toggle('paused', !playing);
  $('#play').setAttribute('aria-label', playing ? '暂停' : '播放');
}

// -- interface ------------------------------------------------------------

function segmented(selector, onPick) {
  const root = $(selector);
  root.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    for (const other of root.querySelectorAll('button')) other.classList.toggle('on', other === button);
    onPick(button.dataset);
  });
}

function renderLegend() {
  const kind = KINDS[state.kind];
  const colours = categoryColours(state.kind);
  $('#legend-title').textContent = `${kind.label} · ${kind.unit}`;
  const ramp = gradient(state.kind);
  $('#legend-bar').style.background = ramp;
  document.documentElement.style.setProperty('--ramp', ramp);
  $('#legend-rows').innerHTML = kind.categories
    .map(([name, range], i) => `<li><i style="background:${colours[i]}"></i>${name}<span>${range}</span></li>`)
    .join('');
}

function renderTicks() {
  const last = Math.max(1, model.hours.length - 1);
  const parts = [];
  let previous = '';
  for (let i = 0; i <= last; i++) {
    const date = new Date(model.hours[i]);
    if (date.getHours() !== 0 && i !== 0) continue;
    const day = showDay(date);
    if (day === previous) continue;
    previous = day;
    parts.push(`<span style="left:${(i / last) * 100}%">${date.getHours() === 0 ? day : ''}</span>`);
  }
  $('#ticks').innerHTML = parts.join('');
}

let mapPaneBottom = 0;  // 控制卡片在“设置”那一页时的底边：窄屏上图让给它，不管此刻显示的是哪一页

/** The part of the window the panels leave free, as paddings from its edges. */
function freeArea() {
  const wide = WIDE();
  if (!wide && !control.classList.contains('show-city')) mapPaneBottom = control.getBoundingClientRect().bottom + 12;
  const below = wide ? 40 : mapPaneBottom;
  return { left: wide ? 356 : 16, right: wide ? 60 : 16, top: below, bottom: wide ? 126 : 156 };
}

/** Fit the whole country into the part of the window the panels leave free. */
function fitHome() {
  map.fitBounds(HOME, freeArea());
  if (!WIDE()) {
    // 缩放按钮跟在控制面板下面，但不下探到图例上
    const column = 4 * 38 + 3 * 6;  // four buttons and the gaps between them
    const lowest = $('.legend').getBoundingClientRect().top - column - 8;
    const room = freeArea().top;  // where the control card ends
    // 矮屏上卡片展开以后，卡片和图例之间放不下这一列：先不给（收起卡片就有了），也不压在卡片上
    const folded = control.classList.contains('collapsed');
    $('.zoom').classList.toggle('unfit', !folded && lowest < room - 12);
    $('.zoom').style.top = `${Math.max(12, Math.min(room, lowest))}px`;
  }
  home = map.getView();
}

function showHome() {
  map.glideTo(home.center, home.zoom);
}

function setWide(wide) {
  // Narrow screens start with the panel folded; the map needs the room.
  control.classList.toggle('collapsed', !wide);
  controlToggle.setAttribute('aria-expanded', String(wide));
  controlToggle.setAttribute('aria-label', wide ? '收起设置' : '展开设置');
  if (wide) $('.zoom').style.top = '';
  wasWide = wide;
}

function toggleControl() {
  const folded = control.classList.toggle('collapsed');
  controlToggle.setAttribute('aria-expanded', String(!folded));
  controlToggle.setAttribute('aria-label', folded ? '展开设置' : '收起设置');
  fitHome();
  showHome();
}

let toastTimer = 0;
function toast(message, milliseconds = 5200) {
  const element = $('#toast');
  element.textContent = message;
  element.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { element.hidden = true; }, milliseconds);
}

function hideTooltip() {
  $('#tooltip').hidden = true;
  if (state.hover !== -1) {
    state.hover = -1;
    dirty = Math.max(dirty, POINTS);
  }
}

function showTooltip(index, x, y) {
  const place = model.places[index];
  const rows = TOOLTIP_ROWS.map(([key, label]) => {
    const value = valueAt(key, index, state.t);
    const missing = value !== value;
    return `<tr><td>${label}</td><td class="${missing ? 'missing' : ''}">${missing ? '尚未更新' : Math.round(value)}</td></tr>`;
  }).join('');
  const tip = $('#tooltip');
  tip.innerHTML = `<b>${escapeHtml(place.name)}</b><span class="where">${escapeHtml(place.parent_name || '')}</span><table>${rows}</table>`;
  tip.hidden = false;
  const box = tip.getBoundingClientRect();
  let left = x + 18;
  let top = y + 18;
  if (left + box.width > window.innerWidth - 12) left = x - box.width - 18;
  if (top + box.height > window.innerHeight - 12) top = y - box.height - 18;
  // 窄屏上指针两侧都放不下时，提示框会伸出屏幕：贴着屏幕边放
  left = Math.max(12, Math.min(left, window.innerWidth - box.width - 12));
  top = Math.max(12, Math.min(top, window.innerHeight - box.height - 12));
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}

// -- status of the collector ---------------------------------------------

async function pollStatus() {
  const text = $('#status-text');
  try {
    const status = await getJson(HOSTED ? file('data/status.json', true) : '/api/status');
    const jobs = status.collector.jobs;
    const backfill = jobs.backfill;
    const reading = backfill && backfill.state === 'running';
    const working = reading || Object.values(jobs).some((job) => job.state === 'running');
    const failed = Object.values(jobs).find((job) => job.state === 'error');

    const latest = status.latest_hour ? new Date(status.latest_hour) : null;
    const notes = [];
    if (status.history && status.history.newest) {
      notes.push(`历史已读到 ${showDay(new Date(status.history.newest))} ${showClock(new Date(status.history.newest))}`);
    }
    if (status.missing_hours) notes.push(`另有 ${status.missing_hours} 小时待补，来源方的历史到达后自动补齐`);
    text.textContent = !latest ? '还没有数据，采集器正在工作' : `数据截至 ${showDay(latest)} ${showClock(latest)}` + (HOSTED ? '（明细保留最近 5 天）' : '');
    text.title = notes.join('；');
    $('#status-dot').className = `dot ${failed ? 'bad' : working ? '' : 'ok'}`;
    $('#job').hidden = !reading;
    if (reading) {
      $('#job-bar').style.width = `${(backfill.done / Math.max(1, backfill.total)) * 100}%`;
      $('#job-text').textContent = `读取历史 ${backfill.done} / ${backfill.total}`;
    }
    $('#backfill-now').disabled = Boolean(reading);
    if (failed && failed.message !== shownError) {
      shownError = failed.message;
      toast(`采集遇到问题：${failed.message}`, 8000);
    }

    // pick up new hours and new places while the collector is working
    const atEnd = model && state.t >= model.hours.length - 1 - 0.01;
    const changed = knownHour !== null && (status.latest_hour !== knownHour || status.field_points !== knownField);
    knownField = status.field_points;
    knownHour = status.latest_hour;
    const growing = reading && Date.now() - reloadedAt > 60000;
    if (model && model.hours.length && (changed || growing)) {
      reloadedAt = Date.now();
      await loadWindow();
      if (atEnd) state.t = Math.max(0, model.hours.length - 1);
      dirty = VIEW;
    }
    // 城市排名的数据包跟着页面走：托管站每一轮都会重写它（今天还没过完的日均值每小时在变）
    const rerun = Boolean(status.now) && status.now !== knownRun;
    knownRun = status.now || knownRun;
    if (cityPanel.bundle && (rerun || changed)) loadCityBundle(true);
  } catch {
    text.textContent = HOSTED ? '读取数据失败' : '数据服务未连接';
    $('#status-dot').className = 'dot bad';
  }
}

// -- export ---------------------------------------------------------------

const toLocalInput = (date) => `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:00`;

/** What the two export dropdowns hold: every hour that is loaded. */
function fillExportHours() {
  const weekday = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  const options = model.hours
    .map((hour, index) => {
      const date = new Date(hour);
      return `<option value="${index}">${showDay(date)} ${showClock(date)} ${weekday[date.getDay()]}</option>`;
    })
    .join('');
  $('#export-from').innerHTML = options;
  $('#export-to').innerHTML = options;
}

/** 手动改过开始/结束之后，让时长下拉跟上：匹配预设就选它，否则选“自定义”。 */
function syncExportDuration() {
  const select = $('#export-duration');
  const hours = Number($('#export-to').value) - Number($('#export-from').value);
  for (const option of select.options) {
    if (option.value !== 'custom' && Number(option.value) === hours) {
      select.value = option.value;
      return;
    }
  }
  select.value = 'custom';
}

/** 每小时用几帧：由视频时长、帧率和所选时段自动算出。 */
function exportRate() {
  const hours = Math.max(1, Number($('#export-to').value) - Number($('#export-from').value));
  return Math.max(0.05, (exportLength * Number($('#export-fps').value)) / hours);
}

/** 改动导出时刻时，地图停到那一刻：选择的人能看见自己选的起止画面。 */
function followExportTime(index) {
  setPlaying(false);
  state.t = clampIndex(index);
  updateReadout();
  dirty = Math.max(dirty, TIME);
}

function exportRange() {
  const from = Number($('#export-from').value);
  const to = Number($('#export-to').value);
  return Number.isFinite(from) && Number.isFinite(to) && to > from ? [from, to] : null;
}

function fillFps() {
  const select = $('#export-fps');
  const current = select.value;  // 这个格式也有这一档就留着
  select.innerHTML = FPS_OPTIONS[exportFormat]
    .map((fps, i) => `<option value="${fps}"${i === 0 ? ' selected' : ''}>${fps} 帧/秒</option>`)
    .join('');
  if ([...select.options].some((option) => option.value === current)) select.value = current;
}

/** Hours of a range that hardly any place was read for. */
function emptyHours(from, to) {
  const read = model.measured[state.kind] || model.measured[state.kind === 'aqi_us' ? 'pm25' : state.kind];
  const count = model.places.length;
  if (!read) return 0;
  let empty = 0;
  for (let i = from; i <= to; i++) {
    let known = 0;
    for (let j = i * count; j < (i + 1) * count; j++) known += read[j];
    if (known < count * 0.3) empty++;
  }
  return empty;
}

function updateExportSummary() {
  const range = exportRange();
  if (!range) {
    $('#export-summary').textContent = '请选择一个至少跨两个小时的时段。';
    $('#export-start').disabled = true;
    return;
  }
  const [width, height] = $('#export-size').value.split('x').map(Number);
  const fps = Number($('#export-fps').value);
  const frames = Math.max(2, Math.round((range[1] - range[0]) * exportRate()) + 1);
  const empty = emptyHours(...range);
  let warning = empty ? `注意：其中 ${empty} 小时还没有数据，画面会标注“没有实测数据”。` : '';
  if (exportFormat === 'gif') {
    const estimate = (frames * width * height * 0.15) / 1048576;
    if (estimate > 9.5) warning += ` GIF 估计约 ${estimate.toFixed(1)} MB，超过小红书的 10 MB：缩短时段、降低分辨率或帧率，或改用 MP4。`;
    else if (frames / fps > 10) warning += ' 小红书的动图建议 10 秒以内，可缩短时段。';
  }
  $('#export-summary').textContent = `共 ${frames} 帧（每小时 ${exportRate().toFixed(1)} 帧），约 ${(frames / fps).toFixed(0)} 秒，${width} × ${height}。${warning}`;
  $('#export-start').disabled = false;
}

/** Read the hours of the chosen window again and put the timeline on them,
 *  keeping the hour on screen where it was. */
async function loadWindow() {
  const shown = model && model.hours.length ? model.hours[clampIndex(state.t)] : null;
  await load();
  scrub.max = String(Math.max(0, model.hours.length - 1));
  renderTicks();
  const index = shown ? model.hours.indexOf(shown) : -1;
  state.t = index >= 0 ? index : clamp(state.t, 0, model.hours.length - 1);
  updateReadout();
  dirty = VIEW;
}

let exportHoursInit = false;  // 第一次打开导出面板时才填默认时刻

function closeExport() {
  if ($('#export').classList.contains('open')) exportController?.abort();
  $('#export').classList.remove('open');
  $('#export').setAttribute('aria-hidden', 'true');
}

function openExport() {
  const last = model.hours.length - 1;
  if (last < 1) {
    toast('还没有足够的数据可以导出');
    return;
  }
  setCityPanel(false);
  $('#export-days').value = String(state.days);
  const from = $('#export-from');
  const to = $('#export-to');
  const kept = exportHoursInit ? exportRange() : null;  // 上次选的时段还留着，关掉再打开不用重选
  fillExportHours();
  if (kept) {
    from.value = String(Math.min(kept[0], last));
    to.value = String(Math.min(kept[1], last));
  } else {
    from.value = String(Math.max(0, last - 72));  // 第一次打开：最近三天到最新
    to.value = String(last);
  }
  exportHoursInit = true;
  syncExportDuration();
  fillFps();
  updateExportSummary();
  $('#export').classList.add('open');
  $('#export').setAttribute('aria-hidden', 'false');
}

/** A size as people read it: megabytes, or kilobytes under one megabyte. */
const fileSize = (bytes) => (bytes >= 1048576 ? `${(bytes / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`);

function setExportBusy(busy) {
  $('#export-start').hidden = busy;
  $('#export-abort').hidden = !busy;
  $('#export-progress').hidden = !busy;
  $('#export-result').hidden = busy;  // a new export clears the last result; finishing keeps it
  for (const id of ['export-from', 'export-to', 'export-size', 'export-fps', 'export-length', 'export-days', 'export-live']) $(`#${id}`).disabled = busy;
  for (const button of $('#export-format').querySelectorAll('button')) button.disabled = busy;
}

async function startExport() {
  const range = exportRange();
  if (!range) return;
  const [width, height] = $('#export-size').value.split('x').map(Number);
  setExportBusy(true);
  $('#export-progress i').style.width = '0%';
  exportController = new AbortController();
  const wasPlaying = state.playing;
  setPlaying(false);  // the drawing of the frames has the page to itself
  try {
    if (HOSTED) {  // no service to encode: the browser records what it draws
      const recordingStarted = performance.now();
      const recorded = await recordAnimation({
        renderFrame,
        from: range[0],
        to: range[1],
        framesPerHour: exportRate(),
        width,
        height,
        fps: Number($('#export-fps').value),
        format: exportFormat,
        signal: exportController.signal,
        onProgress: (percent) => {
          $('#export-progress i').style.width = `${percent}%`;
          $('#export-progress span').textContent = `${exportFormat === 'gif' ? '正在生成 GIF' : '正在录制'} ${percent}%（请让这个标签页留在前台）`;
        },
      });
      const url = URL.createObjectURL(recorded.blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `dusttrack-${toLocalInput(new Date(model.hours[range[0]])).replace(/[-T:]/g, '')}-${toLocalInput(new Date(model.hours[range[1]])).slice(11, 13)}时.${recorded.extension}`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      stats.recording = { bytes: recorded.blob.size, mime: recorded.mime, frames: recorded.frames, seconds: Math.round(performance.now() - recordingStarted) / 1000 };
      $('#export-result').textContent = `已录制成 ${recorded.extension.toUpperCase()}，${fileSize(recorded.blob.size)}，共 ${recorded.frames} 帧，已开始下载。`;
      $('#export-result').hidden = false;
      return;
    }
    const result = await exportAnimation({
      renderFrame,
      from: range[0],
      to: range[1],
      framesPerHour: exportRate(),
      width,
      height,
      fps: Number($('#export-fps').value),
      format: exportFormat,
      signal: exportController.signal,
      onProgress: (percent) => {
        $('#export-progress i').style.width = `${percent}%`;
        $('#export-progress span').textContent = percent < 94 ? `正在绘制并上传画面 ${percent}%` : '正在编码';
      },
    });
    const link = document.createElement('a');
    link.href = result.url;
    link.download = '';
    document.body.appendChild(link);
    link.click();
    link.remove();
    $('#export-result').innerHTML = `已生成 ${(result.bytes / 1048576).toFixed(1)} MB，共 ${result.frames} 帧，已开始下载。<a href="${result.url}">重新下载</a>`;
    $('#export-result').hidden = false;
  } catch (error) {
    if (error.name !== 'AbortError') toast(`导出失败：${error.message}`, 8000);
  } finally {
    exportController = null;
    setExportBusy(false);
    $('#export-progress').hidden = true;
    if (wasPlaying) setPlaying(true);
  }
}

// -- 城市排名 ----------------------------------------------------------------
// 某一天的日均值，或者过去一段日子（截至昨天）的日均值再平均；点一个城市，展开它每天的柱状图。

const cityPanel = { bundle: null, metric: 'aqi_us', order: 'worst', loading: false, error: '', expanded: null, reveal: null, followNewest: true };
const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
const CITY_UNITS = { aqi_us: 'AQI', aqi_cn: 'AQI', pm25: 'μg/m³', pm10: 'μg/m³' };
/** 过去多长的一段（天数，名字照大家的说法）：一段的日子截至昨天，今天还没过完，不进平均。 */
const PERIODS = [[7, '最近一周'], [30, '过去一个月'], [90, '过去三个月'], [182, '过去半年'], [365, '过去一年']];
const PERIOD_MIN_SHARE = 0.8;  // 一段日子里至少这么多的天有日均值，城市才列入这一段的排名
const CHART_DAYS = 30;  // 看某一天时，柱状图画的窗口：那天前后各半个月

/** 北京时间的今天和昨天，写成数据包里的日期数（20261219）。 */
function beijingDays() {
  const dayNumber = (moment) => moment.getUTCFullYear() * 10000 + (moment.getUTCMonth() + 1) * 100 + moment.getUTCDate();
  const shifted = Date.now() + 8 * 3600 * 1000;
  return { today: dayNumber(new Date(shifted)), yesterday: dayNumber(new Date(shifted - 24 * 3600 * 1000)) };
}

/** 数据包里的日期数（20261219）与“从 1970 年起第几天”互化：日期的加减用后者。 */
const dayNumberOf = (day) => Math.round(Date.UTC(Math.floor(day / 10000), (Math.floor(day / 100) % 100) - 1, day % 100) / 86400000);
const dayFromNumber = (number) => {
  const date = new Date(number * 86400000);
  return date.getUTCFullYear() * 10000 + (date.getUTCMonth() + 1) * 100 + date.getUTCDate();
};
const shortDay = (day) => `${String(day).slice(4, 6)}-${String(day).slice(6, 8)}`;
/** From one date to another, every calendar day between them: 柱状图按日历连续排，没有记录的那天留空。 */
function calendarSpan(first, last) {
  const days = [];
  for (let number = dayNumberOf(first); number <= dayNumberOf(last); number += 1) days.push(dayFromNumber(number));
  return days;
}

/** A day of the bundle as people read it: 12-19 今天（未完）、12-18 昨天、12-17 周四. */
function cityDayLabel(day) {
  const text = String(day);
  const date = new Date(Date.UTC(Number(text.slice(0, 4)), Number(text.slice(4, 6)) - 1, Number(text.slice(6, 8))));
  const { today, yesterday } = beijingDays();
  const shown = day === today ? '今天' : day === yesterday ? '昨天' : WEEKDAYS[date.getUTCDay()];
  const year = date.getUTCFullYear() === Math.floor(today / 10000) ? '' : `${text.slice(0, 4)}-`;  // 跨年才写年份
  return `${year}${text.slice(4, 6)}-${text.slice(6, 8)} ${shown}${day === today ? '（未完）' : ''}`;
}

/** 城市的分级小圆点颜色（美标/国标各自分级）。 */
function cityChip(kind, value) {
  const index = Math.round(toIndex(kind, value));
  return colourAtIndex(kind, index);
}

function cityValue(day, series, cityId) {
  const row = (cityPanel.bundle.data[day] || {})[cityId];
  const value = row ? row[series] : null;
  return value === undefined ? null : value;
}

/** 这一页看的是哪几天：某一天，或者截至昨天的过去一段。previous 是用来比的前一天或前一段，
 *  chart 是点开城市时柱状图画的那些天。 */
function cityWindow() {
  const days = cityPanel.bundle.days;
  const choice = $('#city-when').value;
  const period = PERIODS.find(([size]) => `p${size}` === choice);
  if (!period) {
    const day = Number(choice || days[days.length - 1]);
    const centre = dayNumberOf(day);
    const first = dayNumberOf(days[0]);
    const last = dayNumberOf(days[days.length - 1]);
    // 柱状图：选中的那天前后各半个月，凑满 30 天；靠头靠尾的时候整个窗口往里挪，不画没有记录的日子
    const start = Math.min(Math.max(centre - CHART_DAYS / 2, first), Math.max(first, last - (CHART_DAYS - 1)));
    return { day, days: [day], previous: [dayFromNumber(centre - 1)], chart: calendarSpan(dayFromNumber(start), dayFromNumber(Math.min(start + CHART_DAYS - 1, last))) };
  }
  const [size] = period;
  const complete = days.filter((d) => d < beijingDays().today);  // 今天还没过完
  const end = complete.length ? dayNumberOf(complete[complete.length - 1]) : null;
  const between = (from, to) => complete.filter((d) => {
    const number = dayNumberOf(d);
    return number > from && number <= to;
  });
  const current = end === null ? [] : between(end - size, end);
  // 柱状图从这一段里最早有记录的那天画到最后一天（按日历连续）：“过去一年”还只有几十天时，就画这几十天
  const chart = current.length ? calendarSpan(current[0], current[current.length - 1]) : [];
  return { days: current, previous: end === null ? [] : between(end - 2 * size, end - size), chart };
}

/** Every city that has what it takes for these days, sorted the way asked. */
function cityRows(window) {
  const series = cityPanel.bundle.series.indexOf(cityPanel.metric);
  const meanOver = (days, cityId) => {
    let sum = 0;
    let count = 0;
    for (const day of days) {
      const value = cityValue(day, series, cityId);
      if (value !== null) {
        sum += value;
        count += 1;
      }
    }
    return count ? { mean: sum / count, count } : null;
  };
  const single = window.days.length === 1;
  const rows = [];
  for (const city of cityPanel.bundle.cities) {
    if (single) {
      const value = cityValue(window.days[0], series, city.id);
      if (value === null) continue;
      const before = cityValue(window.previous[0], series, city.id);
      rows.push({ city, day: window.days[0], value, delta: before === null ? null : value - before });
      continue;
    }
    const now = meanOver(window.days, city.id);
    if (!now || now.count < Math.ceil(window.days.length * PERIOD_MIN_SHARE)) continue;
    const before = meanOver(window.previous, city.id);
    const comparable = window.previous.length && before && before.count >= Math.ceil(window.previous.length / 2);
    rows.push({ city, value: now.mean, delta: comparable ? now.mean - before.mean : null });
  }
  rows.sort((a, b) => (cityPanel.order === 'worst' ? b.value - a.value : a.value - b.value));
  return rows;
}

function cityChange(delta, decimals) {
  if (delta === null) return '<span class="delta same" title="没有可比的前一天或前一段">—</span>';
  if (Math.abs(delta) < (decimals ? 0.05 : 0.5)) return '<span class="delta same">持平</span>';
  return `<span class="delta ${delta > 0 ? 'up' : 'down'}" title="${delta > 0 ? '比前一天（段）差' : '比前一天（段）好'}">${delta > 0 ? '+' : '−'}${Math.abs(delta).toFixed(decimals)}</span>`;
}

/** A ceiling a bit above the highest bar, at a number people read: 50, 80, 100, 150, 200 … */
function niceCeiling(value) {
  const power = 10 ** Math.floor(Math.log10(Math.max(value, 1)));
  return [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((step) => step * power >= value) * power;
}

/** 一个城市点开后的柱状图：每天一根，颜色就是分级颜色。看某一天时，点一根柱子就跳到那一天。 */
function cityChart(row, days, single) {
  const kind = cityPanel.metric;
  const decimals = kind.startsWith('pm') ? 1 : 0;
  const series = cityPanel.bundle.series.indexOf(kind);
  const values = days.map((day) => ({ day, value: cityValue(day, series, row.city.id) }));
  const known = values.filter((entry) => entry.value !== null);
  const name = escapeHtml(row.city.name) + (row.city.province ? ` · ${escapeHtml(row.city.province)}` : '');
  if (!known.length) {
    return `<li class="detail"><p class="detail-head"><b>${name}</b><span>这些天没有日均值。</span></p></li>`;
  }
  const top = known.reduce((a, b) => (b.value > a.value ? b : a));
  const low = known.reduce((a, b) => (b.value < a.value ? b : a));
  const ceiling = niceCeiling(top.value);
  const bars = values.map((entry, index) => {
    if (entry.value === null) return '';
    const height = (entry.value / ceiling) * 100;
    const picked = single && entry.day === row.day ? `<rect class="picked" x="${index}" y="0" width="1" height="100"/>` : '';  // 选中的那一天的整列
    return `${picked}<rect x="${(index + 0.18).toFixed(2)}" y="${(100 - height).toFixed(2)}" width="0.64" height="${height.toFixed(2)}" fill="${cityChip(kind, entry.value)}"${single ? ` data-day="${entry.day}"` : ''}><title>${cityDayLabel(entry.day)}：${entry.value.toFixed(decimals)} ${CITY_UNITS[kind]}</title></rect>`;
  }).join('');
  const marks = [...new Set([days[0], days[Math.floor((days.length - 1) / 2)], days[days.length - 1]])];
  const first = shortDay(days[0]);
  const last = shortDay(days[days.length - 1]);
  // 看某一天时图画的是那天前后的 30 天（选中的那天是一列灰色）；看一段时图画的就是这一段
  const scope = `${first} ~ ${last} 这 ${days.length} 天里`;
  return `<li class="detail">
    <p class="detail-head">
      <span class="who"><b>${name}</b>　${single ? '日均' : '均值'} ${row.value.toFixed(decimals)}</span>
      <span class="span">最高 ${top.value.toFixed(decimals)}（${shortDay(top.day)}）· 最低 ${low.value.toFixed(decimals)}（${shortDay(low.day)}）</span>
      <span class="span">${scope} ${known.length} 天有日均值</span>
    </p>
    <div class="detail-chart"><svg viewBox="0 0 ${days.length} 100" preserveAspectRatio="none" role="img" aria-label="${name}每天的${CITY_UNITS[kind]}">${bars}</svg></div>
    <div class="chart-axis">${marks.map((day) => `<span>${shortDay(day)}</span>`).join('')}</div>
  </li>`;
}

/** 点开的图要让人看全。列表矮得放不下“一行加一张图”时（桌面的小卡片、矮手机），把这一行
 *  顶到最上面，再把柱状图压矮到放得下为止（最矮 44px）。mode：'top' 是在图上换了日子，这一行
 *  留在最上面；'nearest' 是刚点开，能不挪就不挪；null 是换了时段或指标，只把看得见的那张图压矮。 */
function settleDetail(list, mode) {
  const row = list.querySelector('li.open');
  const detail = list.querySelector('.detail');
  if (!row || !detail) return;
  const top = () => list.getBoundingClientRect().top;
  const bottom = () => list.getBoundingClientRect().bottom - (parseFloat(getComputedStyle(list).paddingBottom) || 0);
  if (mode === 'top') list.scrollTop += row.getBoundingClientRect().top - top();
  else if (mode === 'nearest') {
    const rowTop = row.getBoundingClientRect().top;
    const detailBottom = detail.getBoundingClientRect().bottom;
    if (detailBottom - rowTop > bottom() - top()) list.scrollTop += rowTop - top();
    else if (detailBottom > bottom()) list.scrollTop += detailBottom - bottom();
    else if (rowTop < top()) list.scrollTop += rowTop - top();
  }
  const chart = detail.querySelector('.detail-chart');
  const over = detail.getBoundingClientRect().bottom - bottom();
  if (chart && over > 0 && row.getBoundingClientRect().top >= top() - 1) {
    chart.style.height = `${Math.max(44, chart.getBoundingClientRect().height - over)}px`;
  }
}

function renderCityList(toTop = false) {
  const list = $('#city-list');
  const kind = cityPanel.metric;
  const decimals = kind.startsWith('pm') ? 1 : 0;
  if (cityPanel.loading) {
    list.innerHTML = '<li class="caption">正在读取城市日均…</li>';
    return;
  }
  const bundle = cityPanel.bundle;
  if (cityPanel.error) {
    list.innerHTML = `<li class="caption">城市日均没能读取：${escapeHtml(cityPanel.error)}。稍后再打开试试。</li>`;
    return;
  }
  if (!bundle || !bundle.days.length) {
    list.innerHTML = '<li class="caption">还没有城市日均数据：采集开始满一天后，这里才会有第一天的均值。</li>';
    return;
  }
  const window = cityWindow();
  const single = window.days.length === 1;
  const kept = list.scrollTop;
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.city : null;
  let caption = '';
  $('#city-value-head').textContent = `${single ? '日均' : '均值'} ${CITY_UNITS[kind]}`;
  $('#city-delta-head').textContent = single ? '较前一日' : '较上期';
  if (!single) {
    const [size] = PERIODS.find(([days]) => `p${days}` === $('#city-when').value);
    if (window.days.length) {
      const first = window.days[0];
      const last = window.days[window.days.length - 1];
      const counted = dayNumberOf(last) - dayNumberOf(first) + 1;  // 头尾两个日子之间一共有几天
      caption = `<li class="caption">${shortDay(first)} ~ ${shortDay(last)}，${counted} 天里 ${window.days.length} 天有日均值，取这些天的平均${counted < size ? `；记录还不满 ${size} 天，这只是有记录的这些天的平均` : ''}。</li>`;
    } else {
      caption = '<li class="caption">这一段还没有过完的一天，暂时没有平均。</li>';
    }
  }
  const rows = cityRows(window);
  if (!rows.length) {
    list.innerHTML = caption + '<li class="caption">这些天还没有哪个城市有日均值。</li>';
    return;
  }
  // 有的日子来源方只剩几个城市的历史（比如 11-08）：说在前面，免得把残缺的几天当成完整的排名
  if (single && rows.length < bundle.cities.length * 0.2) {
    caption = `<li class="caption">这一天只有 ${rows.length} 个城市有日均值（来源方这一天的历史不全），下面的名次只在这几个城市之间成立。</li>`;
  }
  list.innerHTML = caption + rows.map((row, index) => {
    const open = cityPanel.expanded === row.city.id;
    const place = escapeHtml(row.city.name) + (row.city.province ? ` · ${escapeHtml(row.city.province)}` : '');
    const detail = open ? cityChart(row, window.chart, single) : '';
    return `<li class="city-row${open ? ' open' : ''}${index < 3 ? ' top' : ''}" data-city="${row.city.id}" tabindex="0" role="button" aria-expanded="${open}" title="${place}">
      <span class="rank">${index + 1}</span>
      <span class="name">${escapeHtml(row.city.name)}${row.city.province ? `<span class="province">${escapeHtml(row.city.province)}</span>` : ''}</span>
      <span class="value"><i class="chip" style="background:${cityChip(kind, row.value)}"></i>${row.value.toFixed(decimals)}</span>
      ${cityChange(row.delta, decimals)}
      <span class="more" aria-hidden="true">›</span>
    </li>${detail}`;
  }).join('');
  list.scrollTop = toTop ? 0 : kept;  // 换了时段或指标是从头看；只是点开一行时留在原地
  settleDetail(list, cityPanel.reveal);
  cityPanel.reveal = null;
  if (focused) list.querySelector(`li[data-city="${focused}"]`)?.focus({ preventScroll: true });
}

/** 排名的数据包。第一次读时列表写“正在读取”；之后每次页面换了新一小时的数据，``refresh``
 *  再读一遍：选着的时段和指标不动，停在最新那一天的就跟着挪到新的最新一天。 */
async function loadCityBundle(refresh = false) {
  const previous = refresh ? cityPanel.bundle : null;
  const kept = previous ? $('#city-when').value : null;
  if (!previous) {
    cityPanel.loading = true;
    renderCityList();
  }
  cityPanel.error = '';
  try {
    const bundle = await getJsonMaybeGz(HOSTED ? file('data/city_daily.json.gz', refresh) : '/api/city_daily');
    cityPanel.bundle = bundle;
    // 时间：先列过去的一段，再列每一天（新的在前）
    $('#city-when').innerHTML =
      `<optgroup label="过去一段时间">${PERIODS.map(([size, name]) => `<option value="p${size}">${name}</option>`).join('')}</optgroup>` +
      `<optgroup label="某一天">${bundle.days.slice().reverse().map((day) => `<option value="${day}">${cityDayLabel(day)}</option>`).join('')}</optgroup>`;
    if (!refresh && bundle.series.includes($('#city-metric').value)) cityPanel.metric = $('#city-metric').value;  // 默认跟着地图上的指标
    const newest = String(bundle.days[bundle.days.length - 1] || '');
    const stillThere = kept !== null && [...$('#city-when').options].some((option) => option.value === kept);
    $('#city-when').value = stillThere && !cityPanel.followNewest ? kept : newest;
  } catch (error) {
    if (!previous) {  // 已有的数据照旧显示，等下一次页面更新时再试
      cityPanel.bundle = null;
      cityPanel.error = error.message;
    }
  } finally {
    cityPanel.loading = false;
    renderCityList(true);
  }
}

/** 选着的是不是最新那一天：是的话，新的一天到了就跟着挪过去。 */
function noteCityWhen() {
  const newest = cityPanel.bundle ? cityPanel.bundle.days[cityPanel.bundle.days.length - 1] : null;
  cityPanel.followNewest = newest !== null && $('#city-when').value === String(newest);
}

/** 城市排名是控制卡片的第二页：同一张卡片长高，占满卡片和时间轴之间的整列。 */
function setCityPanel(open) {
  if (open) {
    closeExport();
    if (!cityPanel.bundle && !cityPanel.loading) loadCityBundle();
    else if (cityPanel.error) loadCityBundle();
  } else {
    $('#city-note').hidden = true;  // 下次打开时说明是收起的
    $('#city-note-toggle').classList.remove('on');
    $('#city-note-toggle').setAttribute('aria-expanded', 'false');
  }
  control.classList.toggle('show-city', open);
  $('#pane-city').hidden = !open;
  $('#pane-map').hidden = open;
  for (const button of $('#tabs').querySelectorAll('button')) {
    const on = (button.dataset.tab === 'city') === open;
    button.classList.toggle('on', on);
    button.setAttribute('aria-selected', String(on));
  }
  document.body.classList.toggle('city-open', open);
}

// ── wiring ---------------------------------------------------------------

async function setKind(kind) {
  state.kind = kind;
  renderLegend();
  dirty = VIEW;  // the legend colours of the stations and of the field
  try {
    await ensureKinds([kind]);
    dirty = VIEW;
  } catch (error) {
    toast(`读取失败：${error.message}`, 8000);
  }
}

function bindInterface() {
  segmented('#kind', (data) => { setKind(data.kind); });
  segmented('#wind', (data) => {
    state.wind = data.wind;
    dirty = Math.max(dirty, TIME);
  });
  segmented('#speed', (data) => { state.speed = Number(data.speed); });
  segmented('#export-format', (data) => {
    exportFormat = data.format;
    fillFps();
    updateExportSummary();
  });

  $('#toggle-field').addEventListener('click', (event) => {
    state.field = !state.field;
    event.currentTarget.classList.toggle('on', state.field);
    event.currentTarget.setAttribute('aria-pressed', String(state.field));
    dirty = Math.max(dirty, TIME);
  });
  $('#play').addEventListener('click', () => setPlaying(!state.playing));

  scrub.addEventListener('pointerdown', () => { state.scrubbing = true; });
  window.addEventListener('pointerup', () => { state.scrubbing = false; });
  scrub.addEventListener('input', () => {
    state.t = Number(scrub.value);
    updateReadout();
    dirty = Math.max(dirty, TIME);
  });

  const step = (factor) => {
    const target = map.targetFor(map.zoom + Math.log2(factor), map.width / 2, map.height / 2);
    map.glideTo(target.center, target.zoom);
  };
  $('#theme-toggle').addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'day' ? 'night' : 'day';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('dusttrack-theme', next); } catch {}
    document.getElementById('icon-moon').style.display = next === 'day' ? 'none' : '';
    document.getElementById('icon-sun').style.display = next === 'day' ? '' : 'none';
    dirty = Math.max(dirty, VIEW);
  });
  $('#zoom-in').addEventListener('click', () => step(2));
  $('#zoom-out').addEventListener('click', () => step(0.5));
  $('#zoom-home').addEventListener('click', showHome);
  controlToggle.addEventListener('click', toggleControl);
  window.addEventListener('resize', () => {
    map.resize();
    if (WIDE() !== wasWide) {
      setWide(WIDE());
      if (model && model.hours.length) fitHome();
    }
  });

  layers.addEventListener('pointermove', (event) => {
    if (!model || event.buttons || !map.settled) {
      hideTooltip();
      return;
    }
    let best = -1;
    let bestDistance = 18 * 18;
    for (let i = 0; i < model.places.length; i++) {
      const [px, py] = map.project(model.places[i].lon, model.places[i].lat);
      const distance = (px - event.clientX) ** 2 + (py - event.clientY) ** 2;
      if (distance < bestDistance) {
        bestDistance = distance;
        best = i;
      }
    }
    if (best !== state.hover) {
      state.hover = best;
      dirty = Math.max(dirty, POINTS);
    }
    if (best < 0) hideTooltip();
    else showTooltip(best, event.clientX, event.clientY);
  });
  layers.addEventListener('pointerleave', hideTooltip);

  document.addEventListener('keydown', (event) => {
    if (event.target.matches('input, select, textarea') || !model) return;
    if (event.code === 'Escape') {
      setCityPanel(false);
      closeExport();
    } else if (event.code === 'Space') {
      event.preventDefault();
      setPlaying(!state.playing);
    } else if (event.code === 'ArrowLeft' || event.code === 'ArrowRight') {
      setPlaying(false);
      state.t = clampIndex(Math.round(state.t) + (event.code === 'ArrowLeft' ? -1 : 1));
      updateReadout();
      dirty = Math.max(dirty, TIME);
    }
  });

  if (HOSTED) {  // nothing runs behind the page that could be asked to collect
    $('.actions').hidden = true;
    state.days = HOSTED.days;  // all there is, and it is loaded
    $('#export-days').closest('.field').hidden = true;
    $('#status-text').textContent = '正在加载数据';
    $('#export .hint').textContent += ' 视频时长和帧率只决定播放快慢与长短，清晰度由“画面比例与大小”决定。';
  }
  for (const [id, url, started] of HOSTED ? [] : [
    ['collect-now', '/api/collect/snapshot', '已开始采集最新读数'],
    ['backfill-now', '/api/collect/backfill', '已开始读取还没读到的历史'],
  ]) {
    $(`#${id}`).addEventListener('click', async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const response = await fetch(url, { method: 'POST' });
        const body = await response.json();
        toast(body.started ? started : '这一步正在进行中，稍等片刻');
      } catch {
        toast('数据服务未连接');
      } finally {
        button.disabled = false;
        await pollStatus();
      }
    });
  }

  $('#export-open').addEventListener('click', openExport);
  $('#tabs').addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (button) setCityPanel(button.dataset.tab === 'city');
  });

  // 访问次数：只在托管版上读不蒜子的计数脚本（它把数字填进设置页的那一行）。
  // Chrome 有时把它当脚本要来的回答拦掉（Opaque Response Blocking），没等到数字就再问一次；
  // 还没有（被拦截或服务不可用）就不留这一行
  if (HOSTED) {
    const counted = () => /\d/.test($('#busuanzi_value_site_pv').textContent);
    const ask = () => {
      const counter = document.createElement('script');
      counter.async = true;
      counter.src = 'https://busuanzi.ibruce.info/busuanzi/2.3/busuanzi.pure.mini.js';
      document.head.append(counter);
    };
    ask();
    setTimeout(() => { if (!counted()) ask(); }, 4000);
    setTimeout(() => { if (!counted()) $('#busuanzi_container_site_pv').hidden = true; }, 8000);
  } else {
    $('#busuanzi_container_site_pv').hidden = true;
    $('#stats-note').hidden = true;  // 本地版也没有 Google 代码（它只写在托管版的页面里）
  }
  $('#city-note-toggle').addEventListener('click', (event) => {
    const open = $('#city-note').hidden;
    $('#city-note').hidden = !open;
    event.currentTarget.setAttribute('aria-expanded', String(open));
    event.currentTarget.classList.toggle('on', open);
  });
  $('#city-metric').addEventListener('change', (event) => {
    cityPanel.metric = event.currentTarget.value;
    renderCityList(true);
  });
  $('#city-when').addEventListener('change', () => {
    noteCityWhen();
    renderCityList(true);
  });
  // 点一行城市：展开/收起它的柱状图；看某一天时点柱子，跳到那一天
  $('#city-list').addEventListener('click', (event) => {
    const bar = event.target.closest('.detail rect[data-day]');
    if (bar) {
      $('#city-when').value = bar.dataset.day;
      noteCityWhen();
      cityPanel.reveal = 'top';  // 换到那一天后，这一行和它的图还在原处，可以接着点旁边的柱子
      renderCityList();
      return;
    }
    const row = event.target.closest('li[data-city]');
    if (!row) return;
    const id = row.dataset.city;
    cityPanel.expanded = cityPanel.expanded === id ? null : id;
    cityPanel.reveal = cityPanel.expanded ? 'nearest' : null;
    renderCityList();
  });
  $('#city-list').addEventListener('keydown', (event) => {
    if (event.code !== 'Enter' && event.code !== 'Space') return;
    const row = event.target.closest('li[data-city]');
    if (!row) return;
    event.preventDefault();
    row.click();
  });
  segmented('#city-sort', (data) => {
    cityPanel.order = data.order;
    renderCityList();
  });
  $('#export-live').addEventListener('click', () => {  // 3 秒实况：时段由用户选好，这里一键把时长压到 3 秒直接导
    if (!exportRange()) {
      toast('先选好开始和结束时刻');
      return;
    }
    setPlaying(false);
    exportFormat = document.querySelector('#export-format .on')?.dataset.format || 'mp4';
    exportLength = 3;
    $('#export-length').value = '3';
    fillFps();
    $('#export-fps').value = exportFormat === 'gif' ? '10' : '12';
    updateExportSummary();
    startExport();
  });
  $('#export-days').addEventListener('change', async (event) => {
    // older hours are only read from the database when they are asked for
    const select = event.currentTarget;
    state.days = Number(select.value);
    select.disabled = true;
    $('#export-summary').textContent = '正在读取……';
    $('#export-start').disabled = true;
    try {
      await loadWindow();
      updateExportSummary();
    } catch (error) {
      toast(`读取失败：${error.message}`, 8000);
    } finally {
      select.disabled = false;
    }
  });
  $('#export-close').addEventListener('click', closeExport);
  $('#export-abort').addEventListener('click', () => exportController?.abort());
  $('#export-start').addEventListener('click', startExport);
  $('#export-duration').addEventListener('change', (event) => {
    const hours = Number(event.currentTarget.value);
    if (!Number.isFinite(hours)) return;  // 自定义：不动
    const to = Number($('#export-to').value);
    const from = Math.max(0, to - hours);
    $('#export-from').value = String(from);
    followExportTime(from);
    updateExportSummary();
  });
  $('#export-from').addEventListener('change', (event) => {
    followExportTime(Number(event.currentTarget.value));
    syncExportDuration();
    updateExportSummary();
  });
  $('#export-to').addEventListener('change', (event) => {
    followExportTime(Number(event.currentTarget.value));
    syncExportDuration();
    updateExportSummary();
  });
  $('#export-length').addEventListener('change', (event) => {
    exportLength = Number(event.currentTarget.value);
    updateExportSummary();
  });
  for (const id of ['export-size', 'export-fps']) {
    $(`#${id}`).addEventListener('change', updateExportSummary);
  }
}

// -- start ----------------------------------------------------------------

// An unexpected error is shown instead of leaving a half-working page.
window.__dusttrackErrors = [];
function reportError(message) {
  window.__dusttrackErrors.push(message);
  console.error(message);
  toast(`页面出错：${message}`, 10000);
}

// Exposed for diagnosing the page from the browser console.
window.__dusttrack = {
  state, map, stats, render: renderView, Field,
  tick: (frames) => { for (let i = 0; i < (frames || 1); i++) tickWind(performance.now() + i * 16); },
  windState: () => ({
    hasModel: Boolean(model), hasWind: Boolean(model && model.wind), kind: state.wind,
    hasLive: Boolean(live), settled: map.settled, gliding: map.gliding,
    hours: model ? model.hours.length : 0,
    ticks: windTrail.ticks || 0, parts: windTrail.parts.length,
  }),
  get model() { return model; },
  get scene() { return live; },
  show(hour) {  // put the timeline on an hour and draw everything
    state.t = clamp(hour, 0, model.hours.length - 1);
    dirty = VIEW;
  },
  drawHour(hour) {  // draw another hour for the view on screen now; returns the milliseconds it took
    state.t = clamp(hour, 0, model.hours.length - 1);
    const started = performance.now();
    renderTime();
    stats.time = performance.now() - started;
    return stats.time;
  },
};

async function start() {
  window.addEventListener('error', (event) => reportError(event.message || String(event.error)));
  window.addEventListener('unhandledrejection', (event) => reportError(String(event.reason?.message || event.reason)));
  // 主题：上次选的优先，否则跟随系统
  let saved = null;
  try { saved = localStorage.getItem('dusttrack-theme'); } catch {}
  const prefer = saved || (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'day' : 'night');
  document.documentElement.dataset.theme = prefer;
  document.getElementById('icon-moon').style.display = prefer === 'day' ? 'none' : '';
  document.getElementById('icon-sun').style.display = prefer === 'day' ? '' : 'none';
  bindInterface();
  requestAnimationFrame(frame);
  try {
    // 站点、读数、边界一起要（国内到托管站的延迟以秒计，串行会把等待叠起来）；
    // 市级边界大，晚一步到，到之前先画省级的。
    const say = (text) => { $('#loading-text').textContent = text; };
    const geoProvinces = getJson(file('geo/provinces.json')).then((body) => {
      map.setBoundaries(body.features, []);
      return body;
    });
    const geoCities = getJson(file('geo/cities.json'));
    const dataReady = load();
    const provinces = await geoProvinces;
    map.setBoundaries(provinces.features, []);  // 先画省级边界，市级的大文件晚点到
    say('正在加载读数…');
    const model0 = await dataReady;
    void model0;
    setWide(wasWide);
    fitHome();
    state.t = model.first;  // 从窗口的开头播起：不是先停在最新一小时再跳回去
    scrub.max = String(Math.max(0, model.hours.length - 1));
    renderLegend();
    renderTicks();
    // draw at once, rather than waiting for the next animation frame
    updateReadout();
    renderView();
    dirty = NONE;
    reloadedAt = Date.now();
    $('#loading').classList.add('gone');
    setTimeout(() => { $('#loading').hidden = true; }, 800);
    setInterval(pollStatus, HOSTED ? 60000 : 15000);
    pollStatus();
    // 市级边界有 1.8 MB：第一帧不等它，到了以后补画
    geoCities.then((cities) => {
      map.setBoundaries(provinces.features, cities.features);
      dirty = Math.max(dirty, VIEW);
    }).catch((error) => reportError(`边界读取失败：${error.message}`));
    // the rest follows in the background: the wind, then the other kinds. On a
    // static site they are files of their own, and wait until the page is drawn.
    loadWind().then(() => { dirty = TIME; }).catch((error) => reportError(`风场读取失败：${error.message}`));
    const rest = () => ensureKinds(['aqi_us', 'aqi_cn', 'pm10']).catch((error) => reportError(`读取失败：${error.message}`));
    if (HOSTED) (window.requestIdleCallback || ((idle) => setTimeout(idle, 2000)))(rest);
    else rest();
  } catch (error) {
    $('#loading-text').textContent = HOSTED
      ? `没能加载：${error.message}。稍后刷新页面。`
      : `没能加载：${error.message}。请确认数据服务已经用 ./run.sh 启动，然后刷新页面。`;
    document.querySelector('.loading .ring').style.animationPlayState = 'paused';
  }
}

start();
