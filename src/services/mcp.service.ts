import { conversationRepository } from "../repositories/conversation.repository.js";
import { userRepository } from "../repositories/user.repository.js";
import { workspaceRepository } from "../repositories/workspace.repository.js";
import { findMembership } from "./workspaceAccess.js";
import { parseShareLink } from "../utils/shareUrl.js";
import { AppError } from "../utils/appError.js";
import { logger } from "../utils/logger.js";
import type { McpWorkspacesResponse, SaveCaptureBody, SaveCaptureResponse } from "../schemas/mcp.schema.js";

const PERSONAL_NAME = "개인 워크스페이스";

async function requireActiveUser(userId: number) {
    const user = await userRepository.findById(BigInt(userId));
    if (!user || user.deletedAt) throw new AppError("UNAUTHORIZED");
}

export const mcpService = {
    // 내가 저장할 수 있는 공간: 개인 워크스페이스 + 내가 속한 팀 (삭제한 팀 제외, 참여한 순서)
    async listWorkspaces(userId: number): Promise<McpWorkspacesResponse> {
        await requireActiveUser(userId);
        const memberships = await workspaceRepository.findByMember(BigInt(userId));
        return {
            personal: { workspaceId: null, name: PERSONAL_NAME },
            workspaces: memberships.map(({ role, workspace }) => ({
                workspaceId: Number(workspace.workspaceId),
                name: workspace.name,
                role,
                memberCount: workspace._count.members,
            })),
        };
    },

    // ChatGPT에서 보낸 공유 대화를 저장한다 (수집은 MCP 서버가 이미 끝낸 상태).
    //  - workspaceId가 없으면 개인 워크스페이스, 있으면 그 팀 (웹 등록 CONV-01과 같이 팀원이면 역할과 관계없이 저장 가능, 아니면 404 WORKSPACE_NOT_FOUND)
    //  - 웹 등록과 같은 저장 함수(saveCollected)를 써서 중복 규칙(dedup_key, 같은 공간 안에서만)도 같다. source는 SHARE_LINK 그대로
    //  - 중복이면 실패 대화를 목록에 남기지 않는다 (웹과 달리 사용자가 화면에서 보고 지울 기회가 없어서)
    async saveCapture(
        userId: number,
        { workspaceId, shareUrl, ...collected }: SaveCaptureBody,
    ): Promise<SaveCaptureResponse> {
        await requireActiveUser(userId);

        let space: bigint | null = null;
        let workspaceName = PERSONAL_NAME;
        if (workspaceId != null) {
            const membership = await findMembership(userId, workspaceId);
            space = BigInt(workspaceId);
            workspaceName = membership.workspace.name;
        }

        const link = parseShareLink(shareUrl);
        if (!link) throw new AppError("INVALID_SHARE_URL");

        const conversation = await conversationRepository.create(BigInt(userId), space, link.url, link.provider);
        const conversationId = conversation.conversationId;

        let saved;
        try {
            // saveCollected는 collect.py 출력 모양(ok: true 포함)을 받는다
            saved = await conversationRepository.saveCollected(conversationId, { ok: true, ...collected });
        } catch (err) {
            // 저장에 실패하면 방금 만든 COLLECTING 대화가 목록에 남지 않게 지운다
            await conversationRepository.softDelete(conversationId).catch(() => undefined);
            throw err;
        }

        const where = { workspaceId: space === null ? null : Number(space), workspaceName };
        if (saved.result === "DUPLICATED") {
            await conversationRepository.softDelete(conversationId);
            logger.info(
                `ChatGPT에서 보낸 대화가 이미 저장된 대화와 같아 저장하지 않았습니다. (기존 conversationId=${saved.duplicateOf})`,
                {
                    workspaceId: space,
                },
            );
            return {
                status: "duplicated",
                conversationId: Number(saved.duplicateOf),
                ...where,
                message: `${workspaceName}에 이미 저장한 대화입니다.`,
            };
        }
        if (saved.result === "SKIPPED") throw new Error("방금 만든 대화를 저장하지 못했습니다.");

        logger.info(`ChatGPT에서 보낸 공유 대화를 저장하였습니다. 발화 ${collected.messages.length}개`, {
            conversationId,
            workspaceId: space,
        });
        return {
            status: "saved",
            conversationId: Number(conversationId),
            ...where,
            message: `${workspaceName}에 대화를 저장했습니다. AI Archive 웹의 대화 목록에서 문서를 만들 수 있습니다.`,
        };
    },
};
