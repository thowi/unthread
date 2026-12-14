import { forwardRef, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  ActionIcon, Box, Button, Group, Image, Paper, Popover, Stack, Text, Textarea,
  TextInput, Tooltip,
} from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { useQuery } from "@tanstack/react-query";
import { IconClock, IconSend, IconX } from "@tabler/icons-react";
import { api, ChatPerson, MessageOut } from "../api/client";
import { useText } from "../lib/contacts";
import { swapAtCaret, Swap } from "../lib/emoticons";
import { applyMention, matchPeople, mentionAt, mentionCodec } from "../lib/mentions";
import type { Attachment } from "../lib/useSend";

// WhatsApp's six default reactions. The last resort only: the server ranks my
// own emoji first and fills the rest of the picker from the archive's, so these
// are reached for by an archive with almost no emoji in it. Picking the same
// emoji again clears it (WhatsApp semantics).
const REACTIONS = ["👍", "❤️", "😂", "😮", "😢", "🙏"] as const;

// How many emoji the picker offers, and how they sit on a wide screen: Three
// rows of 6 / 6 / 5, with the free-form input as the 18th cell.
const SLOTS = 17;
const COLS = 6;
// One picker cell, square. 44px on a wide screen is the WCAG 2.5.5 (AAA) and
// Apple HIG target size: A comfortable mouse target that still reads as a row
// of icons. The phone row keeps the smaller cell, because it scrolls sideways
// and taller cells there cover the message the reaction is about.
const BTN_WIDE = 44;
const BTN_NARROW = 34;

// A reaction must be a single emoji: Any Extended_Pictographic codepoint and no
// letters/digits. Guards the free-form input so a stray "X" can't be sent as a
// reaction (an odd-client fingerprint). Mirrors server.py `_is_emoji_reaction`.
function isEmojiReaction(s: string): boolean {
  if (!s || /[\p{L}\p{N}]/u.test(s)) return false;
  return /[\p{Extended_Pictographic}\p{Regional_Indicator}]/u.test(s);
}

/** The picker's emoji, best first, and whether the ranking has actually arrived.
 *  Ranked server-side (emoji_stats.py) from the last year of reactions: The ones
 *  I react with, then the archive's to fill out the row, which is what keeps the
 *  picker the same size whether I have used seven emoji or seventy. Cached for
 *  the session, so this is the defaults alone only on a cold open: A valid
 *  picker, just not a personal one. */
function usePickerEmoji(): [string[], boolean] {
  const { data } = useQuery({
    queryKey: ["emoji"],
    queryFn: api.topEmoji,
    staleTime: Infinity,
    gcTime: Infinity,
  });
  const out = (data ?? []).slice(0, SLOTS);
  // The defaults are the floor under an empty archive, not the usual filler,
  // the server has already filled from the archive's own emoji.
  for (const e of REACTIONS) {
    if (out.length >= SLOTS) break;
    if (!out.includes(e)) out.push(e);
  }
  return [out, data !== undefined];
}

