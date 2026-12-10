"use client";

import { type ReactNode, useState } from "react";
import { useTranslations } from "next-intl";
import { Check, Layers, SlidersHorizontal } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Sheet, SheetContent, SheetHeader, SheetTitle, SheetTrigger } from "@/components/ui/sheet";

import type { SkillBinding } from "@/lib/api/types";

type ChatOptionsSheetProps = {
  children: ReactNode;
};

export function ChatOptionsSheet({ children }: ChatOptionsSheetProps) {
  const t = useTranslations("chatOptions");
  const [open, setOpen] = useState(false);

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <SheetTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="h-8 shrink-0 rounded-full px-2.5 md:hidden"
          aria-label={t("title")}
        >
          <SlidersHorizontal className="size-4" />
          <span className="sr-only">{t("title")}</span>
        </Button>
      </SheetTrigger>
      <SheetContent side="bottom" className="pb-safe rounded-t-2xl">
        <SheetHeader>
          <SheetTitle>{t("title")}</SheetTitle>
        </SheetHeader>
        <div className="mt-4 flex flex-col gap-3">{children}</div>
      </SheetContent>
    </Sheet>
  );
}

export type LoadableSkillOption = {
  id: string;
  name: string;
  icon?: string;
};

/** Toggle ``id`` in the loadable set, keeping binding order. */
export function toggleLoadableSkill(selected: readonly string[], id: string): string[] {
  return selected.includes(id) ? selected.filter((item) => item !== id) : [...selected, id];
}

/** The session's full binding set: the primary (if any) first, then the loadable skills. */
export function skillBindingsFor(
  primaryId: string | null | undefined,
  loadable: readonly string[],
): SkillBinding[] {
  return [
    ...(primaryId ? [{ skill_id: primaryId, primary: true }] : []),
    ...loadable.filter((id) => id !== primaryId).map((id) => ({ skill_id: id, primary: false })),
  ];
}

type LoadableSkillsPickerProps = {
  skills: readonly LoadableSkillOption[];
  primaryId?: string | null;
  value: readonly string[];
  onChange: (loadable: string[]) => void;
  disabled?: boolean;
};

/**
 * Skills the model may load on demand (P3-11): listed by name and description
 * only; the primary skill is chosen separately and never offered here.
 */
export function LoadableSkillsPicker({
  skills,
  primaryId,
  value,
  onChange,
  disabled,
}: LoadableSkillsPickerProps) {
  const t = useTranslations("chatOptions");
  const options = skills.filter((skill) => skill.id !== primaryId);
  const selected = value.filter((id) => id !== primaryId);
  if (options.length === 0) return null;

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={disabled}
          className="h-8 shrink-0 gap-1 rounded-full px-2.5 text-xs"
          aria-label={t("loadableSkills")}
          title={t("loadableSkillsHint")}
        >
          <Layers className="size-3.5" />
          {selected.length > 0 ? t("loadableSkillsCount", { count: selected.length }) : null}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-64">
        <DropdownMenuLabel className="text-muted-foreground text-xs font-normal">
          {t("loadableSkillsHint")}
        </DropdownMenuLabel>
        {options.map((skill) => {
          const checked = selected.includes(skill.id);
          return (
            <DropdownMenuItem
              key={skill.id}
              role="menuitemcheckbox"
              aria-checked={checked}
              onSelect={(event) => {
                // Keep the menu open while several skills are toggled.
                event.preventDefault();
                onChange(toggleLoadableSkill(selected, skill.id));
              }}
            >
              <Check className={checked ? "size-4" : "size-4 opacity-0"} />
              {skill.icon ? <span className="text-base leading-none">{skill.icon}</span> : null}
              <span className="truncate">{skill.name}</span>
            </DropdownMenuItem>
          );
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
