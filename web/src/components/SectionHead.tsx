import { Group, Text } from "@mantine/core";

// A heading between the rows of a list in the list pane.
export function SectionHead({ label, n, row }: {
  label: string;
  n?: number;
  // The index of the row below it, so the two scroll in together (nav/scrollRow).
  row: number;
}) {
  return (
    <Group data-nav-heading={row} gap={6} align="baseline" mt={10} mb={2} px={12}>
      <Text fz={11} fw={700} c="dimmed" tt="uppercase" style={{ letterSpacing: "0.06em" }}>
        {label}
      </Text>
      {n != null && <Text fz={11} c="dimmed">{n}</Text>}
    </Group>
  );
}
