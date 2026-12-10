// @vitest-environment jsdom

import { NextIntlClientProvider } from "next-intl";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { InferenceBinding, InferenceEndpoint, InferenceModel } from "@/lib/api/inference";

import { renderComponent } from "@/test-utils/render";

import en from "../../../messages/en.json";
import zh from "../../../messages/zh.json";

const mocks = vi.hoisted(() => ({ useInferenceSettings: vi.fn() }));

vi.mock("@/hooks/use-inference-settings", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/use-inference-settings")>()),
  useInferenceSettings: mocks.useInferenceSettings,
}));

import { InferenceSettings } from "./inference-settings";

afterEach(() => {
  document.body.replaceChildren();
});

function stateFixture() {
  const endpoint = {
    id: "endpoint-1",
    display_name: "Primary OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    credential_configured: true,
    visibility: "private",
    owner_user_id: "user-1",
  } as InferenceEndpoint;
  const chat = {
    id: "chat-1",
    endpoint_id: endpoint.id,
    display_name: "Primary Chat",
    model_name: "gpt-chat",
    kind: "chat",
    settings: { kind: "chat", temperature: 0.7, max_output_tokens: 8192 },
    visibility: "private",
    owner_user_id: "user-1",
  } as InferenceModel;
  const embedding = {
    id: "embedding-1",
    endpoint_id: endpoint.id,
    display_name: "Primary Embedding",
    model_name: "text-embedding",
    kind: "embedding",
    settings: { kind: "embedding", dimensions: 1536, max_batch_size: 64 },
    visibility: "private",
    owner_user_id: "user-1",
  } as InferenceModel;
  const bindings = [
    { purpose: "chat", model_id: chat.id, owner_user_id: "user-1" },
    { purpose: "embedding", model_id: embedding.id, owner_user_id: "user-1" },
  ] as InferenceBinding[];

  return {
    endpoints: [endpoint],
    models: [chat, embedding],
    bindings,
    loading: false,
    saving: false,
    probingId: null,
    endpointDialogOpen: false,
    setEndpointDialogOpen: vi.fn(),
    modelDialogOpen: false,
    setModelDialogOpen: vi.fn(),
    editingEndpoint: null,
    editingModel: null,
    endpointInput: {
      display_name: "",
      provider: "openai",
      base_url: "",
      credential: "",
      visibility: "private",
    },
    setEndpointInput: vi.fn(),
    modelInput: chat,
    setModelInput: vi.fn(),
    openEndpointCreate: vi.fn(),
    openEndpointEdit: vi.fn(),
    saveEndpoint: vi.fn(),
    deleteEndpoint: vi.fn(),
    openModelCreate: vi.fn(),
    openModelEdit: vi.fn(),
    saveModel: vi.fn(),
    deleteModel: vi.fn(),
    probeModel: vi.fn(),
    setBinding: vi.fn(),
    deleteBinding: vi.fn(),
    reload: vi.fn(),
  };
}

