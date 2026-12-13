import { useState, useSyncExternalStore } from "react";

// Remember a small UI choice (e.g. a sort mode) across view switches AND page
// reloads, so navigating away and back doesn't reset it. Backed by localStorage;
// falls back gracefully if storage is unavailable (private mode, quota).
export function usePersisted<T extends string>(
  key: string,
  fallback: T,
): [T, (v: T) => void] {
  const [val, setVal] = useState<T>(() => {
    try {
      return (localStorage.getItem(key) as T | null) ?? fallback;
    } catch {
      return fallback;
    }
  });
  const set = (v: T) => {
    setVal(v);
    try {
      localStorage.setItem(key, v);
    } catch {
      /* ignore */
    }
  };
  return [val, set];
}

function readDraft(key: string | null): string {
  if (!key) return "";
  try {
    return localStorage.getItem(key) ?? "";
  } catch {
    return "";
  }
}

// An unsent composer draft, kept per chat/thread so navigating away doesn't lose
// it (WhatsApp keeps drafts too). Two reasons this isn't just usePersisted:
//
//   - It re-reads when `key` changes. Switching chats keeps the same component
//     mounted, so a mount-time initializer would leave one chat's draft sitting
//     in the next chat's composer, and the first keystroke would save it there.
//   - It DELETES on empty instead of storing "", so sending a message clears the
//     draft rather than leaving a stale key per chat ever visited.
export function useDraft(key: string | null): [string, (v: string) => void] {
  const [saved, setSaved] = useState(() => ({ key, text: readDraft(key) }));
  // Reset during render (the React-sanctioned way to derive state from a prop):
  // an effect would flash the previous chat's draft for a frame first.
  let current = saved;
  if (saved.key !== key) {
    current = { key, text: readDraft(key) };
    setSaved(current);
  }
  const set = (text: string) => {
    setSaved({ key, text });
    if (!key) return;
    try {
      if (text) localStorage.setItem(key, text);
      else localStorage.removeItem(key);
    } catch {
      /* ignore */
    }
    if (key.startsWith(CHAT_DRAFT)) {
      noteChatDraft(key.slice(CHAT_DRAFT.length), !!text);
    }
  };
  return [current.text, set];
}

const CHAT_DRAFT = "draft:chat:";

export const chatDraftKey = (chatId: string) => CHAT_DRAFT + chatId;

function readDraftChats(): ReadonlySet<string> {
  const ids = new Set<string>();
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k?.startsWith(CHAT_DRAFT)) ids.add(k.slice(CHAT_DRAFT.length));
    }
  } catch {
    /* ignore */
  }
  return ids;
}

let draftChats = readDraftChats();
const draftListeners = new Set<() => void>();

// A new Set only when a chat gains or loses its draft, so a keystroke inside a
// draft re-renders nothing that lists chats.
function noteChatDraft(chatId: string, has: boolean): void {
  if (draftChats.has(chatId) === has) return;
  const next = new Set(draftChats);
  if (has) next.add(chatId);
  else next.delete(chatId);
  draftChats = next;
  draftListeners.forEach((l) => l());
}

function subscribeDrafts(listener: () => void): () => void {
  draftListeners.add(listener);
  return () => draftListeners.delete(listener);
}

// The chats with an unsent composer draft, live as drafts come and go.
export function useDraftChats(): ReadonlySet<string> {
  return useSyncExternalStore(subscribeDrafts, () => draftChats);
}

// Boolean variant of usePersisted for on/off toggles (filters, "show archived").
// Stored as "0"/"1" so it rides on the same string-backed localStorage helper.
export function usePersistedBool(
  key: string,
  fallback: boolean,
): [boolean, (v: boolean) => void] {
  const [val, setVal] = usePersisted<"0" | "1">(key, fallback ? "1" : "0");
  return [val === "1", (v: boolean) => setVal(v ? "1" : "0")];
}

// The "Archived" lens is ONE app-global toggle shared by every list (chats,
// threads). Backed by a module-level reactive store (not per-component
// state) so flipping it in any view updates every mounted view instantly and
// their switches stay in sync: Previously each list seeded its own useState
// copy at mount, so a flip in one view left already-mounted views (and their
// rendered toggle) stale until a remount.
//
// sessionStorage, NOT localStorage: The lens survives navigation and reloads,
// but a new tab or a new day starts clean. Left on in localStorage it outlived
// the reason it was turned on, and an archived list looks exactly like an empty
// inbox: The failure is silent and reads as "nothing happened today". Escaping
// it is a per-tab decision, so per-tab storage is also the honest scope.
const ARCHIVED_KEY = "ui:showArchived";

function readArchived(): boolean {
  try {
    return sessionStorage.getItem(ARCHIVED_KEY) === "1";
  } catch {
    return false;
  }
}

let archivedValue = readArchived();
const archivedListeners = new Set<() => void>();

function setArchived(v: boolean): void {
  archivedValue = v;
  try {
    sessionStorage.setItem(ARCHIVED_KEY, v ? "1" : "0");
  } catch {
    /* ignore */
  }
  archivedListeners.forEach((l) => l());
}

function subscribeArchived(listener: () => void): () => void {
  archivedListeners.add(listener);
  return () => archivedListeners.delete(listener);
}

export function useArchivedView(): [boolean, (v: boolean) => void] {
  const value = useSyncExternalStore(subscribeArchived, () => archivedValue);
  return [value, setArchived];
}
