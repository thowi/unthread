import { expect, it } from "vitest";
import type { MessageOut } from "../api/client";
import { imageAlt } from "./media";

it("prefers the description and its text over the caption", () => {
  const alt = (m: Partial<MessageOut>) => imageAlt(m as MessageOut);
  expect(alt({ body: "Look", image_description: "A flyer", image_text: "Free entry" }))
    .toBe("A flyer\nText: Free entry");
  expect(alt({ body: "Look", image_description: "A table" })).toBe("A table");
  expect(alt({ body: "Look" })).toBe("Look");
  expect(alt({ body: null })).toBe("image");
});
