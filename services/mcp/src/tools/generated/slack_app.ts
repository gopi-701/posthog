// AUTO-GENERATED from products/slack_app/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/slack_app/api'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const SlackDailyFocusSearchSchema = () => {
    const SlackDailyFocusSearchQueryParams = orvalSchemas.SlackDailyFocusSearchQueryParams()
    return SlackDailyFocusSearchQueryParams
}

const slackDailyFocusSearch = (): ToolBase<
    ReturnType<typeof SlackDailyFocusSearchSchema>,
    Schemas.SlackDailyFocusSearchPage
> => ({
    name: 'slack-daily-focus-search',
    schema: SlackDailyFocusSearchSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof SlackDailyFocusSearchSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.SlackDailyFocusSearchPage>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/slack_daily_focus/search/`,
            query: {
                after: params.after,
                cursor: params.cursor,
                query: params.query,
            },
        })
        return result
    },
})

const SlackDailyFocusThreadSchema = () => {
    const SlackDailyFocusThreadQueryParams = orvalSchemas.SlackDailyFocusThreadQueryParams()
    return SlackDailyFocusThreadQueryParams
}

const slackDailyFocusThread = (): ToolBase<
    ReturnType<typeof SlackDailyFocusThreadSchema>,
    Schemas.SlackDailyFocusThread
> => ({
    name: 'slack-daily-focus-thread',
    schema: SlackDailyFocusThreadSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof SlackDailyFocusThreadSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.SlackDailyFocusThread>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/slack_daily_focus/thread/`,
            query: {
                channel_id: params.channel_id,
                ts: params.ts,
            },
        })
        return result
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'slack-daily-focus-search': slackDailyFocusSearch,
    'slack-daily-focus-thread': slackDailyFocusThread,
}