// The reaction picker: My 17 most-used emoji plus a free-form input for any
// other emoji WhatsApp accepts. Fully keyboard-driven: Opens with the first
// emoji focused, ←/→ roam the whole picker (the trailing input is the last stop,
// wrapping back to the first emoji), ↑/↓ move a row on a wide screen, Enter
// picks. Reachable via `q` and the per-message react button. The `p` padding
// keeps the focus ring off the modal edges.
export function ReactionRow({ onPick }: { onPick: (emoji: string) => void }) {
  // One scrollable row on a phone: Three rows of thumb-sized buttons would eat
  // the message they are about.
  const narrow = useMediaQuery("(max-width: 899px)") ?? false;
  const btn = narrow ? BTN_NARROW : BTN_WIDE;
  const glyph = narrow ? 20 : 24;   // the emoji itself, sized off the cell
  const [emoji, ranked] = usePickerEmoji();
  const btnRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const inputRef = useRef<HTMLInputElement>(null);
  const [custom, setCustom] = useState("");
  const [invalid, setInvalid] = useState(false);

  // On a cold open the ranking is still in flight, so data-autofocus has already
  // fired on whichever default sat in slot 0. Put focus back on the first emoji
  // when the real list lands, so `q` → Enter is my most-used one either way.
  useEffect(() => {
    if (ranked && btnRefs.current.includes(document.activeElement as HTMLButtonElement)) {
      btnRefs.current[0]?.focus();
    }
  }, [ranked]);

  // Roving focus over slots 0..N-1 (emoji) + N (the input), wrapping both ways.
  const focusSlot = (i: number) => {
    const n = emoji.length;
    const s = ((i % (n + 1)) + (n + 1)) % (n + 1);
    if (s === n) inputRef.current?.focus();
    else btnRefs.current[s]?.focus();
  };

  const onSlotKey = (ev: React.KeyboardEvent, i: number) => {
    const step = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: COLS, ArrowUp: -COLS }[
      ev.key as string];
    // Up/down only mean something where there are rows to move between.
    if (!step || (narrow && Math.abs(step) === COLS)) return;
    ev.preventDefault();
    focusSlot(i + step);
  };

  const input = (
    <TextInput
      ref={inputRef}
      w={btn}
      placeholder="…"
      aria-label="React with another emoji"
      value={custom}
      error={invalid}
      styles={{ input: {
        fontSize: glyph, height: btn, padding: 0, textAlign: "center",
      } }}
      onChange={(ev) => { setCustom(ev.currentTarget.value); setInvalid(false); }}
      onKeyDown={(ev) => {
        const atStart =
          ev.currentTarget.selectionStart === 0 &&
          ev.currentTarget.selectionEnd === 0;
        if (ev.key === "Enter") {
          ev.preventDefault();
          const v = custom.trim();
          if (isEmojiReaction(v)) onPick(v);
          else setInvalid(true);
        } else if (ev.key === "ArrowLeft" && atStart) {
          ev.preventDefault();
          focusSlot(emoji.length - 1);
        } else if (!atStart) {
          ev.stopPropagation();   // typing an emoji is not navigation
        } else {
          onSlotKey(ev, emoji.length);
        }
      }}
    />
  );

  const buttons = emoji.map((e, i) => (
    <ActionIcon
      key={e}
      ref={(el) => (btnRefs.current[i] = el)}
      // Mantine's FocusTrap honors data-autofocus: open with the first emoji
      // focused so `q` → arrows → Enter needs no click.
      data-autofocus={i === 0 ? true : undefined}
      variant="subtle"
      size={btn}
      aria-label={`React ${e}`}
      onClick={() => onPick(e)}
      onKeyDown={(ev) => onSlotKey(ev, i)}
    >
      <span style={{ fontSize: glyph }}>{e}</span>
    </ActionIcon>
  ));

  // The phone row scrolls sideways rather than wrapping, so the picker stays one
  // line high whatever it holds.
  if (narrow) {
    return (
      <Group gap={4} wrap="nowrap" p={6} style={{ overflowX: "auto" }}>
        {buttons}
        {input}
      </Group>
    );
  }
  return (
    <Box
      p={6}
      style={{
        display: "grid",
        gap: 6,
        gridTemplateColumns: `repeat(${COLS}, ${btn}px)`,
        justifyItems: "center",
      }}
    >
      {buttons}
      {input}
    </Box>
  );
}

// How many names the @-picker shows at once. Enough to recognise the one you
// meant without turning the composer into a list you have to read.
const MENTION_SLOTS = 6;

// What the highlight layer copies off the box, so its text wraps exactly where
// the box's does and each mention's tint sits under the name it marks.
const MIRRORED = [
  "borderBottomWidth", "borderLeftWidth", "borderRightWidth", "borderTopWidth",
  "fontFamily", "fontSize", "fontWeight", "letterSpacing", "lineHeight",
  "paddingBottom", "paddingLeft", "paddingTop", "tabSize", "wordSpacing",
] as const;

// Setting the box's text goes through the parent, so a caret we chose only
// survives if we put it back after that render. rAF lands after it.
function setCaret(ta: HTMLTextAreaElement, at: number): void {
  requestAnimationFrame(() => { ta.selectionStart = ta.selectionEnd = at; });
}

// What a datetime-local input holds: Local wall-clock time, "YYYY-MM-DDTHH:mm".
function localInput(d: Date): string {
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
    + `T${p(d.getHours())}:${p(d.getMinutes())}`;
}

// The time the picker offers first: Tomorrow at 9, the usual reason to wait.
function tomorrowMorning(): Date {
  const d = new Date();
  d.setDate(d.getDate() + 1);
  d.setHours(9, 0, 0, 0);
  return d;
}

