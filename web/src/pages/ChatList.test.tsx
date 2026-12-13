import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act, cleanup, render, renderHook, screen,
} from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import type { ChatCard, ChatPage } from "../api/client";
import { chatDraftKey, useDraft } from "../lib/usePersisted";
import { KeyNavProvider } from "../nav/KeyNav";
import ChatListPage from "./ChatList";

function card(chatId: string, name: string, archived: boolean): ChatCard {
  return {
    archived, chat_id: chatId, last_ts: 1_760_000_000, n_members: 2,
    n_msgs: 1, n_open: 0, n_participants: 2, n_threads: 0, n_unread: 0,
    name, pinned: false, preview: "Hi", preview_from_me: false,
    preview_sender: null, snooze_until: null, snoozed: false, threaded: false,
  };
}

const page: ChatPage = {
  chats: [card("1@s.whatsapp.net", "Open chat", false),
    card("2@s.whatsapp.net", "Done chat", true)],
  total: 2,
};

function fakeFetch(input: RequestInfo | URL): Promise<Response> {
  const url = new URL(String(input), "http://test");
  if (url.pathname === "/api/chats") return Promise.resolve(Response.json(page));
  if (url.pathname === "/api/contacts") return Promise.resolve(Response.json({}));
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
  Element.prototype.scrollIntoView = () => {};
});

beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("lists a done chat under Open while it holds a draft", async () => {
  const router = createMemoryRouter([{
    path: "/chats",
    element: <KeyNavProvider><ChatListPage /></KeyNavProvider>,
  }], { initialEntries: ["/chats"] });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MantineProvider>
      <QueryClientProvider client={qc}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </MantineProvider>,
  );
  await screen.findByText("Open chat");
  expect(screen.queryByText("Done chat")).toBeNull();

  const { result } = renderHook(() => useDraft(chatDraftKey("2@s.whatsapp.net")));
  act(() => result.current[1]("Half a reply"));
  expect(screen.getByText("Done chat")).toBeTruthy();

  act(() => result.current[1](""));
  expect(screen.queryByText("Done chat")).toBeNull();
});
