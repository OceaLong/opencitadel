"use client";

import { useCallback, useEffect, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { Copy, KeyRound, Loader2, Plus, Trash2 } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";

import { formatDateTime } from "@/lib/admin-utils";
import {
  type CreatedServiceApiKey,
  KB_READ_SCOPE_PREFIX,
  KB_SCOPE_ID_PATTERN,
  SERVICE_KEY_SCOPES,
  SERVICE_KEY_WRITE_SCOPES,
  type ServiceApiKey,
  serviceKeysApi,
  type ServiceKeyScope,
} from "@/lib/api/service-keys";
import { type Team, teamApi } from "@/lib/api/team";
import { useAuth } from "@/providers/auth-provider";

function parseKbIds(value: string): string[] {
  return [
    ...new Set(
      value
        .split(/[\s,]+/)
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  ];
}

export function ServiceKeysSettings() {
  const t = useTranslations("settingsServiceKeys");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const { user } = useAuth();
  const isAuditor = user?.global_role === "auditor";
  const [keys, setKeys] = useState<ServiceApiKey[]>([]);
  const [loading, setLoading] = useState(true);
  const [createOpen, setCreateOpen] = useState(false);
  const [newName, setNewName] = useState("");
  const [creating, setCreating] = useState(false);
  const [createdKey, setCreatedKey] = useState<CreatedServiceApiKey | null>(null);
  const [scopes, setScopes] = useState<ReadonlySet<ServiceKeyScope>>(() => new Set());
  const [kbIdsText, setKbIdsText] = useState("");
  // 绑定团队：密钥只在该团队工作区生效；空 = 仅创建者个人工作区。
  const [teams, setTeams] = useState<Team[]>([]);
  const [teamId, setTeamId] = useState("");
  const kbIds = parseKbIds(kbIdsText);
  const kbIdsInvalid = kbIds.some((id) => !KB_SCOPE_ID_PATTERN.test(id));
  const scopeLabels: Record<ServiceKeyScope, string> = {
    "a2a:invoke": t("scopes.a2aInvoke"),
    "runs:read": t("scopes.runsRead"),
    "approvals:decide": t("scopes.approvalsDecide"),
  };
  const toggleScope = (scope: ServiceKeyScope, checked: boolean) =>
    setScopes((current) => {
      const next = new Set(current);
      if (checked) next.add(scope);
      else next.delete(scope);
      return next;
    });
  const resetCreateForm = () => {
    setNewName("");
    setScopes(new Set());
    setKbIdsText("");
    setTeamId("");
  };

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await serviceKeysApi.list();
      setKeys(data.keys.filter((k) => !k.revoked_at));
    } catch (e) {
      toast.error(e instanceof Error ? e.message : tCommon("loadFailed"));
    } finally {
      setLoading(false);
    }
  }, [tCommon]);

  useEffect(() => {
    void teamApi
      .list()
      .then((data) => setTeams(data.teams))
      .catch(() => {
        /* 团队列表只用于可选绑定；读取失败时只能创建个人密钥。 */
      });
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleCreate = async () => {
    const name = newName.trim();
    if (!name) {
      toast.error(t("nameRequired"));
      return;
    }
    if (kbIdsInvalid) {
      toast.error(t("scopes.kbIdsInvalid"));
      return;
    }
    // 固定 scope 按声明顺序，知识库读 scope 按输入顺序；审计员不提交写 scope。
    const selected = [
      ...SERVICE_KEY_SCOPES.filter(
        (scope) => scopes.has(scope) && !(isAuditor && SERVICE_KEY_WRITE_SCOPES.has(scope)),
      ),
      ...kbIds.map((id) => `${KB_READ_SCOPE_PREFIX}${id}`),
    ];
    if (selected.length === 0) {
      toast.error(t("scopes.required"));
      return;
    }
    setCreating(true);
    try {
      const created = await serviceKeysApi.create({
        name,
        scopes: selected,
        ...(teamId ? { team_id: teamId } : {}),
      });
      setCreatedKey(created);
      setCreateOpen(false);
      resetCreateForm();
      await load();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : tCommon("saveFailed"));
    } finally {
      setCreating(false);
    }
  };

  const handleRevoke = async (keyId: string) => {
    try {
      await serviceKeysApi.revoke(keyId);
      toast.success(t("revoked"));
      await load();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : tCommon("deleteFailed"));
    }
  };

  const copyPlaintext = async (plaintext: string) => {
    try {
      await navigator.clipboard.writeText(plaintext);
      toast.success(t("copied"));
    } catch {
      toast.error(t("copyFailed"));
    }
  };

  return (
    <div className="w-full px-1">
      <div className="mb-4 flex items-center justify-between gap-3">
        <div>
          <h3 className="text-foreground text-lg font-semibold">{t("title")}</h3>
          <p className="text-muted-foreground mt-1 text-sm">{t("description")}</p>
        </div>
        <Button type="button" size="xs" onClick={() => setCreateOpen(true)}>
          <Plus className="mr-1 size-4" />
          {t("createKey")}
        </Button>
      </div>

      {loading ? (
        <div className="flex justify-center py-8">
          <Loader2 className="text-muted-foreground size-6 animate-spin" />
        </div>
      ) : keys.length === 0 ? (
        <EmptyState title={t("noKeys")} className="py-6" />
      ) : (
        <div className="space-y-2">
          {keys.map((key) => (
            <div
              key={key.id}
              className="border-border/70 flex items-center justify-between gap-3 rounded-xl border px-3 py-3"
            >
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <KeyRound className="text-muted-foreground size-4 shrink-0" />
                  <span className="font-medium">{key.name}</span>
                  <Badge variant="secondary" className="font-mono text-xs">
                    {key.prefix}…
                  </Badge>
                  {key.legacy_full ? (
                    <Badge variant="destructive" data-legacy-full="true">
                      {t("legacyFull")}
                    </Badge>
                  ) : null}
                  {key.team_id ? (
                    <Badge variant="outline" data-team-binding={key.team_id} className="text-xs">
                      {t("team.boundTo", {
                        team: teams.find((team) => team.id === key.team_id)?.name ?? key.team_id,
                      })}
                    </Badge>
                  ) : null}
                  {key.scopes.map((scope, index) => (
                    <Badge
                      key={`${index}:${scope}`}
                      variant="outline"
                      className="font-mono text-xs"
                      translate="no"
                    >
                      {scope}
                    </Badge>
                  ))}
                </div>
                {key.legacy_full ? (
                  <p className="text-warning mt-1 text-xs">{t("legacyFullHint")}</p>
                ) : null}
                <p className="text-muted-foreground mt-1 text-xs">
                  {t("createdAt", { time: formatDateTime(key.created_at, locale) })}
                  {key.last_used_at
                    ? ` · ${t("lastUsedAt", { time: formatDateTime(key.last_used_at, locale) })}`
                    : ""}
                </p>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={() => void handleRevoke(key.id)}
              >
                <Trash2 className="size-4" />
              </Button>
            </div>
          ))}
        </div>
      )}

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("createKey")}</DialogTitle>
            <DialogDescription>{t("createDesc")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-2">
            <Label htmlFor="service-key-name">{t("keyName")}</Label>
            <Input
              id="service-key-name"
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder={t("keyNamePlaceholder")}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="service-key-team">{t("team.label")}</Label>
            <select
              id="service-key-team"
              aria-label={t("team.label")}
              className="bg-background h-9 w-full rounded-md border px-2 text-sm"
              value={teamId}
              onChange={(e) => setTeamId(e.target.value)}
            >
              <option value="">{t("team.personal")}</option>
              {teams.map((team) => (
                <option key={team.id} value={team.id}>
                  {team.name}
                </option>
              ))}
            </select>
            <p className="text-muted-foreground text-xs">{t("team.description")}</p>
          </div>
          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">{t("scopes.label")}</legend>
            <p className="text-muted-foreground text-xs">{t("scopes.description")}</p>
            {SERVICE_KEY_SCOPES.map((scope) => {
              const locked = isAuditor && SERVICE_KEY_WRITE_SCOPES.has(scope);
              const id = `service-key-scope-${scope.replace(":", "-")}`;
              return (
                <div key={scope} className="flex items-center gap-2">
                  <Checkbox
                    id={id}
                    aria-label={scopeLabels[scope]}
                    checked={scopes.has(scope) && !locked}
                    disabled={locked}
                    onCheckedChange={(checked) => toggleScope(scope, checked === true)}
                  />
                  <Label htmlFor={id} className="font-normal">
                    {scopeLabels[scope]}
                    <code className="text-muted-foreground ml-1 text-xs" translate="no">
                      {scope}
                    </code>
                  </Label>
                </div>
              );
            })}
            {isAuditor ? (
              <p className="text-muted-foreground text-xs">{t("scopes.auditorReadOnly")}</p>
            ) : null}
            <Label htmlFor="service-key-kb-ids" className="pt-1">
              {t("scopes.kbIds")}
            </Label>
            <Textarea
              id="service-key-kb-ids"
              aria-label={t("scopes.kbIds")}
              aria-invalid={kbIdsInvalid || undefined}
              aria-describedby={kbIdsInvalid ? "service-key-kb-ids-error" : undefined}
              rows={2}
              value={kbIdsText}
              onChange={(e) => setKbIdsText(e.target.value)}
              placeholder={t("scopes.kbIdsPlaceholder")}
            />
            {kbIdsInvalid ? (
              <p id="service-key-kb-ids-error" role="alert" className="text-destructive text-xs">
                {t("scopes.kbIdsInvalid")}
              </p>
            ) : null}
          </fieldset>
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreateOpen(false)}>
              {tCommon("cancel")}
            </Button>
            <Button onClick={() => void handleCreate()} disabled={creating}>
              {creating && <Loader2 className="mr-1 size-4 animate-spin" />}
              {tCommon("create")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={createdKey != null} onOpenChange={(open) => !open && setCreatedKey(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("keyCreatedTitle")}</DialogTitle>
            <DialogDescription>{t("keyCreatedDesc")}</DialogDescription>
          </DialogHeader>
          {createdKey ? (
            <div className="space-y-3">
              <div className="bg-muted/40 rounded-lg border p-3 font-mono text-xs break-all">
                {createdKey.plaintext}
              </div>
              <Button
                type="button"
                variant="outline"
                onClick={() => void copyPlaintext(createdKey.plaintext)}
              >
                <Copy className="mr-1 size-4" />
                {t("copyKey")}
              </Button>
            </div>
          ) : null}
          <DialogFooter>
            <Button onClick={() => setCreatedKey(null)}>{tCommon("close")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
