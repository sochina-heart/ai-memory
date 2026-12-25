import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {
  errorText,
  isAbort,
  loadScheduleLog,
  loadScheduleLogs,
  loadSchedules,
  runSchedule,
  saveSchedule,
  type ConfigField,
  type ScheduleJob,
  type ScheduleLogRecord,
  type SchedulesView,
} from "../api.ts";
import { Banner, FlashBanner } from "../components/Banner.tsx";
import { Pager, useLocalPagination } from "../components/Pager.tsx";
import { HoverText } from "../components/HoverText.tsx";
import { Button } from "../components/ui/Button.tsx";
import { ClearableInput } from "../components/ui/ClearableInput.tsx";
import { Modal } from "../components/ui/Modal.tsx";
import { Tag } from "../components/ui/Tag.tsx";
import { useSession } from "../session.tsx";

const POLL_MS = 30_000;

function dayDiff(value: Date): number {
  const now = new Date();
  const start = new Date(
    now.getFullYear(),
    now.getMonth(),
    now.getDate(),
  ).getTime();
  const target = new Date(
    value.getFullYear(),
    value.getMonth(),
    value.getDate(),
  ).getTime();
  return Math.round((target - start) / 86_400_000);
}

/** 下次运行：今天/明天 用相对词，其余补日期，时钟一律 24 小时制。 */
function nextText(value: string): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  const clock = `${String(parsed.getHours()).padStart(2, "0")}:${String(parsed.getMinutes()).padStart(2, "0")}`;
  const diff = dayDiff(parsed);
  if (diff === 0) return `今天 ${clock}`;
  if (diff === 1) return `明天 ${clock}`;
  return `${String(parsed.getMonth() + 1).padStart(2, "0")}-${String(parsed.getDate()).padStart(2, "0")} ${clock}`;
}

/** 执行记录：完整年月日 + 时分。 */
function fullStamp(value: string): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  const date = `${parsed.getFullYear()}-${String(parsed.getMonth() + 1).padStart(2, "0")}-${String(parsed.getDate()).padStart(2, "0")}`;
  const clock = `${String(parsed.getHours()).padStart(2, "0")}:${String(parsed.getMinutes()).padStart(2, "0")}`;
  return `${date} ${clock}`;
}

function valuesOf(job: ScheduleJob): Record<string, string> {
  const draft: Record<string, string> = {};
  for (const field of job.fields) {
    const raw = job.values[field.name];
    draft[field.name] = raw === undefined || raw === null ? "" : String(raw);
  }
  return draft;
}

function Switch({
  checked,
  disabled,
  onChange,
}: {
  checked: boolean;
  disabled?: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <label className="switch">
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
      <span className="switch-track" aria-hidden="true">
        <span className="switch-thumb" />
      </span>
    </label>
  );
}

