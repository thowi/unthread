import { useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { invalidateWhenIdle, type Rollback } from "./optimistic";

// Every cache a triage action can change, whichever door it was taken from.
// Archive and snooze are marks on MESSAGES, so one action moves items in lists
// that never name the chat or thread it was aimed at: An interest feed collects
// messages from every chat, so archiving a thread empties the cards quoting it.
// Per-site lists drifted from that: All five of them left the interest feeds
// showing a card whose messages were gone. Invalidating a key only refetches
// MOUNTED queries, so listing broadly costs nothing.
export const TRIAGE_KEYS: readonly (readonly unknown[])[] = [
  ["chat-messages"], ["chats"], ["counts"], ["interest"], ["interests"],
  ["muted"], ["snoozed"], ["thread"],
];

/** Refetch every list a triage action can change. For the paths that navigate
 *  away or sit behind a confirm, which don't need the race guard below. */
export function invalidateTriage(qc: QueryClient): void {
  for (const key of TRIAGE_KEYS) qc.invalidateQueries({ queryKey: key });
}

// The shared shape for triage actions that STAY on the current list: Archive,
// snooze, and their toggles. Two things every such action must do, and that are
// easy to forget (the gap that sat in useSnooze until it moved here):
//   1. cancel in-flight list fetches BEFORE the optimistic edit, so a fetch that
//      is already running can't land afterward and clobber the edit;
//   2. refetch only once no other triage mutation is still in flight
//      (invalidateWhenIdle), so two quick actions (or one racing another) can't
//      revive each other with a stale result.
// This hook bakes both in. Actions that NAVIGATE AWAY or run behind a confirm
// modal don't need it (they leave the list, or the modal serializes them) and
// stay written out explicitly (ThreadView/Conversation.archive).
//
// cancelKeys are the caches the optimistic edit touches (cancelled first).
// invalidateKeys are all the caches to refetch once idle (a superset: Snooze
// touches a couple of lists but refetches every list a snooze can change). `drop`
// applies the optimistic edit and returns its rollback, or undefined to skip it
// (e.g. the un-archive direction of a toggle, which just refreshes into view).
export function useTriageMutation<V, R = unknown>(opts: {
  mutationFn: (v: V) => Promise<R>;
  cancelKeys: readonly (readonly unknown[])[];
  invalidateKeys: readonly (readonly unknown[])[];
  drop: (v: V) => Rollback | undefined;
  onDone?: (data: R, v: V) => void;
  onFail?: () => void;
}) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: opts.mutationFn,
    onMutate: async (v) => {
      await Promise.all(opts.cancelKeys.map((k) => qc.cancelQueries({ queryKey: k })));
      return opts.drop(v);
    },
    onError: (_e, _v, rollback) => { (rollback as Rollback | undefined)?.(); opts.onFail?.(); },
    onSuccess: opts.onDone,
    onSettled: () => invalidateWhenIdle(qc, opts.invalidateKeys),
  });
}
