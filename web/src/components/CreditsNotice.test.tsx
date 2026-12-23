import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, expect, it, vi } from "vitest";
import type { AiOutage, BridgeStatus } from "../api/client";
import { CreditsNotice } from "./CreditsNotice";

const google: AiOutage = {
  features: ["Image descriptions", "Voice transcripts"], provider: "gemini",
  since: 1_760_000_000,
};
const openai: AiOutage = {
  features: ["Summaries"], provider: "openai", since: 1_760_000_100,
};

function show(ai_outages: AiOutage[]) {
  const status: BridgeStatus = { ai_outages, ok: true, reason: null, since: null };
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(["bridge-status"], status);
  render(
    <MantineProvider>
      <QueryClientProvider client={client}><CreditsNotice /></QueryClientProvider>
    </MantineProvider>,
  );
}

beforeAll(() => {
  window.matchMedia = (query: string) => ({
    matches: false, media: query, onchange: null,
    addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
  });
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
});

afterEach(cleanup);

it("names the empty account and what it pauses", () => {
  show([google]);
  expect(screen.getByText(/The Google account ran out of credits/).textContent)
    .toContain("Image descriptions, Voice transcripts");
});

it("dismisses one account's notice and keeps the other", () => {
  show([google, openai]);
  fireEvent.click(screen.getAllByRole("button", { name: "Dismiss" })[0]);
  expect(screen.queryByText(/The Google account/)).toBeNull();
  expect(screen.getByText(/The OpenAI account/)).toBeTruthy();
});
