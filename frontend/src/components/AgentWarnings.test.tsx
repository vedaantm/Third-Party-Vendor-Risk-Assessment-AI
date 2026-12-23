import { render, screen } from "@testing-library/react";
import { truncatedAgentsFromRedFlags } from "../lib/agents";
import AgentWarnings from "./AgentWarnings";

test("renders nothing when every analysis completed in full", () => {
  const { container } = render(<AgentWarnings unavailable={[]} truncated={[]} />);
  expect(container).toBeEmptyDOMElement();
});

test("unavailable agents are shown as a visible warning", () => {
  render(<AgentWarnings unavailable={["financial", "operational"]} truncated={[]} />);
  const warning = screen.getByTestId("unavailable-agents");
  expect(warning).toHaveAttribute("role", "alert");
  expect(warning).toHaveTextContent("2 analyses did not complete: Financial, Operational");
  expect(warning).toHaveTextContent("needs human review");
  expect(screen.queryByTestId("truncated-agents")).not.toBeInTheDocument();
});

test("a single unavailable agent uses singular wording", () => {
  render(<AgentWarnings unavailable={["strategic"]} truncated={[]} />);
  expect(screen.getByTestId("unavailable-agents")).toHaveTextContent("1 analysis did not complete: Strategic fit");
});

test("truncated agents are shown as a visible warning", () => {
  render(<AgentWarnings unavailable={[]} truncated={["reputation"]} />);
  const warning = screen.getByTestId("truncated-agents");
  expect(warning).toHaveAttribute("role", "alert");
  expect(warning).toHaveTextContent("Output cut off for: Reputation");
  expect(warning).toHaveTextContent("red flags and evidence after the cut-off may be missing");
});

test("both warnings show together", () => {
  render(<AgentWarnings unavailable={["compliance"]} truncated={["financial"]} />);
  expect(screen.getAllByRole("alert")).toHaveLength(2);
});

test("the reason an agent failed is shown under the warning", () => {
  render(
    <AgentWarnings
      unavailable={["compliance", "strategic"]}
      truncated={[]}
      errors={{ compliance: "The AI model's usage limit (openai/gpt-oss-120b) is used up; it resets in about 3 hours." }}
    />,
  );
  const reasons = screen.getByTestId("agent-errors");
  expect(reasons).toHaveTextContent("Compliance: The AI model's usage limit");
  // No recorded reason for strategic: no empty bullet for it
  expect(reasons.querySelectorAll("li")).toHaveLength(1);
});

test("no reasons recorded (older results): no reason list", () => {
  render(<AgentWarnings unavailable={["compliance"]} truncated={[]} />);
  expect(screen.queryByTestId("agent-errors")).not.toBeInTheDocument();
});

test("agents run on the fallback model are shown as a visible warning", () => {
  render(<AgentWarnings unavailable={[]} truncated={[]} fallback={["financial", "reputation"]} />);
  const warning = screen.getByTestId("fallback-agents");
  expect(warning).toHaveAttribute("role", "alert");
  expect(warning).toHaveTextContent("Smaller fallback model used for: Financial, Reputation");
  expect(warning).toHaveTextContent("needs human review");
});

describe("truncatedAgentsFromRedFlags (saved reports and pre-field job results)", () => {
  test("reads the meta-agent's truncation red flag", () => {
    expect(
      truncatedAgentsFromRedFlags([
        "[FINANCIAL] Agent output was truncated — red flags may be incomplete",
        "[REPUTATION] Data breach reported [Reuters]",
        "[COMPLIANCE] Agent output was truncated — red flags may be incomplete",
      ]),
    ).toEqual(["compliance", "financial"]);
  });

  test("no flags, no truncation", () => {
    expect(truncatedAgentsFromRedFlags(null)).toEqual([]);
    expect(truncatedAgentsFromRedFlags(["[REPUTATION] Data breach reported"])).toEqual([]);
  });
});
