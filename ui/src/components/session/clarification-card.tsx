"use client";

import { useLayoutEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { MessageCircleQuestion, X } from "lucide-react";
import { toast } from "sonner";

import { ApprovalBar } from "@/components/session/approval-bar";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

import type { InputRequestAnswer, InputRequestSchema } from "@/lib/api/types/session";

type InputContent = NonNullable<InputRequestAnswer["content"]>;

export type ClarificationCardProps = {
  question: string;
  choices: string[];
  onChoose: (choice: string) => Promise<void> | void;
  onDecline: () => Promise<void> | void;
  disabled?: boolean;
  className?: string;
  /** MCP 输入请求：发起请求的服务端（其文本不可信，仅展示）。 */
  server?: string;
  /** MCP 输入请求的字段；无推荐选项时渲染为表单。 */
  fields?: InputRequestSchema;
  onSubmit?: (content: InputContent) => Promise<void> | void;
};

/** 澄清选项卡片：渲染 ask 事件的问题与推荐选项（独立于审批），或 MCP 输入请求表单。 */
export function ClarificationCard(props: ClarificationCardProps) {
  return (
    <ClarificationActions
      key={JSON.stringify([props.question, props.choices, Boolean(props.disabled)])}
      {...props}
    />
  );
}
function ClarificationActions({
  question,
  choices,
  onChoose,
  onDecline,
  disabled = false,
  className,
  server,
  fields,
  onSubmit,
}: ClarificationCardProps) {
  const t = useTranslations("approvalActions");
  const [submitting, setSubmitting] = useState(false);
  const mounted = useRef(true),
    busy = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const run = async (action: () => Promise<void> | void) => {
    if (disabled || busy.current || !mounted.current) return;
    busy.current = true;
    setSubmitting(true);
    try {
      await action();
    } catch (error) {
      if (mounted.current) toast.error(error instanceof Error ? error.message : t("sendFailed"));
    } finally {
      if (mounted.current) {
        busy.current = false;
        setSubmitting(false);
      }
    }
  };

  return (
    <ApprovalBar className={className}>
      <div className="space-y-2">
        <div>
          <p className="text-foreground flex items-center gap-1.5 text-sm font-medium">
            <MessageCircleQuestion className="size-4" />
            {t("clarificationTitle")}
          </p>
          {server ? (
            <p className="text-muted-foreground mt-1 text-xs">
              {t("inputRequestFrom", { server })}
            </p>
          ) : null}
          {question ? (
            <p className="text-muted-foreground mt-1 text-sm whitespace-pre-wrap">{question}</p>
          ) : null}
        </div>
        {fields && onSubmit && choices.length === 0 ? (
          <InputRequestForm
            fields={fields}
            disabled={disabled || submitting}
            submitLabel={t("inputRequestSubmit")}
            onSubmit={(content) => void run(() => onSubmit(content))}
          />
        ) : null}
        <div className="flex flex-wrap gap-2">
          {choices.map((choice, index) => (
            <Button
              key={`${index}-${choice}`}
              size="sm"
              variant="outline"
              disabled={disabled || submitting}
              onClick={() => void run(() => onChoose(choice))}
            >
              {choice}
            </Button>
          ))}
        </div>
        <Button
          size="sm"
          variant="ghost"
          className="text-muted-foreground"
          disabled={disabled || submitting}
          onClick={() => void run(() => onDecline())}
        >
          <X className="size-3.5" />
          {t("clarificationDecline")}
        </Button>
      </div>
    </ApprovalBar>
  );
}

type Draft = Record<string, string | boolean | string[]>;

function initialDraft(fields: InputRequestSchema): Draft {
  const draft: Draft = {};
  for (const [name, field] of Object.entries(fields.properties)) {
    const fallback = field.type === "boolean" ? false : field.type === "array" ? [] : "";
    const value = field.default ?? fallback;
    draft[name] = typeof value === "number" ? String(value) : value;
  }
  return draft;
}

/** 草稿 → 应答内容：空的非必填项不提交，数字字段转为数字。 */
export function inputContent(fields: InputRequestSchema, draft: Draft): InputContent {
  const required = new Set(fields.required ?? []);
  const content: InputContent = {};
  for (const [name, field] of Object.entries(fields.properties)) {
    const value = draft[name];
    if (typeof value === "string") {
      if (value === "" && !required.has(name)) continue;
      content[name] = field.type === "number" || field.type === "integer" ? Number(value) : value;
    } else if (value !== undefined) {
      content[name] = value;
    }
  }
  return content;
}

function InputRequestForm({
  fields,
  disabled,
  submitLabel,
  onSubmit,
}: {
  fields: InputRequestSchema;
  disabled: boolean;
  submitLabel: string;
  onSubmit: (content: InputContent) => void;
}) {
  const [draft, setDraft] = useState<Draft>(() => initialDraft(fields));
  const required = new Set(fields.required ?? []);
  const set = (name: string, value: string | boolean | string[]) =>
    setDraft((current) => ({ ...current, [name]: value }));

  return (
    <form
      className="space-y-2"
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit(inputContent(fields, draft));
      }}
    >
      {Object.entries(fields.properties).map(([name, field]) => {
        const id = `input-request-${name}`;
        const label = `${field.title || name}${required.has(name) ? " *" : ""}`;
        const value = draft[name];
        return (
          <div key={name} className="space-y-1">
            <label htmlFor={id} className="text-foreground text-xs font-medium">
              {label}
            </label>
            {field.description ? (
              <p className="text-muted-foreground text-xs">{field.description}</p>
            ) : null}
            {field.type === "boolean" ? (
              <input
                id={id}
                type="checkbox"
                checked={value === true}
                disabled={disabled}
                onChange={(event) => set(name, event.target.checked)}
              />
            ) : field.type === "array" ? (
              <div id={id} className="flex flex-wrap gap-2">
                {(field.items?.enum ?? []).map((option) => {
                  const selected = Array.isArray(value) && value.includes(option);
                  return (
                    <label key={option} className="flex items-center gap-1 text-xs">
                      <input
                        type="checkbox"
                        checked={selected}
                        disabled={disabled}
                        onChange={(event) => {
                          const current = Array.isArray(value) ? value : [];
                          set(
                            name,
                            event.target.checked
                              ? [...current, option]
                              : current.filter((item) => item !== option),
                          );
                        }}
                      />
                      {option}
                    </label>
                  );
                })}
              </div>
            ) : field.enum ? (
              <select
                id={id}
                className="border-input bg-background h-8 rounded-md border px-2 text-sm"
                value={typeof value === "string" ? value : ""}
                disabled={disabled}
                required={required.has(name)}
                onChange={(event) => set(name, event.target.value)}
              >
                <option value="" />
                {field.enum.map((option) => (
                  <option key={option} value={option}>
                    {option}
                  </option>
                ))}
              </select>
            ) : (
              <Input
                id={id}
                type={
                  field.type === "number" || field.type === "integer"
                    ? "number"
                    : field.format === "email"
                      ? "email"
                      : field.format === "date"
                        ? "date"
                        : "text"
                }
                step={field.type === "integer" ? 1 : undefined}
                min={field.minimum}
                max={field.maximum}
                minLength={field.minLength}
                maxLength={field.maxLength}
                value={typeof value === "string" ? value : ""}
                disabled={disabled}
                required={required.has(name)}
                autoComplete="off"
                onChange={(event) => set(name, event.target.value)}
              />
            )}
          </div>
        );
      })}
      <Button type="submit" size="sm" disabled={disabled}>
        {submitLabel}
      </Button>
    </form>
  );
}
