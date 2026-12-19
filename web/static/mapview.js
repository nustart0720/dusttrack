// A small slippy map drawn on canvases: Web Mercator, pan, zoom, boundary lines
// and names. No tiles and no network, so it works offline and the export can
// redraw it at any resolution.
//
// While a drag or a zoom is under way nothing is drawn: the element that holds
// the layers is only moved and scaled, which the browser does by itself. When
// the movement settles, the layers are drawn again for the new view and the
// transform is dropped again (see present()).

import { currentTheme } from './theme.js';

const TILE = 256;
const SPACE = TILE * 1024;  // size of the coordinate space the boundary paths are built in
const UI_FONT = '"PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans SC", system-ui, sans-serif';
const SETTLE_DELAY = 140;  // ms of quiet after the last wheel event before the layers are drawn again
const GLIDE_DURATION = 260;  // ms of the zoom of the buttons

const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

export class MapView {
  constructor(element, canvases) {
    this.element = element;
    this.canvases = canvases;
    this.center = [104.0, 36.5];
    this.zoom = 4;
    this.minZoom = 3.6;
    this.maxZoom = 10;
    this.onChange = null;  // the view settled on something the layers were not drawn for
    this.provinces = [];
    this.cities = [];
    this.cityLabels = [];
    this.provinceLabels = [];
    this.placeLabels = [];
    this.width = 0;
    this.height = 0;
    this.dpr = 1;
    this.shown = null;  // the view the layers were last drawn for
    this.settled = false;
    // a bound function, so it can be handed to the drawing code as-is
    this.project = (lng, lat) => this._project(lng, lat);
    this._bind();
    this.resize();
  }

  // -- projection ---------------------------------------------------------

  static norm(lng, lat) {
    const radians = (lat * Math.PI) / 180;
    return [
      (lng + 180) / 360,
      (1 - Math.log(Math.tan(Math.PI / 4 + radians / 2)) / Math.PI) / 2,
    ];
  }

  static denorm(x, y) {
    return [
      x * 360 - 180,
      ((2 * Math.atan(Math.exp((1 - 2 * y) * Math.PI)) - Math.PI / 2) * 180) / Math.PI,
    ];
  }

  /** Function turning lng/lat into pixels for a canvas of the given size and view. */
  static projection(width, height, center, zoom) {
    const scale = TILE * 2 ** zoom;
    const [cx, cy] = MapView.norm(center[0], center[1]);
    return (lng, lat) => {
      const [x, y] = MapView.norm(lng, lat);
      return [(x - cx) * scale + width / 2, (y - cy) * scale + height / 2];
    };
  }

  /** The lng/lat rectangle a canvas of this size and view is showing: west, south, east, north. */
  static bounds(width, height, center, zoom) {
    const scale = TILE * 2 ** zoom;
    const [cx, cy] = MapView.norm(center[0], center[1]);
    return [
      MapView.denorm(cx - width / 2 / scale, 0)[0], MapView.denorm(0, cy + height / 2 / scale)[1],
      MapView.denorm(cx + width / 2 / scale, 0)[0], MapView.denorm(0, cy - height / 2 / scale)[1],
    ];
  }

  /** Pixels per kilometre east-west at a latitude, for a view of this zoom. */
  static pixelsPerKm(zoom, lat) {
    return (TILE * 2 ** zoom) / (40075 * Math.max(0.1, Math.cos((lat * Math.PI) / 180)));
  }

  /** Pixels per degree of longitude for a view of this zoom. */
  static pixelsPerDegree(zoom) {
    return (TILE * 2 ** zoom) / 360;
  }

  unproject(x, y) {
    const scale = TILE * 2 ** this.zoom;
    const [cx, cy] = MapView.norm(this.center[0], this.center[1]);
    return MapView.denorm(cx + (x - this.width / 2) / scale, cy + (y - this.height / 2) / scale);
  }

  // -- view ---------------------------------------------------------------

  resize() {
    this.dpr = Math.min(2, window.devicePixelRatio || 1);
    this.width = this.element.clientWidth || window.innerWidth;
    this.height = this.element.clientHeight || window.innerHeight;
    for (const canvas of Object.values(this.canvases)) {
      canvas.width = Math.max(1, Math.round(this.width * this.dpr));
      canvas.height = Math.max(1, Math.round(this.height * this.dpr));
    }
    this.shown = null;  // every layer is blank now
    this._refresh();
    if (this.onChange) this.onChange();
  }

  getView() {
    return { center: [...this.center], zoom: this.zoom };
  }

