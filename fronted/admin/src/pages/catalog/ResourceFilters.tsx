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
import type { ResourceField, ResourceSpec } from "./catalog-shared"

export function ResourceStatusSelect({
  resource,
  value,
  statusSupported,
  onChange,
}: {
  resource: string
  value: unknown
  statusSupported: boolean
  onChange: (nextValue: string) => void
}) {
  return (
    <Select name="status_filter" autoComplete="off"
      value={String(value ?? "") || "ALL"}
      onValueChange={(next) => onChange(next === "ALL" ? "" : next)}
      disabled={!statusSupported}
    >
      <SelectTrigger
        id={`resource-status-${resource}`}
        aria-label={statusSupported ? "状态筛选" : "状态筛选（待开放）"}
        className="w-full"
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="ALL">
          {statusSupported ? "全部状态" : "全部状态 · 待开放"}
        </SelectItem>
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
  searchable,
  keywordSupported,
  statusSupported,
  activeFilter,
  unavailableFilters,
  statusFilter,
}: {
  spec: ResourceSpec
  keyword: string
  setKeyword: Dispatch<SetStateAction<string>>
  setQuery: Dispatch<SetStateAction<Row>>
  searchable: boolean
  keywordSupported: boolean
  statusSupported: boolean
  activeFilter: boolean
  unavailableFilters: ResourceField[]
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
      {searchable && (
        <div className="space-y-2">
          <Label htmlFor={`resource-search-${spec.resource}`}>名称 / 标识</Label>
          <div className="relative">
          <Search className="pointer-events-none absolute top-3 left-3 size-4 text-muted-foreground" />
          <Input
            id={`resource-search-${spec.resource}`}
            aria-label={
              keywordSupported ? "名称或标识" : "名称或标识（待开放）"
            }
            className="pl-9"
            disabled={!keywordSupported}
            placeholder={
              keywordSupported ? "搜索名称或标识" : "搜索名称或标识 · 待开放"
            }
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
          />
          </div>
        </div>
      )}
      {unavailableFilters.map((field) => (
        <div key={field.key} className="space-y-2">
        <Label htmlFor={`resource-filter-${spec.resource}-${field.key}`}>{field.label}</Label>
        <Select autoComplete="off" name="__pilot_unavailable_filter__" value="__pilot_unavailable_filter__" disabled>
          <SelectTrigger id={`resource-filter-${spec.resource}-${field.key}`} aria-label={`${field.label}筛选（待开放）`}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__pilot_unavailable_filter__">{field.label} · 待开放</SelectItem>
            {field.options?.map(([value, label]) => (
              <SelectItem key={String(value)} value={String(value)}>
                {label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        </div>
      ))}
      {activeFilter && spec.resource !== "escort-levels" && <div className="space-y-2"><Label htmlFor={`resource-status-${spec.resource}`}>状态</Label>{statusFilter}</div>}
      </>} actions={<Button type="submit" disabled={!keywordSupported && !statusSupported}>
        <Search className="size-4" />
        查询
      </Button>} />
    </form>
  )
}
