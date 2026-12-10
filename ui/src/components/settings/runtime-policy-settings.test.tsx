// @vitest-environment jsdom

import { act } from "react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api";
import type {
  CurrentCedarPolicy,
  ExecutionPolicy,
  ExecutionPolicyRevision,
} from "@/lib/api/runtime-policies";

import { renderComponent } from "@/test-utils/render";

import en from "../../../messages/en.json";
import zh from "../../../messages/zh.json";

const mocks = vi.hoisted(() => ({
  getExecution: vi.fn(),
  getOperations: vi.fn(),
  listExecutionRevisions: vi.fn(),
  listOperationsRevisions: vi.fn(),
  createExecution: vi.fn(),
  createOperations: vi.fn(),
  restoreExecution: vi.fn(),
  restoreOperations: vi.fn(),
  getCedar: vi.fn(),
  validateCedar: vi.fn(),
  publishCedar: vi.fn(),
  simulateCedar: vi.fn(),
}));

vi.mock("@/lib/api/runtime-policies", () => ({ runtimePolicyApi: mocks }));

import { PolicyHistory } from "./runtime-policy/policy-history";
import { RuntimePolicySettings } from "./runtime-policy-settings";

const HEAD = {
  id: "global",
  version: 4,
  execution_revision_id: "11111111-1111-4111-8111-111111111111",
  operations_revision_id: "22222222-2222-4222-8222-222222222222",
  updated_by: "admin-1",
  updated_at: "2026-08-26T04:00:00Z",
};

const EXECUTION_POLICY = {
  agent: {
    max_iterations: 12,
    max_retries: 2,
    parallel_tool_calls: 4,
    max_tool_calls_per_round: 16,
    retrieval_mode: "on_demand" as const,
    plan_required: false,
    plan_threshold_rounds: 6,
    tool_schema_budget_tokens: 8192,
    tool_search_threshold: 12,
    code_tool_callbacks_max: 50,
    run_token_cap: 2000000,
    max_attempts: 3,
    stream_reasoning_summary: false,
    delegation: { max_depth: 1, max_fanout: 4, default_budget_fraction: 0.25 },
  },
  model_resilience: {
    enabled: true,
    fallback_enabled: false,
    allow_cross_provider_fallback: false,
    fallback_on_quota_exceeded: true,
    allow_cross_provider_fallback_on_quota: true,
    max_attempts_per_call: 3,
    max_call_budget_seconds: 120,
    breaker_window_seconds: 60,
    breaker_error_threshold: 5,
    breaker_open_ttl_seconds: 60,
    breaker_halfopen_probe_timeout_seconds: 10,
    fast_fail_on_open_circuit: true,
  },
  activity: { tool_timeout_seconds: 120, mcp_connect_timeout_seconds: 30 },
  memory: { recall_limit: 20, recall_mode: "always" as const, vector_enabled: false },
  knowledge_base: {
    vector_enabled: true,
    chunk: { parent_max_chars: 2000, child_max_chars: 400, overlap: 50 },
    retrieval: { vector_top_k: 20, bm25_top_k: 20, rrf_k: 60, final_top_k: 8 },
    rerank: { enabled: true, timeout_seconds: 30 },
    graphrag: {
      enabled: true,
      max_parent_chunks_per_doc: 200,
      concurrency: 3,
      max_chunks: 10000,
      max_llm_calls: 10000,
      max_tokens: 1000000,
      deadline_seconds: 300,
    },
    ocr: { mode: "vision_llm", max_pages: 50 },
    document: { max_bytes: 52428800, max_pages: 1000 },
  },
} satisfies ExecutionPolicy;

