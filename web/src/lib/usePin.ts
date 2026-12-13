import { useCallback } from "react";
import { useMutation, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { api, ChatMessages, ChatPage } from "../api/client";
import { optimisticEdit } from "./optimistic";

// Pin / unpin a chat, here and on WhatsApp (the bridge carries it there). Not
// triage: Nothing leaves a list, so there is no race guard and no Undo. Pinning
// again is the undo.
export function usePin() {
  const qc = useQueryClient();
  const pin = useMutation({
    mutationFn: ({ chatId, pinned }: { chatId: string; pinned: boolean }) =>
      api.pinChat(chatId, pinned),
    onMutate: ({ chatId, pinned }) => {
      const list = optimisticEdit<ChatPage>(qc, ["chats"], (d) => ({
        ...d,
        chats: d.chats.map((c) => c.chat_id === chatId ? { ...c, pinned } : c),
      }));
      const feed = optimisticEdit<InfiniteData<ChatMessages>>(
        qc, ["chat-messages", chatId], (d) => ({
          ...d, pages: d.pages.map((p) => ({ ...p, pinned })),
        }));
      return () => { list(); feed(); };
    },
    onError: (_e, { pinned }, rollback) => {
      rollback?.();
      notifications.show({
        color: "red", message: `Couldn't ${pinned ? "pin" : "unpin"}`, autoClose: 2500,
      });
    },
    onSettled: (_r, _e, { chatId }) => {
      qc.invalidateQueries({ queryKey: ["chats"] });
      qc.invalidateQueries({ queryKey: ["chat-messages", chatId] });
    },
  });
  const { mutate } = pin;
  const togglePin = useCallback(
    (chatId: string, pinned: boolean) => mutate({ chatId, pinned: !pinned }),
    [mutate]);
  return { togglePin };
}
