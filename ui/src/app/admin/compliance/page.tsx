"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { Download, ShieldCheck, ShieldX } from "lucide-react";
import { toast } from "sonner";

import { EvidenceExportOptions } from "@/components/admin/evidence-export-options";
import { EmptyState } from "@/components/empty-state";
import { LoadingSpinner } from "@/components/loading-spinner";
import { PageHeader } from "@/components/page-header";
import { StatusBadge } from "@/components/status-badge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";

import {
  complianceApi,
  type EvidenceExportOptions as ExportOptions,
  type EvidenceSessionItem,
} from "@/lib/api/compliance";
import { saveBlob } from "@/lib/download";

export default function AdminCompliancePage() {
  const t = useTranslations("compliance");
  const tCommon = useTranslations("common");
  const tGovernanceProfile = useTranslations("governanceProfile");
  const [sessions, setSessions] = useState<EvidenceSessionItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [chainOk, setChainOk] = useState<boolean | null>(null);
  const [verifyingSessionId, setVerifyingSessionId] = useState<string | null>(null);
  const [downloadingSessionId, setDownloadingSessionId] = useState<string | null>(null);
  const [exportOptions, setExportOptions] = useState<ExportOptions>({
    includeContent: false,
    anchor: false,
  });

  // <a href> 直连改为 authenticatedFetch + Blob：403/500 走 toast，而不是浏览器跳 JSON 错误页。
  const downloadPackage = async (sessionId: string) => {
    setDownloadingSessionId(sessionId);
    try {
      const blob = await complianceApi.downloadEvidencePackage(sessionId, exportOptions);
      saveBlob(blob, `evidence-${sessionId}.zip`);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("exportFailed"));
    } finally {
      setDownloadingSessionId(null);
    }
  };

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [list, chain] = await Promise.all([
        complianceApi.listEvidenceSessions({ limit: 50 }),
        complianceApi.verifyChain(),
      ]);
      setSessions(list.sessions);
      setChainOk(chain.ok);
    } catch (err) {
      // 加载失败要呈现明确错误态,不能伪装成"暂无证据会话"的空态。
      setError(err instanceof Error ? err.message : tCommon("loadFailed"));
    } finally {
      setLoading(false);
    }
  }, [tCommon]);

  useEffect(() => {
    void load();
  }, [load]);

  const verifySessionChain = async (sessionId: string) => {
    setVerifyingSessionId(sessionId);
    try {
      const result = await complianceApi.verifySessionChain(sessionId);
      setSessions((prev) =>
        prev.map((item) =>
          item.session_id === sessionId ? { ...item, chain_ok: result.ok } : item,
        ),
      );
      toast.success(result.ok ? t("sessionChainOk") : t("sessionChainBroken"));
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("verifySessionFailed"));
    } finally {
      setVerifyingSessionId(null);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("evidenceCenterTitle")}
        description={t("evidenceCenterDesc")}
        actions={
          chainOk != null ? (
            <StatusBadge variant={chainOk ? "success" : "destructive"} className="gap-1">
              {chainOk ? <ShieldCheck className="size-3.5" /> : <ShieldX className="size-3.5" />}
              {chainOk ? t("chainIntact") : t("chainBroken")}
            </StatusBadge>
          ) : null
        }
      />

      <Card>
        <CardHeader>
          <CardTitle className="text-base">{t("export.title")}</CardTitle>
          <CardDescription>{t("export.description")}</CardDescription>
        </CardHeader>
        <CardContent>
          <EvidenceExportOptions value={exportOptions} onChange={setExportOptions} />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">{t("evidenceSessionsTitle")}</CardTitle>
          <CardDescription>{t("evidenceSessionsDesc")}</CardDescription>
        </CardHeader>
        <CardContent>
          {loading ? (
            <div className="flex justify-center py-12">
              <LoadingSpinner />
            </div>
          ) : error ? (
            <EmptyState
              title={error}
              className="py-10"
              action={
                <Button variant="outline" size="sm" onClick={() => void load()}>
                  {tCommon("retry")}
                </Button>
              }
            />
          ) : sessions.length === 0 ? (
            <EmptyState title={t("noEvidenceSessions")} className="py-10" />
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b text-left">
                    <th className="text-muted-foreground pr-4 pb-2 font-medium">{t("colTitle")}</th>
                    <th className="text-muted-foreground pr-4 pb-2 font-medium">
                      {t("colWorkspace")}
                    </th>
                    <th className="text-muted-foreground pr-4 pb-2 font-medium">
                      {t("colOperatorScope")}
                    </th>
                    <th className="text-muted-foreground pr-4 pb-2 font-medium">{t("colChain")}</th>
                    <th className="text-muted-foreground pb-2 font-medium">{t("colActions")}</th>
                  </tr>
                </thead>
                <tbody>
                  {sessions.map((s) => (
                    <tr
                      key={s.session_id}
                      className="border-border/50 hover:bg-muted/40 border-b transition-colors"
                    >
                      <td className="py-3 pr-4">
                        <Link
                          href={`/sessions/${s.session_id}`}
                          className="text-primary hover:underline"
                        >
                          {s.title || s.session_id}
                        </Link>
                      </td>
                      <td className="py-3 pr-4">
                        <Badge variant="outline">
                          {s.team_id ? `team:${s.team_id}` : `user:${s.owner_user_id ?? "—"}`}
                        </Badge>
                      </td>
                      <td className="py-3 pr-4">
                        {s.operator_scope ? (
                          <Badge variant="outline">{s.operator_scope}</Badge>
                        ) : (
                          "—"
                        )}
                      </td>
                      <td className="py-3 pr-4">
                        <StatusBadge variant={s.chain_ok ? "success" : "destructive"}>
                          {s.chain_ok ? t("chainOk") : t("chainFail")}
                        </StatusBadge>
                      </td>
                      <td className="py-3">
                        <div className="flex flex-wrap gap-2">
                          <Button
                            variant="outline"
                            size="sm"
                            disabled={verifyingSessionId === s.session_id}
                            onClick={() => void verifySessionChain(s.session_id)}
                          >
                            {verifyingSessionId === s.session_id ? (
                              <LoadingSpinner />
                            ) : (
                              t("verifySessionChain")
                            )}
                          </Button>
                          <Button
                            variant="outline"
                            size="sm"
                            disabled={downloadingSessionId === s.session_id}
                            onClick={() => void downloadPackage(s.session_id)}
                          >
                            {downloadingSessionId === s.session_id ? (
                              <LoadingSpinner />
                            ) : (
                              <Download className="mr-1 size-3.5" />
                            )}
                            {t("downloadPackage")}
                          </Button>
                          <Button variant="outline" size="sm" asChild>
                            <Link href={`/admin/compliance/sessions/${s.session_id}`}>
                              {tGovernanceProfile("viewProfile")}
                            </Link>
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