const OPERATIONS_POLICY = {
  traffic: {
    rate_limit_enabled: true,
    requests_per_minute: 120,
    session_stream_interval_seconds: 15,
  },
  scheduler: {
    enabled: true,
    poll_interval_seconds: 10,
    max_concurrent_jobs: 5,
    leader_lease_seconds: 30,
    webhook_idempotency_ttl_seconds: 600,
  },
  patrol: { admission: "accepting", remediation: "disabled" },
  sandbox: {
    ttl_minutes: 60,
    cleanup_interval_seconds: 300,
    memory_limit: "2g",
    cpu_limit: 2,
    pids_limit: 512,
    pool_enabled: true,
    pool_size: 2,
    idle_timeout_minutes: 30,
    warmup_retry_interval_seconds: 0.5,
    warmup_max_retries: 30,
    max_sandboxes_per_node: 4,
    max_dynamic_sandboxes_global: 0,
    admission_min_host_available_mb: 3072,
    admission_reclaim_target_mb: 4096,
    admission_poll_interval_seconds: 2,
    admission_settle_seconds: 8,
    admission_reclaim_enabled: true,
    reclaim_leader_lease_seconds: 15,
  },
  resource_gc: {
    knowledge_base: { enabled: false, retention_count: 10, retention_min_days: 30, batch_size: 50 },
  },
  patrol_retention: {
    run_days: 30,
    finding_days: 30,
    collector_evidence_days: 7,
    cleanup_batch_size: 100,
  },
  source_access: { url_allowlist: [], url_denylist: [] },
};

const CEDAR: CurrentCedarPolicy = {
  source: "published",
  tiers: "baseline",
  digest: `sha256:${"c".repeat(64)}`,
  schema_digest: `sha256:${"d".repeat(64)}`,
  effective_text: "permit (principal, action, resource);",
  workspace_text: '@id("team-finance")\nforbid (principal, action, resource);',
  note: "initial",
  created_by: "admin-1",
  created_at: "2026-08-26T04:00:00Z",
};

const EXECUTION_REVISION: ExecutionPolicyRevision = {
  id: HEAD.execution_revision_id,
  sequence: 1,
  schema_version: 1,
  policy: EXECUTION_POLICY,
  digest: `sha256:${"a".repeat(64)}`,
  created_by: "admin-1",
  note: "initial",
  restored_from_id: null,
  created_at: "2026-08-26T04:00:00Z",
};

const OPERATIONS_REVISION = {
  ...EXECUTION_REVISION,
  id: HEAD.operations_revision_id,
  policy: OPERATIONS_POLICY,
};

beforeEach(() => {
  mocks.getExecution.mockResolvedValue({ head: HEAD, revision: EXECUTION_REVISION });
  mocks.getOperations.mockResolvedValue({ head: HEAD, revision: OPERATIONS_REVISION });
  mocks.listExecutionRevisions.mockResolvedValue({
    items: [EXECUTION_REVISION],
    limit: 20,
    offset: 0,
  });
  mocks.listOperationsRevisions.mockResolvedValue({
    items: [OPERATIONS_REVISION],
    limit: 20,
    offset: 0,
  });
  mocks.createExecution.mockResolvedValue({ head: HEAD, revision: EXECUTION_REVISION });
  mocks.createOperations.mockResolvedValue({ head: HEAD, revision: OPERATIONS_REVISION });
  mocks.restoreExecution.mockResolvedValue({ head: HEAD, revision: EXECUTION_REVISION });
  mocks.restoreOperations.mockResolvedValue({ head: HEAD, revision: OPERATIONS_REVISION });
  mocks.getCedar.mockResolvedValue(CEDAR);
});

afterEach(() => {
  vi.clearAllMocks();
  document.body.replaceChildren();
});

