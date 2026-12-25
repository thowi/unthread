import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { shrinkImage } from "./shrinkImage";

const MB = 1024 * 1024;
const picture = (type: string, size: number) =>
  new File([new Uint8Array(size)], "a.png", { type });

// The canvas sizes drawn, and the size of each JPEG they give.
let drawn: [number, number][];
let jpegSizes: number[];

beforeEach(() => {
  drawn = [];
  jpegSizes = [];
  vi.stubGlobal("createImageBitmap", async () => (
    { width: 4000, height: 3000, close: () => {} }));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(
    { fillRect: () => {}, drawImage: () => {} } as never);
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(
    function (this: HTMLCanvasElement, done, type) {
      drawn.push([this.width, this.height]);
      done(new Blob([new Uint8Array(jpegSizes.shift()!)], { type }));
    });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("leaves small pictures and GIFs alone", async () => {
  for (const f of [picture("image/png", 8 * MB), picture("image/gif", 9 * MB)]) {
    expect(await shrinkImage(f)).toBe(f);
  }
  expect(drawn).toEqual([]);
});

it("saves a large picture as a JPEG of the same dimensions", async () => {
  jpegSizes = [4 * MB];
  const out = await shrinkImage(picture("image/png", 9 * MB));
  expect([out.name, out.type, out.size]).toEqual(["a.jpg", "image/jpeg", 4 * MB]);
  expect(drawn).toEqual([[4000, 3000]]);
});

it("reduces the dimensions while the JPEG is too large", async () => {
  jpegSizes = [10 * MB, 6 * MB];
  expect((await shrinkImage(picture("image/png", 20 * MB))).size).toBe(6 * MB);
  expect(drawn).toEqual([[4000, 3000], [3000, 2250]]);
});

it("returns a picture the browser can't decode as it is", async () => {
  vi.stubGlobal("createImageBitmap", () => Promise.reject(new Error("bad")));
  const f = picture("image/png", 9 * MB);
  expect(await shrinkImage(f)).toBe(f);
});
