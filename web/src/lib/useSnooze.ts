import { useQueryClient } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { api, nextSixAm, ChatPage, SnoozedPage } from "../api/client";
import { showUndoable } from "./undo";
import { dropThreadFromFeed, optimisticEdit, type Rollback } from "./optimistic";
import { useTriageMutation, invalidateTriage, TRIAGE_KEYS } from "./triage";

// A short, human label for a snooze wake time: "6:00 AM" if it's later today,
// "6:00 AM tomorrow" for the usual next-morning case, else "Mon 6:00 AM".
export function snoozeUntilLabel(ts: number, now: Date = new Date()): string {
  const d = new Date(ts * 1000);
  const time = d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  const startOfDay = (x: Date) =>
    new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((startOfDay(d) - startOfDay(now)) / 86_400_000);
  if (days <= 0) return time;
  if (days === 1) return `${time} tomorrow`;
  return `${d.toLocaleDateString(undefined, { weekday: "short" })} ${time}`;
}

// Snooze / unsnooze threads and chats: The time-boxed cousin of archive. Each
// stays on the current list, so each goes through useTriageMutation, which cancels
// the caches the optimistic drop touches (cancelKeys) and refetches every affected
// list only once no other triage action is in flight (invalidateKeys = TRIAGE_KEYS)
// - so two quick snoozes, or a snooze racing an archive, can't revive each other.
// Wake time = the next local 6am (nextSixAm). A new message wakes it earlier (server).
export function useSnooze() {
  const qc = useQueryClient();
  const refresh = () => invalidateTriage(qc);
  const failToast = (verb: string) =>
    notifications.show({ color: "red", message: `Couldn't ${verb}`, autoClose: 2500 });

  // Optimistic drops. A snoozed item leaves every normal list (it lives only in
  // the Snoozed view). An unsnoozed item leaves Snoozed. Each returns a rollback.
  const dropChatFromLists = (chatId: string): Rollback =>
    optimisticEdit<ChatPage>(qc, ["chats"], (d) =>
      ({ ...d, chats: d.chats.filter((c) => c.chat_id !== chatId) }));
  // Waking a chat wakes every thread in it (see unsnooze_chat), so both halves of
  // the Snoozed page lose it: The chat card and its whole thread group.
  const dropChatFromSnoozed = (chatId: string): Rollback =>
    optimisticEdit<SnoozedPage>(qc, ["snoozed"], (d) => ({
      ...d,
      chats: d.chats.filter((c) => c.chat_id !== chatId),
      threads: d.threads.filter((t) => t.chat_id !== chatId),
    }));
  const dropThreadFromSnoozed = (id: number): Rollback =>
    optimisticEdit<SnoozedPage>(qc, ["snoozed"], (d) =>
      ({ ...d, threads: d.threads.filter((t) => t.thread_id !== id) }));

  const snoozeThread = useTriageMutation({
    mutationFn: (id: number) => api.snoozeThread(id, nextSixAm()),
    cancelKeys: [["chat-messages"]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (id) => dropThreadFromFeed(qc, id),
    onDone: (r, id) =>
      showUndoable(`Snoozed until ${snoozeUntilLabel(r.snooze_until)}`,
        () => api.unsnoozeThread(id).then(refresh)),
    onFail: () => failToast("snooze"),
  });
  const snoozeChat = useTriageMutation({
    mutationFn: (chatId: string) => api.snoozeChat(chatId, nextSixAm()),
    cancelKeys: [["chats"]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (chatId) => dropChatFromLists(chatId),
    onDone: (r, chatId) =>
      showUndoable(`Snoozed until ${snoozeUntilLabel(r.snooze_until)}`,
        () => api.unsnoozeChat(chatId).then(refresh)),
    onFail: () => failToast("snooze"),
  });
  const unsnoozeThread = useTriageMutation({
    mutationFn: (id: number) => api.unsnoozeThread(id),
    cancelKeys: [["snoozed"]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (id) => dropThreadFromSnoozed(id),
    onFail: () => failToast("unsnooze"),
  });
  const unsnoozeChat = useTriageMutation({
    mutationFn: (chatId: string) => api.unsnoozeChat(chatId),
    cancelKeys: [["snoozed"]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (chatId) => dropChatFromSnoozed(chatId),
    onFail: () => failToast("unsnooze"),
  });

  // `mutate` is a stable reference (react-query memoizes it), so callers can wire
  // these straight into useListNav / onSnooze without a useCallback wrapper.
  return {
    snoozeThread: snoozeThread.mutate,
    snoozeChat: snoozeChat.mutate,
    unsnoozeThread: unsnoozeThread.mutate,
    unsnoozeChat: unsnoozeChat.mutate,
  };
}