  /** Show another view at once. */
  setView(center, zoom) {
    this._stop();
    this._move(center, zoom);
    this.settle();
  }

  /** Show another view over a moment, by scaling what is already drawn. */
  glideTo(center, zoom) {
    this._stop();
    this._move(center, zoom);
    if (!this.shown) {  // nothing drawn yet that could be scaled
      this.settle();
      return;
    }
    this._transform();
    this.element.style.transition = `transform ${GLIDE_DURATION}ms cubic-bezier(.2,.8,.2,1)`;
    this._glide = setTimeout(() => {
      this._glide = 0;  // 不清掉的话 gliding 永远为真，页面再也不重绘
      this.element.style.transition = '';
      this.settle();
    }, GLIDE_DURATION + 20);
  }

  _move(center, zoom) {
    this.zoom = clamp(zoom, this.minZoom, this.maxZoom);
    this.center = [clamp(center[0], 20, 200), clamp(center[1], -70, 80)];
    this._refresh();
  }

  panBy(dx, dy) {
    const scale = TILE * 2 ** this.zoom;
    const [cx, cy] = MapView.norm(this.center[0], this.center[1]);
    this._move(MapView.denorm(cx - dx / scale, cy - dy / scale), this.zoom);
    this._transform();
  }

  /** Zoom by a factor while keeping the map point under (x, y) where it is. */
  zoomBy(factor, x, y) {
    this.zoomTo(this.zoom + Math.log2(factor), x, y);
  }

  zoomTo(zoom, x, y) {
    const target = this.targetFor(zoom, x, y);
    if (target.zoom === this.zoom) return;
    this._move(target.center, target.zoom);
    this._transform();
  }

  /** The view that shows `zoom` while keeping the map point under (x, y) where it is. */
  targetFor(zoom, x, y) {
    const anchor = this.unproject(x, y);
    const next = clamp(zoom, this.minZoom, this.maxZoom);
    const scale = TILE * 2 ** next;
    const [ax, ay] = MapView.norm(anchor[0], anchor[1]);
    return { center: MapView.denorm(ax - (x - this.width / 2) / scale, ay - (y - this.height / 2) / scale), zoom: next };
  }

  get gliding() {
    return Boolean(this._glide);
  }

  /** Fit a lng/lat rectangle into the part of the window the panels leave free. */
  fitBounds([west, south, east, north], pad = {}) {
    const left = pad.left || 0;
    const right = pad.right || 0;
    const top = pad.top || 0;
    const bottom = pad.bottom || 0;
    const nw = MapView.norm(west, north);
    const se = MapView.norm(east, south);
    const zoom = clamp(Math.min(
      Math.log2((this.width - left - right) / (TILE * (se[0] - nw[0]))),
      Math.log2((this.height - top - bottom) / (TILE * (se[1] - nw[1]))),
    ), this.minZoom, this.maxZoom);
    const scale = TILE * 2 ** zoom;
    // The centre of the free area sits (left - right) / 2 and (top - bottom) / 2
    // off the centre of the window, so the view centre is that much beyond the
    // middle of the bounds.
    this.setView(MapView.denorm(
      (nw[0] + se[0]) / 2 - (left - right) / (2 * scale),
      (nw[1] + se[1]) / 2 - (top - bottom) / (2 * scale),
    ), zoom);
  }

  _refresh() {
    this._project = MapView.projection(this.width, this.height, this.center, this.zoom);
    this.settled = false;
  }

  /** Move and scale what is drawn so that it shows the current view. */
  _transform() {
    if (!this.shown) return;
    const k = 2 ** (this.zoom - this.shown.zoom);
    const scale = TILE * 2 ** this.zoom;
    const [cx, cy] = MapView.norm(this.center[0], this.center[1]);
    const [sx, sy] = MapView.norm(this.shown.center[0], this.shown.center[1]);
    this.element.style.transform = `translate(${((sx - cx) * scale).toFixed(2)}px, ${((sy - cy) * scale).toFixed(2)}px) scale(${k.toFixed(5)})`;
    this.settled = false;
  }

  _stop() {
    clearTimeout(this._wheel);
    cancelAnimationFrame(this._momentum);
    if (this._glide) {
      clearTimeout(this._glide);
      this._glide = 0;
      this.element.style.transition = '';
    }
  }

  /** The layers were drawn for the current view: drop the transform. */
  present() {
    this.shown = this.getView();
    this.settled = true;
    this.element.style.transform = '';
  }

  settle() {
    if (!this.settled && this.onChange) this.onChange();
  }

