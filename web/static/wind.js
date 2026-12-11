// Wind on regular latitude/longitude grids, read where an arrow is drawn.
// The frames carry two kinds of grid: a coarse one over the whole country and
// fine ones over the detail regions, which are used where they reach. The fine
// regions may use different steps, so the points are split into runs of equal
// step as they are read.

export class Wind {
  /** `lat` and `lon` are the grid points of the frames, the first `coarse` of
   *  them the coarse grid. `blocks` are u10, v10, u100, v100: for each hour,
   *  east and north wind in centimetres per second at every point. */
  constructor(lat, lon, coarse, hours, blocks) {
    this.hours = hours;
    this.index = new Map(hours.map((hour, i) => [hour, i]));
    this.points = lat.length;
    this.u = { '10m': blocks[0], '100m': blocks[2] };
    this.v = { '10m': blocks[1], '100m': blocks[3] };
    this.grids = [];
    if (coarse < lat.length) this.grids.push(...Wind.runs(lat, lon, coarse, lat.length));  // the fine ones first
    this.grids.push(...Wind.runs(lat, lon, 0, coarse));
  }

  /** The regular grids in a run of points: a grid ends where the next row's
   *  first point is not where it would fall in the same grid. Points of one
   *  grid are written row by row, west to east, every row equally wide. */
  static runs(lat, lon, from, to) {
    const grids = [];
    let start = from;
    while (start < to) {
      let cols = 1;
      while (start + cols < to && Math.abs(lat[start + cols] - lat[start]) < 1e-6) cols++;
      if (start + cols >= to) {  // the run ends inside a row: one row, no step north
        grids.push({ from: start, cols: to - start, rows: 1, west: lon[start], south: lat[start],
                     stepLon: lon[start + 1] - lon[start], stepLat: 0 });
        break;
      }
      const stepLat = lat[start + cols] - lat[start];
      const west = lon[start];
      let rows = 1;
      while (start + (rows + 1) * cols < to
             && Math.abs(lon[start + (rows + 1) * cols] - west) < 1e-6
             && Math.abs(lat[start + (rows + 1) * cols] - (lat[start + rows * cols] + stepLat)) < 1e-6) rows++;
      if (to - (start + rows * cols) === cols) rows++;  // the run ends with one more full row: there is no next row to check it against
      grids.push({
        from: start, cols, rows,
        west, south: lat[start],
        stepLon: lon[start + 1] - lon[start], stepLat,
      });
      start += cols * rows;
    }
    return grids;
  }

  /** East and north wind in m/s at a place for the hour at `at`, read between
   *  the four grid points around it; false where no grid reaches. */
  sample(lng, lat, level, at, out) {
    const u = this.u[level];
    const v = this.v[level];
    for (const g of this.grids) {
      const fx = (lng - g.west) / g.stepLon;
      const fy = (lat - g.south) / g.stepLat;
      if (fx < 0 || fy < 0 || fx > g.cols - 1 || fy > g.rows - 1) continue;
      const c = Math.min(g.cols - 2, Math.floor(fx));
      const r = Math.min(g.rows - 2, Math.floor(fy));
      const tx = fx - c;
      const ty = fy - r;
      const a = at * this.points + g.from + r * g.cols + c;
      const b = a + g.cols;
      const lower = (1 - ty);
      out[0] = (u[a] * (1 - tx) * lower + u[a + 1] * tx * lower + u[b] * (1 - tx) * ty + u[b + 1] * tx * ty) / 100;
      out[1] = (v[a] * (1 - tx) * lower + v[a + 1] * tx * lower + v[b] * (1 - tx) * ty + v[b + 1] * tx * ty) / 100;
      return true;
    }
    return false;
  }
}
