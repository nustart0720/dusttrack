// The estimate between stations, the layer the interface labels as such: each
// station spreads its reading over the cells around it, weighted by how far
// they are, and a cell's estimate is the weighted average of what reached it.
//
// The grid is the screen, at a cell size that keeps it near a fixed number of
// cells, so it costs about the same at every zoom. Distances are in pixels and
// the caller says how far a station's reach is on the view being drawn, so the
// look stays the same when zooming.

const PASSES = 3;  // softening passes over the grid

export class Field {
  constructor(cells = 36000, passes = PASSES) {
    this.limit = cells;
    this.passes = passes;
    this.cell = 0;
    this.cols = 0;
    this.rows = 0;
    this.canvas = document.createElement('canvas');
    this.context = this.canvas.getContext('2d');
  }

  /** Fit the grid to a picture of this size in pixels: as close to the number
   *  of cells aimed at as one cell size for both directions allows. */
  fit(width, height) {
    const cell = Math.max(3, Math.ceil(Math.sqrt((width * height) / this.limit)));
    const cols = Math.ceil(width / cell) + 1;
    const rows = Math.ceil(height / cell) + 1;
    if (cell === this.cell && cols === this.cols && rows === this.rows) return;
    this.cell = cell;
    this.cols = cols;
    this.rows = rows;
    const size = cols * rows;
    this.grid = new Float32Array(size);
    this.tmp = new Float32Array(size);
    this.fade = new Float32Array(size);
    this.sum = new Float32Array(size);
    this.total = new Float32Array(size);
    this.near = new Float32Array(size);
    this.canvas.width = cols;
    this.canvas.height = rows;
    this.image = this.context.createImageData(cols, rows);
  }

  /** Estimate every cell from the station values of one hour (NaN = no
   *  reading) at the screen positions `xs`, `ys`. A reading reaches `reach`
   *  pixels; `smoothing` keeps a lone station from making a sharp peak. The
   *  estimate is solid within `fadeFrom` pixels of the nearest station that has
   *  a reading and dissolves by `fadeOut`, so it has no straight edges, and an
   *  hour that only some stations have shows nothing where they are absent. */
  compute(xs, ys, values, reach, smoothing, fadeFrom, fadeOut) {
    const { cols, rows, cell, sum, total, near, grid, fade } = this;
    sum.fill(0);
    total.fill(0);
    near.fill(Infinity);
    const s2 = smoothing * smoothing;
    const reach2 = reach * reach;
    const cell2 = cell * cell;
    const span = reach / cell;  // the reach in cells
    const span2 = span * span;
    for (let i = 0; i < values.length; i++) {
      const value = values[i];
      if (value !== value) continue;
      const x = xs[i] / cell - 0.5;  // cell centres are half a cell in
      const y = ys[i] / cell - 0.5;
      if (x < -span - 1 || y < -span - 1 || x > cols + span || y > rows + span) continue;
      const c0 = Math.max(0, Math.ceil(x - span));
      const c1 = Math.min(cols - 1, Math.floor(x + span));
      const r0 = Math.max(0, Math.ceil(y - span));
      const r1 = Math.min(rows - 1, Math.floor(y + span));
      for (let r = r0; r <= r1; r++) {
        const dy = r - y;
        const dy2 = dy * dy;
        if (dy2 > span2) continue;
        let at = r * cols + c0;
        for (let c = c0; c <= c1; c++, at++) {
          const dx = c - x;
          const d2 = (dx * dx + dy2) * cell2;
          if (d2 > reach2) continue;
          const w = 1 / (d2 + s2);
          sum[at] += w * value;
          total[at] += w;
          if (d2 < near[at]) near[at] = d2;
        }
      }
    }
    const over = fadeOut - fadeFrom;
    for (let at = 0; at < grid.length; at++) {
      if (total[at] > 0) {
        grid[at] = sum[at] / total[at];
        const d = Math.sqrt(near[at]);
        const t = d <= fadeFrom ? 0 : d >= fadeOut ? 1 : (d - fadeFrom) / over;
        fade[at] = 1 - t * t * (3 - 2 * t);
      } else {
        grid[at] = NaN;
        fade[at] = 0;
      }
    }
    for (let pass = 0; pass < this.passes; pass++) this.blur();
  }

  blur() {
    const { grid, tmp, cols, rows } = this;
    const kernel = [1, 4, 6, 4, 1];
    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        let sum = 0;
        let total = 0;
        for (let k = -2; k <= 2; k++) {
          const column = c + k;
          if (column < 0 || column >= cols) continue;
          const value = grid[r * cols + column];
          if (value !== value) continue;
          sum += kernel[k + 2] * value;
          total += kernel[k + 2];
        }
        tmp[r * cols + c] = total > 0 ? sum / total : NaN;
      }
    }
    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        let sum = 0;
        let total = 0;
        for (let k = -2; k <= 2; k++) {
          const row = r + k;
          if (row < 0 || row >= rows) continue;
          const value = tmp[row * cols + c];
          if (value !== value) continue;
          sum += kernel[k + 2] * value;
          total += kernel[k + 2];
        }
        grid[r * cols + c] = total > 0 ? sum / total : NaN;
      }
    }
  }
}
