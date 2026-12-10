"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";

import { AdminStatCard } from "@/components/admin/stat-card";
import { EmptyState } from "@/components/empty-state";
import { PageHeader } from "@/components/page-header";
import { StatusBadge } from "@/components/status-badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";

import { get } from "@/lib/api/fetch";
import type { components } from "@/lib/api/generated/schema";
import { IconActivity } from "@/lib/icons";

type ObservabilityStatus = components["schemas"]["ObservabilityStatus"];

export default function AdminObservabilityPage() {
  const t = useTranslations("adminObservability");
  const tCommon = useTranslations("common");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<ObservabilityStatus | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const data = await get<ObservabilityStatus>("/admin/observability");
        if (!cancelled) setStatus(data);
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : tCommon("loadFailed"));
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, [tCommon]);

  if (loading) {
    return (
      <div className="space-y-6">
        <Skeleton className="h-8 w-40" />
        <Skeleton className="h-40 rounded-xl" />
      </div>
    );
  }

  if (error || !status) {
    return (
      <div className="space-y-6">
        <PageHeader title={t("pageTitle")} description={t("pageDescription")} />
        <EmptyState title={error ?? t("noData")} className="py-12" />
      </div>
    );
  }

  const exporter = status.exporter;

  return (
    <div className="space-y-6">
      <PageHeader title={t("pageTitle")} description={t("pageDescription")} />

      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
        <Card className="gap-0 py-4">
          <CardHeader className="pb-2">
            <CardTitle className="text-muted-foreground text-sm font-medium">
              {t("statOtel")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <StatusBadge variant={status.otel_enabled ? "success" : "secondary"}>
              {status.otel_enabled ? t("enabled") : t("disabled")}
            </StatusBadge>
            <p className="text-muted-foreground mt-1 font-mono text-xs">
              {status.exporter_endpoint_host || t("noEndpoint")}
            </p>
          </CardContent>
        </Card>
        <Card className="gap-0 py-4">
          <CardHeader className="pb-2">
            <CardTitle className="text-muted-foreground text-sm font-medium">
              {t("statCaptureContent")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <div className="font-mono text-lg font-semibold" data-testid="capture-content">
              {status.capture_content}
            </div>
          </CardContent>
        </Card>
        <AdminStatCard
          label={t("statExported")}
          value={exporter.in_process ? exporter.exported_total : t("notInProcessShort")}
          hint={
            exporter.in_process ? t("dedupedHint", { count: exporter.deduped_total }) : undefined
          }
          icon={IconActivity}
        />
        <AdminStatCard
          label={t("statErrors")}
          value={exporter.in_process ? exporter.errors_total : t("notInProcessShort")}
        />
      </div>

      <Card>
        <CardHeader>
          <CardTitle>{t("exporterTitle")}</CardTitle>
          <CardDescription>
            {exporter.in_process ? t("exporterDescription") : t("notInProcess")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-2 text-sm">
          <div>
            <span className="text-muted-foreground">{t("lastError")}: </span>
            {exporter.last_error ? (
              <span className="font-mono break-all" data-testid="last-error">
                {exporter.last_error}
              </span>
            ) : (
              t("noErrors")
            )}
          </div>
          {exporter.last_error_at ? (
            <div className="text-muted-foreground text-xs">
              {new Date(exporter.last_error_at).toLocaleString()}
            </div>
          ) : null}
          <div className="text-muted-foreground text-xs">
            {t("metricsEndpoint")}: {status.metrics_endpoint_enabled ? t("enabled") : t("disabled")}
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
