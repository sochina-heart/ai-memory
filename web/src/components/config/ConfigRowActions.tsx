import { TestStateText, type TestState } from '../ConnectionTest.tsx'
import { Button } from '../ui/Button.tsx'

/** 配置表格行操作：删除（红）、测试连接（绿）、编辑（默认），右对齐成一组。默认设置放在「默认」列。 */
export function ConfigRowActions({
  locked,
  testState,
  onTest,
  onEdit,
  onDelete,
  onRun,
  runLabel = '立即解析',
  runDisabled = false,
}: {
  locked: boolean
  testState?: TestState
  onTest: () => void
  onEdit?: () => void
  onDelete?: () => void
  onRun?: () => void
  runLabel?: string
  runDisabled?: boolean
}) {
  return (
    <>
      <div className="row-action-buttons">
        {onRun ? (
          <Button variant="primary" size="sm" disabled={locked || runDisabled} onClick={onRun}>
            {runLabel}
          </Button>
        ) : null}
        {/* 删除放最左：缺删除的行不会把它右边的按钮挤歪，各列按钮始终对齐 */}
        {onDelete ? (
          <Button variant="danger" size="sm" disabled={locked} onClick={onDelete}>
            删除
          </Button>
        ) : null}
        <Button variant="success" size="sm" disabled={locked} onClick={onTest}>
          测试连接
        </Button>
        {onEdit ? (
          <Button variant="default" size="sm" disabled={locked} onClick={onEdit}>
            编辑
          </Button>
        ) : null}
      </div>
      <TestStateText state={testState} />
    </>
  )
}
