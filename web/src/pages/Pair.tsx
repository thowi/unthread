import { Card, Stack, Title, Text, Image, List, Loader, Center } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";

// Links a WhatsApp device to the capture bridge. Polls the backend relay
// (/api/pair/status → the bridge's localhost status) once a second and renders
// the rotating QR, which arrives as a data: URI, so there's no separate image
// request. The bridge serves a code only while waiting to link. Once linked
// (capturing) or not running it reports running:false and we say so.
export default function PairPage() {
  const { data, isLoading } = useQuery({
    queryKey: ["pair-status"],
    queryFn: api.pairStatus,
    refetchInterval: 1000,
    refetchIntervalInBackground: true,
  });

  return (
    <Center mih="60vh" p="md">
      <Card withBorder radius="lg" padding="xl" w="100%" maw={420}>
        {isLoading ? (
          <Center mih={280}><Loader /></Center>
        ) : !data?.running ? (
          <Stack gap="xs">
            <Title order={4}>Bridge isn’t in pairing mode</Title>
            <Text size="sm" c="dimmed">
              The bridge serves a code only while it’s waiting to link a device, so
              it’s either already linked and capturing, or not running. To re-link,
              restart it unpaired, then reload this page.
            </Text>
          </Stack>
        ) : data.paired ? (
          <Stack align="center" gap="xs">
            <Text fz={40}>✅</Text>
            <Title order={4} c="brand">Linked</Title>
            <Text size="sm" c="dimmed" ta="center">
              {data.paired_as ? `Paired as ${data.paired_as}. ` : "Device linked. "}
              You can close this page.
            </Text>
          </Stack>
        ) : data.failed ? (
          <Stack gap="xs">
            <Title order={4} c="red">Pairing stopped</Title>
            <Text size="sm" c="dimmed">{data.failed}</Text>
          </Stack>
        ) : (
          <Stack align="center" gap="md">
            <Title order={4}>Scan to link the bridge</Title>
            {/* QR needs a light quiet-zone to scan reliably: Keep it white in
                both themes. */}
            <div style={{ background: "#fff", borderRadius: "var(--mantine-radius-md)", padding: 12 }}>
              {data.qr ? (
                <Image src={data.qr} alt="pairing QR" w={260} h={260}
                       style={{ imageRendering: "pixelated" }} />
              ) : (
                <Center w={260} h={260}><Loader /></Center>
              )}
            </div>
            <Text size="sm" c="dimmed">
              {data.expires_in ? `Code refreshes in ${data.expires_in}s` : "Refreshing code…"}
            </Text>
            <List size="sm" c="dimmed" w="100%">
              <List.Item>On your phone, open WhatsApp.</List.Item>
              <List.Item>Settings → Linked devices → Link a device.</List.Item>
              <List.Item>Point the camera at the code above.</List.Item>
            </List>
          </Stack>
        )}
      </Card>
    </Center>
  );
}
