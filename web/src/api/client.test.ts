import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "./client";

// The server's events for one answer, cut into chunks at awkward places.
function respond(body: string, chunk = 7) {
  const bytes = new TextEncoder().encode(body);
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      for (let i = 0; i < bytes.length; i += chunk) c.enqueue(bytes.slice(i, i + chunk));
      c.close();
    },
  });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(stream, { status: 200 })));
}

const sse = (event: string, data: unknown) =>
  `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

afterEach(() => vi.unstubAllGlobals());

describe("api.askAll", () => {
  it("passes on the text as written and resolves with the checked answer", async () => {
    const done = { answer: "Dr. Meier [1].", citations: [], queries: ["x"], timings_ms: {} };
    respond(sse("stage", { stage: "rewrite" }) + sse("delta", { text: "Dr. Mei" })
      + sse("delta", { text: "er [1]." }) + sse("done", done));
    const pieces: string[] = [];
    const answer = await api.askAll("Dentist?", [], (t) => pieces.push(t));
    expect(pieces).toEqual(["Dr. Mei", "er [1]."]);
    expect(answer).toEqual(done);
  });

  it("fails on an error event and on a stream that ends early", async () => {
    respond(sse("error", { detail: "could not get an answer" }));
    await expect(api.askAll("x", [], () => {})).rejects.toThrow("could not get an answer");
    respond(sse("delta", { text: "a" }));
    await expect(api.askAll("x", [], () => {})).rejects.toThrow("ended early");
  });
});
