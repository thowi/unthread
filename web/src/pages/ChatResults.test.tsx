import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import { KeyNavProvider } from "../nav/KeyNav";
import ChatResultsPage from "./ChatResults";

beforeAll(() => {
  window.matchMedia = (query: string) => ({
    matches: false, media: query, onchange: null,
    addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
  });
});

const fetched = vi.fn((_input: RequestInfo | URL) =>
  Promise.resolve(new Response(null, { status: 404 })));

beforeEach(() => {
  fetched.mockClear();
  vi.stubGlobal("fetch", fetched);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function renderResults(desktop: boolean) {
  const router = createMemoryRouter([{
    path: "/search",
    element: <KeyNavProvider><ChatResultsPage desktop={desktop} /></KeyNavProvider>,
  }], { initialEntries: ["/search?q=padel"] });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MantineProvider>
      <QueryClientProvider client={qc}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </MantineProvider>,
  );
}

it("offers the question box on a phone and asks nothing by itself", async () => {
  renderResults(false);
  await screen.findByText("Nothing matches “padel”.");
  expect(screen.getByRole("button", { name: "Ask" })).toBeTruthy();
  const urls = fetched.mock.calls.map(([input]) => String(input));
  expect(urls.filter((u) => u.includes("/api/ask"))).toEqual([]);
});

it("leaves the question box to the main pane on desktop", async () => {
  renderResults(true);
  await screen.findByText("Nothing matches “padel”.");
  expect(screen.queryByRole("button", { name: "Ask" })).toBeNull();
});
