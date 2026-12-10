"use client";

import { useEffect, useState } from "react";
import { useLocale, useTranslations } from "next-intl";

import { executionViewApi } from "@/lib/api/execution-view";
import type { RunPlan } from "@/lib/api/types/execution-view";

type PlanStatus = RunPlan["items"][number]["status"];

/**
 * The Run's recorded plan (P3-08): head items and the version timeline, from
 * the formal projection. A live projection, never part of an as-of cut; it
 * refetches on each live revision (new formal events) like the tool exposure.
 */
export function PlanPanel({
  runId,
  workspaceId,
  revision,
}: {
  runId: string;
  workspaceId: string;
  revision: number;
}) {
  const t = useTranslations("executionPlan");
  const locale = useLocale();
  const recordedAt = new Intl.DateTimeFormat(locale, { dateStyle: "short", timeStyle: "medium" });
  const statuses: Record<PlanStatus, string> = {
    pending: t("status.pending"),
    in_progress: t("status.in_progress"),
    done: t("status.done"),
    blocked: t("status.blocked"),
    skipped: t("status.skipped"),
  };
  const kinds = { write: t("kind.write"), update: t("kind.update") };
  const [observed, setObserved] = useState<{ runId: string; value: RunPlan } | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    executionViewApi
      .getRunPlan(runId, { workspaceId, signal: controller.signal, skipErrorHandler: true })
      .then((value) => {
        if (!controller.signal.aborted) setObserved({ runId, value });
      })
      .catch(() => {
        // Diagnostic only: a failed refetch keeps the last value shown; a Run
        // never read successfully shows nothing.
      });
    return () => controller.abort();
  }, [runId, workspaceId, revision]);
  const value = observed?.runId === runId ? observed.value : null;
  if (!value || !value.plan_id) return null;
  const history = [...value.history].reverse();
  return (
    <section data-plan-panel className="space-y-2 rounded-md border p-3 text-xs">
      <h3 className="font-medium">{t("title", { version: value.version })}</h3>
      <ol className="space-y-1">
        {value.items.map((item) => (
          <li key={item.item_id} data-plan-item data-status={item.status} className="break-words">
            <span className="bg-muted mr-1 rounded px-1 py-0.5">{statuses[item.status]}</span>
            <span className="font-mono">{item.item_id}</span> {item.title}
            {item.depends_on.length > 0 && (
              <span className="text-muted-foreground">
                {" "}
                {t("dependsOn", { items: item.depends_on.join(", ") })}
              </span>
            )}
            {item.note && <p className="text-muted-foreground pl-4">{item.note}</p>}
          </li>
        ))}
      </ol>
      {history.length > 0 && (
        <details open>
          <summary>{t("timeline", { count: value.history.length })}</summary>
          <ol className="space-y-1 pl-2">
            {history.map((entry) => (
              <li key={entry.version} data-plan-version={entry.version}>
                <p>
                  {t("version", { version: entry.version, round: entry.round_index })} ·{" "}
                  {kinds[entry.kind]} ·{" "}
                  <time dateTime={entry.recorded_at}>
                    {recordedAt.format(new Date(entry.recorded_at))}
                  </time>
                </p>
                <ul className="list-disc pl-4">
                  {entry.changes.map((change) => (
                    <li key={change.item_id} className="break-words">
                      <span className="font-mono">{change.item_id}</span> {change.title} →{" "}
                      {statuses[change.status]}
                    </li>
                  ))}
                </ul>
              </li>
            ))}
          </ol>
          {value.truncated > 0 && (
            <p className="text-muted-foreground">{t("truncated", { count: value.truncated })}</p>
          )}
        </details>
      )}
    </section>
  );
}
