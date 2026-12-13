import { Loader, Stack, Text, TextInput } from "@mantine/core";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { api, QaTurn } from "../api/client";
import { useText } from "../lib/contacts";
import { linkify } from "../lib/linkify";

// Kept for the life of the tab, never stored: Leaving a thread and coming back
// shows what you asked, and a reload starts every box empty.
const asked = new Map<number, QaTurn[]>();

const FZ = "var(--ut-msg-fz)";

function Turn({ answer, question }: { answer?: string; question: string }) {
  const T = useText();
  return (
    <div>
      <Text fw={700} fz={FZ}>{question}</Text>
      {answer === undefined
        ? <Loader size="xs" type="dots" color="var(--ut-deep)" />
        : <Text fz={FZ} style={{ whiteSpace: "pre-wrap" }}>{linkify(T.text(answer))}</Text>}
    </div>
  );
}

// Follow-up questions under the thread's summary, answered from its messages.
// Mount with `key={threadId}`, so another thread starts from its own turns.
export function ThreadAsk({ threadId }: { threadId: number }) {
  const [turns, setTurns] = useState(() => asked.get(threadId) ?? []);
  const [question, setQuestion] = useState("");
  const ask = useMutation({
    mutationFn: (q: string) => api.askThread(threadId, q, turns),
    // Back in the box, so Enter asks again.
    onError: (_e, q) => setQuestion(q),
    // Stored even after you left the thread: The answer is there when you return.
    onSuccess: ({ answer }, q) => {
      const next = [...turns, { answer, question: q }];
      asked.set(threadId, next);
      setTurns(next);
    },
  });
  const submit = () => {
    const q = question.trim();
    if (!q || ask.isPending) return;
    setQuestion("");
    ask.mutate(q);
  };

  return (
    <Stack gap="xs" mt="sm">
      {turns.map((t, i) => <Turn key={i} answer={t.answer} question={t.question} />)}
      {ask.isPending && ask.variables && <Turn question={ask.variables} />}
      {ask.isError && (
        <Text c="red" fz="sm">Could not get an answer. Press Enter to try again.</Text>
      )}
      <TextInput
        aria-label="Ask about this thread"
        onChange={(e) => setQuestion(e.currentTarget.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            submit();
          }
        }}
        placeholder="Ask about this thread…"
        size="sm"
        value={question}
      />
    </Stack>
  );
}
