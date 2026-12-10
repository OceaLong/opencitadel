"use client";

import { useTranslations } from "next-intl";

import { FieldDescription, FieldGroup, FieldLegend, FieldSet } from "@/components/ui/field";

import type { ExecutionPolicy } from "@/lib/api/runtime-policies";

import {
  collectPolicyIssues,
  PolicyField,
  type PolicyFieldIssue,
  type PolicyGroupDefinition,
  readPolicyPath,
  usePolicyIssueMessage,
  writePolicyPath,
} from "./policy-field";

const GROUPS: readonly PolicyGroupDefinition[] = [
  {
    key: "agent",
    fields: [
      { path: "agent.max_iterations", type: "number", min: 1, max: 1000 },
      { path: "agent.max_retries", type: "number", min: 0, max: 10 },
      { path: "agent.parallel_tool_calls", type: "number", min: 1, max: 8 },
      { path: "agent.max_tool_calls_per_round", type: "number", min: 1, max: 16 },
      { path: "agent.retrieval_mode", type: "enum", options: ["always", "on_demand", "off"] },
      { path: "agent.plan_required", type: "boolean" },
      { path: "agent.plan_threshold_rounds", type: "number", min: 1, max: 1000 },
      { path: "agent.tool_schema_budget_tokens", type: "number", min: 1024, max: 131072 },
      { path: "agent.tool_search_threshold", type: "number", min: 1, max: 512 },
      { path: "agent.code_tool_callbacks_max", type: "number", min: 1, max: 500 },
      { path: "agent.run_token_cap", type: "number", min: 1000 },
      { path: "agent.max_attempts", type: "number", min: 1, max: 10 },
      { path: "agent.stream_reasoning_summary", type: "boolean" },
      { path: "agent.delegation.max_depth", type: "number", min: 1, max: 2 },
      { path: "agent.delegation.max_fanout", type: "number", min: 1, max: 16 },
      {
        path: "agent.delegation.default_budget_fraction",
        type: "number",
        min: 0.01,
        max: 1,
        step: 0.01,
      },
    ],
  },
  {
    key: "model_resilience",
    fields: [
      { path: "model_resilience.enabled", type: "boolean" },
      { path: "model_resilience.fallback_enabled", type: "boolean" },
      { path: "model_resilience.allow_cross_provider_fallback", type: "boolean" },
      { path: "model_resilience.fallback_on_quota_exceeded", type: "boolean" },
      { path: "model_resilience.allow_cross_provider_fallback_on_quota", type: "boolean" },
      { path: "model_resilience.max_attempts_per_call", type: "number", min: 1, max: 10 },
      {
        path: "model_resilience.max_call_budget_seconds",
        type: "number",
        min: 0.01,
        max: 600,
        step: 0.1,
      },
      { path: "model_resilience.breaker_window_seconds", type: "number", min: 1, max: 3600 },
      { path: "model_resilience.breaker_error_threshold", type: "number", min: 1, max: 100 },
      {
        path: "model_resilience.breaker_open_ttl_seconds",
        type: "number",
        min: 1,
        max: 3600,
      },
      {
        path: "model_resilience.breaker_halfopen_probe_timeout_seconds",
        type: "number",
        min: 1,
        max: 60,
      },
      { path: "model_resilience.fast_fail_on_open_circuit", type: "boolean" },
    ],
  },
  {
    key: "activity",
    fields: [
      { path: "activity.tool_timeout_seconds", type: "number", min: 1, max: 86400 },
      { path: "activity.mcp_connect_timeout_seconds", type: "number", min: 1, max: 3600 },
    ],
  },
  {
    key: "memory",
    fields: [
      { path: "memory.recall_limit", type: "number", min: 1, max: 100 },
      { path: "memory.recall_mode", type: "enum", options: ["always", "on_demand", "off"] },
      { path: "memory.vector_enabled", type: "boolean" },
    ],
  },
  {
    key: "knowledge_base",
    fields: [
      { path: "knowledge_base.vector_enabled", type: "boolean" },
      { path: "knowledge_base.chunk.parent_max_chars", type: "number", min: 101, max: 20000 },
      { path: "knowledge_base.chunk.child_max_chars", type: "number", min: 51, max: 5000 },
      { path: "knowledge_base.chunk.overlap", type: "number", min: 0, max: 1000 },
      { path: "knowledge_base.retrieval.vector_top_k", type: "number", min: 1, max: 100 },
      { path: "knowledge_base.retrieval.bm25_top_k", type: "number", min: 1, max: 100 },
      { path: "knowledge_base.retrieval.rrf_k", type: "number", min: 1, max: 1000 },
      { path: "knowledge_base.retrieval.final_top_k", type: "number", min: 1, max: 30 },
      { path: "knowledge_base.rerank.enabled", type: "boolean" },
      {
        path: "knowledge_base.rerank.timeout_seconds",
        type: "number",
        min: 0.01,
        max: 180,
        step: 0.1,
      },
      { path: "knowledge_base.graphrag.enabled", type: "boolean" },
      {
        path: "knowledge_base.graphrag.max_parent_chunks_per_doc",
        type: "number",
        min: 0,
        max: 5000,
      },
      { path: "knowledge_base.graphrag.concurrency", type: "number", min: 1, max: 20 },
      { path: "knowledge_base.graphrag.max_chunks", type: "number", min: 1, max: 1000000 },
      { path: "knowledge_base.graphrag.max_llm_calls", type: "number", min: 1, max: 1000000 },
      { path: "knowledge_base.graphrag.max_tokens", type: "number", min: 1, max: 1000000000 },
      {
        path: "knowledge_base.graphrag.deadline_seconds",
        type: "number",
        min: 0.01,
        max: 3600,
        step: 0.1,
      },
      {
        path: "knowledge_base.ocr.mode",
        type: "enum",
        options: ["off", "rapidocr", "vision_llm"],
      },
      { path: "knowledge_base.ocr.max_pages", type: "number", min: 0, max: 1000 },
      { path: "knowledge_base.document.max_bytes", type: "number", min: 1, max: 524288000 },
      { path: "knowledge_base.document.max_pages", type: "number", min: 1, max: 10000 },
    ],
  },
  {
    key: "governance",
    fields: [
      { path: "governance.tiers", type: "enum", options: ["baseline", "template"] },
      { path: "governance.self_approval", type: "enum", options: ["policy", "deny"] },
      { path: "governance.quorum", type: "number", min: 2, max: 5 },
      {
        path: "governance.on_expire",
        type: "enum",
        options: ["cancel_run", "decline_with_feedback", "extend_once"],
      },
      { path: "governance.require_preview", type: "boolean" },
      {
        path: "governance.escalation.at_fraction",
        type: "number",
        min: 0,
        max: 1,
        exclusive: true,
        step: 0.05,
      },
      {
        path: "governance.escalation.chain",
        type: "multi-enum",
        options: ["approver_group", "team_owner", "webhook"],
      },
      {
        path: "governance.escalation.webhook_url",
        type: "string",
        pattern: "httpUrl",
        maxLength: 2048,
        nullable: true,
      },
    ],
  },
  {
    key: "safety",
    fields: [
      {
        path: "safety.injection_detector",
        type: "enum",
        options: ["off", "heuristic", "external"],
      },
      {
        path: "safety.external_endpoint",
        type: "string",
        pattern: "httpUrl",
        maxLength: 2048,
        nullable: true,
      },
      { path: "safety.secret_scan", type: "boolean" },
    ],
  },
];

