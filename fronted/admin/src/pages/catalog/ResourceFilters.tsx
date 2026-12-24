import type { Dispatch, ReactNode, SetStateAction } from "react"
import { Search } from "@/components/ui/icons"
import { AdminFilters } from "@/components/AdminFilters"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import type { Row } from "@/components/business"
import type { ResourceSpec } from "./catalog-shared"

export function ResourceStatusSelect({
  resource,
  value,
  onChange,
}: {
  resource: string
  value: unknown
  onChange: (nextValue: string) => void
}) {
  return (
    <Select name="status_filter" autoComplete="off"
      value={String(value ?? "") || "ALL"}
      onValueChange={(next) => onChange(next === "ALL" ? "" : next)}
    >
      <SelectTrigger
        id={`resource-status-${resource}`}
        aria-label="状态筛选"
        className="w-full"
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="ALL">全部状态</SelectItem>
        <SelectItem value="true">启用</SelectItem>
        <SelectItem value="false">停用</SelectItem>
      </SelectContent>
    </Select>
  )
}

export function ResourceFilterBar({
  spec,
  keyword,
  setKeyword,
  setQuery,
  keywordSupported,
  statusSupported,
  statusFilter,
}: {
  spec: ResourceSpec
  keyword: string
  setKeyword: Dispatch<SetStateAction<string>>
  setQuery: Dispatch<SetStateAction<Row>>
  keywordSupported: boolean
  statusSupported: boolean
  statusFilter: ReactNode
}) {
  return (
    <form
      className="w-full"
      onSubmit={(event) => {
        event.preventDefault()
        if (keywordSupported) setQuery((old) => ({ ...old, keyword }))
      }}
    >
      <AdminFilters title="目录筛选" primary={<>
      {keywordSupported && (
        <div className="space-y-2">
          <Label htmlFor={`resource-search-${spec.resource}`}>名称 / 标识</Label>
          <div className="relative">
          <Search className="pointer-events-none absolute top-3 left-3 size-4 text-muted-foreground" />
          <Input
            id={`resource-search-${spec.resource}`}
            aria-label="名称或标识"
            className="pl-9"
            placeholder="搜索名称或标识"
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
          />
          </div>
        </div>
      )}
      {statusSupported && spec.resource !== "escort-levels" && <div className="space-y-2"><Label htmlFor={`resource-status-${spec.resource}`}>状态</Label>{statusFilter}</div>}
      </>} actions={keywordSupported ? <Button type="submit">
        <Search className="size-4" />
        查询
      </Button> : undefined} />
    </form>
  )
}