describe("Runtime Policy settings", () => {
  it.each([
    ["en", en],
    ["zh", zh],
  ] as const)("renders server-provided basic knowledge policy in %s", async (locale, messages) => {
    const policy = {
      ...structuredClone(EXECUTION_POLICY),
      knowledge_base: {
        ...structuredClone(EXECUTION_POLICY.knowledge_base),
        vector_enabled: false,
        rerank: { ...EXECUTION_POLICY.knowledge_base.rerank, enabled: false },
        graphrag: { ...EXECUTION_POLICY.knowledge_base.graphrag, enabled: false },
        ocr: { ...EXECUTION_POLICY.knowledge_base.ocr, mode: "off" },
      },
    } satisfies ExecutionPolicy;
    mocks.getExecution.mockResolvedValue({
      head: HEAD,
      revision: { ...EXECUTION_REVISION, policy },
    });
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale={locale} messages={messages}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    const fields = messages.runtimePolicy.fields.knowledge_base;
    for (const label of [fields.vector_enabled, fields.rerank.enabled, fields.graphrag.enabled]) {
      expect(container.querySelector(`[aria-label="${label}"]`)?.getAttribute("aria-checked")).toBe(
        "false",
      );
    }
    expect(container.querySelector(`[aria-label="${fields.ocr.mode}"]`)?.textContent).toContain(
      messages.runtimePolicy.knowledgeSetup.ocrOff,
    );
    for (const label of [
      fields.retrieval.vector_top_k,
      fields.rerank.timeout_seconds,
      fields.graphrag.max_llm_calls,
      fields.ocr.max_pages,
    ]) {
      expect(container.querySelector(`[aria-label="${label}"]`)).toBeNull();
    }
    expect(container.textContent).toContain(messages.runtimePolicy.knowledgeSetup.basic);
    expect(container.textContent).toContain(messages.runtimePolicy.knowledgeSetup.enableSteps);
    expect(container.querySelector(`[aria-label="${fields.retrieval.bm25_top_k}"]`)).toBeTruthy();
    expect(mocks.createExecution).not.toHaveBeenCalled();
    await unmount();
  });

  it.each([
    ["en", en],
    ["zh", zh],
  ] as const)("keeps existing enhanced policy visible in %s", async (locale, messages) => {
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale={locale} messages={messages}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    const fields = messages.runtimePolicy.fields.knowledge_base;
    for (const label of [fields.vector_enabled, fields.rerank.enabled, fields.graphrag.enabled]) {
      expect(container.querySelector(`[aria-label="${label}"]`)?.getAttribute("aria-checked")).toBe(
        "true",
      );
    }
    expect(container.querySelector(`[aria-label="${fields.ocr.mode}"]`)?.textContent).toContain(
      messages.runtimePolicy.knowledgeSetup.ocrVision,
    );
    for (const label of [
      fields.retrieval.vector_top_k,
      fields.rerank.timeout_seconds,
      fields.graphrag.max_llm_calls,
      fields.ocr.max_pages,
    ]) {
      expect(container.querySelector(`[aria-label="${label}"]`)).toBeTruthy();
    }
    expect(container.textContent).toContain(messages.runtimePolicy.knowledgeSetup.enhanced);
    expect(mocks.createExecution).not.toHaveBeenCalled();
    await unmount();
  });

  it("hides disabled tuning without changing the stored tuning values", async () => {
    const policy = {
      ...structuredClone(EXECUTION_POLICY),
      knowledge_base: {
        ...structuredClone(EXECUTION_POLICY.knowledge_base),
        ocr: { ...EXECUTION_POLICY.knowledge_base.ocr, mode: "rapidocr" },
      },
    } satisfies ExecutionPolicy;
    mocks.getExecution.mockResolvedValue({
      head: HEAD,
      revision: { ...EXECUTION_REVISION, policy },
    });
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    expect(container.querySelector('[aria-label="OCR mode"]')?.textContent).toContain(
      en.runtimePolicy.knowledgeSetup.ocrReserved,
    );
    const vector = container.querySelector('[aria-label="Vector indexing enabled"]');
    await act(async () => (vector as HTMLButtonElement).click());
    expect(container.querySelector('[aria-label="Vector top-K"]')).toBeNull();
    expect(container.querySelector('[aria-label="Maximum graph LLM calls"]')).toBeTruthy();
    const note = container.querySelector('input[aria-label="Change note"]') as HTMLInputElement;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype,
        "value",
      )?.set;
      setter?.call(note, "Disable vector indexing");
      note.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const save = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Save execution policy",
    );
    await act(async () => save?.click());
    expect(mocks.createExecution).toHaveBeenCalledOnce();
    expect(mocks.createExecution.mock.calls[0][0].policy.knowledge_base).toEqual({
      ...policy.knowledge_base,
      vector_enabled: false,
    });
    await unmount();
  });

  it("preserves edits and offers reload on a head conflict", async () => {
    mocks.createExecution.mockRejectedValue(
      new ApiError(409, "conflict", { version: 9 }, "runtimePolicy.headConflict"),
    );
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    await act(async () => Promise.resolve());

    const input = container.querySelector(
      'input[aria-label="Maximum iterations"]',
    ) as HTMLInputElement;
    expect(input).toBeTruthy();
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype,
        "value",
      )?.set;
      setter?.call(input, "20");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const note = container.querySelector('input[aria-label="Change note"]') as HTMLInputElement;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype,
        "value",
      )?.set;
      setter?.call(note, "Tune agent budget");
      note.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const save = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Save execution policy",
    );
    await act(async () => save?.click());

    expect(input.value).toBe("20");
    expect(container.textContent).toContain("Reload active revision");
    await unmount();
  });

  it("requires confirmation before restoring a revision", async () => {
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <PolicyHistory
          kind="execution"
          head={HEAD}
          revisions={[
            {
              ...EXECUTION_REVISION,
              id: "33333333-3333-4333-8333-333333333333",
              sequence: 1,
            },
          ]}
          onRestored={vi.fn()}
        />
      </NextIntlClientProvider>,
    );
    const restore = Array.from(container.querySelectorAll("button")).find((button) =>
      button.textContent?.includes("Restore revision 1"),
    );
    await act(async () => restore?.click());
    expect(mocks.restoreExecution).not.toHaveBeenCalled();
    const confirm = Array.from(document.body.querySelectorAll("button")).find((button) =>
      button.textContent?.includes("Confirm restore"),
    );
    await act(async () => confirm?.click());
    expect(mocks.restoreExecution).toHaveBeenCalledOnce();
    await unmount();
  });
});