function fieldIsVisible(policy: ExecutionPolicy, path: string): boolean {
  const knowledge = policy.knowledge_base;
  if (path === "knowledge_base.retrieval.vector_top_k") return knowledge?.vector_enabled === true;
  if (path === "knowledge_base.rerank.timeout_seconds") return knowledge?.rerank?.enabled === true;
  if (path.startsWith("knowledge_base.graphrag.") && path !== "knowledge_base.graphrag.enabled") {
    return knowledge?.graphrag?.enabled === true;
  }
  if (path === "knowledge_base.ocr.max_pages") {
    return knowledge?.ocr?.mode === "vision_llm" || knowledge?.ocr?.mode === "rapidocr";
  }
  return true;
}

/** 执行策略的前端校验（字段约束 + 后端 model_validator 的跨字段规则）。 */
export function executionPolicyIssues(policy: ExecutionPolicy): Record<string, PolicyFieldIssue> {
  const issues = collectPolicyIssues(GROUPS, policy, (path) => fieldIsVisible(policy, path));
  const safety = policy.safety;
  if (
    safety?.injection_detector === "external" &&
    !safety.external_endpoint &&
    !issues["safety.external_endpoint"]
  ) {
    issues["safety.external_endpoint"] = { kind: "externalEndpointRequired" };
  }
  return issues;
}