// The server wants a send-later at least this far ahead (_SCHEDULE_MIN_LEAD_S).
const MIN_LEAD_MS = 60_000;

// Send later: A clock beside Send that opens a date and time picker. The
// browser's own datetime-local input, which already speaks the viewer's locale
// and has a native picker on a phone.
function ScheduleButton(
  { disabled, onSchedule }: { disabled: boolean; onSchedule: (at: Date) => void },
) {
  const [opened, setOpened] = useState(false);
  const [value, setValue] = useState("");
  const at = value ? new Date(value) : null;   // no offset, so local time
  const valid = !!at && at.getTime() > Date.now() + MIN_LEAD_MS;
  const submit = () => {
    if (!at || !valid) return;
    onSchedule(at);
    setOpened(false);
  };
  return (
    <Popover
      opened={opened} onChange={setOpened} position="top-end" shadow="md"
      trapFocus withArrow
    >
      <Tooltip label="Send later" openDelay={400}>
        <Popover.Target>
          <ActionIcon
            variant="subtle" color="gray" size="lg" aria-label="Send later"
            disabled={disabled}
            onClick={() => {
              setValue(localInput(tomorrowMorning()));
              setOpened((o) => !o);
            }}
          >
            <IconClock size={18} />
          </ActionIcon>
        </Popover.Target>
      </Tooltip>
      <Popover.Dropdown>
        <Stack gap="xs">
          <TextInput
            data-autofocus
            type="datetime-local"
            label="Send at"
            min={localInput(new Date())}
            value={value}
            error={value && !valid ? "Pick a time at least a minute ahead" : undefined}
            onChange={(e) => setValue(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                submit();
              }
            }}
          />
          <Button size="xs" disabled={!valid} onClick={submit}>Schedule</Button>
        </Stack>
      </Popover.Dropdown>
    </Popover>
  );
}

type Props = {
  chatName: string | null;
  replyTo: MessageOut | null;
  // The message this box is currently rewriting, if any. Mutually exclusive with
  // replyTo: You are either answering something or correcting your own.
  editing: MessageOut | null;
  value: string;
  onChange: (v: string) => void;
  onSend: () => void;
  onSendArchive: () => void;
  // Send later, at `at`. Offered for a message only: Not while editing, and not
  // with pictures waiting, which the server won't hold.
  onSchedule?: (at: Date) => void;
  onClearReply: () => void;
  onCancelEdit: () => void;
  // The pasted pictures waiting to go, and the two ways they change: `onAttach`
  // is handed the clipboard's (or a drop's) files and says whether it took any,
  // and `onClearAttachment` drops one by index, or all of them with no index.
  attachments?: Attachment[];
  onAttach?: (files: FileList | File[] | null) => boolean;
  onClearAttachment?: (index?: number) => void;
  // Who `@` can offer in this chat. Empty in a 1:1, where there is nobody to
  // single out.
  people?: ChatPerson[];
  busy?: boolean;
};

