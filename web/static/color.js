// Colour scales. Every kind is mapped onto one 0–500 "index" scale so a colour
// always means the same thing: the official health category.

const CN_STOPS = [
  [0, '#2ba7d9'], [20, '#28c79a'], [35, '#62cf5f'], [50, '#b5d93a'], [75, '#e6dc3a'], [100, '#f9b53c'],
  [125, '#fa8a3d'], [150, '#f65f37'], [175, '#ee3a4e'], [200, '#cf2270'], [250, '#ab2296'],
  [300, '#8d2bd0'], [400, '#c44df0'], [500, '#ff6fe0'],
];
const US_STOPS = [
  ...CN_STOPS.filter(([at]) => at < 200), [200, '#8f3f97'], [300, '#b83b86'], [500, '#ff5c8a'],
];

const channels = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));

function buildLut(stops) {
  const lut = new Uint8ClampedArray(256 * 3);
  const parsed = stops.map(([at, hex]) => [at, channels(hex)]);
  for (let i = 0; i < 256; i++) {
    const x = (i / 255) * 500;
    let a = parsed[0];
    let b = parsed[parsed.length - 1];
    for (let k = 0; k < parsed.length - 1; k++) {
      if (x >= parsed[k][0] && x <= parsed[k + 1][0]) {
        a = parsed[k];
        b = parsed[k + 1];
        break;
      }
    }
    const t = b[0] === a[0] ? 0 : (x - a[0]) / (b[0] - a[0]);
    for (let c = 0; c < 3; c++) lut[i * 3 + c] = a[1][c] + (b[1][c] - a[1][c]) * t;
  }
  return lut;
}

const AIR = [0, 50, 100, 150, 200, 300, 400, 500];

export const KINDS = {
  pm25: {
    label: 'PM2.5', unit: 'μg/m³', lut: buildLut(CN_STOPS), index: AIR,
    values: [0, 35, 75, 115, 150, 250, 350, 500],
    categories: [['优', '0–35'], ['良', '35–75'], ['轻度污染', '75–115'], ['中度污染', '115–150'], ['重度污染', '150–250'], ['严重污染', '> 250']],
  },
  pm10: {
    label: 'PM10', unit: 'μg/m³', lut: buildLut(CN_STOPS), index: AIR,
    values: [0, 50, 150, 250, 350, 420, 500, 600],
    categories: [['优', '0–50'], ['良', '50–150'], ['轻度污染', '150–250'], ['中度污染', '250–350'], ['重度污染', '350–420'], ['严重污染', '> 420']],
  },
  aqi_cn: {
    label: 'AQI', unit: '中国标准', lut: buildLut(CN_STOPS), index: AIR, values: AIR,
    categories: [['优', '0–50'], ['良', '51–100'], ['轻度污染', '101–150'], ['中度污染', '151–200'], ['重度污染', '201–300'], ['严重污染', '> 300']],
  },
  aqi_us: {
    label: 'AQI', unit: '美国标准', lut: buildLut(US_STOPS), index: AIR, values: AIR,
    categories: [['优', '0–50'], ['良', '51–100'], ['敏感人群不适', '101–150'], ['不健康', '151–200'], ['很不健康', '201–300'], ['危险', '301–500']],
  },
};

/** Position on the 0–500 index scale of one measured value. */
export function toIndex(kind, value) {
  const { values, index } = KINDS[kind];
  if (value <= values[0]) return 0;
  for (let i = 0; i < values.length - 1; i++) {
    if (value <= values[i + 1]) {
      return index[i] + ((value - values[i]) / (values[i + 1] - values[i])) * (index[i + 1] - index[i]);
    }
  }
  return 500;
}

/** Byte offset into the kind's colour table, or -1 for a missing value. */
export function lutOffset(kind, value) {
  if (value !== value || value < 0) return -1;
  return Math.round((toIndex(kind, value) / 500) * 255) * 3;
}

export function colourAt(kind, value, alpha = 1) {
  const lut = KINDS[kind].lut;
  const at = lutOffset(kind, value);
  if (at < 0) return `rgba(233,238,247,${0.25 * alpha})`;
  return `rgba(${lut[at]},${lut[at + 1]},${lut[at + 2]},${alpha})`;
}

/** CSS gradient of a colour table, for the legend and the layer swatch. */
export function gradient(kind) {
  const lut = KINDS[kind].lut;
  const stops = [];
  for (let i = 0; i <= 20; i++) {
    stops.push(`${colourAtIndex(kind, (i / 20) * 500)} ${(i / 20) * 100}%`);
  }
  return `linear-gradient(90deg, ${stops.join(',')})`;
}

export function colourAtIndex(kind, index) {
  const lut = KINDS[kind].lut;
  const at = Math.round((Math.max(0, Math.min(500, index)) / 500) * 255) * 3;
  return `rgb(${lut[at]},${lut[at + 1]},${lut[at + 2]})`;
}

/** Colour of each category of a kind, taken from the middle of its range. */
export function categoryColours(kind) {
  const bounds = KINDS[kind].index;
  return KINDS[kind].categories.map((_, i) => colourAtIndex(kind, (bounds[i] + bounds[i + 1]) / 2));
}
