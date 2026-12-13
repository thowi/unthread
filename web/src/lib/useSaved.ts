import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";

// Save/un-save (bookmark) messages, mirroring ~/Code/news' useBookmark but at the
// message level and single-user. Holds an optimistic override keyed by msg_id so
// the bookmark icon flips instantly (and the Saved view drops a row the moment
// it's un-saved); the server flag is the source of truth on the next read. The
// POST is an idempotent set, so a double-tap is harmless. On success we
// invalidate ["saved"] (and ["counts"], the Saved badge) so the Saved view
// reflects the change on its next read.
export function useSaveToggle() {
  const qc = useQueryClient();
  const [override, setOverride] = useState<Map<number, boolean>>(new Map());

  const isSaved = (m: { msg_id: number; saved?: boolean }) =>
    override.has(m.msg_id) ? !!override.get(m.msg_id) : !!m.saved;

  const toggle = (msgId: number, next: boolean) => {
    setOverride((o) => new Map(o).set(msgId, next));
    api.saveMessage(msgId, next).then(
      () => {
        qc.invalidateQueries({ queryKey: ["saved"] });
        qc.invalidateQueries({ queryKey: ["counts"] });
      },
      () => setOverride((o) => new Map(o).set(msgId, !next)), // revert on failure
    );
  };

  return { isSaved, toggle };
}
