import { useQueryClient } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { api, ThreadPage } from "../api/client";
import { showUndoable } from "./undo";
import { dropThreadFromFeed, optimisticEdit, type Rollback } from "./optimistic";
import { useTriageMutation, invalidateTriage, TRIAGE_KEYS } from "./triage";

// Mute / unmute threads: The standing hide, next to archive (until new
// activity) and snooze (until a time). A muted thread leaves every list and
// stays gone however many messages arrive. The Muted view is the way back.
//
// Threads only: There is no chat-level mute (a chat you never want to see, you
// leave). Both directions stay on their list, so both go through
// useTriageMutation for the cancel-then-invalidate-when-idle race guards.
export function useMute() {
  const qc = useQueryClient();
  const refresh = () => invalidateTriage(qc);
  const failToast = (verb: string) =>
    notifications.show({ color: "red", message: `Couldn't ${verb}`, autoClose: 2500 });

  const dropFromMuted = (id: number): Rollback =>
    optimisticEdit<ThreadPage>(qc, ["muted"], (d) =>
      ({ ...d, threads: d.threads.filter((t) => t.thread_id !== id) }));

  // Mute offers an Undo even though it is meant to be permanent: That is
  // precisely why: it's the one triage action a stray keystroke can't otherwise
  // walk back, since the thread doesn't reappear on its own.
  const muteThread = useTriageMutation({
    mutationFn: (id: number) => api.muteThread(id),
    cancelKeys: [["chat-messages"]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (id) => dropThreadFromFeed(qc, id),
    onDone: (_r, id) =>
      showUndoable("Thread muted", () => api.unmuteThread(id).then(refresh)),
    onFail: () => failToast("mute"),
  });
  const unmuteThread = useTriageMutation({
    mutationFn: (id: number) => api.unmuteThread(id),
    cancelKeys: [["muted"]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (id) => dropFromMuted(id),
    onFail: () => failToast("unmute"),
  });

  // `mutate` is stable (react-query memoizes it), so these wire straight into
  // useListNav without a useCallback.
  return { muteThread: muteThread.mutate, unmuteThread: unmuteThread.mutate };
}
