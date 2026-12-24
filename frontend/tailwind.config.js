/** @type {import('tailwindcss').Config} */

// Design tokens (ADR 0025). The values live as CSS variables in
// src/index.css; this file only names them. `colors` is replaced, not
// extended, so Tailwind's own palettes (slate, emerald, …) don't exist and
// every colour in the app comes from the scale below.
const scale = (name, steps) =>
  Object.fromEntries(steps.map((step) => [step, `rgb(var(--${name}-${step}) / <alpha-value>)`]));

const STEPS = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000];
const SEMANTIC_STEPS = [100, 200, 400, 700, 900, 1000];

export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    colors: {
      transparent: "transparent",
      current: "currentColor",
      white: "rgb(255 255 255 / <alpha-value>)",
      black: "rgb(0 0 0 / <alpha-value>)",
      background: scale("background", [100, 200]),
      gray: scale("gray", STEPS),
      blue: scale("blue", SEMANTIC_STEPS),
      green: scale("green", SEMANTIC_STEPS),
      amber: scale("amber", SEMANTIC_STEPS),
      red: scale("red", SEMANTIC_STEPS),
    },
    extend: {
      fontFamily: {
        sans: ['"Geist Variable"', "ui-sans-serif", "system-ui", "-apple-system", "Segoe UI", "sans-serif"],
        mono: ['"Geist Mono Variable"', "ui-monospace", "SFMono-Regular", "Menlo", "monospace"],
      },
      fontSize: {
        // Geist's most common sizes for labels and secondary copy
        13: ["13px", { lineHeight: "18px" }],
      },
      borderRadius: {
        md: "6px",
        lg: "12px",
        xl: "16px",
      },
      boxShadow: {
        surface: "0 1px 2px 0 rgb(0 0 0 / 0.04)",
        menu: "0 4px 8px -2px rgb(0 0 0 / 0.08), 0 12px 24px -4px rgb(0 0 0 / 0.08)",
        modal: "0 8px 16px -4px rgb(0 0 0 / 0.12), 0 24px 48px -8px rgb(0 0 0 / 0.16)",
      },
    },
  },
  plugins: [],
};
