// The server's limit per picture (config.SEND_IMAGE_MAX_BYTES).
const MAX_BYTES = 8 * 1024 * 1024;
const JPEG_QUALITY = 0.85;
// Safari on iOS draws nothing on a larger canvas.
const MAX_PIXELS = 4096 * 4096;
const MAX_TRIES = 5;

/** Returns a picture over the server's limit as a JPEG that fits. Reduces its
 *  dimensions only if the JPEG is still too big. Returns `file` itself if it
 *  fits already, is a GIF (a JPEG has no animation), or can't be converted. */
export async function shrinkImage(file: File): Promise<File> {
  if (file.size <= MAX_BYTES || file.type === "image/gif") return file;
  try {
    const bitmap = await createImageBitmap(file);
    try {
      let scale = Math.min(1, Math.sqrt(MAX_PIXELS / (bitmap.width * bitmap.height)));
      for (let i = 0; i < MAX_TRIES; i++) {
        const blob = await toJpeg(bitmap, scale);
        if (!blob) return file;
        if (blob.size <= MAX_BYTES) {
          const name = file.name.replace(/\.\w+$/, "") + ".jpg";
          return new File([blob], name, { type: blob.type });
        }
        scale *= 0.75;
      }
    } finally {
      bitmap.close();
    }
  } catch {
    /* Not decodable here: The server decides. */
  }
  return file;
}

function toJpeg(bitmap: ImageBitmap, scale: number): Promise<Blob | null> {
  const canvas = document.createElement("canvas");
  canvas.width = Math.floor(bitmap.width * scale);
  canvas.height = Math.floor(bitmap.height * scale);
  const ctx = canvas.getContext("2d");
  if (!ctx) return Promise.resolve(null);
  // JPEG has no transparency: Unpainted areas would turn black.
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", JPEG_QUALITY));
}
