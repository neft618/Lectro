// The tube, light and character ramp come from the original Lectro illustration.
// The depth buffer and perspective keep the over/under crossings in view.
const COLUMNS = 112;
const ROWS = 50;
const STRIDE = COLUMNS + 1;
const TAU = Math.PI * 2;
const RINGS = 120;
const SIDES = 16;
const RADIUS = 0.48;
const PALETTE = Uint8Array.from(' .,:;~-+!*=/ioaxZ%#@', char => char.charCodeAt(0));

function buildTube() {
  // Vertex layout: world position followed by the outward unit normal.
  const vertices = new Float32Array(RINGS * SIDES * 6);
  const triangles = new Uint16Array(RINGS * SIDES * 6);
  let index = 0;
  for (let ring = 0; ring < RINGS; ring++) {
    const t = TAU * ring / RINGS;
    const cx = Math.sin(t) + 2 * Math.sin(2 * t);
    const cy = Math.cos(t) - 2 * Math.cos(2 * t);
    const cz = -Math.sin(3 * t);
    const dx = Math.cos(t) + 4 * Math.cos(2 * t);
    const dy = -Math.sin(t) + 4 * Math.sin(2 * t);
    const dz = -3 * Math.cos(3 * t);
    const length = Math.hypot(dx, dy, dz);
    const horizontal = Math.hypot(dx, dy);
    const ux = dy / horizontal, uy = -dx / horizontal;
    const vx = -dz * uy / length, vy = dz * ux / length, vz = -horizontal / length;

    for (let side = 0; side < SIDES; side++) {
      const around = TAU * side / SIDES;
      const ca = Math.cos(around), sa = Math.sin(around);
      const nx = ux * ca + vx * sa, ny = uy * ca + vy * sa, nz = vz * sa;
      const a = ring * SIDES + side;
      const b = ring * SIDES + (side + 1) % SIDES;
      const c = ((ring + 1) % RINGS) * SIDES + side;
      const d = ((ring + 1) % RINGS) * SIDES + (side + 1) % SIDES;
      vertices.set([cx + RADIUS * nx, cy + RADIUS * ny, cz + RADIUS * nz, nx, ny, nz], a * 6);
      triangles.set([a, b, c, b, d, c], index);
      index += 6;
    }
  }
  return { vertices, triangles };
}

function drawTriangle(points, a, b, c, depth, pixels) {
  const x = points[a], y = points[a + 1];
  const bx = points[b] - x, by = points[b + 1] - y;
  const cx = points[c] - x, cy = points[c + 1] - y;
  const area = bx * cy - by * cx;
  // Screen Y runs down, so front-facing triangles have a negative signed area.
  if (area >= -0.00001) return;
  const left = Math.max(0, Math.ceil(x + Math.min(0, bx, cx)));
  const right = Math.min(COLUMNS - 1, Math.floor(x + Math.max(0, bx, cx)));
  const top = Math.max(0, Math.ceil(y + Math.min(0, by, cy)));
  const bottom = Math.min(ROWS - 1, Math.floor(y + Math.max(0, by, cy)));
  const baseZ = points[a + 2], baseLight = points[a + 3];
  const bz = points[b + 2] - baseZ, cz = points[c + 2] - baseZ;
  const bl = points[b + 3] - baseLight, cl = points[c + 3] - baseLight;
  const inverse = 1 / area;
  for (let row = top; row <= bottom; row++) {
    for (let col = left; col <= right; col++) {
      const u = ((col - x) * cy - (row - y) * cx) * inverse;
      const v = (bx * (row - y) - by * (col - x)) * inverse;
      if (u < 0 || v < 0 || u + v > 1) continue;
      const cell = row * STRIDE + col;
      const z = baseZ + u * bz + v * cz;
      if (z <= depth[cell]) continue;
      depth[cell] = z;
      const light = Math.max(0, Math.min(1, baseLight + u * bl + v * cl));
      pixels[cell] = PALETTE[Math.round(light * (PALETTE.length - 1))];
    }
  }
}

/** Allocate one reusable mesh and frame buffer. Phase is a periodic angle in radians. */
export function createKnotRenderer() {
  const { vertices, triangles } = buildTube();
  const points = new Float32Array(RINGS * SIDES * 4);
  const pixels = new Uint8Array(STRIDE * ROWS - 1);
  const depth = new Float32Array(pixels.length);
  const decoder = new TextDecoder();
  const baseRoll = -Math.atan2(0.414, 0.91);
  const basePitch = Math.atan2(0.527, 0.85);

  return function render(phaseRadians) {
    const phase = phaseRadians % TAU;
    const roll = phase + baseRoll;
    // The inclined camera orbits the trefoil with a slight change in elevation.
    const pitch = basePitch + 0.07 * Math.sin(phase);
    const cr = Math.cos(roll), sr = Math.sin(roll);
    const cp = Math.cos(pitch), sp = Math.sin(pitch);
    // Rotate the directional light into object space once per frame.
    const ly = 0.33 * cp + 0.45 * sp;
    const lightX = -0.39 * cr + ly * sr, lightY = 0.39 * sr + ly * cr;
    const lightZ = -0.33 * sp + 0.45 * cp;

    for (let i = 0, j = 0; i < vertices.length; i += 6, j += 4) {
      const px = vertices[i], py = vertices[i + 1], pz = vertices[i + 2];
      const x = cr * px - sr * py, planarY = sr * px + cr * py;
      const y = cp * planarY - sp * pz, z = sp * planarY + cp * pz;
      const scale = 1 / (1 - 0.046 * z);
      points[j] = COLUMNS * 0.5 + x * 15.1 * scale;
      points[j + 1] = ROWS * 0.506 - y * 7.25 * scale;
      points[j + 2] = z;
      points[j + 3] = 0.32 + lightX * vertices[i + 3] + lightY * vertices[i + 4] + lightZ * vertices[i + 5];
    }

    pixels.fill(32);
    depth.fill(-Infinity);
    for (let i = COLUMNS; i < pixels.length; i += STRIDE) pixels[i] = 10;
    for (let i = 0; i < triangles.length; i += 3) {
      drawTriangle(points, triangles[i] * 4, triangles[i + 1] * 4, triangles[i + 2] * 4, depth, pixels);
    }
    return decoder.decode(pixels);
  };
}