// The always-visible send bar pinned under a thread/chat message list. `a` focuses
// it; `r` fills replyTo (a quoted preview strip appears above the input). Enter
// sends, ⌘/Ctrl+Enter sends and archives (Gmail), Shift+Enter (or Alt+Enter)
// inserts a newline (box grows), Esc clears any reply context (then blurs,
// handled by the caller).
export const Composer = forwardRef<HTMLTextAreaElement, Props>(function Composer(
  { chatName, replyTo, editing, value, onChange, onSend, onSendArchive, onSchedule,
    onClearReply, onCancelEdit, attachments = [], onAttach, onClearAttachment,
    people = [], busy },
  ref,
) {
  const T = useText();
  // The last emoticon swapped for an emoji, if it is still the newest thing in
  // the box. Backspace on it puts the typed characters back, which is the only
  // way left to write a literal `:)`.
  const swapped = useRef<(Swap & { was: string; wasCaret: number }) | null>(null);
  // The box itself. The parent owns the forwarded ref (it focuses the composer
  // from a keyboard shortcut), and the @-picker needs the same node to read the
  // caret off, so both are set from one callback below.
  const composerBox = useRef<HTMLTextAreaElement | null>(null);
  // Behind the box: The same text in transparent ink, with each mention tinted.
  // A textarea cannot style part of its text, so the tint is painted under it.
  const highlight = useRef<HTMLDivElement | null>(null);

  // `value` is the wire format, `@<digits>`, and the box shows `@<name>`. Every
  // edit converts back, so the parent's draft, edit and send never see a name.
  const codec = mentionCodec(people);
  const shown = codec.toDisplay(value);
  const emit = (text: string) => onChange(codec.toWire(text));

  // The @-token being typed, and which name in the list is picked. Null while
  // no `@` is open, which is also what Esc and a completed pick put it back to.
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null);
  const [mentionAt_, setMentionAt] = useState(0);
  const matches = mention ? matchPeople(people, mention.query, MENTION_SLOTS) : [];
  const picked = Math.min(mentionAt_, Math.max(0, matches.length - 1));

  // Re-read the token under the caret after anything that could have moved it.
  // Only where there is somebody to offer: A 1:1 has no @-picker at all.
  const syncMention = (ta: HTMLTextAreaElement) => {
    const at = people.length && ta.selectionStart === ta.selectionEnd
      ? mentionAt(ta.value, ta.selectionStart) : null;
    setMention(at);
    if (!at) setMentionAt(0);
  };

  const pickMention = (p: ChatPerson) => {
    const ta = composerBox.current;
    if (!mention || !ta) return;
    // The name goes in the box, and emit turns it into the digits WhatsApp puts
    // in the text. A person with no name is the digits either way.
    const next = applyMention(ta.value, mention.start, ta.selectionStart, p.name);
    emit(next.text);
    setCaret(ta, next.caret);
    setMention(null);
    setMentionAt(0);
  };

  const onType = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const ta = e.currentTarget;
    const was = ta.value;
    const wasCaret = ta.selectionStart;
    // Mid-composition (an IME, Android's autocorrect) the box's text is not
    // settled yet, and rewriting it there corrupts what is being composed.
    const swap = (e.nativeEvent as InputEvent).isComposing
      ? null : swapAtCaret(was, wasCaret);
    swapped.current = swap && { ...swap, was, wasCaret };
    emit(swap ? swap.text : was);
    if (swap) setCaret(ta, swap.caret);
    syncMention(ta);
  };

  // Backspace straight after a swap, with nothing typed since, undoes it.
  const undoSwap = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    const s = swapped.current;
    const ta = e.currentTarget;
    if (!s || ta.value !== s.text
        || ta.selectionStart !== s.caret || ta.selectionEnd !== s.caret) return;
    e.preventDefault();
    swapped.current = null;
    emit(s.was);
    setCaret(ta, s.wasCaret);
  };

  // A picture is a message on its own: WhatsApp sends one with no caption, and
  // requiring text to enable the button would make the thumbnail look stuck.
  const canSend = (value.trim().length > 0 || attachments.length > 0) && !busy;

  // Keep the layer lined up with the box: Its font and padding (which follow
  // the breakpoints), the scrollbar a long message adds, and the scroll offset.
  useLayoutEffect(() => {
    const ta = composerBox.current;
    const hl = highlight.current;
    if (!ta || !hl) return;
    const cs = getComputedStyle(ta);
    for (const k of MIRRORED) hl.style[k] = cs[k];
    const bars = ta.offsetWidth - ta.clientWidth
      - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
    hl.style.paddingRight = `${parseFloat(cs.paddingRight) + bars}px`;
    hl.scrollTop = ta.scrollTop;
  });
  return (
    <Paper
      withBorder
      p="xs"
      style={{
        position: "sticky", bottom: 0, zIndex: 2,
        background: "var(--mantine-color-body)",
      }}
    >
      {editing && (
        // A different colour and a different verb from the reply strip: The two
        // strips sit in the same place and do opposite things to the same box,
        // and hitting Enter on the wrong one rewrites a message you meant to
        // answer. The original text is here in the box, so the strip only has to
        // name what is happening.
        <Group
          justify="space-between"
          wrap="nowrap"
          mb={6}
          pl="xs"
          style={{ borderLeft: "3px solid var(--ut-accent)" }}
        >
          <Text size="xs" c="brand" fw={600}>
            Editing your message · Enter saves, Esc cancels
          </Text>
          <ActionIcon
            variant="subtle" color="gray" aria-label="Cancel edit"
            onClick={onCancelEdit}
          >
            <IconX size={16} />
          </ActionIcon>
        </Group>
      )}
      {replyTo && (
        <Group
          justify="space-between"
          wrap="nowrap"
          mb={6}
          pl="xs"
          style={{ borderLeft: "3px solid var(--mantine-color-brand-5)" }}
        >
          <div style={{ minWidth: 0 }}>
            <Text size="xs" c="brand" fw={600}>
              Replying to {replyTo.from_me ? "yourself" : T.name(replyTo.sender) || "message"}
            </Text>
            <Text size="xs" c="dimmed" lineClamp={1}>
              {replyTo.is_media ? "📎 media" : T.rich(replyTo.body) || "message"}
            </Text>
          </div>
          <ActionIcon variant="subtle" color="gray" aria-label="Cancel reply" onClick={onClearReply}>
            <IconX size={16} />
          </ActionIcon>
        </Group>
      )}
      {attachments.length > 0 && (
        // Above the box rather than inside it: The caption is still ordinary
        // text you type and edit, and what is about to be sent with it should be
        // visible without being in the way of the cursor.
        //
        // A row that scrolls sideways rather than wrapping, so a handful of
        // screenshots can't push the box you are typing in off the screen. Each
        // one goes as its own message, in this order, and only the first
        // carries the caption.
        <Group gap="xs" wrap="nowrap" mb={6} pt={8} style={{ overflowX: "auto" }}>
          {attachments.map((a, i) => (
            <div
              key={a.url}
              style={{ position: "relative", flex: "none", lineHeight: 0 }}
            >
              <Image
                src={a.url}
                alt={a.file.name || `pasted image ${i + 1}`}
                h={56} w="auto" mah={56} fit="contain"
                radius="sm"
              />
              {/* `md` (34px), not the 44 the HIG asks for: This sits ON a 56px
                  thumbnail, and a 44px badge would cover most of the picture it
                  is meant to let you check. The same trade the reaction row
                  makes. */}
              <ActionIcon
                size="md" radius="xl" variant="filled" color="dark"
                aria-label={`Remove image ${i + 1}`}
                onClick={() => onClearAttachment?.(i)}
                style={{ position: "absolute", right: -8, top: -8 }}
              >
                <IconX size={16} />
              </ActionIcon>
            </div>
          ))}
        </Group>
      )}
      {matches.length > 0 && (
        // Above the box, not below it: The box is pinned to the bottom of the
        // screen, so there is nothing under it to open into.
        <Paper
          withBorder
          shadow="md"
          radius="md"
          p={4}
          role="listbox"
          aria-label="Mention someone"
          style={{
            bottom: "calc(100% - 6px)", left: 8, maxWidth: 340,
            position: "absolute", right: 8, zIndex: 3,
          }}
        >
          {matches.map((person, i) => (
            <Group
              key={person.id}
              role="option"
              aria-selected={i === picked}
              gap="xs"
              wrap="nowrap"
              px={8}
              py={6}
              // mousedown, not click: The box's blur closes this picker, and a
              // click fires after it. Suppressing the default keeps the caret
              // where it was, which is what the insert is measured from.
              onMouseDown={(ev: React.MouseEvent) => {
                ev.preventDefault();
                pickMention(person);
              }}
              onMouseEnter={() => setMentionAt(i)}
              style={{
                background: i === picked ? "var(--ut-soft)" : undefined,
                borderRadius: "var(--mantine-radius-sm)",
                cursor: "pointer",
              }}
            >
              <Text size="sm" fw={500} lineClamp={1}>{person.name}</Text>
            </Group>
          ))}
        </Paper>
      )}
      <Group gap="xs" wrap="nowrap" align="flex-end">
        <Textarea
          ref={(el) => {
            composerBox.current = el;
            if (typeof ref === "function") ref(el);
            else if (ref) ref.current = el;
          }}
          flex={1}
          autosize
          minRows={1}
          maxRows={6}
          // The bubble's own type, so what you are writing is already the size
          // it will be once it is up there. Transparent, so the mention tint
          // painted behind it shows through.
          styles={{ input: {
            background: "transparent", fontSize: "var(--ut-msg-fz)", lineHeight: 1.45,
          } }}
          inputContainer={(box) => (
            <div style={{ position: "relative" }}>
              <div
                ref={highlight}
                aria-hidden
                style={{
                  borderColor: "transparent", borderStyle: "solid",
                  boxSizing: "border-box", color: "transparent", inset: 0,
                  overflow: "hidden", overflowWrap: "break-word",
                  pointerEvents: "none", position: "absolute", whiteSpace: "pre-wrap",
                }}
              >
                {codec.parts(shown).map((part, i) => (part.mention ? (
                  <mark
                    key={i}
                    style={{
                      background: "var(--ut-mid)", borderRadius: 4,
                      boxDecorationBreak: "clone", color: "transparent",
                      WebkitBoxDecorationBreak: "clone",
                    }}
                  >
                    {part.text}
                  </mark>
                ) : part.text))}
              </div>
              {box}
            </div>
          )}
          placeholder={editing ? "Edit your message…"
            : attachments.length ? "Add a caption…"
            : replyTo ? "Reply…" : `Message ${chatName ?? "chat"}…`}
          value={shown}
          onChange={onType}
          // A screenshot is on the clipboard as a FILE, alongside whatever text
          // came with it. Take the picture and let the text paste as text, so
          // copying an image out of a page still gives you its caption.
          onPaste={(e) => {
            if (onAttach?.(e.clipboardData?.files ?? null)) e.preventDefault();
          }}
          onDragOver={(e) => { if (onAttach) e.preventDefault(); }}
          onDrop={(e) => {
            if (onAttach?.(e.dataTransfer?.files ?? null)) e.preventDefault();
          }}
          // A click or an arrow key can leave the caret in (or out of) an
          // @-token without changing a character, so the token is re-read here
          // too, after the browser has moved it.
          onSelect={(e) => syncMention(e.currentTarget)}
          onScroll={(e) => {
            if (highlight.current) highlight.current.scrollTop = e.currentTarget.scrollTop;
          }}
          onBlur={() => setMention(null)}
          onKeyDown={(e) => {
            // The @-picker owns the arrows, Enter and Tab while it is open: It
            // is the innermost thing on screen, and Enter there completes a name
            // rather than sending a message half-typed.
            if (matches.length > 0) {
              if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                e.preventDefault();
                const step = e.key === "ArrowDown" ? 1 : -1;
                const n = matches.length;
                setMentionAt((((picked + step) % n) + n) % n);
                return;
              }
              if (e.key === "Enter" || e.key === "Tab") {
                e.preventDefault();
                pickMention(matches[picked]);
                return;
              }
              if (e.key === "Escape") {
                e.preventDefault();
                setMention(null);
                return;
              }
            }
            // Enter sends. Shift+Enter inserts a newline via the textarea default.
            // Alt+Enter should too, but the browser doesn't insert one for it, so
            // do it by hand at the caret. Both checked before the send branch.
            // ⌘/Ctrl+Enter is Gmail's send+archive: the reply was the last thing
            // this conversation needed, so it also leaves the list in one stroke.
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
              e.preventDefault();
              // While editing there is nothing to archive: No new message
              // arrives, so ⌘Enter is just a save, same as Enter.
              if (canSend) (editing ? onSend : onSendArchive)();
            } else if (e.key === "Enter" && e.altKey && !e.shiftKey) {
              e.preventDefault();
              const { selectionStart: s, selectionEnd: end } = e.currentTarget;
              emit(shown.slice(0, s) + "\n" + shown.slice(end));
              setCaret(e.currentTarget, s + 1);
            } else if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              if (canSend) onSend();
            } else if (e.key === "Backspace") {
              undoSwap(e);
            } else if (e.key === "Escape"
                       && (editing || replyTo || attachments.length)) {
              e.preventDefault();
              // One thing per press, innermost first: The last picture you
              // pasted is the first thing Esc takes back, so a batch unwinds in
              // the order you built it.
              if (attachments.length) onClearAttachment?.(attachments.length - 1);
              else if (editing) onCancelEdit();
              else onClearReply();
            }
          }}
        />
        {onSchedule && !editing && !attachments.length && (
          <ScheduleButton disabled={!canSend} onSchedule={onSchedule} />
        )}
        <Tooltip
          label={editing ? "Save edit (Enter)"
            : "Send (Enter) · send + archive (⌘Enter)"}
          openDelay={400}
        >
          <ActionIcon
            variant="filled"
            color="brand"
            size="lg"
            aria-label={editing ? "Save edit" : "Send"}
            disabled={!canSend}
            loading={busy}
            onClick={onSend}
          >
            <IconSend size={18} />
          </ActionIcon>
        </Tooltip>
      </Group>
    </Paper>
  );
});
