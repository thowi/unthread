import { Box, Button, Divider, Drawer, Stack, Text } from "@mantine/core";
import { useRef, type ReactNode, type TouchEvent } from "react";
import { ReactionRow } from "./Composer";

export type SheetAction = {
  icon: ReactNode;
  label: string;
  onAct: () => void;
};

// How far the sheet has to be pulled down before it goes.
const SWIPE_CLOSE_PX = 60;

// What a row can do, on a phone. A desktop reveals those buttons on hover and a
// keyboard has a letter for each. A touch screen has neither, so a press and
// hold (lib/useLongPress) raises them here as a sheet you can actually hit with
// a thumb. Swipe still covers the one or two actions worth a gesture: This is
// where the rest of them live.
//
// Three ways out without picking anything: Pull the sheet down, tap the chat
// showing above it, or press Esc.
export function ActionSheet({
  opened, onClose, title, onReact, actions,
}: {
  opened: boolean;
  onClose: () => void;
  // The row this is about, so a sheet that opened on the wrong message is
  // obvious before you tap something.
  title: string;
  // Messages only, and only reactable ones: The six default emoji sit at the
  // top, where WhatsApp's own long-press menu puts them, so the most common
  // reply to a message stays one tap even from here.
  onReact?: (emoji: string) => void;
  actions: SheetAction[];
}) {
  // The pull doesn't follow the finger: Mantine's transition owns the content's
  // transform, and its slide-down exit is the motion the pull was asking for.
  const from = useRef<number | null>(null);
  const onTouchStart = (e: TouchEvent<HTMLDivElement>) => {
    // Only from the top of a sheet long enough to scroll, so a pull is never
    // competing with the scroll under it. The dialog is the scrolling box.
    const box = e.currentTarget.closest('[role="dialog"]');
    from.current = box && box.scrollTop > 0 ? null : e.touches[0].clientY;
  };
  const onTouchMove = (e: TouchEvent<HTMLDivElement>) => {
    if (from.current === null) return;
    if (e.touches[0].clientY - from.current < SWIPE_CLOSE_PX) return;
    from.current = null;
    onClose();
  };
  const onTouchEnd = () => { from.current = null; };

  return (
    <Drawer
      opened={opened}
      onClose={onClose}
      position="bottom"
      radius="lg"
      withCloseButton={false}
      padding="md"
      overlayProps={{ backgroundOpacity: 0.35, blur: 2 }}
      styles={{
        // Mantine has no "as tall as the content" size: `size="auto"` resolves
        // to an undefined variable and falls back to the full screen, which
        // also leaves no chat left to tap to get out. Let the content set the
        // height, capped by Mantine's own max-height so a long sheet scrolls.
        content: { height: "auto" },
        // Keep the last button clear of the home indicator.
        body: { paddingBottom: "calc(var(--mantine-spacing-md) + env(safe-area-inset-bottom))" },
      }}
    >
      <Stack
        gap={6}
        onTouchStart={onTouchStart}
        onTouchMove={onTouchMove}
        onTouchEnd={onTouchEnd}
        onTouchCancel={onTouchEnd}
      >
        {/* Says "this is draggable" and gives the pull somewhere to start. */}
        <Box
          mx="auto"
          mb={2}
          w={36}
          h={4}
          style={{
            borderRadius: 2,
            background: "light-dark(var(--mantine-color-gray-4), var(--mantine-color-dark-3))",
          }}
        />
        <Text fz={12} c="dimmed" lineClamp={1}>{title}</Text>
        {onReact && (
          <>
            <ReactionRow onPick={(emoji) => { onReact(emoji); onClose(); }} />
            <Divider />
          </>
        )}
        {actions.map((a) => (
          <Button
            key={a.label}
            variant="subtle"
            color="gray"
            size="md"
            justify="flex-start"
            fullWidth
            leftSection={a.icon}
            onClick={() => { a.onAct(); onClose(); }}
          >
            {a.label}
          </Button>
        ))}
      </Stack>
    </Drawer>
  );
}
