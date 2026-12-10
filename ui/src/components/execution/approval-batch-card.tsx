"use client";
import { useLayoutEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";

import {
  type ApprovalBatch,
  approvalsApi,
  type ApprovalVerdict,
  type BatchDecisionResult,
} from "@/lib/api/approvals";

export type ApprovalBatchCardProps = {
  batch: ApprovalBatch;
  disabled?: boolean;
  onDecided?: (results: BatchDecisionResult[]) => void;
};

type Choice = { decision: ApprovalVerdict | null; feedback: string };

/**
 * 一个审批批次：逐项选择批准 / 拒绝 / 附意见拒绝该调用，再一次提交。
 * 「全部批准」「全部拒绝」只批量填充逐项选择，不直接提交。
 */
export function ApprovalBatchCard({ batch, disabled = false, onDecided }: ApprovalBatchCardProps) {
  const t = useTranslations("approvals.batch");
  const decidable = batch.items.filter((item) => item.invocation_id);
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [results, setResults] = useState<Record<string, BatchDecisionResult["status"]>>({});
  const [submitting, setSubmitting] = useState(false);
  const [failed, setFailed] = useState(false);
  const mounted = useRef(true);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const choiceOf = (id: string): Choice => choices[id] ?? { decision: null, feedback: "" };
  const choose = (id: string, update: Partial<Choice>) =>
    setChoices((current) => ({ ...current, [id]: { ...choiceOf(id), ...update } }));
  const fillAll = (decision: ApprovalVerdict) =>
    setChoices((current) =>
      Object.fromEntries(
        decidable.map((item) => [
          item.invocation_id!,
          { feedback: current[item.invocation_id!]?.feedback ?? "", decision },
        ]),
      ),
    );
  const pending = decidable.filter((item) => !results[item.invocation_id!]);
  const complete =
    pending.length > 0 &&
    pending.every((item) => {
      const choice = choiceOf(item.invocation_id!);
      return (
        choice.decision !== null &&
        (choice.decision !== "declined_with_feedback" || choice.feedback.trim() !== "")
      );
    });
  const locked = disabled || submitting;

  const submit = async () => {
    if (locked || !complete) return;
    setSubmitting(true);
    setFailed(false);
    try {
      const response = await approvalsApi.decideBatch(
        batch.batchId,
        pending.map((item) => {
          const choice = choiceOf(item.invocation_id!);
          return {
            invocation_id: item.invocation_id!,
            expected_subject_digest: item.subject_digest ?? null,
            decision: choice.decision!,
            feedback: choice.decision === "declined_with_feedback" ? choice.feedback.trim() : "",
          };
        }),
      );
      if (!mounted.current) return;
      setResults((current) => ({
        ...current,
        ...Object.fromEntries(response.results.map((item) => [item.invocation_id, item.status])),
      }));
      onDecided?.(response.results);
    } catch {
      if (mounted.current) setFailed(true);
    } finally {
      if (mounted.current) setSubmitting(false);
    }
  };

  const verdicts: { value: ApprovalVerdict; label: string }[] = [
    { value: "approved", label: t("approve") },
    { value: "rejected", label: t("reject") },
    { value: "declined_with_feedback", label: t("decline") },
  ];
  const resultLabels: Record<BatchDecisionResult["status"], string> = {
    applied: t("result.applied"),
    subject_changed: t("result.subjectChanged"),
    not_pending: t("result.notPending"),
  };

  return (
    <section
      className="space-y-3 rounded-md border p-3"
      aria-label={t("title", { count: batch.items.length })}
    >
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-medium">{t("title", { count: batch.items.length })}</h3>
        <div className="flex gap-2">
          <Button size="sm" variant="outline" disabled={locked} onClick={() => fillAll("approved")}>
            {t("approveAll")}
          </Button>
          <Button size="sm" variant="outline" disabled={locked} onClick={() => fillAll("rejected")}>
            {t("rejectAll")}
          </Button>
        </div>
      </header>
      <ol className="space-y-2">
        {batch.items.map((item) => {
          const id = item.invocation_id;
          const choice = id ? choiceOf(id) : null;
          const result = id ? results[id] : undefined;
          return (
            <li key={item.approval_id} className="space-y-1 border-t pt-2">
              <p className="text-sm">{item.subject_label}</p>
              <p className="text-muted-foreground text-xs">{item.risk_summary}</p>
              {!id ? (
                <p role="status" className="text-xs">
                  {t("notBatchable")}
                </p>
              ) : result ? (
                <p role="status" className="text-xs">
                  {resultLabels[result]}
                </p>
              ) : (
                <>
                  <div role="radiogroup" aria-label={item.subject_label} className="flex gap-2">
                    {verdicts.map((verdict) => (
                      <Button
                        key={verdict.value}
                        size="sm"
                        role="radio"
                        aria-checked={choice?.decision === verdict.value}
                        variant={choice?.decision === verdict.value ? "default" : "outline"}
                        disabled={locked}
                        onClick={() => choose(id, { decision: verdict.value })}
                      >
                        {verdict.label}
                      </Button>
                    ))}
                  </div>
                  {choice?.decision === "declined_with_feedback" && (
                    <Textarea
                      aria-label={t("feedbackLabel")}
                      placeholder={t("feedbackPlaceholder")}
                      maxLength={2048}
                      value={choice.feedback}
                      disabled={locked}
                      onChange={(event) => choose(id, { feedback: event.target.value })}
                    />
                  )}
                </>
              )}
            </li>
          );
        })}
      </ol>
      {failed && (
        <p role="alert" className="text-destructive text-xs">
          {t("failed")}
        </p>
      )}
      {pending.length > 0 && (
        <Button size="sm" disabled={locked || !complete} onClick={() => void submit()}>
          {submitting ? t("submitting") : t("submit")}
        </Button>
      )}
    </section>
  );
}
