"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { KeyRound, Loader2 } from "lucide-react";
import { toast } from "sonner";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field";
import { Switch } from "@/components/ui/switch";

import { complianceApi, type EvidenceExportOptions as Options } from "@/lib/api/compliance";
import { saveBlob } from "@/lib/download";

/**
 * 证据包导出参数：附带脱敏原文（include_content）、时间戳锚定（anchor），
 * 以及离线校验用的签名公钥下载（GET /api/compliance/signing-keys）。
 */
export function EvidenceExportOptions({
  value,
  onChange,
}: {
  value: Options;
  onChange: (value: Options) => void;
}) {
  const t = useTranslations("compliance.export");
  const [downloadingKeys, setDownloadingKeys] = useState(false);

  const downloadKeys = async () => {
    setDownloadingKeys(true);
    try {
      const keys = await complianceApi.listSigningKeys();
      saveBlob(
        new Blob([JSON.stringify(keys, null, 2)], { type: "application/json" }),
        "opencitadel-evidence-signing-keys.json",
      );
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("signingKeysFailed"));
    } finally {
      setDownloadingKeys(false);
    }
  };

  return (
    <div className="space-y-4">
      <Field orientation="horizontal">
        <div className="space-y-1">
          <FieldLabel htmlFor="evidence-include-content">{t("includeContent")}</FieldLabel>
          <FieldDescription>{t("includeContentDescription")}</FieldDescription>
        </div>
        <Switch
          id="evidence-include-content"
          aria-label={t("includeContent")}
          checked={Boolean(value.includeContent)}
          onCheckedChange={(checked) => onChange({ ...value, includeContent: checked })}
        />
      </Field>
      {value.includeContent ? (
        <Alert variant="destructive">
          <AlertDescription className="text-foreground">
            {t("includeContentWarning")}
          </AlertDescription>
        </Alert>
      ) : null}
      <Field orientation="horizontal">
        <div className="space-y-1">
          <FieldLabel htmlFor="evidence-anchor">{t("anchor")}</FieldLabel>
          <FieldDescription>{t("anchorDescription")}</FieldDescription>
        </div>
        <Switch
          id="evidence-anchor"
          aria-label={t("anchor")}
          checked={Boolean(value.anchor)}
          onCheckedChange={(checked) => onChange({ ...value, anchor: checked })}
        />
      </Field>
      <div className="flex flex-wrap items-center gap-3">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={downloadingKeys}
          onClick={() => void downloadKeys()}
        >
          {downloadingKeys ? (
            <Loader2 className="size-3.5 animate-spin" />
          ) : (
            <KeyRound className="size-3.5" />
          )}
          {t("signingKeys")}
        </Button>
        <span className="text-muted-foreground text-xs">{t("signingKeysDescription")}</span>
      </div>
    </div>
  );
}
