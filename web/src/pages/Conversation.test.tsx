import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act, cleanup, fireEvent, render, screen, waitFor,
} from "@testing-library/react";
import {
  MemoryRouter, Route, Routes, useNavigate,
} from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessages, MessageOut } from "../api/client";
import { KeyNavProvider } from "../nav/KeyNav";
import ConversationPage from "./Conversation";

function message(chatId: string, i: number): MessageOut {
  return {
    msg_id: i + 1, chat_id: chatId, thread_id: null, chat_name: chatId,
    sender: "4911111111", from_me: false, ts: 1_760_000_000 + i * 60,
    body: `${chatId} message ${i + 1}`, is_media: false, mime: null,
    media_kind: null, media_removed: false, media_pending: false,
    media_missing: false, archived: false, saved: false, is_status: false,
    reactable: true, stanza_id: `S${i}`, reactions: [], reply_to_id: null,
    reply_sender: null, reply_from_me: null, reply_body: null,
    reply_is_media: false, status: null, delivered_count: 0, read_count: 0,
    n_recipients: 2,
  };
}

function chat(chatId: string, n: number): ChatMessages {
  return {
    chat_id: chatId, chat_name: chatId, n_msgs: n, n_members: 3,
    n_participants: 3, threaded: false, n_done: 0, n_threads: 0,
    has_open: true, pinned: false, first_unread_id: null, offset: 0,
    messages: Array.from({ length: n }, (_, i) => message(chatId, i)),
    threads: [],
  };
}

// A short chat first, then a longer one: The cursor index the first leaves
// behind is a real row, deep in the history, of the second.
const CHATS: Record<string, ChatMessages> = {
  "a@g.us": chat("a@g.us", 5),
  "b@g.us": chat("b@g.us", 50),
};

// What POST /send answers, and the bodies it was sent.
const sendStatus = { code: 200 };
const sendBodies: { action_id: string; text: string }[] = [];
// The same for /send-media: Its answers, taken from the end, and action_ids.
const mediaStatus: number[] = [];
const mediaIds: string[] = [];

function fakeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://test");
  const json = (body: unknown) => Promise.resolve(Response.json(body));
  if (url.pathname.endsWith("/send-media")) {
    mediaIds.push(String((init?.body as FormData).get("action_id")));
    const status = mediaStatus.pop() ?? 200;
    return Promise.resolve(status === 200
      ? Response.json({ status: "pending" })
      : Response.json({ detail: "image over 8 MB" }, { status }));
  }
  if (url.pathname.endsWith("/send")) {
    sendBodies.push(JSON.parse(String(init?.body)));
    return Promise.resolve(sendStatus.code === 200
      ? Response.json({ status: "pending" })
      : new Response("Service Unavailable", { status: sendStatus.code }));
  }
  const m = url.pathname.match(/^\/api\/chats\/([^/]+)\/messages$/);
  if (m) return json(CHATS[decodeURIComponent(m[1])]);
  if (url.pathname.endsWith("/people")) return json([]);
  if (url.pathname === "/api/contacts") return json({});
  return Promise.resolve(new Response(null, { status: 404 }));
}

beforeAll(() => {
  window.matchMedia = (query: string) => ({
    matches: false, media: query, onchange: null,
    addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
  });
  window.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  window.scrollBy = () => {};
  window.scrollTo = () => {};
  Element.prototype.scrollIntoView = () => {};
  Element.prototype.scrollBy = () => {};
  Element.prototype.animate = () => ({}) as Animation;
});

beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
  localStorage.clear();
  sendStatus.code = 200;
  sendBodies.length = 0;
  mediaStatus.length = 0;
  mediaIds.length = 0;
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// The focus ring is the one inline style that names this token.
const focusedText = () =>
  document.querySelector('[style*="--ut-ring-soft"]')?.textContent ?? null;

// Stands in for the chat list beside the conversation: A link to another chat.
function NextChat() {
  const navigate = useNavigate();
  return <button onClick={() => navigate("/chats/b@g.us")}>Next chat</button>;
}

// Feedback #23: The next chat (picked in the list, or the one `e` moves on to)
// reused the page of the one before, so it never ran its own open: No scroll
// to the newest message, and the cursor kept the old chat's index.
it("opens the next chat on its newest message", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MantineProvider>
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/chats/a@g.us"]}>
          <KeyNavProvider>
            <NextChat />
            <Routes>
              <Route path="/chats/:chatId" element={<ConversationPage />} />
            </Routes>
          </KeyNavProvider>
        </MemoryRouter>
      </QueryClientProvider>
    </MantineProvider>,
  );
  await screen.findByText("a@g.us message 5");
  expect(focusedText()).toContain("a@g.us message 5");

  const scrollTo = vi.fn();
  vi.stubGlobal("scrollTo", scrollTo);
  fireEvent.click(screen.getByText("Next chat"));
  await screen.findByText("b@g.us message 50");
  await act(() => new Promise((r) => requestAnimationFrame(r)));

  expect(focusedText()).toContain("b@g.us message 50");
  expect(scrollTo).toHaveBeenCalled();
});