function setValue(element: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype =
    element instanceof HTMLTextAreaElement
      ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(prototype, "value")?.set?.call(element, value);
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

function findButton(root: ParentNode, label: string) {
  return Array.from(root.querySelectorAll("button")).find(
    (button) => button.textContent?.trim() === label,
  ) as HTMLButtonElement | undefined;
}

async function openTab(container: HTMLElement, label: string) {
  const trigger = Array.from(container.querySelectorAll('[role="tab"]')).find(
    (tab) => tab.textContent === label,
  ) as HTMLElement;
  await act(async () => {
    trigger.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, button: 0 }));
    await Promise.resolve();
  });
}

const GOVERNED_POLICY = {
  ...structuredClone(EXECUTION_POLICY),
  governance: {
    tiers: "baseline" as const,
    self_approval: "policy" as const,
    quorum: 2,
    on_expire: "cancel_run" as const,
    require_preview: false,
    escalation: {
      at_fraction: 0.75,
      chain: ["approver_group" as const, "team_owner" as const, "webhook" as const],
      webhook_url: null,
    },
    cedar_revision_digest: null,
  },
  safety: { injection_detector: "heuristic" as const, external_endpoint: null, secret_scan: true },
} satisfies ExecutionPolicy;

describe("Runtime Policy governance and safety", () => {
  it("validates governance and safety fields like the backend before saving", async () => {
    mocks.getExecution.mockResolvedValue({
      head: HEAD,
      revision: { ...EXECUTION_REVISION, policy: GOVERNED_POLICY },
    });
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    const fields = en.runtimePolicy.fields;
    const quorum = container.querySelector(
      `input[aria-label="${fields.governance.quorum}"]`,
    ) as HTMLInputElement;
    expect(quorum.value).toBe("2");
    await act(async () => setValue(quorum, "7"));
    expect(quorum.getAttribute("aria-invalid")).toBe("true");
    expect(container.textContent).toContain("between 2 and 5");

    const note = container.querySelector('input[aria-label="Change note"]') as HTMLInputElement;
    await act(async () => setValue(note, "Tighten governance"));
    const save = findButton(container, "Save execution policy")!;
    expect(save.disabled).toBe(true);
    await act(async () => setValue(quorum, "3"));
    expect(save.disabled).toBe(false);

    const endpoint = container.querySelector(
      `input[aria-label="${fields.safety.external_endpoint}"]`,
    ) as HTMLInputElement;
    await act(async () => setValue(endpoint, "ftp://classifier"));
    expect(endpoint.getAttribute("aria-invalid")).toBe("true");
    expect(save.disabled).toBe(true);
    await act(async () => setValue(endpoint, ""));
    expect(save.disabled).toBe(false);

    await act(async () => save.click());
    expect(mocks.createExecution).toHaveBeenCalledOnce();
    const sent = mocks.createExecution.mock.calls[0][0].policy;
    expect(sent.governance.quorum).toBe(3);
    expect(sent.safety.external_endpoint).toBeNull();
    await unmount();
  });

  it("rejects a non DNS-1123 runtime class and warns that allowlist mode blocks unlisted egress", async () => {
    mocks.getOperations.mockResolvedValue({
      head: HEAD,
      revision: {
        ...OPERATIONS_REVISION,
        policy: {
          ...OPERATIONS_POLICY,
          sandbox: {
            ...OPERATIONS_POLICY.sandbox,
            runtime_class_name: "",
            runtime_class_user_namespaces: false,
            chromium_sandbox: "auto",
          },
          egress_proxy: { mode: "allowlist" },
          kill_switch: { tool_names: [], integration_ids: [], run_ids: [] },
        },
      },
    });
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    await openTab(container, en.runtimePolicy.operations.title);
    expect(container.textContent).toContain(en.runtimePolicy.egress.allowlistWarning);
    expect(container.textContent).toContain(en.runtimePolicy.egress.allowlistEmpty);

    const runtimeClass = container.querySelector(
      `input[aria-label="${en.runtimePolicy.fields.sandbox.runtime_class_name}"]`,
    ) as HTMLInputElement;
    await act(async () => setValue(runtimeClass, "gVisor_runtime"));
    expect(runtimeClass.getAttribute("aria-invalid")).toBe("true");
    expect(container.textContent).toContain(en.runtimePolicy.validation.dns1123);
    await act(async () => setValue(runtimeClass, "gvisor"));
    expect(runtimeClass.getAttribute("aria-invalid")).toBeNull();

    const runIds = container.querySelector(
      `textarea[aria-label="${en.runtimePolicy.fields.kill_switch.run_ids}"]`,
    ) as HTMLTextAreaElement;
    await act(async () => setValue(runIds, "not-a-run-id"));
    expect(runIds.getAttribute("aria-invalid")).toBe("true");
    await unmount();
  });
});