function LogTable({
  rows,
  selected,
  onSelect,
}: {
  rows: ScheduleLogRecord[];
  selected: number | null;
  onSelect: (id: number) => void;
}) {
  return (
    <div className="table-wrap-new">
      <table className="eval-record-table schedule-log-table">
        <colgroup>
          <col className="id" />
          <col className="time" />
          <col className="state" />
          <col className="text" />
          <col className="path" />
        </colgroup>
        <thead>
          <tr>
            <th>编号</th>
            <th>时间</th>
            <th>结果</th>
            <th>说明</th>
            <th>文件</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr
              key={row.id}
              className={`schedule-log-row${row.id === selected ? " is-selected" : ""}`}
              tabIndex={0}
              aria-selected={row.id === selected}
              onClick={() => onSelect(row.id)}
              onKeyDown={(event) => {
                if (event.key !== "Enter" && event.key !== " ") return;
                event.preventDefault();
                onSelect(row.id);
              }}
            >
              <td>{row.id}</td>
              <td>{fullStamp(row.at)}</td>
              <td>
                <Tag tone={row.ok ? "success" : "danger"}>
                  {row.ok ? "成功" : "失败"}
                </Tag>
              </td>
              <td className="clip">
                <HoverText text={row.text}>{row.text}</HoverText>
              </td>
              <td className="mono clip">
                <HoverText text={row.path ?? ""}>{row.path ?? "—"}</HoverText>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function JobModal({
  job,
  busy,
  onClose,
  onSave,
  onRun,
  onToggle,
}: {
  job: ScheduleJob;
  busy: boolean;
  onClose: () => void;
  onSave: (values: Record<string, string>) => Promise<boolean>;
  onRun: () => Promise<void>;
  onToggle: (next: boolean) => void;
}) {
  const { token } = useSession();
  const [draft, setDraft] = useState<Record<string, string>>(() =>
    valuesOf(job),
  );
  const [tab, setTab] = useState<"settings" | "logs">("settings");
  const [logs, setLogs] = useState<ScheduleLogRecord[]>([]);
  const [logsError, setLogsError] = useState<string | null>(null);
  const [loadingLogs, setLoadingLogs] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState<ScheduleLogRecord | null>(null);

  function patch(name: string, value: string) {
    setDraft((current) => ({ ...current, [name]: value }));
  }

  const refreshLogs = useCallback(() => {
    setLoadingLogs(true);
    setLogsError(null);
    loadScheduleLogs(job.key, token)
      .then((payload) => setLogs(payload.records))
      .catch((reason: unknown) => setLogsError(errorText(reason)))
      .finally(() => setLoadingLogs(false));
  }, [job.key, token]);

  function openLogs() {
    setTab("logs");
    setSelected(null);
    setDetail(null);
    refreshLogs();
  }

  function openDetail(id: number) {
    setSelected(id);
    setDetail(null);
    loadScheduleLog(job.key, id, token)
      .then((payload) => setDetail(payload.record))
      .catch((reason: unknown) => setLogsError(errorText(reason)));
  }

  const viewingLogs = tab === "logs";

  return (
    <Modal
      title={viewingLogs ? `${job.label} · 执行记录` : job.label}
      wide
      closeDisabled={busy}
      onClose={onClose}
      footer={
        viewingLogs ? (
          <>
            <Button
              onClick={() => void onRun().then(refreshLogs)}
              disabled={busy || Boolean(job.running) || loadingLogs}
            >
              {job.running ? "运行中…" : "立即运行"}
            </Button>
            <Button onClick={refreshLogs} disabled={loadingLogs}>
              {loadingLogs ? "读取中…" : "刷新"}
            </Button>
            <Button onClick={() => setTab("settings")} disabled={busy}>
              返回
            </Button>
            <Button variant="primary" onClick={onClose}>
              关闭
            </Button>
          </>
        ) : (
          <>
            <Button onClick={() => void onRun()} disabled={busy || Boolean(job.running)}>
              {job.running ? "扫描中…" : "立即运行"}
            </Button>
            <Button onClick={openLogs} disabled={busy}>
              执行记录
            </Button>
            <Button onClick={onClose} disabled={busy}>
              取消
            </Button>
            <Button
              variant="primary"
              type="submit"
              form="schedule-form"
              disabled={busy}
            >
              {busy ? "保存中…" : "保存"}
            </Button>
          </>
        )
      }
    >
      {viewingLogs ? (
        <div className="dialog-body">
          <p className="muted-hint">
            每次运行写一份 data/{job.key}/&lt;编号&gt;.json，编号从 1
            开始自增；点一行可看完整内容。这里只列最新的 100 份。
          </p>
          {logsError ? <Banner tone="bad" text={logsError} /> : null}
          {loadingLogs && logs.length === 0 ? (
            <p className="empty">正在读取…</p>
          ) : logs.length === 0 ? (
            <p className="empty">还没有运行记录。</p>
          ) : (
            <LogTable rows={logs} selected={selected} onSelect={openDetail} />
          )}
          {detail ? (
            <div className="schedule-log-detail">
              <header>
                <h3>{detail.path ?? `data/${job.key}/${detail.id}.json`}</h3>
                <span className="muted-hint">
                  {fullStamp(detail.at)} · {detail.text}
                </span>
              </header>
              <pre>{JSON.stringify(detail, null, 2)}</pre>
            </div>
          ) : selected !== null ? (
            <p className="muted-hint">正在读取第 {selected} 条…</p>
          ) : null}
        </div>
      ) : (
        <form
          id="schedule-form"
          className="model-form-body model-form-body--two-col"
          onSubmit={(event) => {
            event.preventDefault();
            void onSave(draft).then((ok) => {
              if (ok) onClose();
            });
          }}
        >
          <div className="span-2 schedule-switch-row">
            <span className="form-field-label">定时开关</span>
            {job.switch ? (
              <div className="schedule-switch">
                <Switch
                  checked={job.enabled}
                  disabled={busy}
                  onChange={onToggle}
                />
                <Tag tone={job.enabled ? "success" : "info"}>
                  {job.enabled ? "开启" : "关闭"}
                </Tag>
              </div>
            ) : (
              <Tag>常驻</Tag>
            )}
          </div>
          {job.fields.map((field: ConfigField) =>
            field.input === "bool" ? (
              <div key={field.name} className="form-field-row">
                <span className="form-field-label">{field.label}</span>
                <label className="switch">
                  <input
                    type="checkbox"
                    checked={draft[field.name] === "true"}
                    disabled={busy}
                    onChange={(event) =>
                      patch(
                        field.name,
                        event.target.checked ? "true" : "false",
                      )
                    }
                  />
                  <span className="switch-track" aria-hidden="true">
                    <span className="switch-thumb" />
                  </span>
                </label>
              </div>
            ) : (
              <label key={field.name}>
                {field.label}
                {field.optional ? "（可留空）" : ""}
                <input
                  inputMode={
                    field.input === "float"
                      ? "decimal"
                      : field.input === "int"
                        ? "numeric"
                        : undefined
                  }
                  value={draft[field.name] ?? ""}
                  disabled={busy}
                  placeholder={
                    field.input === "time"
                      ? "HH:MM"
                      : field.name.endsWith("_at")
                        ? "HH:MM"
                        : undefined
                  }
                  onChange={(event) => patch(field.name, event.target.value)}
                />
                {field.low !== undefined || field.high !== undefined ? (
                  <span className="muted-hint">
                    范围 {field.low ?? "—"} 到 {field.high ?? "—"}
                  </span>
                ) : null}
              </label>
            ),
          )}
        </form>
      )}
    </Modal>
  );
}

/** 错峰间隔：后端读运行时配置，保存后热生效。 */
function StaggerBar({
  stagger,
  busy,
  onSave,
}: {
  stagger: SchedulesView["stagger"];
  busy: boolean;
  onSave: (minutes: number) => void;
}) {
  const field = stagger.field;
  const [draft, setDraft] = useState(String(stagger.value));
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    setDraft(String(stagger.value));
    setLocalError(null);
  }, [stagger.value]);

  function submit(event: FormEvent) {
    event.preventDefault();
    const raw = draft.trim();
    const value = Number(raw);
    if (!raw || !Number.isInteger(value)) {
      setLocalError("错峰间隔要填整数分钟");
      return;
    }
    const low = field?.low ?? 0;
    const high = field?.high ?? 1440;
    if (value < low || value > high) {
      setLocalError(`错峰间隔要在 ${low} 到 ${high} 分钟之间`);
      return;
    }
    setLocalError(null);
    onSave(value);
  }

  return (
    <section className="config-block schedule-stagger">
      <form className="schedule-stagger-bar" onSubmit={submit}>
        <label>
          <span className="form-field-label">
            {field?.label ?? "任务错峰间隔（分钟）"}
          </span>
          <input
            inputMode="numeric"
            value={draft}
            disabled={busy}
            aria-label="任务错峰间隔（分钟）"
            onChange={(event) => setDraft(event.target.value)}
          />
        </label>
        <Button size="sm" type="submit" disabled={busy}>
          保存错峰
        </Button>
        <span className="muted-hint">
          相邻优先级任务按该间隔依次错开，保存后动态生效；日终总结与每日备份仍按固定钟点。
        </span>
      </form>
      {localError ? <Banner tone="bad" text={localError} /> : null}
    </section>
  );
}

