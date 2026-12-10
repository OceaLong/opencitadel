"use client";

import { type FormEvent, useCallback, useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { AlertTriangle, Loader2, RefreshCw } from "lucide-react";
import { toast } from "sonner";

import { RiskTierBadge } from "@/components/execution/approval-governance";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";

import { ApiError } from "@/lib/api";
import {
  type ActiveExecutionPolicy,
  type CedarSimulateSubject,
  type CedarValidation,
  type CurrentCedarPolicy,
  type PolicyDecision,
  runtimePolicyApi,
} from "@/lib/api/runtime-policies";

const EFFECTS = [
  "read_only",
  "workspace_write",
  "external_write",
  "interactive",
  "irreversible",
  "kernel_state",
] as const;
const CAPABILITIES = [
  "knowledge_read",
  "code_read",
  "integration_read",
  "web_read",
  "generation",
  "execution",
  "unknown",
] as const;
const IDEMPOTENCY = ["safe", "idempotent_with_key", "non_idempotent", "unknown"] as const;
const APPROVAL_MODES = ["never", "policy", "always"] as const;
const INTEGRATION_KINDS = ["native", "mcp", "a2a", "actuator"] as const;
const SCOPE_TYPES = ["personal", "team"] as const;

type SimulateForm = {
  name: string;
  effect: (typeof EFFECTS)[number];
  capability: (typeof CAPABILITIES)[number];
  idempotency: (typeof IDEMPOTENCY)[number];
  approval: (typeof APPROVAL_MODES)[number];
  integrationKind: (typeof INTEGRATION_KINDS)[number];
  scopeType: (typeof SCOPE_TYPES)[number];
  useDraft: boolean;
};

const INITIAL_SIMULATION: SimulateForm = {
  name: "",
  effect: "external_write",
  capability: "unknown",
  idempotency: "non_idempotent",
  approval: "policy",
  integrationKind: "native",
  scopeType: "team",
  useDraft: true,
};

export type CedarPolicyEditorProps = {
  /** 审计员：只读查看当前生效策略，不显示校验 / 发布 / 模拟。 */
  readOnly?: boolean;
  /** 发布所需的执行策略 head（乐观并发）；只读时可省略。 */
  expected?: { headVersion: number; revisionId: string };
  onPublished?: (active: ActiveExecutionPolicy) => void;
  /**
   * head 冲突后重新读取共享 head（不动编辑器文本）。返回 false 表示执行策略的生效修订
   * 已被别人改过：需要先在执行策略页签整体重新加载，head 才会推进。
   */
  onReloadHead?: () => Promise<boolean>;
  /** 执行策略表单有未保存改动：发布后会被新的生效修订覆盖，确认框里提示。 */
  executionDraftDirty?: boolean;
};

/**
 * Cedar 策略编辑器：工作区策略文本的校验、发布（二次确认）与模拟。
 * 发布必须基于「最近一次校验通过且之后未改动」的文本。
 */
export function CedarPolicyEditor({
  readOnly = false,
  expected,
  onPublished,
  onReloadHead,
  executionDraftDirty = false,
}: CedarPolicyEditorProps) {
  const t = useTranslations("runtimePolicy.cedar");
  const tApprovals = useTranslations("approvals");
  const [current, setCurrent] = useState<CurrentCedarPolicy>();
  const [loadFailed, setLoadFailed] = useState(false);
  const [text, setText] = useState("");
  const [validation, setValidation] = useState<{ text: string; result: CedarValidation }>();
  const [validating, setValidating] = useState(false);
  const [note, setNote] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [publishing, setPublishing] = useState(false);
  // 冲突按发生时的 expected（head 版本 + 执行修订）记住：expected 推进后自动解除。
  const expectedKey = expected ? `${expected.headVersion}:${expected.revisionId}` : "";
  const [conflictKey, setConflictKey] = useState<string | null>(null);
  const [blockedKey, setBlockedKey] = useState<string | null>(null);
  const headConflict = conflictKey !== null && conflictKey === expectedKey;
  const executionChanged = headConflict && blockedKey === expectedKey;
  const [reloadingHead, setReloadingHead] = useState(false);
  // 重新读取 head 时发现生效 Cedar 策略已被别人发布：记住新 digest 并提示重新校验。
  const [activeChanged, setActiveChanged] = useState<string | null>(null);
  const [simulation, setSimulation] = useState<SimulateForm>(INITIAL_SIMULATION);
  const [simulating, setSimulating] = useState(false);
  const [decision, setDecision] = useState<PolicyDecision>();

  const load = useCallback(async () => {
    try {
      const next = await runtimePolicyApi.getCedar();
      setCurrent(next);
      setText(next.workspace_text ?? "");
      setValidation(undefined);
      setLoadFailed(false);
    } catch (error) {
      setLoadFailed(true);
      toast.error(error instanceof Error ? error.message : t("loadFailed"));
    }
  }, [t]);

  useEffect(() => {
    void load();
  }, [load]);

  const validate = async () => {
    setValidating(true);
    try {
      const snapshot = text;
      setValidation({ text: snapshot, result: await runtimePolicyApi.validateCedar(snapshot) });
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("validateFailed"));
    } finally {
      setValidating(false);
    }
  };

  const validated = validation?.text === text && validation.result.valid;
  const canPublish = !readOnly && !!expected && validated && note.trim() !== "" && !publishing;

  const publish = async () => {
    if (!canPublish || !expected) return;
    setPublishing(true);
    try {
      const active = await runtimePolicyApi.publishCedar({
        text,
        note: note.trim(),
        expected_head_version: expected.headVersion,
        expected_active_revision_id: expected.revisionId,
      });
      setConfirmOpen(false);
      setNote("");
      setConflictKey(null);
      setActiveChanged(null);
      toast.success(t("publishSuccess"));
      onPublished?.(active);
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.errorKey === "runtimePolicy.headConflict") {
        // 共享 head 已被其它保存推进：保留编辑器文本与校验结果，只需重新读取 head。
        setConfirmOpen(false);
        setConflictKey(expectedKey);
        return;
      }
      toast.error(error instanceof Error ? error.message : t("publishFailed"));
    } finally {
      setPublishing(false);
    }
  };

  const reloadHead = async () => {
    if (!onReloadHead) return;
    setReloadingHead(true);
    try {
      const ready = await onReloadHead();
      if (!ready) setBlockedKey(expectedKey);
      const next = await runtimePolicyApi.getCedar();
      if (current && next.digest !== current.digest) {
        // 文本保留，但校验结果基于旧的生效策略：作废，发布前必须重新校验。
        setCurrent(next);
        setValidation(undefined);
        setActiveChanged(next.digest);
      }
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("loadFailed"));
    } finally {
      setReloadingHead(false);
    }
  };

  const simulate = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const name = simulation.name.trim();
    if (!name) {
      toast.error(t("simulate.toolNameRequired"));
      return;
    }
    const subject: CedarSimulateSubject = {
      action: {
        name,
        family: "tool",
        effect: simulation.effect,
        capability: simulation.capability,
        idempotency: simulation.idempotency,
        approval: simulation.approval,
        approval_kind: "tool_effect",
        exposure_tier: "core",
        integration_kind: simulation.integrationKind,
      },
      scope_type: simulation.scopeType,
      batch_size: 1,
      depth: 0,
      is_child_run: false,
      purpose: "simulate",
      text: simulation.useDraft ? text : null,
    };
    setSimulating(true);
    try {
      setDecision(await runtimePolicyApi.simulateCedar(subject));
    } catch (error) {
      setDecision(undefined);
      toast.error(error instanceof Error ? error.message : t("simulate.failed"));
    } finally {
      setSimulating(false);
    }
  };

  if (!current) {
    return (
      <div className="flex min-h-32 items-center justify-center" role="status">
        {loadFailed ? (
          <Button type="button" variant="outline" size="sm" onClick={() => void load()}>
            {t("retry")}
          </Button>
        ) : (
          <Loader2 className="text-muted-foreground size-6 animate-spin" />
        )}
      </div>
    );
  }

  const outcomeLabels: Record<PolicyDecision["outcome"], string> = {
    allow: t("simulate.outcome.allow"),
    require_approval: t("simulate.outcome.require_approval"),
    deny: t("simulate.outcome.deny"),
  };
  const selectField = <K extends keyof SimulateForm>(
    key: K,
    label: string,
    options: readonly string[],
  ) => (
    <Field>
      <FieldLabel>{label}</FieldLabel>
      <Select
        value={String(simulation[key])}
        onValueChange={(value) => setSimulation((form) => ({ ...form, [key]: value }))}
      >
        <SelectTrigger aria-label={label}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {options.map((option) => (
            <SelectItem key={option} value={option} translate="no">
              {option}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </Field>
  );

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Badge variant="outline">
          {current.source === "published" ? t("sourcePublished") : t("sourceBuiltin")}
        </Badge>
        <Badge variant="secondary" translate="no">
          {t("tiers", { tiers: current.tiers })}
        </Badge>
        <code className="text-muted-foreground text-xs break-all" translate="no">
          {current.digest}
        </code>
      </div>
      {readOnly ? (
        <Alert variant="info">
          <AlertDescription>{t("readOnly")}</AlertDescription>
        </Alert>
      ) : null}

      <Field>
        <FieldLabel htmlFor="cedar-policy-text">{t("text")}</FieldLabel>
        <FieldDescription>{t("textDescription")}</FieldDescription>
        <Textarea
          id="cedar-policy-text"
          aria-label={t("text")}
          className="min-h-56 font-mono text-xs"
          spellCheck={false}
          translate="no"
          readOnly={readOnly}
          value={text}
          onChange={(event) => setText(event.target.value)}
        />
      </Field>
      <details className="text-xs" open={activeChanged !== null}>
        <summary className="cursor-pointer">{t("effectiveText")}</summary>
        <pre
          className="bg-muted/40 mt-2 max-h-64 overflow-auto rounded-md border p-2 whitespace-pre-wrap"
          translate="no"
        >
          {current.effective_text}
        </pre>
      </details>

      {readOnly ? null : (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" variant="outline" disabled={validating} onClick={validate}>
              {validating ? <Loader2 className="animate-spin" /> : null}
              {t("validate")}
            </Button>
            {validation && validation.text === text ? (
              validation.result.valid ? (
                <span role="status" className="text-success text-sm">
                  {t("valid")}
                </span>
              ) : (
                <div role="alert" className="text-destructive text-sm">
                  <p>{t("invalid")}</p>
                  <ul className="list-disc pl-5 font-mono text-xs" translate="no">
                    {validation.result.errors.map((error, index) => (
                      <li key={`${index}:${error}`}>{error}</li>
                    ))}
                  </ul>
                </div>
              )
            ) : (
              <span className="text-muted-foreground text-xs">{t("needsValidation")}</span>
            )}
          </div>
          <Field>
            <FieldLabel htmlFor="cedar-policy-note">{t("note")}</FieldLabel>
            <Input
              id="cedar-policy-note"
              aria-label={t("note")}
              value={note}
              maxLength={1000}
              onChange={(event) => setNote(event.target.value)}
            />
          </Field>
          {headConflict ? (
            <div
              role="alert"
              className="border-warning-subtle bg-warning-subtle text-warning flex flex-wrap items-center justify-between gap-3 rounded-lg border p-3 text-sm"
            >
              <span className="flex items-center gap-2">
                <AlertTriangle className="size-4" />
                {executionChanged ? t("executionChanged") : t("headConflict")}
              </span>
              <Button
                type="button"
                size="xs"
                variant="outline"
                disabled={reloadingHead || executionChanged}
                onClick={() => void reloadHead()}
              >
                <RefreshCw className="size-3.5" />
                {t("reloadHead")}
              </Button>
            </div>
          ) : null}
          {activeChanged ? (
            <div role="alert" className="text-warning space-y-1 text-sm">
              <p>{t("activeChanged")}</p>
              <code className="text-xs break-all" translate="no">
                {activeChanged}
              </code>
            </div>
          ) : null}
          <Button
            type="button"
            disabled={!canPublish || headConflict}
            onClick={() => setConfirmOpen(true)}
          >
            {t("publish")}
          </Button>

          <form
            className="space-y-3 rounded-lg border p-4"
            aria-label={t("simulate.title")}
            onSubmit={simulate}
          >
            <div>
              <h4 className="text-sm font-medium">{t("simulate.title")}</h4>
              <p className="text-muted-foreground text-xs">{t("simulate.description")}</p>
            </div>
            <Field>
              <FieldLabel htmlFor="cedar-simulate-tool">{t("simulate.toolName")}</FieldLabel>
              <Input
                id="cedar-simulate-tool"
                aria-label={t("simulate.toolName")}
                value={simulation.name}
                translate="no"
                onChange={(event) =>
                  setSimulation((form) => ({ ...form, name: event.target.value }))
                }
              />
            </Field>
            <div className="grid gap-3 sm:grid-cols-2">
              {selectField("effect", t("simulate.effect"), EFFECTS)}
              {selectField("capability", t("simulate.capability"), CAPABILITIES)}
              {selectField("idempotency", t("simulate.idempotency"), IDEMPOTENCY)}
              {selectField("approval", t("simulate.approval"), APPROVAL_MODES)}
              {selectField("integrationKind", t("simulate.integrationKind"), INTEGRATION_KINDS)}
              {selectField("scopeType", t("simulate.scopeType"), SCOPE_TYPES)}
            </div>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                className="accent-primary size-4"
                checked={simulation.useDraft}
                onChange={(event) =>
                  setSimulation((form) => ({ ...form, useDraft: event.target.checked }))
                }
              />
              {t("simulate.useDraft")}
            </label>
            <Button type="submit" variant="secondary" disabled={simulating}>
              {simulating ? <Loader2 className="animate-spin" /> : null}
              {t("simulate.run")}
            </Button>
            {decision ? (
              <div
                data-testid="simulate-result"
                role="status"
                className="bg-muted/40 space-y-2 rounded-md border p-3 text-sm"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <RiskTierBadge tier={decision.tier} />
                  <span className="font-medium">{outcomeLabels[decision.outcome]}</span>
                </div>
                {decision.outcome === "deny" ? (
                  <p className="text-destructive text-xs">{tApprovals("policyDenied")}</p>
                ) : null}
                <p className="text-xs">
                  <span className="text-muted-foreground">{tApprovals("matchedPolicies")}: </span>
                  {decision.matched_policy_ids.length > 0 ? (
                    <span className="font-mono" translate="no">
                      {decision.matched_policy_ids.join(", ")}
                    </span>
                  ) : (
                    t("simulate.noMatches")
                  )}
                </p>
                {decision.reason ? (
                  <p className="text-xs" translate="no">
                    {t("simulate.reason", { reason: decision.reason })}
                  </p>
                ) : null}
                <p className="text-muted-foreground text-xs">
                  {decision.self_approval_permitted
                    ? t("simulate.selfApprovalPermitted")
                    : t("simulate.selfApprovalDenied")}
                  {decision.tier_bumped_by_safety ? ` · ${t("simulate.tierBumped")}` : ""}
                </p>
              </div>
            ) : null}
          </form>
        </>
      )}

      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("publishConfirmTitle")}</DialogTitle>
            <DialogDescription>{t("publishConfirmDescription")}</DialogDescription>
            {executionDraftDirty ? (
              <p role="alert" className="text-warning text-sm">
                {t("publishDiscardsDraft")}
              </p>
            ) : null}
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmOpen(false)}>
              {t("cancel")}
            </Button>
            <Button disabled={!canPublish} onClick={() => void publish()}>
              {publishing ? <Loader2 className="animate-spin" /> : null}
              {t("publishConfirm")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
