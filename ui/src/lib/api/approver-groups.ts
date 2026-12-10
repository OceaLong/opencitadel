import { del, get, patch, post, put } from "./fetch";
import type { components } from "./generated/schema";

export type ApproverGroup = components["schemas"]["ApproverGroupItem"];
export type ApproverGroupMember = components["schemas"]["ApproverGroupMemberItem"];

const base = (teamId: string) => `/teams/${encodeURIComponent(teamId)}/approver-groups`;
const group = (teamId: string, groupId: string) => `${base(teamId)}/${encodeURIComponent(groupId)}`;

/** 团队审批组（仅团队 OWNER / ADMIN 可管理；成员必须是团队成员）。 */
export const approverGroupsApi = {
  list: (teamId: string): Promise<{ items: ApproverGroup[] }> =>
    get<{ items: ApproverGroup[] }>(base(teamId)),
  create: (teamId: string, name: string): Promise<ApproverGroup> =>
    post<ApproverGroup>(base(teamId), { name }),
  rename: (teamId: string, groupId: string, name: string): Promise<ApproverGroup> =>
    patch<ApproverGroup>(group(teamId, groupId), { name }),
  remove: (teamId: string, groupId: string): Promise<void> => del<void>(group(teamId, groupId)),
  addMember: (teamId: string, groupId: string, userId: string): Promise<ApproverGroup> =>
    put<ApproverGroup>(`${group(teamId, groupId)}/members/${encodeURIComponent(userId)}`),
  removeMember: (teamId: string, groupId: string, userId: string): Promise<ApproverGroup> =>
    del<ApproverGroup>(`${group(teamId, groupId)}/members/${encodeURIComponent(userId)}`),
};
