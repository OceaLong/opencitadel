// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from "vitest";

import { mockNextIntl } from "@/test-utils/mocks";
import { renderComponent } from "@/test-utils/render";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("next-intl", () =>
  mockNextIntl({
    pageTitle: "Observability",
    pageDescription: "desc",
    noData: "No data",
    statOtel: "OpenTelemetry",
    enabled: "Enabled",
    disabled: "Disabled",
    noEndpoint: "No endpoint",
    statCaptureContent: "Content capture",
    statExported: "Spans exported",
    statErrors: "Export errors",
    notInProcessShort: "n/a",
    notInProcess: "The exporter runs in the execution kernel, not the API process.",
    dedupedHint: (values?: Record<string, unknown>) => `${values?.count ?? 0} deduped`,
    exporterTitle: "Exporter",
    exporterDescription: "Live exporter counters",
    lastError: "Last error",
    noErrors: "None",
    metricsEndpoint: "Metrics endpoint",
    loadFailed: "Load failed",
  }),
);
vi.mock("@/lib/api/fetch", () => ({ get: mocks.get }));

import AdminObservabilityPage from "./page";

const BASE = {
  otel_enabled: true,
  exporter_endpoint_host: "collector.internal:4317",
  capture_content: "redacted_preview",
  metrics_endpoint_enabled: true,
  exporter: {
    in_process: true,
    enabled: true,
    exported_total: 12,
    deduped_total: 3,
    errors_total: 2,
    last_error: "collector unreachable",
    last_error_at: "2026-11-03T00:00:00Z",
  },
};

describe("AdminObservabilityPage", () => {
  afterEach(() => {
    mocks.get.mockReset();
    document.body.replaceChildren();
  });

  it("shows export status, last error and capture_content", async () => {
    mocks.get.mockResolvedValue(BASE);
    const { container, unmount } = await renderComponent(<AdminObservabilityPage />);

    expect(mocks.get).toHaveBeenCalledWith("/admin/observability");
    expect(container.textContent).toContain("collector.internal:4317");
    expect(container.querySelector("[data-testid='capture-content']")?.textContent).toBe(
      "redacted_preview",
    );
    expect(container.querySelector("[data-testid='last-error']")?.textContent).toBe(
      "collector unreachable",
    );
    expect(container.textContent).toContain("12");
    await unmount();
  });

  it("says the exporter is not in this process instead of showing healthy zeros", async () => {
    mocks.get.mockResolvedValue({
      ...BASE,
      exporter: {
        ...BASE.exporter,
        in_process: false,
        exported_total: 0,
        errors_total: 0,
        last_error: null,
        last_error_at: null,
      },
    });
    const { container, unmount } = await renderComponent(<AdminObservabilityPage />);

    expect(container.textContent).toContain("not the API process");
    expect(container.textContent).toContain("n/a");
    await unmount();
  });

  it("renders an error state when the request fails", async () => {
    mocks.get.mockRejectedValue(new Error("boom"));
    const { container, unmount } = await renderComponent(<AdminObservabilityPage />);
    expect(container.textContent).toContain("boom");
    await unmount();
  });
});
