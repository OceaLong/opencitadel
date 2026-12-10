"use client";

import { useId } from "react";
import { useTranslations } from "next-intl";

import { Checkbox } from "@/components/ui/checkbox";
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";

export type PolicyFieldDefinition = {
  path: string;
  type: "boolean" | "number" | "string" | "enum" | "multi-enum" | "string-list";
  min?: number;
  max?: number;
  /** min / max 为开区间（后端 gt / lt）。 */
  exclusive?: boolean;
  step?: number;
  options?: readonly string[];
  /** 文本（或 string-list 的每一行）须匹配的规则，与后端 pattern 一致。 */
  pattern?: "dns1123" | "httpUrl" | "uuid";
  maxLength?: number;
  /** 空文本写回 null（后端 `str | None` 字段）。 */
  nullable?: boolean;
};

// Kubernetes RuntimeClass 名称（DNS-1123 subdomain）；空串表示默认运行时。
const DNS1123_SUBDOMAIN = /^$|^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$/;
const HTTP_URL = /^https?:\/\/\S+$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PATTERNS = { dns1123: DNS1123_SUBDOMAIN, httpUrl: HTTP_URL, uuid: UUID } as const;

export type PolicyFieldIssue =
  | { kind: "range"; min: number; max: number }
  | { kind: "exclusiveRange"; min: number; max: number }
  | { kind: "min"; min: number }
  | { kind: "max"; max: number }
  | { kind: "integer" }
  | { kind: "maxLength"; max: number }
  | { kind: "pattern"; pattern: NonNullable<PolicyFieldDefinition["pattern"]> }
  | { kind: "externalEndpointRequired" };

/** 与后端字段约束一致的前端校验；undefined / null 视为「沿用后端默认」，不报错。 */
export function validatePolicyField(
  definition: PolicyFieldDefinition,
  value: unknown,
): PolicyFieldIssue | null {
  if (value === undefined || value === null) return null;
  if (definition.type === "number") {
    if (typeof value !== "number" || Number.isNaN(value)) return { kind: "integer" };
    const { min, max } = definition;
    const below = min !== undefined && (definition.exclusive ? value <= min : value < min);
    const above = max !== undefined && (definition.exclusive ? value >= max : value > max);
    if (below || above) {
      if (min !== undefined && max !== undefined)
        return { kind: definition.exclusive ? "exclusiveRange" : "range", min, max };
      return min !== undefined ? { kind: "min", min } : { kind: "max", max: max! };
    }
    if (definition.step === undefined && !Number.isInteger(value)) return { kind: "integer" };
    return null;
  }
  const items =
    definition.type === "string-list" && Array.isArray(value)
      ? value.map(String)
      : definition.type === "string" && typeof value === "string"
        ? [value]
        : [];
  for (const item of items) {
    if (definition.maxLength !== undefined && item.length > definition.maxLength)
      return { kind: "maxLength", max: definition.maxLength };
    if (definition.pattern && !PATTERNS[definition.pattern].test(item))
      return { kind: "pattern", pattern: definition.pattern };
  }
  return null;
}

/** 一组字段的问题表（只校验可见字段）；键为字段 path。 */
export function collectPolicyIssues(
  groups: readonly PolicyGroupDefinition[],
  policy: unknown,
  visible: (path: string) => boolean = () => true,
): Record<string, PolicyFieldIssue> {
  const issues: Record<string, PolicyFieldIssue> = {};
  for (const group of groups) {
    for (const definition of group.fields) {
      if (!visible(definition.path)) continue;
      const issue = validatePolicyField(definition, readPolicyPath(policy, definition.path));
      if (issue) issues[definition.path] = issue;
    }
  }
  return issues;
}

/** 把校验问题翻译成提示文本（静态键，便于 i18n 检查）。 */
export function usePolicyIssueMessage() {
  const t = useTranslations("runtimePolicy.validation");
  return (issue: PolicyFieldIssue): string => {
    switch (issue.kind) {
      case "range":
        return t("range", { min: issue.min, max: issue.max });
      case "exclusiveRange":
        return t("exclusiveRange", { min: issue.min, max: issue.max });
      case "min":
        return t("min", { min: issue.min });
      case "max":
        return t("max", { max: issue.max });
      case "integer":
        return t("integer");
      case "maxLength":
        return t("maxLength", { max: issue.max });
      case "externalEndpointRequired":
        return t("externalEndpointRequired");
      case "pattern":
        return issue.pattern === "dns1123"
          ? t("dns1123")
          : issue.pattern === "httpUrl"
            ? t("httpUrl")
            : t("uuid");
    }
  };
}

