import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act, cleanup, render, renderHook, screen,
} from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatCard, ChatPage } from "../api/client";
import { dayGroup } from "../lib/dates";
import { chatDraftKey, useDraft } from "../lib/usePersisted";
import { KeyNavProvider } from "../nav/KeyNav";
import { scrollRowIntoView } from "../nav/scrollRow";
import ChatListPage from "./ChatList";

function card(chatId: string, name: string, archived: boolean): ChatCard {
  return {
    archived, chat_id: chatId, last_ts: 1_760_000_000, n_members: 2,
    n_msgs: 1, n_open: 0, n_participants: 2, n_threads: 0, n_unread: 0,
    name, pinned: false, preview: "Hi", preview_from_me: false,
    preview_sender: null, snooze_until: null, snoozed: false,
    sort_ts: 1_760_000_000, threaded: false,
  };
}

let page: ChatPage;
const twoChats: ChatPage = {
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
  page = twoChats;
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

function renderList() {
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
}

it("lists a done chat under Open while it holds a draft", async () => {
  renderList();
  await screen.findByText("Open chat");
  expect(screen.queryByText("Done chat")).toBeNull();

  const { result } = renderHook(() => useDraft(chatDraftKey("2@s.whatsapp.net")));
  act(() => result.current[1]("Half a reply"));
  expect(screen.getByText("Done chat")).toBeTruthy();

  act(() => result.current[1](""));
  expect(screen.queryByText("Done chat")).toBeNull();
});

// Seconds, like `last_ts`, for a local time.
const at = (...d: [number, number, number, number?, number?, number?]) =>
  new Date(...d).getTime() / 1000;

describe("dayGroup", () => {
  it("splits at local midnight, today and seven days back", () => {
    const now = new Date(2026, 5, 15, 12).getTime();
    expect(dayGroup(at(2026, 5, 15), now)).toBe("Today");
    expect(dayGroup(at(2026, 5, 14, 23, 59, 59), now)).toBe("Last 7 days");
    expect(dayGroup(at(2026, 5, 8), now)).toBe("Last 7 days");
    expect(dayGroup(at(2026, 5, 7, 23, 59, 59), now)).toBe("Earlier");
    expect(dayGroup(null, now)).toBe("Earlier");
  });

  it("counts calendar days across a clock change", () => {
    vi.stubEnv("TZ", "Europe/Berlin");
    // Guards the test itself: Without the zone there is no clock change.
    expect(new Date(2026, 6, 1).getTimezoneOffset()).toBe(-120);
    const spring = new Date(2026, 3, 1, 12).getTime();
    expect(dayGroup(at(2026, 2, 25), spring)).toBe("Last 7 days");
    expect(dayGroup(at(2026, 2, 24, 23, 30), spring)).toBe("Earlier");
    const autumn = new Date(2026, 9, 28, 12).getTime();
    expect(dayGroup(at(2026, 9, 21, 0, 30), autumn)).toBe("Last 7 days");
    expect(dayGroup(at(2026, 9, 20, 23, 30), autumn)).toBe("Earlier");
  });
});

describe("sections", () => {
  const chat = (
    name: string, last_ts: number | null, pinned = false, sort_ts = last_ts,
  ) => ({ ...card(`${name}@g.us`, name, false), last_ts, pinned, sort_ts });

  // Headings and rows, top to bottom. A row reads as its index and name.
  const layout = () =>
    [...document.querySelectorAll<HTMLElement>("[data-nav-heading], [data-nav-index]")]
      .map((el) => {
        if (el.dataset.navHeading != null) return el.textContent;
        const row = page.chats.find(
          (c) => el.getAttribute("href")?.endsWith(encodeURIComponent(c.chat_id)));
        return `${el.dataset.navIndex} ${row?.name}`;
      });

  beforeEach(() => {
    vi.useFakeTimers({ now: new Date(2026, 5, 15, 23, 59), toFake: ["Date"] });
  });

  it("groups the rows, each heading once, pinned first", async () => {
    page = { total: 6, chats: [
      chat("Pinned old", at(2025, 0, 1), true),
      chat("Fresh", at(2026, 5, 15, 9)),
      // Woke from a snooze today, so it belongs here with its old message.
      chat("Woken", at(2026, 4, 1), false, at(2026, 5, 15, 6)),
      chat("Week", at(2026, 5, 10)),
      chat("Old", at(2026, 3, 1)),
      chat("Undated", null),
    ] };
    renderList();
    await screen.findByText("Fresh");
    expect(layout()).toEqual([
      "Pinned", "0 Pinned old", "Today", "1 Fresh", "2 Woken",
      "Last 7 days", "3 Week", "Earlier", "4 Old", "5 Undated",
    ]);
  });

  it("shows no heading for an empty section and rolls over at midnight", async () => {
    page = { total: 2, chats: [
      chat("Fresh", at(2026, 5, 15, 9)), chat("Week", at(2026, 5, 8))] };
    renderList();
    await screen.findByText("Fresh");
    expect(layout()).toEqual(["Today", "0 Fresh", "Last 7 days", "1 Week"]);

    vi.setSystemTime(new Date(2026, 5, 16, 0, 1));
    // Runs the shared clock's tick (lib/useNow).
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(layout()).toEqual(["Last 7 days", "0 Fresh", "Earlier", "1 Week"]);
  });
});

it("scrolls a section's heading into view with its first row", () => {
  const scroller = document.createElement("div");
  scroller.innerHTML = `<p data-nav-heading="0"></p><a data-nav-index="0"></a>`;
  const [heading, row] = scroller.children as unknown as HTMLElement[];
  scroller.getBoundingClientRect = () => new DOMRect(0, 0, 300, 500);
  heading.getBoundingClientRect = () => new DOMRect(0, -30, 300, 20);
  row.getBoundingClientRect = () => new DOMRect(0, 20, 300, 60);
  scroller.scrollBy = vi.fn();
  scrollRowIntoView(row, scroller);
  // 12 px of air above the heading.
  expect(scroller.scrollBy).toHaveBeenCalledWith({ top: -42 });
});
