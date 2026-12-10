import { post, type RequestOptions } from "./fetch";
import type { InputRequestAnswer } from "./types/session";

/** MCP 输入请求应答（P3-10）：只有运行发起人或团队管理员可应答。 */
export const inputRequestsApi = {
  answer: (run: string, request: string, body: InputRequestAnswer, options?: RequestOptions) =>
    post(
      `/execution-runs/${encodeURIComponent(run)}/input-requests/${encodeURIComponent(request)}/commands/answer`,
      body,
      options,
    ),
};
