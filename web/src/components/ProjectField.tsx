import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { isAbort, loadProjects } from '../api.ts'
import { useSession } from '../session.tsx'
import { ClearButton } from './ui/ClearButton.tsx'
import type { ProjectInfo } from '../types.ts'

/** 项目输入框：聚焦时列出已有项目，也可以直接输入新的项目标识。 */
export function ProjectField({
  value,
  placeholder = '留空为 global',
  allProjects = false,
  onChange,
  onSelect,
  onSelectAll,
  onFlush,
}: {
  value: string
  placeholder?: string
  allProjects?: boolean
  onChange: (value: string) => void
  onSelect: (value: string) => void
  onSelectAll?: () => void
  onFlush: () => void
}) {
  const { token } = useSession()
  const [projects, setProjects] = useState<ProjectInfo[]>([])
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(-1)
  const box = useRef<HTMLDivElement>(null)
  const listId = useId()

  useEffect(() => {
    const controller = new AbortController()
    loadProjects(token, controller.signal)
      .then((next) => setProjects(next.projects ?? []))
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setProjects([])
      })
    return () => controller.abort()
  }, [token])

  useEffect(() => {
    if (!open) return
    function onDocMouseDown(event: MouseEvent) {
      if (box.current && !box.current.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDocMouseDown)
    return () => document.removeEventListener('mousedown', onDocMouseDown)
  }, [open])

  const options = useMemo(() => {
    const keyword = value.trim().toLowerCase()
    const matched = keyword
      ? projects.filter((item) => item.project.toLowerCase().includes(keyword))
      : projects
    return matched.slice(0, 12)
  }, [projects, value])

  function choose(project: string) {
    onChange(project)
    onSelect(project)
    setOpen(false)
    setActive(-1)
  }

  function move(delta: number) {
    setOpen(true)
    setActive((current) => {
      if (options.length === 0) return -1
      if (current < 0) return delta > 0 ? 0 : options.length - 1
      const next = current + delta
      if (next < 0) return options.length - 1
      if (next >= options.length) return 0
      return next
    })
  }

  return (
    <div className="project-field" ref={box}>
      <input
        type="text"
        role="combobox"
        aria-expanded={open}
        aria-controls={listId}
        aria-autocomplete="list"
        aria-activedescendant={active >= 0 ? `${listId}-${active}` : undefined}
        value={value}
        placeholder={placeholder}
        spellCheck={false}
        autoComplete="off"
        onChange={(event) => {
          onChange(event.target.value)
          setOpen(true)
          setActive(-1)
        }}
        onFocus={() => setOpen(true)}
        onBlur={() => {
          setOpen(false)
          onFlush()
        }}
        onKeyDown={(event) => {
          if (event.key === 'ArrowDown') {
            event.preventDefault()
            move(1)
          } else if (event.key === 'ArrowUp') {
            event.preventDefault()
            move(-1)
          } else if (event.key === 'Enter' && open && active >= 0 && options[active]) {
            event.preventDefault()
            choose(options[active].project)
          } else if (event.key === 'Escape') {
            setOpen(false)
            setActive(-1)
          }
        }}
      />
      {value ? (
        <ClearButton className="project-clear" label="清除项目" onClear={() => choose('')} />
      ) : null}
      {open && (allProjects || onSelectAll || options.length > 0 || value) ? (
        <ul className="project-menu" id={listId} role="listbox">
          {onSelectAll ? (
            <li role="option" aria-selected={allProjects}>
              <button
                type="button"
                onPointerDown={(event) => event.preventDefault()}
                onClick={() => {
                  onChange('')
                  onSelectAll()
                  setOpen(false)
                  setActive(-1)
                }}
              >
                <span>全部项目</span>
                {allProjects ? <b>当前</b> : null}
              </button>
            </li>
          ) : null}
          {value || allProjects ? (
            <li role="option" aria-selected={!allProjects && !value.trim()}>
              <button
                type="button"
                onPointerDown={(event) => event.preventDefault()}
                onClick={() => choose('')}
              >
                <span>{allProjects ? 'global（仅全局）' : 'global（清除项目）'}</span>
              </button>
            </li>
          ) : null}
          <li className="project-menu-head">已有项目</li>
          {options.map((item, index) => (
            <li
              key={item.project}
              id={`${listId}-${index}`}
              role="option"
              aria-selected={item.project === value}
              data-active={index === active ? 'true' : undefined}
            >
              <button
                type="button"
                onPointerDown={(event) => event.preventDefault()}
                onClick={() => choose(item.project)}
              >
                <span className="project-name">{item.project}</span>
                <b>{item.count}</b>
              </button>
            </li>
          ))}
          {options.length === 0 ? <li className="project-menu-empty">没有匹配的项目</li> : null}
        </ul>
      ) : null}
    </div>
  )
}
