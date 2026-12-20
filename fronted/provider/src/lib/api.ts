import { createApiClient } from "@pilot/shared"

export type ApiClient = ReturnType<typeof createApiClient>
export const client: ApiClient = createApiClient("provider")
