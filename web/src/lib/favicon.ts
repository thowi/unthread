// Favicon with a live unread-groups badge.
//
// Browsers can't style a favicon, so to show a count we rasterize the base icon
// onto a canvas, stamp a red bubble with the number in the corner, and point a
// <link rel="icon"> at the resulting data URL. Falls back silently to the static
// icon if anything goes wrong (canvas unavailable, image blocked, etc.).

const SIZE = 64; // canvas px; browsers downscale to the tab's ~16px

let basePromise: Promise<HTMLImageElement | null> | null = null;
function loadBase(): Promise<HTMLImageElement | null> {
  if (!basePromise) {
    basePromise = new Promise((resolve) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => resolve(null);
      img.src = "/icon-192.png";
    });
  }
  return basePromise;
}

function linkEl(): HTMLLinkElement {
  let el = document.querySelector<HTMLLinkElement>("link#dyn-favicon");
  if (!el) {
    el = document.createElement("link");
    el.id = "dyn-favicon";
    el.rel = "icon";
    el.type = "image/png";
    document.head.appendChild(el);
  }
  return el;
}

let lastCount = -1;

/** Update the tab icon to show `count` unread groups (0 = plain icon). */
export async function setFaviconBadge(count: number): Promise<void> {
  const n = Math.max(0, Math.floor(count || 0));
  if (n === lastCount) return;
  lastCount = n;

  const base = await loadBase();
  if (!base) return;
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = SIZE;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  ctx.drawImage(base, 0, 0, SIZE, SIZE);

  if (n > 0) {
    const label = n > 99 ? "99+" : String(n);
    const r = label.length > 1 ? 22 : 19;
    // Bottom-right corner.
    const cx = SIZE - r + 4;
    const cy = SIZE - r + 4;

    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, 2 * Math.PI);
    ctx.fillStyle = "#e5484d"; // red badge
    ctx.fill();
    ctx.lineWidth = 4;
    ctx.strokeStyle = "#ffffff"; // ring so it reads on any tab bg
    ctx.stroke();

    ctx.fillStyle = "#ffffff";
    ctx.font = `bold ${label.length > 2 ? 24 : 30}px system-ui, sans-serif`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(label, cx, cy + 1);
  }

  try {
    linkEl().href = canvas.toDataURL("image/png");
  } catch {
    /* toDataURL can throw if tainted: Keep the static icon */
  }
}