  // -- boundaries ---------------------------------------------------------

  setBoundaries(provinces, cities) {
    const prepare = (features) => features.map((feature) => {
      const path = new Path2D();
      let west = 180;
      let south = 90;
      let east = -180;
      let north = -90;
      for (const polygon of feature.geometry.coordinates) {
        for (const ring of polygon) {
          for (let i = 0; i < ring.length; i++) {
            const x = ((ring[i][0] + 180) / 360) * SPACE;
            const radians = (ring[i][1] * Math.PI) / 180;
            const y = (1 - Math.log(Math.tan(Math.PI / 4 + radians / 2)) / Math.PI) / 2 * SPACE;
            if (i === 0) path.moveTo(x, y);
            else path.lineTo(x, y);
            if (ring[i][0] < west) west = ring[i][0];
            if (ring[i][0] > east) east = ring[i][0];
            if (ring[i][1] < south) south = ring[i][1];
            if (ring[i][1] > north) north = ring[i][1];
          }
          path.closePath();
        }
      }
      return { path, bbox: [west, south, east, north] };
    });
    const named = (features) => features
      .filter((feature) => feature.properties.label)
      .map((feature) => ({ text: feature.properties.short, at: feature.properties.label }))
      .sort((a, b) => a.text.localeCompare(b.text, 'zh'));

    this.provinces = prepare(provinces);
    this.cities = prepare(cities);
    this.cityLabels = named(cities);
    this.provinceLabels = named(provinces);
  }

  /** Sea and land, as the lowest layer. */
  paintBase(context, width, height, center = this.center, zoom = this.zoom, ratio = 1) {
    const c = currentTheme();
    const sea = context.createRadialGradient(width / 2, height * 0.42, 0, width / 2, height * 0.42, Math.max(width, height) * 0.85);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    sea.addColorStop(0, c.seaInner);
    sea.addColorStop(1, c.seaOuter);
    context.fillStyle = sea;
    context.fillRect(0, 0, width, height);
    const transform = this._landTransform(context, width, height, center, zoom, ratio);
    const view = MapView.bounds(width, height, center, zoom);
    context.fillStyle = c.provinceFill;
    for (const feature of this.provinces) {
      if (_visible(feature.bbox, view)) context.fill(feature.path);
    }
    context.lineJoin = 'round';
    context.lineCap = 'round';
    if (zoom >= 6.2) {
      context.strokeStyle = c.cityLine;
      context.lineWidth = 0.6 / transform;
      for (const feature of this.cities) {
        if (_visible(feature.bbox, view)) context.stroke(feature.path);
      }
    }
    // provinces: a soft wide line under a thin one
    context.strokeStyle = c.provinceWide;
    context.lineWidth = 3.4 / transform;
    for (const feature of this.provinces) {
      if (_visible(feature.bbox, view)) context.stroke(feature.path);
    }
    context.strokeStyle = c.provinceThin;
    context.lineWidth = 1 / transform;
    for (const feature of this.provinces) {
      if (_visible(feature.bbox, view)) context.stroke(feature.path);
    }
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
  }

  /** Land as an opaque silhouette on nothing: to cut the estimate to the land with. */
  paintLand(context, width, height, center = this.center, zoom = this.zoom, ratio = 1) {
    this._landTransform(context, width, height, center, zoom, ratio);
    context.fillStyle = '#fff';
    for (const feature of this.provinces) context.fill(feature.path);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
  }

  _landTransform(context, width, height, center, zoom, ratio) {
    const scale = TILE * 2 ** zoom;
    const k = (scale / SPACE) * ratio;
    const [cx, cy] = MapView.norm(center[0], center[1]);
    context.setTransform(k, 0, 0, k, (width / 2 - cx * scale) * ratio, (height / 2 - cy * scale) * ratio);
    return k;
  }

  /** Place names for a view, kept clear of each other. */
  /** Names of districts and counties, shown once the map is close enough. */
  setPlaceLabels(labels) {
    this.placeLabels = labels;
  }

