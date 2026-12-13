import { Stack, Text, List } from "@mantine/core";
import { useText } from "../lib/contacts";
import { linkify } from "../lib/linkify";

// The LLM recap (`summary_long`) is a sequence of "Label: text" lines, Issue,
// Details, Conclusion, Plan, Options, and a long tail of one-offs. Labels repeat
// (a long thread's Details: runs over several lines), so consecutive same-label
// lines collapse into one bulleted group rather than repeating the prefix.
type Block = { label: string; items: string[] };

// The prompt forbids these, and the model mostly obeys. When it doesn't, the
// line is a point under the label above it: Never a label of its own, even
// when it happens to contain a colon.
const BULLET = /^[-*•]\s+/;
const LABEL = /^([A-Z][A-Za-z ]{1,24}):\s*(.*)$/;

function parse(text: string): Block[] {
  const blocks: Block[] = [];
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    const last = blocks[blocks.length - 1];
    if (BULLET.test(line) && last) {
      last.items.push(line.replace(BULLET, ""));
      continue;
    }
    const m = line.match(LABEL);
    if (m) {
      const [, label, body] = m;
      if (last && last.label === label) {
        if (body) last.items.push(body);
      } else {
        blocks.push({ label, items: body ? [body] : [] });
      }
    } else if (last?.items.length) {
      // A wrapped line: It continues the point above it.
      last.items[last.items.length - 1] += " " + line;
    } else if (last) {
      last.items.push(line);   // the first point under a bare "Label:" line
    } else {
      blocks.push({ label: "", items: [line] });
    }
  }
  return blocks;
}

// The recap reads at the size the messages under it do: It is prose about the
// same conversation, on the same surface, so a smaller face made it look like
// chrome bolted above the thread rather than the first thing to read.
const FZ = "var(--ut-msg-fz)";

export function ThreadSummary({ text }: { text: string }) {
  const T = useText();
  const blocks = parse(text);
  const render = (s: string) => linkify(T.text(s));
  return (
    <Stack gap="xs">
      {blocks.map((b, i) => (
        // The label is a heading on its own line, never inline with the text it
        // introduces: A long recap is read by scanning the labels down the left
        // edge, and "Details: …" run into the sentence hid them.
        <div key={i}>
          {b.label && <Text fw={700} fz={FZ}>{b.label}</Text>}
          {b.items.length > 1 ? (
            <List fz={FZ} spacing={2} withPadding>
              {b.items.map((it, j) => (
                <List.Item key={j}>{render(it)}</List.Item>
              ))}
            </List>
          ) : (
            <Text fz={FZ}>{render(b.items[0] ?? "")}</Text>
          )}
        </div>
      ))}
    </Stack>
  );
}
