import { useCallback, useEffect, useRef, useState } from "react";
import {
  errorText,
  isAbort,
  loadSchedules,
  runSchedule,
  saveSchedule,
  type ConfigField,
  type ScheduleJob,
  type ScheduleRun,
  type SchedulesView,
} from "../api.ts";
import { Banner, FlashBanner } from "../components/Banner.tsx";
import { Button } from "../components/ui/Button.tsx";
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

/** 最近一次：只到分钟，跨天补日期。 */
function stampText(value: string): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  const clock = `${String(parsed.getHours()).padStart(2, "0")}:${String(parsed.getMinutes()).padStart(2, "0")}`;
  const diff = dayDiff(parsed);
  if (diff === 0) return clock;
  if (diff === -1) return `昨天 ${clock}`;
  return `${String(parsed.getMonth() + 1).padStart(2, "0")}-${String(parsed.getDate()).padStart(2, "0")} ${clock}`;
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

function History({ runs }: { runs: ScheduleRun[] }) {
  if (runs.length === 0) return <p className="empty">还没有运行记录。</p>;
  return (
    <ul className="schedule-history">
      {runs.map((run) => (
        <li key={`${run.at}-${run.text}`}>
          <span className="schedule-history-time">{stampText(run.at)}</span>
          <span className={run.ok ? "" : "schedule-failed"}>{run.text}</span>
        </li>
      ))}
    </ul>
  );
}

function JobModal({
  job,
  busy,
  onClose,
  onSave,
  onRun,
}: {
  job: ScheduleJob;
  busy: boolean;
  onClose: () => void;
  onSave: (values: Record<string, string>) => Promise<boolean>;
  onRun: () => void;
}) {
  const [draft, setDraft] = useState<Record<string, string>>(() =>
    valuesOf(job),
  );

  function patch(name: string, value: string) {
    setDraft((current) => ({ ...current, [name]: value }));
  }

  return (
    <Modal
      title={job.label}
      wide
      closeDisabled={busy}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onRun} disabled={busy || Boolean(job.running)}>
            {job.running ? "扫描中…" : "立即运行"}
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
      }
    >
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
        {job.fields.map((field: ConfigField) => (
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
              placeholder={field.name.endsWith("_at") ? "HH:MM" : undefined}
              onChange={(event) => patch(field.name, event.target.value)}
            />
            {field.low !== undefined || field.high !== undefined ? (
              <span className="muted-hint">
                范围 {field.low ?? "—"} 到 {field.high ?? "—"}
              </span>
            ) : null}
          </label>
        ))}
        <div className="span-2">
          <span className="form-field-label">最近三次</span>
          <History runs={job.history} />
        </div>
      </form>
    </Modal>
  );
}

export function SchedulesPage() {
  const { token } = useSession();
  const [view, setView] = useState<SchedulesView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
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

  return (
    <div className="page wide">
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}

      <section className="config-block">
        <header className="overview-head">
          <h2>周期任务</h2>
          <div className="maint-history-tools">
            <Button className="refresh" disabled={busy} onClick={refresh}>
              刷新
            </Button>
          </div>
        </header>
        <div className="table-wrap-new">
          <table className="models-table schedules-table">
            <thead>
              <tr>
                <th>任务</th>
                <th>状态</th>
                <th>节奏</th>
                <th>下次</th>
                <th>最近一次</th>
                <th style={{ textAlign: "right" }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {!view ? (
                <tr>
                  <td colSpan={6} className="empty">
                    正在读取…
                  </td>
                </tr>
              ) : (
                view.jobs.map((item) => (
                  <tr key={item.key}>
                    <td>
                      {item.label}
                      <span className="muted-hint"> {item.key}</span>
                    </td>
                    <td>
                      {item.switch ? (
                        <div className="schedule-switch">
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
                        </div>
                      ) : (
                        <Tag>常驻</Tag>
                      )}
                    </td>
                    <td>{item.cadence}</td>
                    <td className="muted-cell">
                      {item.next_at ? nextText(item.next_at) : "—"}
                    </td>
                    <td>
                      {item.running ? (
                        <span className="muted-cell">正在扫描</span>
                      ) : item.last ? (
                        <>
                          <span className="muted-cell">
                            {stampText(item.last.at)}
                          </span>{" "}
                          <span
                            className={item.last.ok ? "" : "schedule-failed"}
                          >
                            {item.last.text}
                          </span>
                        </>
                      ) : (
                        <span className="muted-cell">还没有记录</span>
                      )}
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
      </section>

      {job ? (
        <JobModal
          job={job}
          busy={busy}
          onClose={() => setEditing(null)}
          onSave={(values) => onSave(job.key, values)}
          onRun={() => void onRun(job.key)}
        />
      ) : null}
    </div>
  );
}
