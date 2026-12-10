"use client";

import { type FormEvent, useLayoutEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Check, MessageSquareReply, ShieldAlert, X } from "lucide-react";
import { toast } from "sonner";

import { ApprovalBar } from "@/components/session/approval-bar";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";

import type { ApprovalEventData } from "@/lib/api/types";

export type ApprovalActionsBarProps = {
  approval: Pick<ApprovalEventData, "approval_id" | "payload">;
  onSend: (decision: "approve" | `reject: ${string}`, feedback?: string) => Promise<void> | void;
  /**
   * 提供时「附意见拒绝」（declined_with_feedback，意见回填给模型、Run 继续）成为默认的
   * 否决动作，「拒绝并取消 Run」退为面板内的次级动作；未提供时保持旧的拒绝流程。
   */
  onDecline?: (feedback: string) => Promise<void> | void;
  disabled?: boolean;
  className?: string;
};

export function ApprovalActionsBar(props: ApprovalActionsBarProps) {
  return (
    <ApprovalActions key={`${props.approval.approval_id}:${Boolean(props.disabled)}`} {...props} />
  );
}
function ApprovalActions({
  approval,
  onSend,
  onDecline,
  disabled = false,
  className,
}: ApprovalActionsBarProps) {
  const t = useTranslations("approvalActions");
  const tApprovals = useTranslations("approvals");
  const tCommon = useTranslations("common");
  const [rejectOpen, setRejectOpen] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const payload = approval.payload;
  const mounted = useRef(true),
    busy = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  /** 执行一次决定；失败时提示并返回 false（附意见面板据此保持打开，意见不丢）。 */
  const run = async (action: () => Promise<void> | void): Promise<boolean> => {
    if (disabled || busy.current || !mounted.current) return false;
    busy.current = true;
    setSubmitting(true);
    try {
      await action();
      return true;
    } catch (error) {
      if (mounted.current) toast.error(error instanceof Error ? error.message : t("sendFailed"));
      return false;
    } finally {
      if (mounted.current) {
        busy.current = false;
        setSubmitting(false);
      }
    }
  };

  const send = (decision: "approve" | `reject: ${string}`, choiceFeedback?: string) =>
    run(() => onSend(decision, choiceFeedback));

  const withFeedback = async (decision: "reject" | "decline") => {
    if (disabled || busy.current || !mounted.current) return;
    const reason = feedback.trim();
    if (!reason) {
      toast.error(onDecline ? tApprovals("feedbackRequired") : t("rejectReasonRequired"));
      return;
    }
    const sent = await (decision === "decline" && onDecline
      ? run(() => onDecline(reason))
      : send(`reject: ${reason}`));
    if (sent && mounted.current) {
      setRejectOpen(false);
      setFeedback("");
    }
  };

  const submitDecline = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void withFeedback("decline");
  };

  return (
    <ApprovalBar className={className}>
      <div className="mb-2 flex flex-wrap items-start justify-between gap-2">
        <div>
          <p className="text-foreground flex items-center gap-1.5 text-sm font-medium">
            <ShieldAlert className="size-4" />
            {t("toolConfirmTitle")}
          </p>
          <p className="text-muted-foreground text-xs">{payload.tool_name ?? t("unknownTool")}</p>
          {payload.note ? <p className="text-warning mt-1 text-xs">{payload.note}</p> : null}
        </div>
        {!rejectOpen ? (
          <div className="flex gap-2">
            <Button
              size="sm"
              disabled={disabled || submitting}
              onClick={() => void send("approve")}
            >
              <Check className="size-3.5" />
              {t("approve")}
            </Button>
            <Button
              size="sm"
              variant={onDecline ? "secondary" : "outline"}
              disabled={disabled || submitting}
              onClick={() => setRejectOpen(true)}
            >
              {onDecline ? <MessageSquareReply className="size-3.5" /> : <X className="size-3.5" />}
              {onDecline ? tApprovals("declineWithFeedback") : t("reject")}
            </Button>
          </div>
        ) : null}
      </div>

      {rejectOpen && onDecline ? (
        <form className="space-y-2" onSubmit={submitDecline}>
          <Textarea
            aria-label={tApprovals("feedbackLabel")}
            value={feedback}
            onChange={(event) => setFeedback(event.target.value)}
            placeholder={tApprovals("feedbackPlaceholder")}
            rows={2}
            autoFocus
          />
          <p className="text-muted-foreground text-xs">{tApprovals("declineHint")}</p>
          <div className="flex flex-wrap gap-2">
            <Button type="submit" size="sm" disabled={disabled || submitting}>
              {tApprovals("declineSubmit")}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="text-destructive"
              disabled={disabled || submitting}
              onClick={() => void withFeedback("reject")}
            >
              {tApprovals("rejectAndCancel")}
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => setRejectOpen(false)}>
              {tCommon("cancel")}
            </Button>
          </div>
        </form>
      ) : rejectOpen ? (
        <div className="space-y-2">
          <Textarea
            value={feedback}
            onChange={(event) => setFeedback(event.target.value)}
            placeholder={t("rejectPlaceholder")}
            rows={2}
          />
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="destructive"
              disabled={disabled || submitting}
              onClick={() => void withFeedback("reject")}
            >
              {t("confirmReject")}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setRejectOpen(false)}>
              {tCommon("cancel")}
            </Button>
          </div>
        </div>
      ) : null}
    </ApprovalBar>
  );
}
