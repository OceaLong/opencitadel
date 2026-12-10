import { del, get, post } from "./fetch";
import type { components } from "./generated/schema";

export type ServiceApiKey = components["schemas"]["ServiceApiKeyResponse"];
export type CreatedServiceApiKey = components["schemas"]["CreatedServiceApiKeyResponse"];
export type CreateServiceApiKeyRequest = components["schemas"]["CreateServiceApiKeyRequest"];

/** 服务密钥可声明的固定 scope（`kb:read:{id}` 按知识库另行拼接）。 */
export const SERVICE_KEY_SCOPES = ["a2a:invoke", "runs:read", "approvals:decide"] as const;
export type ServiceKeyScope = (typeof SERVICE_KEY_SCOPES)[number];
/** 会改变状态的 scope：审计员密钥不得持有（与后端 WRITE_SCOPES 一致）。 */
export const SERVICE_KEY_WRITE_SCOPES: ReadonlySet<string> = new Set([
  "a2a:invoke",
  "approvals:decide",
]);
export const KB_READ_SCOPE_PREFIX = "kb:read:";
/** 与后端 `_KB_READ_SCOPE` 相同的知识库 id 规则。 */
export const KB_SCOPE_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;

export const serviceKeysApi = {
  list: (): Promise<{ keys: ServiceApiKey[] }> => get<{ keys: ServiceApiKey[] }>("/service-keys"),

  create: (body: CreateServiceApiKeyRequest): Promise<CreatedServiceApiKey> =>
    post<CreatedServiceApiKey>("/service-keys", body),

  revoke: (keyId: string): Promise<void> => del<void>(`/service-keys/${keyId}`),
};
