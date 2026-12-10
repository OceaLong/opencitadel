// @vitest-environment jsdom

import { act, useState } from "react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, describe, expect, it, vi } from "vitest";

import { complianceApi, type EvidenceExportOptions as Options } from "@/lib/api/compliance";
import * as fetchModule from "@/lib/api/fetch";

import { renderComponent } from "@/test-utils/render";

import en from "../../../messages/en.json";

const mocks = vi.hoisted(() => ({ saveBlob: vi.fn() }));
vi.mock("@/lib/download", () => ({ saveBlob: mocks.saveBlob }));

import { EvidenceExportOptions } from "./evidence-export-options";

const t = en.compliance.export;

function Harness({ onChange }: { onChange: (value: Options) => void }) {
  const [value, setValue] = useState<Options>({ includeContent: false, anchor: false });
  return (
    <EvidenceExportOptions
      value={value}
      onChange={(next) => {
        setValue(next);
        onChange(next);
      }}
    />
  );
}

async function render(onChange = vi.fn()) {
  return renderComponent(
    <NextIntlClientProvider locale="en" messages={en}>
      <Harness onChange={onChange} />
    </NextIntlClientProvider>,
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  mocks.saveBlob.mockReset();
  document.body.replaceChildren();
});

describe("Evidence export options", () => {
  it("warns that include_content exports content to auditors", async () => {
    const onChange = vi.fn();
    const { container, unmount } = await render(onChange);
    expect(container.textContent).not.toContain(t.includeContentWarning);
    const toggle = container.querySelector(
      `[role="switch"][aria-label="${t.includeContent}"]`,
    ) as HTMLButtonElement;
    await act(async () => toggle.click());
    expect(onChange).toHaveBeenLastCalledWith({ includeContent: true, anchor: false });
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      t.includeContentWarning,
    );
    const anchor = container.querySelector(
      `[role="switch"][aria-label="${t.anchor}"]`,
    ) as HTMLButtonElement;
    await act(async () => anchor.click());
    expect(onChange).toHaveBeenLastCalledWith({ includeContent: true, anchor: true });
    await unmount();
  });

  it("downloads the public signing keys", async () => {
    const keys = {
      keys: [
        {
          key_id: "k1",
          algorithm: "ed25519",
          public_key_b64: "AAAA",
          valid_from: "2026-12-01T00:00:00Z",
        },
      ],
    };
    const list = vi.spyOn(complianceApi, "listSigningKeys").mockResolvedValue(keys);
    const { container, unmount } = await render();
    const download = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent?.trim() === t.signingKeys,
    )!;
    await act(async () => download.click());
    expect(list).toHaveBeenCalledOnce();
    const [blob, filename] = mocks.saveBlob.mock.calls[0];
    expect(filename).toBe("opencitadel-evidence-signing-keys.json");
    const text = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blob as Blob);
    });
    expect(JSON.parse(text)).toEqual(keys);
    await unmount();
  });

  it("passes include_content and anchor to the package download", async () => {
    const fetchSpy = vi
      .spyOn(fetchModule, "authenticatedFetch")
      .mockImplementation(async () => new Response("zip", { status: 200 }));
    await complianceApi.downloadEvidencePackage("s-1", { includeContent: true, anchor: true });
    expect(fetchSpy.mock.calls[0][0]).toBe(
      "/admin/evidence/sessions/s-1/package?include_content=true&anchor=true",
    );
    await complianceApi.downloadEvidencePackage("s-1");
    expect(fetchSpy.mock.calls[1][0]).toBe("/admin/evidence/sessions/s-1/package");
  });
});
