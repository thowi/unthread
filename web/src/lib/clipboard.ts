import { notifications } from "@mantine/notifications";

// Copy, and say so. Both ways in are the same gesture in different clothes,
// `c` on the keyboard cursor (nav/useListNav) and Copy in the touch action
// sheet, so they answer the same way, including when the browser says no.
export function copyText(text: string | null | undefined) {
  if (!text) return;
  void navigator.clipboard?.writeText(text).then(
    () => notifications.show({ message: "Copied", autoClose: 1500 }),
    () => notifications.show({ color: "red", message: "Couldn't copy", autoClose: 2000 }),
  );
}
