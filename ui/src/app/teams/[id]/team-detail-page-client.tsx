"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { Copy, Loader2, LogOut, Trash2 } from "lucide-react";
import { toast } from "sonner";

import { ConfirmDeleteDialog } from "@/components/confirm-delete-dialog";
import { EmptyState } from "@/components/empty-state";
import { PageHeader } from "@/components/page-header";
import { ScrollablePageContent } from "@/components/scrollable-page-content";
import { ApproverGroups } from "@/components/settings/approver-groups";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

import {
  memberDisplayName,
  type Team,
  teamApi,
  type TeamMember,
  type TeamMemberDetail,
} from "@/lib/api/team";
import { toBcp47 } from "@/lib/utils";
import { useAuth } from "@/providers/auth-provider";
import { useClientDataScope } from "@/providers/client-data-provider";

export function TeamDetailPageClient({ teamId }: { teamId: string }) {
  const router = useRouter();
  const { user } = useAuth();
  const { resetWorkspaceIfMatches } = useClientDataScope();
  const t = useTranslations("teams");
  const tCommon = useTranslations("common");
  const tApproverGroups = useTranslations("approverGroups");
  const locale = useLocale();
  const [team, setTeam] = useState<Team | null>(null);
  const [members, setMembers] = useState<TeamMemberDetail[]>([]);
  const [loading, setLoading] = useState(true);
  const [inviteRole, setInviteRole] = useState<TeamMember["role"]>("member");
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviting, setInviting] = useState(false);
  const [inviteUrl, setInviteUrl] = useState("");
  const [deleting, setDeleting] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [leaveDialogOpen, setLeaveDialogOpen] = useState(false);

  const myRole = useMemo(
    () => members.find((member) => member.user_id === user?.id)?.role,
    [members, user?.id],
  );
  const isOwner = myRole === "owner";
  const canManageMembers = myRole === "owner" || myRole === "admin";
  const ownerCount = useMemo(
    () => members.filter((member) => member.role === "owner").length,
    [members],
  );
  const isSoleOwner = isOwner && ownerCount <= 1;

  function roleLabel(role: TeamMember["role"]) {
    if (role === "owner") return t("roleOwner");
    if (role === "admin") return t("roleAdmin");
    return t("roleMember");
  }

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const [teamData, membersData] = await Promise.all([
        teamApi.get(teamId),
        teamApi.members(teamId),
      ]);
      setTeam(teamData);
      setMembers(membersData.members);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : tCommon("loadFailed"));
    } finally {
      setLoading(false);
    }
  }, [teamId, tCommon]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  async function handleInvite() {
    setInviting(true);
    try {
      const data = await teamApi.invite(teamId, inviteRole, inviteEmail);
      setInviteUrl(data.url);
      toast.success(t("inviteGenerated"));
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("inviteFailed"));
    } finally {
      setInviting(false);
    }
  }

  async function copyInviteUrl() {
    if (!inviteUrl) return;
    try {
      await navigator.clipboard.writeText(inviteUrl);
      toast.success(tCommon("copied"));
    } catch {
      toast.error(tCommon("copyFailed"));
    }
  }

  async function handleRemoveMember(userId: string) {
    try {
      await teamApi.removeMember(teamId, userId);
      toast.success(t("memberRemoved"));
      await loadData();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("memberRemoveFailed"));
    }
  }

  async function handleRoleChange(userId: string, role: TeamMember["role"]) {
    try {
      await teamApi.updateMemberRole(teamId, userId, role);
      toast.success(t("roleUpdated"));
      await loadData();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("roleUpdateFailed"));
    }
  }

  async function handleDeleteTeam() {
    setDeleting(true);
    try {
      await teamApi.remove(teamId);
      resetWorkspaceIfMatches(teamId);
      toast.success(t("deleteSuccess"));
      router.push("/teams");
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("deleteFailed"));
    } finally {
      setDeleting(false);
    }
  }

  async function handleLeaveTeam() {
    setLeaving(true);
    try {
      await teamApi.leave(teamId);
      resetWorkspaceIfMatches(teamId);
      toast.success(t("leaveSuccess"));
      router.push("/teams");
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("leaveFailed"));
    } finally {
      setLeaving(false);
    }
  }

  if (loading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );
  }

  if (!team) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-sm">
        <p className="text-muted-foreground">{t("teamNotFound")}</p>
        <Button variant="outline" asChild>
          <Link href="/teams">{t("backToTeams")}</Link>
        </Button>
      </div>
    );
  }

  return (
    <ScrollablePageContent>
      <PageHeader
        title={team.name}
        description={team.description || undefined}
        actions={
          <>
            <Button variant="outline" size="sm" asChild>
              <Link href="/teams">{t("backToTeams")}</Link>
            </Button>
            {myRole ? (
              <Button
                variant="outline"
                size="sm"
                onClick={() => setLeaveDialogOpen(true)}
                disabled={leaving || isSoleOwner}
                title={isSoleOwner ? t("soleOwnerCannotLeave") : undefined}
              >
                {leaving ? (
                  <Loader2 className="animate-spin" />
                ) : (
                  <LogOut className="mr-1 size-4" />
                )}
                {t("leaveTeam")}
              </Button>
            ) : null}
            {isOwner ? (
              <Button
                variant="destructive"
                size="sm"
                onClick={() => setDeleteDialogOpen(true)}
                disabled={deleting}
              >
                {deleting ? (
                  <Loader2 className="animate-spin" />
                ) : (
                  <Trash2 className="mr-1 size-4" />
                )}
                {t("deleteTeam")}
              </Button>
            ) : null}
          </>
        }
      />

      {canManageMembers ? (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">{t("inviteMember")}</CardTitle>
            <CardDescription>{t("inviteDescription")}</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Select
                value={inviteRole}
                onValueChange={(value) => setInviteRole(value as TeamMember["role"])}
              >
                <SelectTrigger className="w-40">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="member">{t("roleMember")}</SelectItem>
                  <SelectItem value="admin">{t("roleAdmin")}</SelectItem>
                  <SelectItem value="owner">{t("roleOwner")}</SelectItem>
                </SelectContent>
              </Select>
              <Input
                className="min-w-[220px] flex-1"
                value={inviteEmail}
                onChange={(e) => setInviteEmail(e.target.value)}
                placeholder={t("inviteEmailPlaceholder")}
                type="email"
              />
              <Button onClick={() => void handleInvite()} disabled={inviting}>
                {inviting ? <Loader2 className="animate-spin" /> : null}
                {t("generateInviteLink")}
              </Button>
            </div>
            <p className="text-muted-foreground text-xs">{t("inviteEmailHint")}</p>
            {inviteUrl ? (
              <div className="flex items-center gap-2 rounded-lg border px-3 py-2 text-sm">
                <span className="min-w-0 flex-1 truncate">{inviteUrl}</span>
                <Button variant="ghost" size="icon-sm" onClick={() => void copyInviteUrl()}>
                  <Copy className="size-4" />
                </Button>
              </div>
            ) : null}
          </CardContent>
        </Card>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle className="text-base">{t("membersTitle")}</CardTitle>
          <CardDescription>{t("membersDescription")}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          {members.length === 0 ? <EmptyState title={t("emptyMembers")} className="py-8" /> : null}
          {members.map((member) => (
            <div
              key={member.user_id}
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-sm"
            >
              <div className="min-w-0">
                <div className="truncate font-medium">
                  {memberDisplayName(member)}
                  {member.user_id === user?.id ? (
                    <span className="text-muted-foreground ml-1 text-xs">({t("you")})</span>
                  ) : null}
                </div>
                {member.email && member.display_name ? (
                  <div className="text-muted-foreground truncate text-xs">{member.email}</div>
                ) : null}
                <div className="text-muted-foreground text-xs">
                  {t("joinedAt", {
                    date: new Date(member.joined_at).toLocaleString(toBcp47(locale)),
                  })}
                </div>
              </div>
              <div className="flex items-center gap-2">
                {isOwner && member.user_id !== user?.id ? (
                  <Select
                    value={member.role}
                    onValueChange={(value) =>
                      void handleRoleChange(member.user_id, value as TeamMember["role"])
                    }
                  >
                    <SelectTrigger className="w-32">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="member">{t("roleMember")}</SelectItem>
                      <SelectItem value="admin">{t("roleAdmin")}</SelectItem>
                      <SelectItem value="owner">{t("roleOwner")}</SelectItem>
                    </SelectContent>
                  </Select>
                ) : (
                  <Badge variant="secondary">{roleLabel(member.role)}</Badge>
                )}
                {canManageMembers && member.user_id !== user?.id ? (
                  <Button
                    variant="ghost"
                    size="icon-sm"
                    onClick={() => void handleRemoveMember(member.user_id)}
                  >
                    <Trash2 className="text-destructive size-4" />
                  </Button>
                ) : null}
              </div>
            </div>
          ))}
        </CardContent>
      </Card>

      {canManageMembers ? (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">{tApproverGroups("title")}</CardTitle>
            <CardDescription>{tApproverGroups("description")}</CardDescription>
          </CardHeader>
          <CardContent>
            <ApproverGroups teamId={teamId} members={members} />
          </CardContent>
        </Card>
      ) : null}

      <ConfirmDeleteDialog
        open={deleteDialogOpen}
        onOpenChange={setDeleteDialogOpen}
        onConfirm={handleDeleteTeam}
        title={t("deleteConfirmTitle")}
        description={t("deleteConfirm")}
      />
      <ConfirmDeleteDialog
        open={leaveDialogOpen}
        onOpenChange={setLeaveDialogOpen}
        onConfirm={handleLeaveTeam}
        title={t("leaveConfirmTitle")}
        description={t("leaveConfirm")}
        confirmLabel={t("leaveTeam")}
        confirmingLabel={t("leavingTeam")}
      />
    </ScrollablePageContent>
  );
}
