import { useSyncExternalStore } from "react";

// The accent themes the menu offers. Each ramp is Mantine's 10 shades: Light
// mode fills from shade 6, dark mode from shade 5 (see main.tsx). Shade 5 keeps
// white text at 3.2:1 or more on a filled button.
export const ACCENTS = {
  seaglass: {
    label: "Sea glass",
    ramp: [
      "#edf7f9", "#d2ebf1", "#aedbe5", "#84c8d8", "#50b1c8",
      "#1f9bb8", "#0e6f8a", "#0c6178", "#0a5266", "#084353",
    ],
  },
  spruce: {
    label: "Spruce",
    ramp: [
      "#f2f7f6", "#deebe9", "#c1d9d5", "#a0c5bf", "#7cafa6",
      "#5b9b90", "#33675f", "#2d5b54", "#264d47", "#20403b",
    ],
  },
  darkblue: {
    label: "Dark blue",
    ramp: [
      "#f3f6fd", "#e2e8f9", "#c8d3f3", "#abbbed", "#8ca1e6",
      "#6f8ae0", "#203c8c", "#1c357b", "#182d69", "#142557",
    ],
  },
  violet: {
    label: "Violet",
    ramp: [
      "#f6f3fe", "#e8e1fc", "#d5c9fa", "#bfadf7", "#a58bf3",
      "#8b6af0", "#6b3fd4", "#5d37b8", "#4f2f9d", "#40267f",
    ],
  },
  orange: {
    label: "Orange",
    ramp: [
      "#fdf4ed", "#f9e2d2", "#f5ccae", "#efb084", "#e88f50",
      "#e2701f", "#bd4f0c", "#a4450a", "#8c3a09", "#712f07",
    ],
  },
} as const;

export type Accent = keyof typeof ACCENTS;

const KEY = "ut:accent";

function read(): Accent {
  try {
    const v = localStorage.getItem(KEY);
    if (v && v in ACCENTS) return v as Accent;
  } catch {
    /* storage unavailable */
  }
  return "seaglass";
}

let accent = read();
const listeners = new Set<() => void>();

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

// A store rather than usePersisted: The provider in main.tsx and the picker in
// the menu are two components that must agree on one value.
export function useAccent(): Accent {
  return useSyncExternalStore(subscribe, () => accent);
}

export function setAccent(next: Accent): void {
  accent = next;
  try {
    localStorage.setItem(KEY, next);
  } catch {
    /* storage unavailable */
  }
  listeners.forEach((l) => l());
}
