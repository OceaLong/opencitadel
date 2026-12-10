"use client";

import { type FormEvent, useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { Check, MessageSquareReply, ShieldAlert } from "lucide-react";
import { toast } from "sonner";

import { AsyncBoundary } from "@/components/async-boundary";
import { EmptyState } from "@/components/empty-state";
import { ApprovalGovernance, RiskTierBadge } from "@/components/execution/approval-governance";
import { ApprovalLineage } from "@/components/execution/approval-lineage";
import { LoadingSpinner } from "@/components/loading-spinner";
import { PageHeader } from "@/components/page-header";
import { ScrollablePageContent } from "@/components/scrollable-page-content";
import { StatusBadge, type StatusBadgeVariant } from "@/components/status-badge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";

import { type PaginatedFetcher, usePaginatedList } from "@/hooks/use-paginated-list";
import { formatDateTime } from "@/lib/admin-utils";
import {
  type ApprovalInboxItem,
  type ApprovalInboxStatus,
  approvalsApi,
} from "@/lib/api/approvals";
import { sessionApi } from "@/lib/api/session";

function approvalStatusVariant(status: string): StatusBadgeVariant {
  if (status === "pending") return "warning";
  if (status === "approved") return "success";
  if (status === "rejected") return "destructive";
  if (status === "declined_with_feedback") return "info";
  return "secondary";
}

function ApprovalInboxRow({
  item,
  statusLabels,
  onDecided,
}: {
  item: ApprovalInboxItem;
  statusLabels: Record<string, string>;
  onDecided: () => void;
}) {
  const t = useTranslations("approvals");
  const tActions = useTranslations("approvalActions");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [decisionError, setDecisionError] = useState<string | null>(null);

  const decide = async (
    decision: "approved" | "rejected" | "declined_with_feedback",
    reason = "",
  ): Promise<boolean> => {
    setSubmitting(true);
    setDecisionError(null);
    try {
      await sessionApi.decideApproval(item.approval_id, decision, reason);
      // 决定接口不返回法定人数进度，卡片上的进度可能已过期：T2 的同意只说「已记票」，
      // 是否已达到法定人数以刷新后的列表为准。
      toast.success(
        decision === "approved"
          ? item.quorum_progress
            ? t("voteRecorded")
            : t("approveSuccess")
          : decision === "rejected"
            ? t("rejectSuccess")
            : t("declineSuccess"),
      );
      onDecided();
      return true;
    } catch (error) {
      // 收件箱条目不带「谁已投过票」，重复投票由后端拒绝：把拒绝原因直接显示在卡片上。
      const message = error instanceof Error ? error.message : tActions("sendFailed");
      setDecisionError(message);
      toast.error(message);
      return false;
    } finally {
      setSubmitting(false);
    }
  };

  // 附意见拒绝是默认的否决动作（反馈回填给模型，Run 继续）；拒绝并取消 Run 为次级动作。
  const sendFeedback = async (decision: "declined_with_feedback" | "rejected") => {
    const reason = feedback.trim();
    if (!reason) {
      toast.error(t("feedbackRequired"));
      return;
    }
    if (await decide(decision, reason)) {
      setFeedbackOpen(false);
      setFeedback("");
    }
  };

  const submitFeedback = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void sendFeedback("declined_with_feedback");
  };

  const sessionHref =
    item.source_entity_type === "session" ? `/sessions/${item.source_entity_id}` : null;

  return (
    <div
      className="grid gap-3 rounded-lg border p-4"
      data-approval-id={item.approval_id}
      data-run-id={item.run_id}
      data-subject-activity-id={item.subject_activity_id}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <StatusBadge variant={approvalStatusVariant(item.status)}>
              {statusLabels[item.status] ?? item.status}
            </StatusBadge>
            <RiskTierBadge tier={item.tier} />
            <Badge variant="outline" translate="no">
              {item.approval_kind}
            </Badge>
          </div>
          <h3 className="mt-2 text-sm font-medium break-all">{item.subject_label}</h3>
          <ApprovalLineage item={item} />
          <ApprovalGovernance item={item} />
          <p className="text-muted-foreground mt-1 text-xs break-all">{item.risk_summary}</p>
          <p className="text-muted-foreground mt-1 text-xs">
            {t("requestedAt", { time: formatDateTime(item.requested_at, locale) })}
            {item.decided_at
              ? ` · ${t("decidedAt", { time: formatDateTime(item.decided_at, locale) })}`
              : ""}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {sessionHref ? (
            <Button variant="ghost" size="sm" asChild>
              <Link href={sessionHref}>{t("viewSession")}</Link>
            </Button>
          ) : null}
          {item.status === "pending" && !feedbackOpen ? (
            <>
              <Button size="sm" disabled={submitting} onClick={() => void decide("approved")}>
                <Check className="size-3.5" />
                {tActions("approve")}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                disabled={submitting}
                onClick={() => setFeedbackOpen(true)}
              >
                <MessageSquareReply className="size-3.5" />
                {t("declineWithFeedback")}
              </Button>
            </>
          ) : null}
        </div>
      </div>
      {decisionError ? (
        <p role="alert" className="text-destructive text-xs break-words">
          {decisionError}
        </p>
      ) : null}
      {feedbackOpen ? (
        <form className="space-y-2" onSubmit={submitFeedback}>
          <Textarea
            aria-label={t("feedbackLabel")}
            value={feedback}
            onChange={(event) => setFeedback(event.target.value)}
            placeholder={t("feedbackPlaceholder")}
            rows={2}
            autoFocus
          />
          <p className="text-muted-foreground text-xs">{t("declineHint")}</p>
          <div className="flex flex-wrap gap-2">
            <Button type="submit" size="sm" disabled={submitting}>
              {t("declineSubmit")}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="text-destructive"
              disabled={submitting}
              onClick={() => void sendFeedback("rejected")}
            >
              {t("rejectAndCancel")}
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => setFeedbackOpen(false)}>
              {tCommon("cancel")}
            </Button>
          </div>
        </form>
      ) : null}
    </div>
  );
}

