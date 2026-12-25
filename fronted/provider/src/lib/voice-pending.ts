/** 上传结果待核对时，用户改选一条可用录音即可结束核对。 */

export type SelectableRecording = {
  id: number
  available?: boolean
}

export function shouldClearPendingOnSelection(
  nextId: number | null,
  rows: readonly SelectableRecording[],
): boolean {
  if (nextId === null) return false
  const row = rows.find((item) => item.id === nextId)
  return Boolean(row && row.available !== false)
}
