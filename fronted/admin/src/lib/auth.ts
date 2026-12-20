import { useSession, type SessionUser } from "@pilot/shared"

export type AdminProfile = SessionUser

export function useAdminAuth() {
  const session = useSession("admin")
  const profile: AdminProfile | null = session.user
  const hasPerm = (permission?: string | string[]) =>
    !permission ||
    !!profile?.is_superuser ||
    (Array.isArray(permission) ? permission : [permission]).some((code) =>
      profile?.permissions?.includes(code)
    )
  return { ...session, profile, hasPerm }
}
