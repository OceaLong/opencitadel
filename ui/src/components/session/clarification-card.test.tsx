// @vitest-environment jsdom

import { act } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { mockNextIntl, mockSonner } from "@/test-utils/mocks";
import { renderComponent } from "@/test-utils/render";

vi.mock("next-intl", () =>
  mockNextIntl({
    clarificationTitle: "Your choice is needed",
    clarificationDecline: "Decline",
    sendFailed: "Failed to send response",
    inputRequestFrom: "From MCP server",
    inputRequestSubmit: "Submit",
  }),
);
vi.mock("sonner", () => mockSonner());

import { ClarificationCard, inputContent } from "./clarification-card";

const baseProps = {
  question: "Which environment should I target?",
  choices: ["Staging", "Production"],
};

function buttonsOf(container: HTMLElement): HTMLButtonElement[] {
  return [...container.querySelectorAll("button")];
}

afterEach(() => {
  document.body.replaceChildren();
  vi.clearAllMocks();
});

describe("ClarificationCard", () => {
  it("renders the question and one button per choice plus a decline button", async () => {
    const { container, unmount } = await renderComponent(
      <ClarificationCard {...baseProps} onChoose={vi.fn()} onDecline={vi.fn()} />,
    );

    expect(container.textContent).toContain("Your choice is needed");
    expect(container.textContent).toContain("Which environment should I target?");
    const labels = buttonsOf(container).map((button) => button.textContent);
    expect(labels).toEqual(["Staging", "Production", "Decline"]);
    await unmount();
  });

  it("clicking a choice calls onChoose with the choice text", async () => {
    const onChoose = vi.fn();
    const onDecline = vi.fn();
    const { container, unmount } = await renderComponent(
      <ClarificationCard {...baseProps} onChoose={onChoose} onDecline={onDecline} />,
    );

    await act(async () => {
      buttonsOf(container)
        .find((button) => button.textContent === "Production")!
        .click();
    });

    expect(onChoose).toHaveBeenCalledTimes(1);
    expect(onChoose).toHaveBeenCalledWith("Production");
    expect(onDecline).not.toHaveBeenCalled();
    await unmount();
  });

  it("clicking decline calls onDecline", async () => {
    const onChoose = vi.fn();
    const onDecline = vi.fn();
    const { container, unmount } = await renderComponent(
      <ClarificationCard {...baseProps} onChoose={onChoose} onDecline={onDecline} />,
    );

    await act(async () => {
      buttonsOf(container)
        .find((button) => button.textContent === "Decline")!
        .click();
    });

    expect(onDecline).toHaveBeenCalledTimes(1);
    expect(onChoose).not.toHaveBeenCalled();
    await unmount();
  });

  it("disables all buttons when disabled", async () => {
    const { container, unmount } = await renderComponent(
      <ClarificationCard {...baseProps} onChoose={vi.fn()} onDecline={vi.fn()} disabled />,
    );

    expect(buttonsOf(container).every((button) => button.disabled)).toBe(true);
    await unmount();
  });

  it("disables all buttons while a decision is in flight", async () => {
    let resolveChoose: () => void = () => {};
    const onChoose = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveChoose = resolve;
        }),
    );
    const { container, unmount } = await renderComponent(
      <ClarificationCard {...baseProps} onChoose={onChoose} onDecline={vi.fn()} />,
    );

    await act(async () => {
      buttonsOf(container)[0].click();
    });
    expect(buttonsOf(container).every((button) => button.disabled)).toBe(true);

    await act(async () => {
      resolveChoose();
    });
    expect(buttonsOf(container).every((button) => button.disabled)).toBe(false);
    await unmount();
  });

  it("renders an MCP input request as a form and submits typed content", async () => {
    const onSubmit = vi.fn();
    const fields = {
      type: "object" as const,
      properties: {
        name: { type: "string" as const, title: "收件人" },
        count: { type: "integer" as const },
        urgent: { type: "boolean" as const },
      },
      required: ["name"],
    };
    const { container, unmount } = await renderComponent(
      <ClarificationCard
        question="收件人？"
        choices={[]}
        server="fixture"
        fields={fields}
        onChoose={vi.fn()}
        onDecline={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(container.textContent).toContain("From MCP server");
    expect(container.textContent).toContain("收件人 *");
    const name = container.querySelector<HTMLInputElement>("#input-request-name")!;
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    await act(async () => {
      setValue.call(name, "张三");
      name.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      buttonsOf(container)
        .find((button) => button.textContent === "Submit")!
        .click();
    });

    expect(onSubmit).toHaveBeenCalledWith({ name: "张三", urgent: false });
    await unmount();
  });

  it("builds answer content: numbers converted, empty optional fields omitted", () => {
    const fields = {
      type: "object" as const,
      properties: {
        name: { type: "string" as const },
        count: { type: "number" as const },
        tags: { type: "array" as const, items: { type: "string" as const, enum: ["a", "b"] } },
      },
      required: ["count"],
    };
    expect(inputContent(fields, { name: "", count: "2.5", tags: ["b"] })).toEqual({
      count: 2.5,
      tags: ["b"],
    });
  });
});