describe.each([
  ["en", en],
  ["zh", zh],
] as const)("Inference settings %s", (locale, messages) => {
  it("renders typed models and all three purpose bindings", async () => {
    mocks.useInferenceSettings.mockReturnValue(stateFixture());

    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale={locale} messages={messages}>
        <InferenceSettings userId="user-1" />
      </NextIntlClientProvider>,
    );

    expect(container.textContent).toContain(messages.settingsInference.inferenceTitle);
    expect(container.textContent).toContain(messages.settingsInference.purpose_chat);
    expect(container.textContent).toContain(messages.settingsInference.purpose_embedding);
    expect(container.textContent).toContain(messages.settingsInference.purpose_rerank);
    expect(container.textContent).toContain(messages.settingsInference.knowledgeBindingsHint);
    expect(container.textContent).toContain(messages.settingsInference.purposeHint_embedding);
    expect(container.textContent).toContain(messages.settingsInference.purposeHint_rerank);
    expect(container.textContent).toContain("Primary Chat");
    expect(container.textContent).toContain("Primary Embedding");
    expect(container.textContent).toContain("1536");
    await unmount();
  });

  it("blocks saving a fixed thinking budget that does not fit the output cap", async () => {
    for (const [budget, invalid] of [
      [null, true],
      [8192, true],
      [1023, true],
      [2048, false],
    ] as const) {
      const state = stateFixture();
      state.modelDialogOpen = true;
      state.modelInput = {
        ...state.modelInput,
        settings: {
          kind: "chat",
          temperature: 0.7,
          max_output_tokens: 8192,
          thinking_mode: "budget",
          thinking_budget_tokens: budget,
        },
      } as InferenceModel;
      mocks.useInferenceSettings.mockReturnValue(state);
      const { unmount } = await renderComponent(
        <NextIntlClientProvider locale={locale} messages={messages}>
          <InferenceSettings userId="user-1" />
        </NextIntlClientProvider>,
      );
      const text = document.body.textContent ?? "";
      expect(text.includes(messages.settingsInference.thinkingBudgetInvalid)).toBe(invalid);
      const save = [...document.body.querySelectorAll("button")].find(
        (button) => button.textContent === messages.common.save,
      );
      expect(save?.disabled).toBe(invalid);
      await unmount();
      document.body.replaceChildren();
    }
  });

  it("warns when an Anthropic model cannot take the configured thinking mode", async () => {
    for (const provider of ["anthropic", "openai"] as const) {
      const state = stateFixture();
      state.endpoints = [{ ...state.endpoints[0], provider } as InferenceEndpoint];
      state.models = [
        {
          ...state.models[0],
          model_name: "claude-opus-5-5",
          settings: {
            kind: "chat",
            temperature: 0.7,
            max_output_tokens: 8192,
            thinking_mode: "budget",
            thinking_budget_tokens: 4096,
          },
          thinking_compatibility: {
            configured_mode: "budget",
            effective_mode: "adaptive",
            effective_budget_tokens: null,
            reason: "budget_unsupported",
          },
        } as InferenceModel,
        state.models[1],
      ];
      mocks.useInferenceSettings.mockReturnValue(state);
      const { container, unmount } = await renderComponent(
        <NextIntlClientProvider locale={locale} messages={messages}>
          <InferenceSettings userId="user-1" />
        </NextIntlClientProvider>,
      );
      const warning = container.querySelector('[role="status"]');
      if (provider === "anthropic") {
        expect(warning?.textContent).toContain(messages.settingsInference.thinkingModeBudget);
        expect(warning?.textContent).toContain(messages.settingsInference.thinkingModeAdaptive);
      } else {
        // Only the Anthropic adapter sends the typed thinking mode.
        expect(warning).toBeNull();
      }
      await unmount();
      document.body.replaceChildren();
    }
  });
});

describe("thinking compatibility notice", () => {
  it("is shown for Anthropic endpoints only", async () => {
    const { thinkingCompatNotice } = await import("@/hooks/use-inference-settings");
    const notice = {
      configured_mode: "adaptive",
      effective_mode: "budget",
      effective_budget_tokens: 2048,
      reason: "adaptive_unsupported",
    };
    expect(thinkingCompatNotice({ thinking_compatibility: notice }, "anthropic")).toEqual(notice);
    expect(thinkingCompatNotice({ thinking_compatibility: notice }, "openai")).toBeNull();
    expect(thinkingCompatNotice({ thinking_compatibility: null }, "anthropic")).toBeNull();
  });
});

describe("thinking compatibility while editing", () => {
  it("hides the saved-model warning once a setting it depends on changes", async () => {
    const { thinkingSettingsUnchanged } = await import("@/hooks/use-inference-settings");
    const saved = {
      model_name: "claude-opus-5-5",
      settings: {
        kind: "chat",
        temperature: 0.7,
        max_output_tokens: 8192,
        thinking_mode: "budget",
        thinking_budget_tokens: 4096,
      },
    } as InferenceModel;
    expect(thinkingSettingsUnchanged(saved, { ...saved, settings: { ...saved.settings } })).toBe(
      true,
    );
    expect(thinkingSettingsUnchanged(saved, { ...saved, model_name: "claude-haiku-4-5" })).toBe(
      false,
    );
    for (const change of [
      { thinking_mode: "adaptive", thinking_budget_tokens: null },
      { thinking_budget_tokens: 2048 },
      { max_output_tokens: 16000 },
    ]) {
      expect(
        thinkingSettingsUnchanged(saved, {
          ...saved,
          settings: { ...saved.settings, ...change },
        } as InferenceModel),
      ).toBe(false);
    }
  });
});

describe("thinking budget defaults", () => {
  it("picks a fitting default or none", async () => {
    const { defaultThinkingBudget, thinkingBudgetInvalid } =
      await import("@/hooks/use-inference-settings");
    expect(defaultThinkingBudget(8192)).toBe(2048);
    expect(defaultThinkingBudget(1500)).toBe(1499);
    expect(defaultThinkingBudget(1025)).toBe(1024);
    expect(defaultThinkingBudget(1024)).toBeNull();
    expect(defaultThinkingBudget(512)).toBeNull();
    expect(thinkingBudgetInvalid({ thinking_mode: "adaptive", max_output_tokens: 512 })).toBe(
      false,
    );
    expect(
      thinkingBudgetInvalid({
        thinking_mode: "budget",
        thinking_budget_tokens: null,
        max_output_tokens: 1024,
      }),
    ).toBe(true);
  });
});
