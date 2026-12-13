import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act, cleanup, fireEvent, render, screen, waitFor,
} from "@testing-library/react";
import { createMemoryRouter, Outlet, RouterProvider } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessages, MessageOut, ThreadDetail } from "../api/client";
import { KeyNavProvider } from "../nav/KeyNav";
import ConversationPage from "./Conversation";
import ThreadViewPage from "./ThreadView";

// How much a keystroke renders. React Compiler can compile a page and still
// cache none of it, and then every key renders every message: j/k took half a
// second in a long chat (6fed81e). Nothing else catches that, so these tests
// count three things, each of which missed a regression the others caught:
//
//   - bubbles: MessageBubble renders, the expensive part of a row.
//   - components: Renders of anything React Compiler compiled (each one calls
//     its cache hook once). Caught every row rendering again on j/k.
//   - elements: JSX our code created. Caught a page that built its whole list
//     again on each key, which the rows then skipped through `memo`.

const counter = vi.hoisted(() => ({ bubbles: 0, components: 0, elements: 0 }));

vi.mock("react/jsx-dev-runtime", async (importOriginal) => {
  const mod = await importOriginal<typeof import("react/jsx-dev-runtime")>();
  return {
    ...mod,
    jsxDEV: (...args: Parameters<typeof mod.jsxDEV>) => {
      counter.elements++;
      return mod.jsxDEV(...args);
    },
  };
});

vi.mock("react-compiler-runtime", async (importOriginal) => {
  const mod = await importOriginal<typeof import("react-compiler-runtime")>();
  return { ...mod, c: (size: number) => { counter.components++; return mod.c(size); } };
});

vi.mock("../components/MessageBubble", async (importOriginal) => {
  const mod = await importOriginal<typeof import("../components/MessageBubble")>();
  const Real = mod.MessageBubble;
  return {
    ...mod,
    MessageBubble: (props: Parameters<typeof Real>[0]) => {
      counter.bubbles++;
      return <Real {...props} />;
    },
  };
});

const N = 200;
// What a keystroke may cost whatever the list's length: The page, its hooks,
// the composer. Well under N, so work that grows with the list fails it.
const FEW = N / 4;
const CHAT = "123@g.us";
const THREAD = 7;

function message(i: number): MessageOut {
  return {
    msg_id: i + 1, chat_id: CHAT, thread_id: null, chat_name: "Test group",
    sender: i % 3 ? "4911111111" : "4922222222", from_me: i % 3 === 0,
    ts: 1_760_000_000 + i * 60, body: `Message ${i + 1}`,
    is_media: false, mime: null, media_kind: null, media_removed: false,
    media_pending: false, media_missing: false, archived: false, saved: false,
    is_status: false, reactable: true, stanza_id: `S${i}`, reactions: [],
    reply_to_id: null, reply_sender: null, reply_from_me: null, reply_body: null,
    reply_is_media: false, status: null, delivered_count: 0, read_count: 0,
    n_recipients: 2,
  };
}

const messages = Array.from({ length: N }, (_, i) => message(i));

const chatPage: ChatMessages = {
  chat_id: CHAT, chat_name: "Test group", n_msgs: N, n_members: 3,
  n_participants: 3, threaded: false, n_done: 0, n_threads: 0, has_open: true,
  pinned: false,
  first_unread_id: null, offset: 0, messages, threads: [],
};

const thread: ThreadDetail = {
  thread_id: THREAD, chat_id: CHAT, chat_name: "Test group", label: null,
  summary: null, summary_long: null, start_ts: messages[0].ts,
  end_ts: messages[N - 1].ts, n_msgs: N, archived: false, muted: false,
  archived_cutoff_ts: null, messages,
};

// Only what the two pages ask for. Anything else 404s, which a query just
// treats as an error.
function fakeFetch(input: RequestInfo | URL): Promise<Response> {
  const url = new URL(String(input), "http://test");
  const json = (body: unknown) => Promise.resolve(Response.json(body));
  if (url.pathname === `/api/chats/${encodeURIComponent(CHAT)}/messages`) return json(chatPage);
  if (url.pathname === `/api/threads/${THREAD}`) return json(thread);
  if (url.pathname.endsWith("/people")) return json([]);
  if (url.pathname === "/api/contacts") return json({});
  return Promise.resolve(new Response(null, { status: 404 }));
}

beforeAll(() => {
  // What jsdom leaves out and the app touches.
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
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function renderAt(path: string) {
  const router = createMemoryRouter([{
    element: <KeyNavProvider><Outlet /></KeyNavProvider>,
    children: [
      { path: "/chats/:chatId", element: <ConversationPage /> },
      { path: "/threads/:id", element: <ThreadViewPage /> },
    ],
  }], { initialEntries: [path] });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MantineProvider>
      <QueryClientProvider client={qc}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </MantineProvider>,
  );
}

// What `run` rendered, once everything it set off has settled.
async function rendersFor(run: () => void): Promise<typeof counter> {
  Object.assign(counter, { bubbles: 0, components: 0, elements: 0 });
  await act(async () => run());
  return { ...counter };
}

const press = (key: string) => fireEvent.keyDown(window, { key });

describe.each([
  ["chat", `/chats/${CHAT}`],
  ["thread", `/threads/${THREAD}`],
])("%s page", (_name, path) => {
  beforeEach(async () => {
    renderAt(path);
    await screen.findByText(`Message ${N}`);
  });

  // Not `elements`: Each row's `focused` is part of the list, so j/k builds
  // the list's elements again. The rows themselves skip.
  it("renders only the two rows j/k moves between", async () => {
    for (const key of ["k", "k", "j"]) {
      const r = await rendersFor(() => press(key));
      expect(r.bubbles).toBe(2);
      expect(r.components).toBeLessThan(FEW);
    }
  });

  it("renders no row while typing", async () => {
    const box = screen.getByRole("textbox");
    for (const value of ["H", "Hi"]) {
      const r = await rendersFor(() => fireEvent.change(box, { target: { value } }));
      expect(r.bubbles).toBe(0);
      expect(r.components).toBeLessThan(FEW);
      expect(r.elements).toBeLessThan(FEW);
    }
  });

  it("renders no row when replying", async () => {
    const r = await rendersFor(() => press("r"));
    expect(r.bubbles).toBe(0);
    expect(r.components).toBeLessThan(FEW);
    expect(r.elements).toBeLessThan(FEW);
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("textbox")));
  });
});