export default function ApprovalsPage() {
  const t = useTranslations("approvals");
  const tCommon = useTranslations("common");
  const [status, setStatus] = useState<ApprovalInboxStatus | "all">("pending");

  const statusLabels: Record<string, string> = {
    pending: t("status.pending"),
    approved: t("status.approved"),
    rejected: t("status.rejected"),
    declined_with_feedback: t("status.declined_with_feedback"),
    cancelled: t("status.cancelled"),
    expired: t("status.expired"),
  };

  // /api/approvals 不返回 total：多取一条判断是否还有下一页，total 只用于翻页判定。
  const fetchApprovals = useCallback<PaginatedFetcher<ApprovalInboxItem>>(
    async ({ limit, offset }) => {
      const data = await approvalsApi.list({
        status: status === "all" ? undefined : status,
        limit: limit + 1,
        offset,
        groupBy: "root_run",
      });
      const hasMore = data.items.length > limit;
      const items = hasMore ? data.items.slice(0, limit) : data.items;
      return { items, total: offset + items.length + (hasMore ? 1 : 0) };
    },
    [status],
  );

  const { items, loading, error, offset, canPrev, canNext, load, nextPage, prevPage } =
    usePaginatedList<ApprovalInboxItem>(fetchApprovals);

  useEffect(() => {
    // status 筛选变化时回到第一页重新加载。
    void load(0);
  }, [fetchApprovals, load]);

  return (
    <ScrollablePageContent>
      <div className="grid gap-5">
        <PageHeader
          title={t("title")}
          description={t("description")}
          actions={
            <Select
              value={status}
              onValueChange={(value) => setStatus(value as ApprovalInboxStatus | "all")}
            >
              <SelectTrigger className="w-full sm:w-[180px]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="pending">{statusLabels.pending}</SelectItem>
                <SelectItem value="approved">{statusLabels.approved}</SelectItem>
                <SelectItem value="rejected">{statusLabels.rejected}</SelectItem>
                <SelectItem value="declined_with_feedback">
                  {statusLabels.declined_with_feedback}
                </SelectItem>
                <SelectItem value="cancelled">{statusLabels.cancelled}</SelectItem>
                <SelectItem value="expired">{statusLabels.expired}</SelectItem>
                <SelectItem value="all">{t("filterAll")}</SelectItem>
              </SelectContent>
            </Select>
          }
        />
        <AsyncBoundary
          loading={loading}
          error={error}
          onRetry={() => void load(offset)}
          loadingFallback={
            <div className="flex justify-center py-12">
              <LoadingSpinner />
            </div>
          }
        >
          {items.length === 0 ? (
            <EmptyState icon={ShieldAlert} title={t("empty")} className="py-12" />
          ) : (
            <div className="grid gap-3">
              {items.map((item) => (
                <ApprovalInboxRow
                  key={item.approval_id}
                  item={item}
                  statusLabels={statusLabels}
                  onDecided={() => void load(offset)}
                />
              ))}
            </div>
          )}
          {(canPrev || canNext) && (
            <div className="mt-4 flex justify-end gap-2">
              <Button
                variant="outline"
                size="sm"
                disabled={!canPrev}
                onClick={() => void prevPage()}
              >
                {tCommon("previousPage")}
              </Button>
              <Button
                variant="outline"
                size="sm"
                disabled={!canNext}
                onClick={() => void nextPage()}
              >
                {tCommon("nextPage")}
              </Button>
            </div>
          )}
        </AsyncBoundary>
      </div>
    </ScrollablePageContent>
  );
}
