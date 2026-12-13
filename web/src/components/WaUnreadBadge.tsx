import { Badge, Tooltip } from "@mantine/core";
import { IconBrandWhatsapp } from "@tabler/icons-react";

// WhatsApp's own unread count: "New" in the app's vocabulary, and NOT our Open
// state (the design port). A live snapshot from the last wa-web sync,
// projected onto messages. See api/ingest.py. The icon says whose count it is.
//
// The chat list has retired this for the two-segment CountPill, which shows New
// beside Open. The thread lists still use it until their own stage.
export function WaUnreadBadge({ count }: { count: number }) {
  if (!count) return null;
  return (
    <Tooltip label="New on WhatsApp (as of your last sync)" withArrow>
      <Badge
        variant="filled"
        color="green"
        radius="sm"
        leftSection={<IconBrandWhatsapp size={12} />}
      >
        {count}
      </Badge>
    </Tooltip>
  );
}