  paintLabels(context, project, zoom, view) {
    const c = currentTheme();
    const [west, south, east, north] = view;
    const placed = [];
    const named = new Set();  // a name written once stays once: 直辖市在省、市两层各有一个标注
    const put = (label, font, colour, gap, once = true) => {
      const [lng, lat] = label.at;
      if (lng < west || lng > east || lat < south || lat > north) return;
      if (once && named.has(label.text)) return;
      const [x, y] = project(lng, lat);
      context.font = font;
      const half = context.measureText(label.text).width / 2;
      const box = [x - half - gap, y - 9 - gap, x + half + gap, y + 9 + gap];
      for (const other of placed) {
        if (box[0] < other[2] && box[2] > other[0] && box[1] < other[3] && box[3] > other[1]) return;
      }
      placed.push(box);
      if (once) named.add(label.text);
      context.textAlign = 'center';
      context.textBaseline = 'middle';
      context.lineJoin = 'round';
      context.lineWidth = 3.5;
      context.strokeStyle = c.labelHalo;  // 夜间是深色底、日间是白色底：字才不会被自己的描边糊成一团
      context.strokeText(label.text, x, y);
      context.fillStyle = colour;
      context.fillText(label.text, x, y);
    };
    if (zoom <= 9.4) {
      context.letterSpacing = '4px';
      const country = zoom < 5.6;  // the whole country at a glance: the names carry the map
      for (const label of this.provinceLabels) {
        put(label, `600 ${country ? 13 : 12.5}px ${UI_FONT}`, country ? c.provinceLabel : c.provinceLabelSmall, 12);
      }
      context.letterSpacing = '0px';
    }
    if (zoom >= 5.6) {
      for (const label of this.cityLabels) put(label, '500 12px ' + UI_FONT, c.cityLabel, 6);
    }
    if (zoom >= 7.2 && this.placeLabels) {
      for (const label of this.placeLabels) put(label, '400 11px ' + UI_FONT, c.placeLabel, 4, false);
    }
  }

  // -- interaction --------------------------------------------------------

  _bind() {
    const element = this.element;
    const pointers = new Map();
    let pinch = null;
    let velocity = [0, 0];

    const glide = () => {
      if (Math.hypot(velocity[0], velocity[1]) < 0.4) {
        this.settle();
        return;
      }
      this.panBy(velocity[0], velocity[1]);
      velocity = [velocity[0] * 0.9, velocity[1] * 0.9];
      this._momentum = requestAnimationFrame(glide);
    };

    element.addEventListener('pointerdown', (event) => {
      this._stop();
      try {
        element.setPointerCapture(event.pointerId);
      } catch {
        // a pointer that is not down cannot be captured; the gesture still works
      }
      pointers.set(event.pointerId, [event.clientX, event.clientY]);
      if (pointers.size === 1) {
        velocity = [0, 0];
        element.classList.add('dragging');
      }
    });

    element.addEventListener('pointermove', (event) => {
      if (!pointers.has(event.pointerId)) return;
      const before = pointers.get(event.pointerId);
      pointers.set(event.pointerId, [event.clientX, event.clientY]);
      if (pointers.size === 1) {
        const dx = event.clientX - before[0];
        const dy = event.clientY - before[1];
        this.panBy(dx, dy);
        velocity = [dx, dy];
      } else if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        const middle = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
        const distance = Math.hypot(a[0] - b[0], a[1] - b[1]);
        if (pinch) {
          this.zoomBy(distance / pinch.distance, middle[0], middle[1]);
          this.panBy(middle[0] - pinch.middle[0], middle[1] - pinch.middle[1]);
        }
        pinch = { middle, distance };
      }
    });

    const release = (event) => {
      pointers.delete(event.pointerId);
      pinch = null;
      if (pointers.size === 0) {
        element.classList.remove('dragging');
        glide();
      }
    };
    element.addEventListener('pointerup', release);
    element.addEventListener('pointercancel', release);

    element.addEventListener('wheel', (event) => {
      event.preventDefault();
      this._stop();
      this.zoomBy(Math.exp(-event.deltaY * (event.deltaMode ? 0.05 : 0.0016)), event.clientX, event.clientY);
      clearTimeout(this._wheel);
      this._wheel = setTimeout(() => this.settle(), SETTLE_DELAY);
    }, { passive: false });

    element.addEventListener('dblclick', (event) => {
      const anchor = this.unproject(event.clientX, event.clientY);
      const zoom = clamp(this.zoom + 1, this.minZoom, this.maxZoom);
      const scale = TILE * 2 ** zoom;
      const [ax, ay] = MapView.norm(anchor[0], anchor[1]);
      this.glideTo(MapView.denorm(ax - (event.clientX - this.width / 2) / scale, ay - (event.clientY - this.height / 2) / scale), zoom);
    });
  }
}

function _visible(bbox, view) {
  return bbox[2] >= view[0] && bbox[0] <= view[2] && bbox[3] >= view[1] && bbox[1] <= view[3];
}
