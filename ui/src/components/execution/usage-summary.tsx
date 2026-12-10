"use client";

import { useTranslations } from "next-intl";

import type { RunView } from "@/lib/api/types/execution-view";

type UsageGroup = NonNullable<NonNullable<RunView["usage"]>[string]>;

/** These subtotals belong to the same authorized public cut as the Run. */
export function ExecutionUsageSummary({
  usage,
  runId,
}: {
  usage: RunView["usage"];
  runId?: string;
}) {
  const t = useTranslations("executionUsage");
  const entries = Object.entries(usage ?? {});
  if (!entries.length) return null;
  const purposes: Record<string, string> = {
    production: t("purpose.production"),
    evaluation_subject: t("purpose.evaluation_subject"),
    evaluation_judge: t("purpose.evaluation_judge"),
    unknown: t("purpose.unknown"),
  };
  const kinds: Record<string, string> = {
    main_answer: t("kind.main_answer"),
    context_summary: t("kind.context_summary"),
    other: t("kind.other"),
  };
  const unknown = t("unknownValue");
  const count = (value: number | null | undefined) => (value == null ? unknown : String(value));
  const ms = (value: number | null | undefined) =>
    value == null ? unknown : t("milliseconds", { value });
  const callsHref = `${runId ? `/runs/${encodeURIComponent(runId)}` : ""}?${runId ? `run=${encodeURIComponent(runId)}&` : ""}view=debug&kind=model`;
  const cells = (group: UsageGroup) => (
    <>
      <td>{group.calls}</td>
      <td>{count(group.tokens?.input)}</td>
      <td>{count(group.tokens?.output)}</td>
      <td>{count(group.tokens?.cache_read)}</td>
      <td>{count(group.tokens?.cache_write)}</td>
      <td className="font-mono">{t("amountUsd", { amount: group.known_cost_usd })}</td>
      <td>{group.unknown_cost_calls}</td>
      <td className="font-mono">
        {(["queue_wait_ms", "ttft_ms", "stream_ms", "total_ms"] as const).map((field) => (
          <span key={field} className="mr-2 whitespace-nowrap">
            {t(`latency.${field}`)} {ms(group.latency?.[field])}
          </span>
        ))}
      </td>
      <td>
        {(group.replayed_calls ?? 0) > 0 && (
          <span className="rounded border px-1" data-usage-replayed>
            {t("replayed", { count: group.replayed_calls ?? 0 })}
          </span>
        )}
      </td>
    </>
  );
  return (
    <section className="bg-card space-y-3 rounded-md border p-3 text-sm" aria-label={t("title")}>
      <h2 className="font-medium">{t("title")}</h2>
      <p className="text-muted-foreground text-xs">{t("knownOnly")}</p>
      {entries.map(([purpose, value]) => (
        <div key={purpose} className="space-y-2">
          <h3 className="font-medium">{purposes[purpose] ?? purposes.unknown}</h3>
          <table className="w-full text-left text-xs">
            <thead>
              <tr>
                <th>{t("group")}</th>
                <th>{t("calls")}</th>
                <th>{t("tokens.input")}</th>
                <th>{t("tokens.output")}</th>
                <th>{t("tokens.cache_read")}</th>
                <th>{t("tokens.cache_write")}</th>
                <th>{t("knownCost")}</th>
                <th>{t("unknownCost")}</th>
                <th>{t("latency.title")}</th>
                <th>{t("replayedHeader")}</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(value.groups ?? { other: value }).map(([kind, group]) => (
                <tr key={kind} data-usage-kind={kind}>
                  <th className="font-normal">{kinds[kind] ?? kinds.other}</th>
                  {cells(group)}
                </tr>
              ))}
              {Object.entries(value.by_model ?? {}).map(([model, group]) => (
                <tr key={`model:${model}`} data-usage-model={model}>
                  <th className="pl-3 font-normal break-all" translate="no">
                    {model}
                  </th>
                  {cells(group)}
                </tr>
              ))}
            </tbody>
          </table>
          <a className="underline" href={callsHref}>
            {t("viewCalls")}
          </a>
        </div>
      ))}
    </section>
  );
}