export function SchedulesPage() {
  const { token } = useSession();
  const [view, setView] = useState<SchedulesView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const awaitingScan = useRef<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    loadSchedules(token, controller.signal)
      .then((next) => {
        setView(next);
        setError(null);
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason));
      });
    return () => controller.abort();
  }, [token]);

  const noteFinishedScan = useCallback((next: SchedulesView) => {
    const waiting = awaitingScan.current;
    if (waiting === null) return;
    const job = next.jobs.find((item) => item.key === "dedupe_scan");
    if (!job || job.running) return;
    if ((job.last?.at ?? "") === waiting) return;
    awaitingScan.current = null;
    if (job.last) setNotice(job.last.text);
  }, []);

  const refresh = useCallback(() => {
    loadSchedules(token)
      .then((next) => {
        setView(next);
        setError(null);
        noteFinishedScan(next);
      })
      .catch((reason: unknown) => setError(errorText(reason)));
  }, [token, noteFinishedScan]);

  useEffect(() => {
    const timer = window.setInterval(refresh, POLL_MS);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const scanRunning = Boolean(view?.jobs.some((item) => item.running));
  useEffect(() => {
    if (!scanRunning) return;
    const timer = window.setInterval(refresh, 2_000);
    return () => window.clearInterval(timer);
  }, [scanRunning, refresh]);

  const job = view?.jobs.find((item) => item.key === editing) ?? null;

  function applyResult(next: SchedulesView) {
    setView(next);
    setError(null);
    if (next.apply_error) setNotice(next.apply_error);
    else if (next.restart_required)
      setNotice("已保存，这一项要重启服务才生效。");
    else if (next.ran) setNotice(`${next.ran.text}`);
    else setNotice("已保存，下一轮生效。");
  }

  async function onSave(key: string, values: Record<string, string>) {
    setBusy(true);
    try {
      applyResult(await saveSchedule(key, values, token));
      return true;
    } catch (reason) {
      setError(errorText(reason));
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function onSaveStagger(minutes: number) {
    setBusy(true);
    try {
      applyResult(await saveSchedule("stagger", { stagger_minutes: minutes }, token));
    } catch (reason: unknown) {
      setError(errorText(reason));
    } finally {
      setBusy(false);
    }
  }

  async function onToggle(key: string, switchField: string, next: boolean) {
    setBusy(true);
    try {
      applyResult(await saveSchedule(key, { [switchField]: next }, token));
    } catch (reason) {
      setError(errorText(reason));
    } finally {
      setBusy(false);
    }
  }

  async function onRun(key: string) {
    setBusy(true);
    try {
      const before =
        view?.jobs.find((item) => item.key === "dedupe_scan")?.last?.at ?? "";
      const next = await runSchedule(key, token);
      applyResult(next);
      if (key === "dedupe_scan" && next.ran?.text === "扫描已开始") {
        awaitingScan.current = before;
        noteFinishedScan(next);
      }
    } catch (reason) {
      setError(errorText(reason));
    } finally {
      setBusy(false);
    }
  }

  const filteredJobs = useMemo(() => {
    const jobs = view?.jobs ?? [];
    const needle = query.trim().toLowerCase();
    if (!needle) return jobs;
    return jobs.filter((item) =>
      `${item.label} ${item.key} ${item.cadence}`.toLowerCase().includes(needle),
    );
  }, [view, query]);

  const { start, pageSize, pager } = useLocalPagination({
    total: filteredJobs.length,
    resetKey: query,
  });
  const visibleJobs = filteredJobs.slice(start, start + pageSize);

  return (
    <div className="page wide">
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}

      {view ? (
        <StaggerBar
          stagger={view.stagger}
          busy={busy}
          onSave={(minutes) => void onSaveStagger(minutes)}
        />
      ) : null}

      <section className="config-block">
        <header className="overview-head">
          <h2>周期任务</h2>
          <div className="maint-history-tools">
            <Button className="refresh" disabled={busy} onClick={refresh}>
              刷新
            </Button>
          </div>
        </header>
        <div className="fields">
          <label className="grow">
            筛选
            <ClearableInput
              value={query}
              placeholder="按任务名、标识或节奏筛选"
              onChange={setQuery}
              onClear={() => setQuery('')}
              clearLabel="清除任务筛选"
            />
          </label>
          <span className="help">显示 {filteredJobs.length} 项</span>
        </div>
        <div className="table-wrap-new">
          <table className="models-table schedules-table">
            <thead>
              <tr>
                <th>任务</th>
                <th>状态</th>
                <th>节奏</th>
                <th>下次</th>
                <th style={{ textAlign: "right" }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {!view ? (
                <tr>
                  <td colSpan={5} className="empty">
                    正在读取…
                  </td>
                </tr>
              ) : (
                visibleJobs.map((item) => (
                  <tr key={item.key}>
                    <td>
                      {item.label}
                      <span className="muted-hint"> {item.key}</span>
                    </td>
                    <td>
                      <div className="schedule-switch">
                        {item.switch ? (
                          <>
                            <Switch
                              checked={item.enabled}
                              disabled={busy}
                              onChange={(next) =>
                                void onToggle(
                                  item.key,
                                  item.switch as string,
                                  next,
                                )
                              }
                            />
                            <Tag tone={item.enabled ? "success" : "info"}>
                              {item.enabled ? "开启" : "关闭"}
                            </Tag>
                          </>
                        ) : (
                          <Tag>常驻</Tag>
                        )}
                        {item.running ? <Tag tone="warning">扫描中</Tag> : null}
                      </div>
                    </td>
                    <td>{item.cadence}</td>
                    <td className="muted-cell">
                      {item.next_at ? nextText(item.next_at) : "—"}
                    </td>
                    <td style={{ textAlign: "right" }}>
                      <div className="row-actions">
                        <Button
                          size="sm"
                          disabled={busy}
                          onClick={() => setEditing(item.key)}
                        >
                          调整
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
        <Pager {...pager} />
      </section>

      {job ? (
        <JobModal
          job={job}
          busy={busy}
          onClose={() => setEditing(null)}
          onSave={(values) => onSave(job.key, values)}
          onRun={() => onRun(job.key)}
          onToggle={(next) =>
            void onToggle(job.key, job.switch as string, next)
          }
        />
      ) : null}
    </div>
  );
}