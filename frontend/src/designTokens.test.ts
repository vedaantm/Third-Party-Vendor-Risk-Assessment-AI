/**
 * The theme replaces Tailwind's palettes (ADR 0025), so a class such as
 * `text-slate-600` or `bg-red-50` compiles to nothing and the element
 * silently loses its colour. This test fails on any colour class outside
 * the tokens defined in tailwind.config.js.
 */
const SOURCES = import.meta.glob(["./**/*.{ts,tsx}", "!./**/*.test.{ts,tsx}"], {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

const ALL = ["100", "200", "300", "400", "500", "600", "700", "800", "900", "1000"];
const SEMANTIC = ["100", "200", "400", "700", "900", "1000"];
const ALLOWED: Record<string, string[]> = {
  background: ["100", "200"],
  gray: ALL,
  blue: SEMANTIC,
  green: SEMANTIC,
  amber: SEMANTIC,
  red: SEMANTIC,
};

const UTILITY =
  /(?<![\w-])(?:[a-z-]+:)*(?:bg|text|border(?:-[trblxy])?|ring|ring-offset|divide|outline|accent|fill|stroke|decoration|placeholder|from|via|to|caret)-([a-z]+)-(\d+)(?:\/\d+)?(?![\w-])/g;

export function strayColours(source: string): string[] {
  const found: string[] = [];
  for (const match of source.matchAll(UTILITY)) {
    const [whole, family, step] = match as unknown as [string, string, string];
    if (!ALLOWED[family]?.includes(step)) found.push(whole);
  }
  return found;
}

test("the guard recognises colours outside the tokens", () => {
  expect(strayColours('className="text-slate-600 hover:bg-red-50 border-gray-1000 bg-green-700/20"')).toEqual([
    "text-slate-600",
    "hover:bg-red-50",
  ]);
  expect(strayColours("text-amber-300 ring-blue-500")).toEqual(["text-amber-300", "ring-blue-500"]);
  expect(strayColours("h-4 w-4 text-13 px-3 grid-cols-2 bg-background-200 text-gray-900")).toEqual([]);
});

test("every colour class in the app is a design token", () => {
  expect(Object.keys(SOURCES).length).toBeGreaterThan(20);
  const stray = Object.entries(SOURCES).flatMap(([file, source]) => strayColours(source).map((c) => `${file}: ${c}`));
  expect(stray).toEqual([]);
});