export function ExecutionPolicyForm({
  policy,
  disabled,
  onChange,
}: {
  policy: ExecutionPolicy;
  disabled?: boolean;
  onChange: (policy: ExecutionPolicy) => void;
}) {
  const t = useTranslations("runtimePolicy");
  const issueMessage = usePolicyIssueMessage();
  const issues = executionPolicyIssues(policy);
  const knowledge = policy.knowledge_base;
  const basicKnowledge =
    knowledge?.vector_enabled === false &&
    knowledge?.rerank?.enabled === false &&
    knowledge?.graphrag?.enabled === false &&
    knowledge?.ocr?.mode === "off";
  const enhancedKnowledge =
    knowledge?.vector_enabled === true ||
    knowledge?.rerank?.enabled === true ||
    knowledge?.graphrag?.enabled === true ||
    knowledge?.ocr?.mode === "vision_llm" ||
    knowledge?.ocr?.mode === "rapidocr";
  const descriptions: Record<string, string> = {
    "knowledge_base.vector_enabled": t("knowledgeSetup.vector"),
    "knowledge_base.rerank.enabled": t("knowledgeSetup.rerank"),
    "knowledge_base.graphrag.enabled": t("knowledgeSetup.graph"),
    "knowledge_base.ocr.mode": t("knowledgeSetup.ocr"),
  };
  const ocrOptions = {
    off: t("knowledgeSetup.ocrOff"),
    rapidocr: t("knowledgeSetup.ocrReserved"),
    vision_llm: t("knowledgeSetup.ocrVision"),
  };

  return (
    <FieldGroup className="gap-6">
      {GROUPS.map((group) => (
        <FieldSet key={group.key} className="rounded-lg border p-4">
          <FieldLegend>{t(`groups.execution.${group.key}` as Parameters<typeof t>[0])}</FieldLegend>
          <FieldDescription>
            {t(`groupDescriptions.execution.${group.key}` as Parameters<typeof t>[0])}
          </FieldDescription>
          {group.key === "governance" ? (
            <FieldDescription>
              {policy.governance?.cedar_revision_digest
                ? t("governanceCedarPublished", {
                    digest: policy.governance.cedar_revision_digest,
                  })
                : t("governanceCedarBuiltin")}
            </FieldDescription>
          ) : null}
          {group.key === "knowledge_base" ? (
            <div className="bg-muted/40 space-y-2 rounded-md p-3 text-sm">
              <p className="font-medium">
                {basicKnowledge
                  ? t("knowledgeSetup.basic")
                  : enhancedKnowledge
                    ? t("knowledgeSetup.enhanced")
                    : t("knowledgeSetup.configured")}
              </p>
              <FieldDescription>{t("knowledgeSetup.enableSteps")}</FieldDescription>
            </div>
          ) : null}
          {group.fields
            .filter((definition) => fieldIsVisible(policy, definition.path))
            .map((definition) => (
              <PolicyField
                key={definition.path}
                definition={definition}
                label={t(`fields.${definition.path}` as Parameters<typeof t>[0])}
                description={descriptions[definition.path]}
                optionLabels={
                  definition.path === "knowledge_base.ocr.mode" ? ocrOptions : undefined
                }
                disabledOptions={
                  definition.path === "knowledge_base.ocr.mode" ? ["rapidocr"] : undefined
                }
                value={readPolicyPath(policy, definition.path)}
                disabled={disabled}
                error={issues[definition.path] ? issueMessage(issues[definition.path]) : undefined}
                onChange={(value) => onChange(writePolicyPath(policy, definition.path, value))}
              />
            ))}
        </FieldSet>
      ))}
    </FieldGroup>
  );
}
