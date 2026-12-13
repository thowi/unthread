import { Fragment } from "react";
import { useText } from "../lib/contacts";

// A full-text snippet, with the matched terms wrapped in `[...]` by the server's
// snippet() markers. Both scopes of search draw it: The chat rows in the list
// pane and the message hits in the main pane.
//
// Each run between markers is formatted on its own, so a `*bold*` pair that
// STRADDLES a highlight has no partner in either half and stays raw. That is
// what every snippet did before there was any formatting here at all, so it is
// the old behaviour surviving in the one case, not a new fault, and repairing
// it would mean carrying the marks through the node tree rather than splitting
// the string, which is a lot of machinery for an excerpt.
export function Snippet({ text }: { text: string }) {
  const T = useText();
  return (
    <>
      {text.split(/(\[[^\]]*\])/g).map((part, i) =>
        part.startsWith("[") && part.endsWith("]") ? (
          <mark
            key={i}
            style={{
              background: "var(--ut-soft)", borderRadius: 4,
              color: "var(--ut-deep)", padding: "0 2px",
            }}
          >
            {T.rich(part.slice(1, -1))}
          </mark>
        ) : (
          <Fragment key={i}>{T.rich(part)}</Fragment>
        ),
      )}
    </>
  );
}
