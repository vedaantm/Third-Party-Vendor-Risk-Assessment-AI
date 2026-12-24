import { initials } from "./App";

test("initials take the first and last name", () => {
  expect(initials("Alan Analyst")).toBe("AA");
  expect(initials("  bea   de la cruz ")).toBe("BC");
  expect(initials("admin")).toBe("A");
  expect(initials("")).toBe("");
});
