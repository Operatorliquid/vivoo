/**
 * The club's mark for its videos. Whatever picture the club has (usually its
 * logo on a black or white square), what is burned on the highlights is the
 * logo alone: a plain background is removed, the empty margin is trimmed and
 * the result is a transparent PNG. Its size on the video is decided by vivoo.
 */

export const WATERMARK_TYPES = ['image/png', 'image/jpeg', 'image/webp'];
export const WATERMARK_INPUT_LIMIT = 5 * 1024 * 1024;
const WATERMARK_DATA_LIMIT = 680_000;

/**
 * Makes a plain background transparent, in place. "Plain" means the four
 * corners share one colour; only what is that colour AND reachable from the
 * border goes, so a dark racket inside a logo on black stays. Returns the
 * share of the picture that was removed (0 when there was nothing to remove).
 */
export function removePlainBackground(pixels: Uint8ClampedArray, width: number, height: number, tolerance = 28): number {
  if (width < 2 || height < 2) return 0;
  const at = (x: number, y: number) => (y * width + x) * 4;
  const corners = [at(0, 0), at(width - 1, 0), at(0, height - 1), at(width - 1, height - 1)];
  if (corners.some((i) => pixels[i + 3] < 250)) return 0;            // already has a transparent background
  const background = [0, 1, 2].map((c) => corners.reduce((sum, i) => sum + pixels[i + c], 0) / 4);
  const near = (i: number) => (
    pixels[i + 3] >= 250
    && Math.abs(pixels[i] - background[0]) < tolerance
    && Math.abs(pixels[i + 1] - background[1]) < tolerance
    && Math.abs(pixels[i + 2] - background[2]) < tolerance
  );
  if (!corners.every(near)) return 0;                                  // a photo, not a logo on a plain colour

  const removed = new Uint8Array(width * height);
  const queue = new Int32Array(width * height);
  let head = 0;
  let tail = 0;
  const visit = (x: number, y: number) => {
    const p = y * width + x;
    if (removed[p] || !near(p * 4)) return;
    removed[p] = 1;
    queue[tail++] = p;
  };
  for (let x = 0; x < width; x += 1) { visit(x, 0); visit(x, height - 1); }
  for (let y = 0; y < height; y += 1) { visit(0, y); visit(width - 1, y); }
  while (head < tail) {
    const p = queue[head++];
    const x = p % width;
    const y = (p - x) / width;
    if (x > 0) visit(x - 1, y);
    if (x < width - 1) visit(x + 1, y);
    if (y > 0) visit(x, y - 1);
    if (y < height - 1) visit(x, y + 1);
  }
  if (tail === 0) return 0;

  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const p = y * width + x;
      if (removed[p]) { pixels[p * 4 + 3] = 0; continue; }
      // soft edge: the more removed neighbours, the lighter the pixel
      let gone = 0;
      for (let dy = -1; dy <= 1; dy += 1) {
        for (let dx = -1; dx <= 1; dx += 1) {
          const nx = x + dx;
          const ny = y + dy;
          if (nx < 0 || ny < 0 || nx >= width || ny >= height || removed[ny * width + nx]) gone += 1;
        }
      }
      if (gone) pixels[p * 4 + 3] = Math.round(pixels[p * 4 + 3] * (9 - gone) / 9);
    }
  }
  return tail / (width * height);
}

/** Smallest rectangle holding everything that is not (almost) transparent. */
export function contentBox(pixels: Uint8ClampedArray, width: number, height: number): { x: number; y: number; width: number; height: number } | null {
  let left = width;
  let top = height;
  let right = -1;
  let bottom = -1;
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      if (pixels[(y * width + x) * 4 + 3] > 16) {
        if (x < left) left = x;
        if (x > right) right = x;
        if (y < top) top = y;
        if (y > bottom) bottom = y;
      }
    }
  }
  return right < left ? null : { x: left, y: top, width: right - left + 1, height: bottom - top + 1 };
}

/** The picture the club chose, as the transparent PNG that is burned on its videos. */
export async function prepareWatermark(file: File): Promise<string> {
  if (!WATERMARK_TYPES.includes(file.type)) throw new Error('Elegí una imagen PNG, JPG o WebP.');
  if (file.size > WATERMARK_INPUT_LIMIT) throw new Error('La imagen supera el máximo de 5 MB.');
  const objectUrl = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.decoding = 'async';
    image.src = objectUrl;
    await new Promise<void>((resolve, reject) => {
      image.onload = () => resolve();
      image.onerror = () => reject(new Error('No pudimos leer esa imagen.'));
    });
    const work = Math.min(1, 1024 / Math.max(image.naturalWidth, image.naturalHeight));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(2, Math.round(image.naturalWidth * work));
    canvas.height = Math.max(2, Math.round(image.naturalHeight * work));
    const context = canvas.getContext('2d', { willReadFrequently: true });
    if (!context) throw new Error('No pudimos preparar la marca de agua.');
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    const picture = context.getImageData(0, 0, canvas.width, canvas.height);
    removePlainBackground(picture.data, canvas.width, canvas.height);
    const box = contentBox(picture.data, canvas.width, canvas.height);
    if (!box || box.width < 8 || box.height < 8) throw new Error('No encontramos un logo en esa imagen.');
    context.putImageData(picture, 0, 0);

    for (const edge of [640, 480, 360]) {
      const scale = Math.min(1, edge / Math.max(box.width, box.height));
      const out = document.createElement('canvas');
      out.width = Math.max(1, Math.round(box.width * scale));
      out.height = Math.max(1, Math.round(box.height * scale));
      const target = out.getContext('2d');
      if (!target) throw new Error('No pudimos preparar la marca de agua.');
      target.imageSmoothingQuality = 'high';
      target.drawImage(canvas, box.x, box.y, box.width, box.height, 0, 0, out.width, out.height);
      const dataUrl = out.toDataURL('image/png');
      if (dataUrl.length <= WATERMARK_DATA_LIMIT) return dataUrl;
    }
    throw new Error('La imagen es demasiado compleja. Probá con una versión más simple.');
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}
