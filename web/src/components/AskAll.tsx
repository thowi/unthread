import { Button, Group, Loader, Stack, Text, TextInput } from "@mantine/core";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api, AskAnswer, AskCitation } from "../api/client";
import { useText } from "../lib/contacts";
import { relDate, absDateTime } from "../lib/dates";
import { messageHref } from "../lib/deepLink";
import { linkify } from "../lib/linkify";

type Turn = { answer: AskAnswer; question: string };

// Kept for the life of the tab, never stored, like ThreadAsk: Coming back to
// the same search shows what you asked, and a reload starts empty.
const asked = new Map<string, Turn[]>();

const FZ = "var(--ut-msg-fz)";

function Chip({ c, n, q }: { c: AskCitation; n: number; q: string }) {
  return (
    <Link
      to={messageHref(c, { q })}
      title={`${c.chat_name ?? c.chat_id} · ${absDateTime(c.ts)}`}
      style={{
        background: "var(--ut-mid)", borderRadius: "var(--mantine-radius-xl)",
        color: "var(--ut-deep)", fontSize: 11, fontWeight: 700,
        margin: "0 1px", padding: "0 6px", textDecoration: "none",
        verticalAlign: "1px",
      }}
    >
      {n}
    </Link>
  );
}

function Answer({ a, q }: { a: AskAnswer; q: string }) {
  const T = useText();
  // `[n]` points at the n-th citation. One the server could not resolve has
  // already been dropped from the text, so a miss here is only a stray bracket.
  const parts = T.text(a.answer).split(/\[(\d+)\]/);
  return (
    <>
      <Text fz={FZ} style={{ whiteSpace: "pre-wrap" }}>
        {parts.map((p, i) => {
          const c = i % 2 ? a.citations[Number(p) - 1] : undefined;
          if (i % 2 === 0) return <span key={i}>{linkify(p)}</span>;
          return c ? <Chip key={i} c={c} n={Number(p)} q={q} /> : `[${p}]`;
        })}
      </Text>
      {a.citations.length > 0 && (
        <Stack gap={2} mt={4}>
          {a.citations.map((c, i) => (
            <Text key={c.msg_id} size="xs" c="dimmed" lineClamp={1}>
              <Chip c={c} n={i + 1} q={q} /> {c.chat_name ?? c.chat_id} · {relDate(c.ts)}
              {c.snippet ? ` · ${T.text(c.snippet)}` : ""}
            </Text>
          ))}
        </Stack>
      )}
    </>
  );
}

// An answer to the search query from all chats, with numbered citations that
// open each message. Paid, so it runs only when asked. Mount with `key={q}`.
export function AskAll({ q }: { q: string }) {
  const T = useText();
  const [turns, setTurns] = useState(() => asked.get(q) ?? []);
  const [question, setQuestion] = useState("");
  // The answer as the model writes it, until the checked one replaces it.
  const [partial, setPartial] = useState("");
  const ask = useMutation({
    mutationFn: (text: string) => {
      setPartial("");
      return api.askAll(
        text, turns.map((t) => ({ answer: t.answer.answer, question: t.question })),
        (piece) => setPartial((p) => p + piece));
    },
    onError: (_e, text) => { if (turns.length) setQuestion(text); },
    onSuccess: (answer, text) => {
      const next = [...turns, { answer, question: text }];
      asked.set(q, next);
      setTurns(next);
    },
  });
  const submit = (text: string) => {
    const t = text.trim();
    if (!t || ask.isPending) return;
    setQuestion("");
    ask.mutate(t);
  };

  return (
    <Stack
      gap="xs"
      style={{
        background: "var(--ut-soft)", borderRadius: "var(--mantine-radius-md)",
        boxShadow: "inset 0 0 0 1px var(--ut-mid)", color: "var(--ut-deep)",
        padding: "8px 12px",
      }}
    >
      {turns.map((t, i) => (
        <div key={i}>
          <Text fw={700} fz={FZ}>{t.question}</Text>
          <Answer a={t.answer} q={q} />
        </div>
      ))}
      {ask.isPending && (
        <div>
          <Text fw={700} fz={FZ}>{ask.variables}</Text>
          {partial && (
            // Its [n] markers are not checked yet: Hidden until the chips come.
            <Text fz={FZ} style={{ whiteSpace: "pre-wrap" }}>
              {T.text(partial.replace(/\s*\[[\d,\s]*(\]|$)/g, ""))}
            </Text>
          )}
          <Group gap={6}>
            <Loader size="xs" type="dots" color="var(--ut-deep)" />
            {!partial && <Text size="xs" c="dimmed">Reading the matching chats…</Text>}
          </Group>
        </div>
      )}
      {ask.isError && <Text c="red" fz="sm">Could not get an answer. Try again.</Text>}
      {turns.length === 0 ? (
        !ask.isPending && (
          <Group justify="space-between" wrap="nowrap">
            <Text size="sm">Answer this from all your chats.</Text>
            <Button size="xs" onClick={() => submit(q)}>Ask</Button>
          </Group>
        )
      ) : (
        <TextInput
          aria-label="Ask a follow-up question"
          onChange={(e) => setQuestion(e.currentTarget.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              submit(question);
            }
          }}
          placeholder="Ask a follow-up…"
          size="sm"
          value={question}
        />
      )}
    </Stack>
  );
}