describe("Cedar policy editor", () => {
  it("cedar editor validates then publishes and shows simulate decision", async () => {
    mocks.validateCedar.mockResolvedValueOnce({
      valid: false,
      errors: ["line 2: unexpected token"],
    });
    mocks.validateCedar.mockResolvedValueOnce({ valid: true, errors: [] });
    mocks.publishCedar.mockResolvedValue({
      head: { ...HEAD, version: 5 },
      revision: EXECUTION_REVISION,
    });
    mocks.simulateCedar.mockResolvedValue({
      outcome: "require_approval",
      tier: "T2",
      matched_policy_ids: ["team-finance"],
      reason: null,
      self_approval_permitted: false,
      tier_bumped_by_safety: false,
      policy_input_digest: `sha256:${"e".repeat(64)}`,
      policy_revision_digest: `sha256:${"f".repeat(64)}`,
    });
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    await openTab(container, en.runtimePolicy.cedar.tab);
    await act(async () => Promise.resolve());
    expect(mocks.getCedar).toHaveBeenCalledOnce();
    const cedar = en.runtimePolicy.cedar;
    const text = container.querySelector(
      `textarea[aria-label="${cedar.text}"]`,
    ) as HTMLTextAreaElement;
    expect(text.value).toContain("team-finance");

    const publish = findButton(container, cedar.publish)!;
    expect(publish.disabled).toBe(true);
    await act(async () => findButton(container, cedar.validate)!.click());
    expect(container.textContent).toContain("line 2: unexpected token");
    expect(publish.disabled).toBe(true);

    await act(async () =>
      setValue(text, '@id("team-finance")\npermit (principal, action, resource);'),
    );
    await act(async () => findButton(container, cedar.validate)!.click());
    expect(mocks.validateCedar).toHaveBeenLastCalledWith(
      '@id("team-finance")\npermit (principal, action, resource);',
    );
    expect(container.textContent).toContain(cedar.valid);
    const note = container.querySelector(`input[aria-label="${cedar.note}"]`) as HTMLInputElement;
    await act(async () => setValue(note, "Allow finance"));
    expect(publish.disabled).toBe(false);

    await act(async () => publish.click());
    expect(mocks.publishCedar).not.toHaveBeenCalled();
    mocks.getCedar.mockResolvedValue({
      ...CEDAR,
      workspace_text: '@id("team-finance")\npermit (principal, action, resource);',
    });
    const confirm = findButton(document.body, cedar.publishConfirm)!;
    await act(async () => confirm.click());
    expect(mocks.publishCedar).toHaveBeenCalledWith({
      text: '@id("team-finance")\npermit (principal, action, resource);',
      note: "Allow finance",
      expected_head_version: HEAD.version,
      expected_active_revision_id: EXECUTION_REVISION.id,
    });
    // 发布后重新读取当前策略，编辑器显示刚发布的文本。
    expect(mocks.getCedar).toHaveBeenCalledTimes(2);

    const toolName = container.querySelector(
      `input[aria-label="${cedar.simulate.toolName}"]`,
    ) as HTMLInputElement;
    await act(async () => setValue(toolName, "transfer_funds"));
    await act(async () => findButton(container, cedar.simulate.run)!.click());
    const subject = mocks.simulateCedar.mock.calls[0][0];
    expect(subject.action.name).toBe("transfer_funds");
    expect(subject.action.family).toBe("tool");
    expect(subject.text).toBe('@id("team-finance")\npermit (principal, action, resource);');
    const result = container.querySelector('[data-testid="simulate-result"]')!;
    expect(result.textContent).toContain(en.approvals.riskTier.T2);
    expect(result.textContent).toContain("team-finance");
    expect(result.textContent).toContain(cedar.simulate.outcome.require_approval);
    await unmount();
  });

  it("an auditor sees the Cedar policy read-only and nothing else", async () => {
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings readOnly />
      </NextIntlClientProvider>,
    );
    await act(async () => Promise.resolve());
    expect(mocks.getExecution).not.toHaveBeenCalled();
    expect(mocks.getCedar).toHaveBeenCalledOnce();
    const cedar = en.runtimePolicy.cedar;
    const text = container.querySelector(
      `textarea[aria-label="${cedar.text}"]`,
    ) as HTMLTextAreaElement;
    expect(text.readOnly).toBe(true);
    expect(container.textContent).toContain(cedar.readOnly);
    expect(findButton(container, cedar.validate)).toBeUndefined();
    expect(findButton(container, cedar.publish)).toBeUndefined();
    expect(findButton(container, cedar.simulate.run)).toBeUndefined();
    await unmount();
  });
});

