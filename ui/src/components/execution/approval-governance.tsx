"use client";

import { useTranslations } from "next-intl";

import { StatusBadge, type StatusBadgeVariant } from "@/components/status-badge";
import { Badge } from "@/components/ui/badge";

import type { ApprovalInboxItem } from "@/lib/api/approvals";

export type RiskTier = NonNullable<ApprovalInboxItem["tier"]>;

const TIER_VARIANTS: Record<RiskTier, StatusBadgeVariant> = {
  T0: "secondary",
  T1: "info",
  T2: "warning",
  T3: "destructive",
};

/** RiskTier 徽标：T0 直接执行 / T1 单人审批 / T2 双人审批 / T3 策略拒绝。 */
export function RiskTierBadge({ tier }: { tier: RiskTier | null | undefined }) {
  const t = useTranslations("approvals");
  if (!tier) return null;
  const labels: Record<RiskTier, string> = {
    T0: t("riskTier.T0"),
    T1: t("riskTier.T1"),
    T2: t("riskTier.T2"),
    T3: t("riskTier.T3"),
  };
  return (
    <StatusBadge variant={TIER_VARIANTS[tier]} data-testid="risk-tier">
      {labels[tier]}
    </StatusBadge>
  );
}

/** 审批卡治理字段；收件箱条目与执行视图的审批记录都只带其中一部分。 */
export type ApprovalGovernanceFields = Partial<
  Pick<
    ApprovalInboxItem,
    | "tier"
    | "matched_policy_ids"
    | "preview_status"
    | "preview_summary"
    | "preview_changed"
    | "credential_scopes"
    | "quorum_progress"
  >
>;

/**
 * 审批卡的治理摘要：命中策略、preview、凭据使用范围与 T2 法定人数进度。
 *
 * preview 摘要来自工具输出，属于不可信内容：只作为纯文本渲染（React 文本节点，
 * 不解析 Markdown / HTML，不把 URL 变成链接）。preview_changed：同一调用此前已获批，
 * 发送前重算的 preview 变了，旧审批作废、本卡是对新 preview 的重新审批。
 */
export function ApprovalGovernance({ item }: { item: ApprovalGovernanceFields }) {
  const t = useTranslations("approvals");
  const policies = item.matched_policy_ids ?? [];
  const scopes = item.credential_scopes ?? [];
  const quorum = item.quorum_progress;
  const preview = item.preview_summary?.trim();
  return (
    <div className="mt-2 space-y-2 text-xs">
      {quorum ? (
        <p data-testid="quorum-progress" className="text-warning font-medium">
          {t("quorumProgress", { approvals: quorum.approvals, required: quorum.required })}
        </p>
      ) : null}
      {policies.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-muted-foreground">{t("matchedPolicies")}</span>
          {policies.map((id, index) => (
            <Badge key={`${index}:${id}`} variant="outline" className="font-mono" translate="no">
              {id}
            </Badge>
          ))}
        </div>
      ) : null}
      {scopes.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-muted-foreground">{t("credentialScopes")}</span>
          {scopes.map((scope, index) => (
            <Badge
              key={`${index}:${scope.integration_name}:${scope.scope}`}
              variant="secondary"
              className="font-mono"
              translate="no"
            >
              {scope.integration_name} · {scope.scope}
            </Badge>
          ))}
        </div>
      ) : null}
      {item.preview_status === "preview_unavailable" ? (
        <p role="status" className="text-warning">
          {t("previewUnavailable")}
        </p>
      ) : preview ? (
        <section className="space-y-1" aria-label={t("preview")}>
          {item.preview_changed ? (
            <p role="status" data-testid="preview-changed" className="text-warning font-medium">
              {t("previewChanged")}
            </p>
          ) : null}
          <p className="text-muted-foreground">
            {t("preview")} · {t("previewUntrusted")}
          </p>
          <pre
            className="bg-muted/40 max-h-48 overflow-auto rounded-md border p-2 break-all whitespace-pre-wrap"
            translate="no"
          >
            {preview}
          </pre>
        </section>
      ) : null}
    </div>
  );
}
