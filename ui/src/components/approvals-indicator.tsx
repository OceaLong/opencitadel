"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { ClipboardCheck } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

import { approvalsApi } from "@/lib/api/approvals";
import { APPROVALS_CHANGED_EVENT, subscribeAppEvent } from "@/lib/events";
import { cn } from "@/lib/utils";
import { useAuth } from "@/providers/auth-provider";

/** 角标轮询间隔（毫秒）。 */
const POLL_INTERVAL_MS = 60_000;
/** 单次拉取上限：只用于角标计数，达到上限显示 9+。 */
const COUNT_FETCH_LIMIT = 10;

/**
 * 顶栏"待我审批"入口：铃铛旁的图标按钮，带待审批数量角标，点击进入 /approvals
 * 收件箱。刷新时机：APPROVALS_CHANGED_EVENT（决策成功 / 新审批通知到达时立即
 * 刷新）+ 路由变化 + 60s 轮询兜底。
 */
export function ApprovalsIndicator({ className }: { className?: string }) {
  const t = useTranslations("approvals");
  const pathname = usePathname();
  const { user, loading: authLoading } = useAuth();
  const [pendingCount, setPendingCount] = useState(0);
  // 待审批里有 T2（双人审批）时角标加描边并换用更明确的无障碍标签。
  // 局限：/api/approvals 没有按 tier 过滤或计数的参数，这里只看角标拉取的前
  // COUNT_FETCH_LIMIT 条待审批；更早的 T2 落在第 10 条之后时不会点亮。
  const [highRisk, setHighRisk] = useState(false);

  useEffect(() => {
    // 未登录时组件不渲染（下方 return null），无需在此重置计数。
    if (authLoading || !user) return;
    let cancelled = false;
    const poll = async () => {
      try {
        const data = await approvalsApi.list(
          { status: "pending", limit: COUNT_FETCH_LIMIT },
          { skipAuthRefresh: true, skipAuthRedirect: true },
        );
        if (!cancelled) {
          setPendingCount(data.items.length);
          setHighRisk(data.items.some((item) => item.tier === "T2"));
        }
      } catch {
        // 静默失败：角标只是辅助提示，不打断当前页面。
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), POLL_INTERVAL_MS);
    const unsubscribe = subscribeAppEvent(APPROVALS_CHANGED_EVENT, () => void poll());
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      unsubscribe();
    };
  }, [authLoading, user, pathname]);

  if (authLoading || !user) return null;
  const label = highRisk ? t("indicatorHighRisk") : t("indicatorLabel");

  return (
    <Button
      variant="outline"
      size="icon-sm"
      className={cn("relative", className)}
      aria-label={label}
      title={label}
      asChild
    >
      <Link href="/approvals">
        <ClipboardCheck className="size-4" />
        {pendingCount > 0 && (
          <Badge
            variant="destructive"
            data-high-risk={highRisk ? "true" : undefined}
            className={cn(
              "text-2xs absolute -top-1 -right-1 flex size-4 items-center justify-center rounded-full p-0",
              highRisk && "ring-warning ring-2",
            )}
          >
            {pendingCount > 9 ? "9+" : pendingCount}
          </Badge>
        )}
      </Link>
    </Button>
  );
}
