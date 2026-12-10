"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useTranslations } from "next-intl";

import { executionViewApi } from "@/lib/api/execution-view";
import { ApiError } from "@/lib/api/fetch";
import type { RunDelegation } from "@/lib/api/types/execution-view";
import { useAuth } from "@/providers/auth-provider";
import { useClientDataScope } from "@/providers/client-data-provider";

const TERMINAL_CHILD = new Set(["completed", "failed", "cancelled"]);
const REFRESH_MS = 5000;

/** A delegation may still change while its child can run or is not projected yet. */
function settled(item: RunDelegation) {
  if (item.replayed) return item.status !== "started";
  return (
    item.status !== "started" &&
    (item.child_status == null ? item.status !== "unknown" : TERMINAL_CHILD.has(item.child_status))
  );
}

/** The current delegation projection of a parent Run; never part of an as-of view. */
export function ExecutionDelegations({
  runId,
  historical = false,
}: {
  runId: string;
  historical?: boolean;
}) {
  const { user, loading } = useAuth();
  const { scope, scopeRevision } = useClientDataScope();
  if (loading || !user || !scope || scope.userId !== user.id || !runId || historical) return null;
  return (
    <DelegationPanel
      key={`${user.id}:${scope.workspaceId}:${scopeRevision}:${runId}`}
      runId={runId}
      workspaceId={scope.workspaceId}
    />
  );
}

export function DelegationPanel({ runId, workspaceId }: { runId: string; workspaceId: string }) {
  const t = useTranslations("executionDelegations");
  const [observation, setObservation] = useState<{
    runId: string;
    items: RunDelegation[];
    failed: boolean;
  } | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refresh = async () => {
      let again = true;
      try {
        const value = await executionViewApi.getRunDelegations(runId, {
          workspaceId,
          signal: controller.signal,
          skipErrorHandler: true,
        });
        if (controller.signal.aborted) return;
        // Never show another Run's children after navigation.
        const items = value.items.filter((item) => item.parent_run_id === runId);
        setObservation({ runId, items, failed: false });
        again = items.some((item) => !settled(item));
      } catch (error) {
        if (controller.signal.aborted) return;
        again = !(error instanceof ApiError && [401, 403, 404].includes(error.code));
        setObservation({ runId, items: [], failed: again });
      }
      if (again && !controller.signal.aborted) timer = setTimeout(() => void refresh(), REFRESH_MS);
    };
    void refresh();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [runId, workspaceId]);
  if (observation?.runId !== runId) return null;
  if (observation.failed) return <p role="status">{t("loadFailed")}</p>;
  if (observation.items.length === 0) return null;
  return (
    <section aria-label={t("title")} className="space-y-2 rounded-md border p-3 text-sm">
      <h3 className="font-medium">{t("title")}</h3>
      <ul className="space-y-2">
        {observation.items.map((item) => (
          <li key={item.delegation_id} className="space-y-1" data-status={item.status}>
            <div className="flex flex-wrap items-center gap-2">
              <span className="bg-muted rounded px-1.5 py-0.5 text-xs">
                {t(`status.${item.status}`)}
              </span>
              {item.replayed ? (
                <span className="text-muted-foreground">{t("replayed")}</span>
              ) : (
                <>
                  <span className="text-muted-foreground">
                    {item.child_status
                      ? t("childStatus", {
                          status: t(`childStatusLabel.${item.child_status}`),
                        })
                      : t("childPending")}
                  </span>
                  <Link
                    className="underline"
                    href={`/runs/${encodeURIComponent(item.child_run_id)}`}
                  >
                    {t("openChild")}
                  </Link>
                </>
              )}
            </div>
            <p className="line-clamp-3 break-words" title={item.brief}>
              <span className="sr-only">{t("brief")}: </span>
              {item.brief}
            </p>
            <p className="text-muted-foreground text-xs">
              {t("budget", { percent: Math.round(item.budget_fraction * 100) })}
            </p>
            {item.failure_code && (
              <p className="text-xs">{t("failure", { code: item.failure_code })}</p>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