export type PolicyGroupDefinition = {
  key: string;
  fields: readonly PolicyFieldDefinition[];
};

export function readPolicyPath(value: unknown, path: string): unknown {
  return path.split(".").reduce<unknown>((current, segment) => {
    if (typeof current !== "object" || current === null || Array.isArray(current)) return undefined;
    return (current as Record<string, unknown>)[segment];
  }, value);
}

export function writePolicyPath<T>(value: T, path: string, next: unknown): T {
  const clone = structuredClone(value) as Record<string, unknown>;
  const segments = path.split(".");
  let target = clone;
  for (const segment of segments.slice(0, -1)) {
    const child = target[segment];
    if (typeof child !== "object" || child === null || Array.isArray(child)) {
      target[segment] = {};
    }
    target = target[segment] as Record<string, unknown>;
  }
  target[segments.at(-1)!] = next;
  return clone as T;
}

export function PolicyField({
  definition,
  label,
  description,
  optionLabels,
  disabledOptions,
  value,
  disabled,
  error,
  onChange,
}: {
  definition: PolicyFieldDefinition;
  label: string;
  description?: string;
  optionLabels?: Readonly<Record<string, string>>;
  disabledOptions?: readonly string[];
  value: unknown;
  disabled?: boolean;
  /** 已翻译的校验提示；存在时字段标记 aria-invalid 并关联到提示。 */
  error?: string;
  onChange: (value: unknown) => void;
}) {
  const errorId = useId();
  const invalid = error
    ? ({ "aria-invalid": true, "aria-describedby": errorId } as const)
    : ({} as const);
  const errorText = error ? (
    <p id={errorId} role="alert" className="text-destructive text-xs">
      {error}
    </p>
  ) : null;
  const sharedLabel = (
    <div className="space-y-1">
      <FieldLabel>{label}</FieldLabel>
      {description ? <FieldDescription>{description}</FieldDescription> : null}
    </div>
  );

  if (definition.type === "multi-enum") {
    const selected = Array.isArray(value) ? (value as string[]) : [];
    const options = definition.options ?? [];
    return (
      <Field>
        {sharedLabel}
        <div role="group" aria-label={label} {...invalid} className="flex flex-wrap gap-4">
          {options.map((option) => (
            <label key={option} className="flex items-center gap-2 text-sm">
              <Checkbox
                checked={selected.includes(option)}
                disabled={disabled}
                onCheckedChange={(checked) =>
                  // 按 options 的固定顺序写回，保持后端链路顺序。
                  onChange(
                    options.filter((item) =>
                      item === option ? checked === true : selected.includes(item),
                    ),
                  )
                }
              />
              <span translate={optionLabels ? undefined : "no"}>
                {optionLabels?.[option] ?? option}
              </span>
            </label>
          ))}
        </div>
        {errorText}
      </Field>
    );
  }

  if (definition.type === "boolean") {
    return (
      <Field orientation="horizontal">
        {sharedLabel}
        <Switch
          aria-label={label}
          checked={Boolean(value)}
          disabled={disabled}
          onCheckedChange={onChange}
        />
      </Field>
    );
  }

  if (definition.type === "enum") {
    return (
      <Field>
        {sharedLabel}
        <Select
          value={typeof value === "string" ? value : undefined}
          disabled={disabled}
          onValueChange={onChange}
        >
          <SelectTrigger aria-label={label}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {definition.options?.map((option) => (
              <SelectItem
                key={option}
                value={option}
                disabled={disabledOptions?.includes(option)}
                translate={optionLabels ? undefined : "no"}
              >
                {optionLabels?.[option] ?? option}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </Field>
    );
  }

  if (definition.type === "string-list") {
    return (
      <Field>
        {sharedLabel}
        <Textarea
          aria-label={label}
          {...invalid}
          rows={4}
          value={Array.isArray(value) ? value.join("\n") : ""}
          disabled={disabled}
          onChange={(event) =>
            onChange(
              event.target.value
                .split("\n")
                .map((item) => item.trim())
                .filter(Boolean),
            )
          }
        />
        {errorText}
      </Field>
    );
  }

  return (
    <Field>
      {sharedLabel}
      <Input
        aria-label={label}
        {...invalid}
        type={definition.type === "number" ? "number" : "text"}
        min={definition.min}
        max={definition.max}
        step={definition.step}
        value={value === undefined || value === null ? "" : String(value)}
        disabled={disabled}
        onChange={(event) =>
          onChange(
            definition.type === "number"
              ? event.target.value === ""
                ? undefined
                : Number(event.target.value)
              : definition.nullable && event.target.value.trim() === ""
                ? null
                : event.target.value,
          )
        }
      />
      {errorText}
    </Field>
  );
}
