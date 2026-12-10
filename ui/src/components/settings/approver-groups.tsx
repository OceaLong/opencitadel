"use client";

import { type FormEvent, useCallback, useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Loader2, Pencil, Plus, Trash2, UserMinus } from "lucide-react";
import { toast } from "sonner";

import { ConfirmDeleteDialog } from "@/components/confirm-delete-dialog";
import { EmptyState } from "@/components/empty-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

import { type ApproverGroup, approverGroupsApi } from "@/lib/api/approver-groups";
import { memberDisplayName, type TeamMemberDetail } from "@/lib/api/team";

const NAME_MAX = 128;

/**
 * 团队审批组管理（团队 OWNER / ADMIN）：审批组成员是 T1/T2 审批的合格审批人，
 * 也是升级链路的第一跳。成员只能从团队成员中选择。
 */
export function ApproverGroups({
  teamId,
  members,
}: {
  teamId: string;
  members: readonly TeamMemberDetail[];
}) {
  const t = useTranslations("approverGroups");
  const [groups, setGroups] = useState<ApproverGroup[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<{ id: string; name: string } | null>(null);
  const [deleting, setDeleting] = useState<ApproverGroup | null>(null);
  const [picks, setPicks] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      setGroups((await approverGroupsApi.list(teamId)).items);
    } catch (error) {
      // 读取失败不能伪装成「还没有审批组」：显示错误与重试。
      setLoadError(error instanceof Error ? error.message : t("loadFailed"));
    } finally {
      setLoading(false);
    }
  }, [teamId, t]);

  useEffect(() => {
    void load();
  }, [load]);

  const replace = (next: ApproverGroup) =>
    setGroups((current) => current.map((item) => (item.id === next.id ? next : item)));

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    try {
      await action();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("saveFailed"));
    } finally {
      setBusy(false);
    }
  };

  const validName = (name: string) => name.length > 0 && name.length <= NAME_MAX;

  const create = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    // 列表没加载成功时不允许创建：无法判断重名，也看不到已有的组。
    if (loadError !== null) return;
    const name = newName.trim();
    if (!validName(name)) {
      toast.error(t("nameInvalid"));
      return;
    }
    void run(async () => {
      const created = await approverGroupsApi.create(teamId, name);
      setGroups((current) => [...current, created]);
      setNewName("");
      toast.success(t("created"));
    });
  };

  const rename = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!editing) return;
    const name = editing.name.trim();
    if (!validName(name)) {
      toast.error(t("nameInvalid"));
      return;
    }
    void run(async () => {
      replace(await approverGroupsApi.rename(teamId, editing.id, name));
      setEditing(null);
    });
  };

  const addMember = (groupId: string) => {
    const userId = picks[groupId];
    if (!userId) return;
    void run(async () => {
      replace(await approverGroupsApi.addMember(teamId, groupId, userId));
      setPicks((current) => ({ ...current, [groupId]: "" }));
    });
  };

  const removeMember = (groupId: string, userId: string) =>
    void run(async () => {
      replace(await approverGroupsApi.removeMember(teamId, groupId, userId));
    });

  const nameOf = (userId: string) => {
    const member = members.find((item) => item.user_id === userId);
    return member ? memberDisplayName(member) : userId;
  };

  return (
    <div className="space-y-4">
      <form className="flex flex-wrap items-center gap-2" onSubmit={create}>
        <Input
          aria-label={t("nameLabel")}
          disabled={loading || loadError !== null}
          className="max-w-xs"
          value={newName}
          maxLength={NAME_MAX}
          placeholder={t("namePlaceholder")}
          onChange={(event) => setNewName(event.target.value)}
        />
        <Button
          type="submit"
          size="sm"
          disabled={busy || loading || loadError !== null || !newName.trim()}
        >
          <Plus className="size-4" />
          {t("create")}
        </Button>
      </form>

      {loading ? (
        <div className="flex justify-center py-6" role="status">
          <Loader2 className="text-muted-foreground size-5 animate-spin" />
        </div>
      ) : loadError ? (
        <EmptyState
          title={t("loadFailed")}
          description={loadError}
          className="py-6"
          action={
            <Button type="button" variant="outline" size="sm" onClick={() => void load()}>
              {t("retry")}
            </Button>
          }
        />
      ) : groups.length === 0 ? (
        <EmptyState title={t("empty")} className="py-6" />
      ) : (
        <ul className="space-y-3">
          {groups.map((group) => {
            const memberIds = new Set(group.members.map((member) => member.user_id));
            const candidates = members.filter((member) => !memberIds.has(member.user_id));
            const pickerId = `approver-group-add-${group.id}`;
            return (
              <li key={group.id} className="space-y-3 rounded-lg border p-3 text-sm">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  {editing?.id === group.id ? (
                    <form className="flex flex-wrap items-center gap-2" onSubmit={rename}>
                      <Input
                        aria-label={t("renameLabel")}
                        className="max-w-xs"
                        value={editing.name}
                        maxLength={NAME_MAX}
                        autoFocus
                        onChange={(event) => setEditing({ id: group.id, name: event.target.value })}
                      />
                      <Button type="submit" size="sm" disabled={busy}>
                        {t("save")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        onClick={() => setEditing(null)}
                      >
                        {t("cancel")}
                      </Button>
                    </form>
                  ) : (
                    <h4 className="font-medium break-all">{group.name}</h4>
                  )}
                  {editing?.id === group.id ? null : (
                    <div className="flex items-center gap-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        aria-label={t("renameGroup", { name: group.name })}
                        onClick={() => setEditing({ id: group.id, name: group.name })}
                      >
                        <Pencil className="size-4" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        aria-label={t("deleteGroup", { name: group.name })}
                        onClick={() => setDeleting(group)}
                      >
                        <Trash2 className="text-destructive size-4" />
                      </Button>
                    </div>
                  )}
                </div>
                {group.members.length === 0 ? (
                  <p className="text-muted-foreground text-xs">{t("noMembers")}</p>
                ) : (
                  <ul className="flex flex-wrap gap-2" aria-label={t("membersLabel")}>
                    {group.members.map((member) => (
                      <li key={member.user_id}>
                        <Badge variant="secondary" className="gap-1 pr-0.5">
                          {nameOf(member.user_id)}
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-sm"
                            className="size-5"
                            disabled={busy}
                            aria-label={t("removeMember", { name: nameOf(member.user_id) })}
                            onClick={() => removeMember(group.id, member.user_id)}
                          >
                            <UserMinus className="size-3" />
                          </Button>
                        </Badge>
                      </li>
                    ))}
                  </ul>
                )}
                <div className="flex flex-wrap items-center gap-2">
                  <select
                    id={pickerId}
                    aria-label={t("addMemberLabel")}
                    className="bg-background h-8 min-w-40 rounded-md border px-2 text-sm"
                    value={picks[group.id] ?? ""}
                    disabled={busy || candidates.length === 0}
                    onChange={(event) =>
                      setPicks((current) => ({ ...current, [group.id]: event.target.value }))
                    }
                  >
                    <option value="">{t("pickMember")}</option>
                    {candidates.map((member) => (
                      <option key={member.user_id} value={member.user_id}>
                        {memberDisplayName(member)}
                      </option>
                    ))}
                  </select>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={busy || !picks[group.id]}
                    onClick={() => addMember(group.id)}
                  >
                    {t("addMember")}
                  </Button>
                </div>
              </li>
            );
          })}
        </ul>
      )}

      <ConfirmDeleteDialog
        open={deleting !== null}
        onOpenChange={(open) => !open && setDeleting(null)}
        title={t("deleteConfirmTitle")}
        description={t("deleteConfirm", { name: deleting?.name ?? "" })}
        onConfirm={async () => {
          if (!deleting) return;
          const target = deleting;
          await run(async () => {
            await approverGroupsApi.remove(teamId, target.id);
            setGroups((current) => current.filter((item) => item.id !== target.id));
            setDeleting(null);
          });
        }}
      />
    </div>
  );
}