// Feedback "A 503 lost my message": A send the server never took dropped its
// bubble, and with it the only copy of the text.
describe("a send the server refuses", () => {
  const openChat = async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <MantineProvider>
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/chats/a@g.us"]}>
            <KeyNavProvider>
              <Routes>
                <Route path="/chats/:chatId" element={<ConversationPage />} />
              </Routes>
            </KeyNavProvider>
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
    await screen.findByText("a@g.us message 5");
  };
  const type = (text: string) => {
    const box = screen.getByRole("textbox");
    fireEvent.change(box, { target: { value: text } });
    fireEvent.keyDown(box, { key: "Enter" });
  };

  beforeEach(() => { sendStatus.code = 503; });

  it("stays as a failed bubble, and each one stays its own", async () => {
    await openChat();
    type("first");
    await screen.findByText(/^Not sent/);
    type("second");
    await waitFor(() => expect(screen.getAllByText(/^Not sent/)).toHaveLength(2));
    const bodies = screen.getAllByText(/^(first|second)$/).map((e) => e.textContent);
    expect(bodies).toEqual(["first", "second"]);
  });

  it("retries under the same action_id", async () => {
    await openChat();
    type("hello");
    await screen.findByText(/^Not sent/);
    sendStatus.code = 200;
    fireEvent.click(screen.getByText("Retry"));
    await waitFor(() => expect(screen.queryByText(/^Not sent/)).toBeNull());
    expect(screen.getByText("hello")).toBeTruthy();
    expect(sendBodies.map((b) => b.action_id)).toEqual(
      [sendBodies[0].action_id, sendBodies[0].action_id]);
    await waitFor(() => expect(localStorage.getItem("unsent:draft:chat:a@g.us")).toBeNull());
  });

  it("fails and retries each picture of a batch on its own", async () => {
    URL.createObjectURL = (f: Blob) => `blob:${(f as File).name}`;
    URL.revokeObjectURL = () => {};
    await openChat();
    // Answered in order: The first picture goes through, the second does not.
    mediaStatus.push(503, 200);
    const files = ["a.png", "b.png"].map((n) => new File(["x"], n, { type: "image/png" }));
    fireEvent.paste(screen.getByRole("textbox"), { clipboardData: { files } });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    await waitFor(() => expect(screen.getAllByText(/^Not sent/)).toHaveLength(1));
    const failed = screen.getByText(/^Not sent/).parentElement!.parentElement!;
    expect(failed.querySelector("img")?.getAttribute("src")).toBe("blob:b.png");
    expect(failed.textContent).toContain("Not sent: image over 8 MB");

    fireEvent.click(screen.getByText("Retry"));
    await waitFor(() => expect(screen.queryByText(/^Not sent/)).toBeNull());
    expect(mediaIds).toEqual([mediaIds[0], mediaIds[1], mediaIds[1]]);
    expect(mediaIds[0]).not.toBe(mediaIds[1]);
  });

  it("outlives a reload, until deleted", async () => {
    await openChat();
    type("keep me");
    await screen.findByText(/^Not sent/);
    cleanup();

    await openChat();
    await screen.findByText(/^Not sent/);
    expect(screen.getByText("keep me")).toBeTruthy();
    fireEvent.click(screen.getByText("Delete"));
    await waitFor(() => expect(screen.queryByText("keep me")).toBeNull());
    expect(localStorage.getItem("unsent:draft:chat:a@g.us")).toBeNull();
  });
});

// Feedback #35: The list keeps a done chat with a draft open, but a click on its
// row bounced straight back out.
describe("a done chat", () => {
  const CHAT = "c@g.us";
  const openChat = async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <MantineProvider>
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={[`/chats/${CHAT}`]}>
            <KeyNavProvider>
              <Routes>
                <Route path="/chats" element={<div>Chat list</div>} />
                <Route path="/chats/:chatId" element={<ConversationPage />} />
              </Routes>
            </KeyNavProvider>
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
    const setOpen = async (has_open: boolean) => {
      CHATS[CHAT].has_open = has_open;
      await act(async () => {
        await qc.invalidateQueries({ queryKey: ["chat-messages"] });
        // React Query tells the page on the next timer tick.
        await new Promise((r) => setTimeout(r));
      });
    };
    return { setOpen };
  };
  const type = (text: string) =>
    fireEvent.change(screen.getByRole("textbox"), { target: { value: text } });
  // Typed while the chat is open, then found done on the next visit.
  const reopenWithDraft = async () => {
    await openChat();
    await screen.findByText(`${CHAT} message 5`);
    type("half a reply");
    cleanup();
    CHATS[CHAT].has_open = false;
    const opened = await openChat();
    await screen.findByText(`${CHAT} message 5`);
    expect(screen.getByRole("textbox")).toHaveProperty("value", "half a reply");
    return opened;
  };

  beforeEach(() => { CHATS[CHAT] = chat(CHAT, 5); });
  // The set of chats with a draft outlives localStorage.clear().
  afterEach(() => {
    if (screen.queryByRole("textbox")) type("");
    delete CHATS[CHAT];
  });

  it("bounces to the list", async () => {
    CHATS[CHAT].has_open = false;
    await openChat();
    await screen.findByText("Chat list");
  });

  it("stays with a draft, also once the draft is cleared", async () => {
    const { setOpen } = await reopenWithDraft();
    type("");
    await setOpen(false);
    expect(screen.queryByText("Chat list")).toBeNull();
  });

  it("stays once the draft is sent, until it opens and is done again", async () => {
    const { setOpen } = await reopenWithDraft();
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    await waitFor(() => expect(sendBodies).toHaveLength(1));
    await setOpen(false);
    expect(screen.queryByText("Chat list")).toBeNull();

    await setOpen(true);
    await setOpen(false);
    await screen.findByText("Chat list");
  });
});