describe("Cedar publish and the shared policy head", () => {
  const DRAFT = '@id("team-finance")\npermit (principal, action, resource);';

  async function validateAndNote(container: HTMLElement) {
    const cedar = en.runtimePolicy.cedar;
    const text = container.querySelector(
      `textarea[aria-label="${cedar.text}"]`,
    ) as HTMLTextAreaElement;
    await act(async () => setValue(text, DRAFT));
    await act(async () => findButton(container, cedar.validate)!.click());
    const note = container.querySelector(`input[aria-label="${cedar.note}"]`) as HTMLInputElement;
    await act(async () => setValue(note, "Allow finance"));
    return text;
  }

  async function publishConfirmed(container: HTMLElement) {
    const cedar = en.runtimePolicy.cedar;
    await act(async () => findButton(container, cedar.publish)!.click());
    await act(async () => findButton(document.body, cedar.publishConfirm)!.click());
  }

  it("publishes with the head advanced by an operations save", async () => {
    mocks.validateCedar.mockResolvedValue({ valid: true, errors: [] });
    mocks.createOperations.mockResolvedValue({
      head: { ...HEAD, version: 5 },
      revision: OPERATIONS_REVISION,
    });
    mocks.publishCedar.mockResolvedValue({
      head: { ...HEAD, version: 6 },
      revision: EXECUTION_REVISION,
    });
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    await openTab(container, en.runtimePolicy.operations.title);
    const note = container.querySelector('input[aria-label="Change note"]') as HTMLInputElement;
    await act(async () => setValue(note, "Tune ops"));
    await act(async () => findButton(container, "Save operations policy")!.click());
    expect(mocks.createOperations).toHaveBeenCalledOnce();

    await openTab(container, en.runtimePolicy.cedar.tab);
    await act(async () => Promise.resolve());
    await validateAndNote(container);
    await publishConfirmed(container);
    expect(mocks.publishCedar.mock.calls[0][0].expected_head_version).toBe(5);
    await unmount();
  });

  it("recovers from a head conflict without losing the edited text and warns about a dirty draft", async () => {
    mocks.validateCedar.mockResolvedValue({ valid: true, errors: [] });
    mocks.publishCedar
      .mockRejectedValueOnce(
        new ApiError(409, "conflict", { version: 9 }, "runtimePolicy.headConflict"),
      )
      .mockResolvedValueOnce({ head: { ...HEAD, version: 10 }, revision: EXECUTION_REVISION });
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    // 执行策略表单有未保存改动。
    const input = container.querySelector(
      'input[aria-label="Maximum iterations"]',
    ) as HTMLInputElement;
    await act(async () => setValue(input, "20"));

    await openTab(container, en.runtimePolicy.cedar.tab);
    await act(async () => Promise.resolve());
    const text = await validateAndNote(container);
    const cedar = en.runtimePolicy.cedar;
    await act(async () => findButton(container, cedar.publish)!.click());
    expect(document.body.textContent).toContain(cedar.publishDiscardsDraft);
    await act(async () => findButton(document.body, cedar.publishConfirm)!.click());
    expect(container.textContent).toContain(cedar.headConflict);
    expect(text.value).toBe(DRAFT);

    mocks.getExecution.mockResolvedValue({
      head: { ...HEAD, version: 9 },
      revision: EXECUTION_REVISION,
    });
    mocks.getOperations.mockResolvedValue({
      head: { ...HEAD, version: 9 },
      revision: OPERATIONS_REVISION,
    });
    await act(async () => findButton(container, cedar.reloadHead)!.click());
    expect(container.textContent).not.toContain(cedar.headConflict);
    expect(text.value).toBe(DRAFT);

    await publishConfirmed(container);
    expect(mocks.publishCedar).toHaveBeenCalledTimes(2);
    expect(mocks.publishCedar.mock.calls[1][0]).toMatchObject({
      text: DRAFT,
      expected_head_version: 9,
    });
    await unmount();
  });

  it("a concurrent execution change blocks saving execution until a full reload", async () => {
    mocks.validateCedar.mockResolvedValue({ valid: true, errors: [] });
    mocks.publishCedar.mockRejectedValue(
      new ApiError(409, "conflict", { version: 9 }, "runtimePolicy.headConflict"),
    );
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    await openTab(container, en.runtimePolicy.cedar.tab);
    await act(async () => Promise.resolve());
    const text = await validateAndNote(container);
    await publishConfirmed(container);

    const changed = {
      ...EXECUTION_REVISION,
      id: "44444444-4444-4444-8444-444444444444",
      policy: {
        ...structuredClone(EXECUTION_POLICY),
        agent: { ...EXECUTION_POLICY.agent, max_iterations: 99 },
      },
    };
    mocks.getExecution.mockResolvedValue({ head: { ...HEAD, version: 9 }, revision: changed });
    const cedar = en.runtimePolicy.cedar;
    await act(async () => findButton(container, cedar.reloadHead)!.click());
    expect(container.textContent).toContain(cedar.executionChanged);
    expect(findButton(container, cedar.publish)!.disabled).toBe(true);
    expect(text.value).toBe(DRAFT);

    await openTab(container, en.runtimePolicy.execution.title);
    const iterations = container.querySelector(
      'input[aria-label="Maximum iterations"]',
    ) as HTMLInputElement;
    // 未采纳别人的新修订：表单仍是旧值，保存被阻止，直到整体重新加载。
    expect(iterations.value).toBe("12");
    const note = container.querySelector('input[aria-label="Change note"]') as HTMLInputElement;
    await act(async () => setValue(note, "Mine"));
    const save = findButton(container, "Save execution policy")!;
    expect(save.disabled).toBe(true);
    await act(async () => findButton(container, en.runtimePolicy.reloadActive)!.click());
    expect(iterations.value).toBe("99");
    expect(container.textContent).toContain(en.runtimePolicy.reloadedNotice);
    expect(save.disabled).toBe(false);
    await unmount();
  });

  it("an active Cedar change found on reload requires validating again", async () => {
    mocks.validateCedar.mockResolvedValue({ valid: true, errors: [] });
    mocks.publishCedar.mockRejectedValueOnce(
      new ApiError(409, "conflict", { version: 9 }, "runtimePolicy.headConflict"),
    );
    const { container, unmount } = await renderComponent(
      <NextIntlClientProvider locale="en" messages={en}>
        <RuntimePolicySettings />
      </NextIntlClientProvider>,
    );
    await openTab(container, en.runtimePolicy.cedar.tab);
    await act(async () => Promise.resolve());
    const text = await validateAndNote(container);
    await publishConfirmed(container);

    const newDigest = `sha256:${"9".repeat(64)}`;
    mocks.getExecution.mockResolvedValue({
      head: { ...HEAD, version: 9 },
      revision: EXECUTION_REVISION,
    });
    mocks.getCedar.mockResolvedValue({
      ...CEDAR,
      digest: newDigest,
      effective_text: "forbid (principal, action, resource) when { true };",
    });
    const cedar = en.runtimePolicy.cedar;
    await act(async () => findButton(container, cedar.reloadHead)!.click());
    expect(container.textContent).not.toContain(cedar.headConflict);
    expect(container.textContent).toContain(cedar.activeChanged);
    expect(container.textContent).toContain(newDigest);
    expect(container.textContent).toContain("when { true }");
    expect(text.value).toBe(DRAFT);
    const publish = findButton(container, cedar.publish)!;
    expect(publish.disabled).toBe(true);
    await act(async () => findButton(container, cedar.validate)!.click());
    expect(publish.disabled).toBe(false);
    await unmount();
  });
});
