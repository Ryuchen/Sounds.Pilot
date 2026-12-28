import { Navigate, useSearchParams } from "react-router"
import { ProviderFeedModeration } from "@/components/ProviderFeedModeration"
import { useAdminAuth } from "@/lib/auth"
import {
  operationPages,
  resolveOperationLocation,
  type OperationSection,
} from "@/lib/operation-navigation"
import { ResourcePage } from "@/pages/Catalog"
import StoreFollowersPage from "@/pages/StoreFollowers"
import { ClaimsPage } from "./ClaimsPage"
import { LotteriesPage } from "./LotteriesPage"
import {
  OperationConfigPage,
  PointsRedemptionConfigIfPermitted,
} from "./OperationConfigPage"
import { TiersPage } from "./TiersPage"
import { VisibilityRecords } from "./VisibilityRecords"
import { operationsSpecs } from "./operation-specs"

export default function ClubOperationsPage() {
  const [params] = useSearchParams()
  const auth = useAdminAuth()
  const target = resolveOperationLocation(params.toString(), auth.hasPerm)
  return <Navigate to={target || "/403"} replace />
}

export function OperationPage({ section }: { section: OperationSection }) {
  const auth = useAdminAuth()
  const page = operationPages.find((item) => item.section === section)!
  if (section === "feed")
    return (
      <div className="admin-operations-page space-y-4">
        <ProviderFeedModeration />
        {auth.hasPerm(page.permission) && <VisibilityRecords kind="feed" />}
      </div>
    )
  if (!auth.hasPerm(page.permission)) return <Navigate to="/403" replace />
  return (
    <div className="admin-operations-page space-y-4">
      {operationsSpecs[section] ? (
        <ResourcePage key={section} spec={operationsSpecs[section]} />
      ) : section === "claims" ? (
        <ClaimsPage />
      ) : section === "tiers" ? (
        <TiersPage />
      ) : section === "followers" ? (
        <StoreFollowersPage key={auth.revision} />
      ) : section === "lotteries" ? (
        <LotteriesPage />
      ) : section === "namings" ? (
        <VisibilityRecords kind={section} />
      ) : (
        <>
          <OperationConfigPage />
          <PointsRedemptionConfigIfPermitted />
        </>
      )}
    </div>
  )
}
