"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";

import type { ApprovalInboxItem } from "@/lib/api/approvals";

/** A delegated child Run's approval: its parent Run and the parent's delegation brief. */
export function ApprovalLineage({ item }: { item: ApprovalInboxItem }) {
  const t = useTranslations("approvals.lineage");
  const parent = item.lineage?.parent_run_id;
  if (!parent) return null;
  return (
    <div className="mt-1 space-y-1 text-xs" data-root-run-id={item.lineage?.root_run_id}>
      <p className="text-muted-foreground flex flex-wrap gap-2">
        <span>{t("delegatedFrom")}</span>
        <Link className="underline" href={`/runs/${encodeURIComponent(parent)}`}>
          {t("openParentRun")}
        </Link>
      </p>
      {item.brief?.summary ? (
        <p className="line-clamp-3 break-words">
          <span className="font-medium">{t("brief")}: </span>
          {item.brief.summary}
        </p>
      ) : null}
    </div>
  );
}
