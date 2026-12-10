// Wind on regular latitude/longitude grids, read where an arrow is drawn.
// The frames carry two grids: a coarse one over the whole country and a fine
// one over the detail regions, which is used where it is.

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
    if (coarse < lat.length) this.grids.push(Wind.grid(lat, lon, coarse, lat.length));  // the fine one first
    this.grids.push(Wind.grid(lat, lon, 0, coarse));
  }

  static grid(lat, lon, from, to) {
    let cols = 1;
    while (from + cols < to && lat[from + cols] === lat[from]) cols++;
    return {
      from, cols, rows: (to - from) / cols,
      west: lon[from], south: lat[from],
      stepLon: lon[from + 1] - lon[from], stepLat: lat[from + cols] - lat[from],
    };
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
