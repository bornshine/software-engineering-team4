import type { TaskExecutionRecord } from "../../api/types";

interface L3RollbackControlsProps {
  task: TaskExecutionRecord;
  selectedVersion: number;
  onSelectVersion: (version: number) => void;
  onRollback: () => void;
  disabled: boolean;
}

export function L3RollbackControls({
  task,
  selectedVersion,
  onSelectVersion,
  onRollback,
  disabled,
}: L3RollbackControlsProps) {
  const versions = [...task.history_versions].sort((a, b) => a - b);
  if (versions.length === 0) return null;
  const value = versions.includes(selectedVersion)
    ? selectedVersion
    : versions[versions.length - 1];
  return (
    <div className="exec-actions" style={{ marginTop: 0 }}>
      <span>历史快照</span>
      <select
        value={value}
        onChange={(e) => onSelectVersion(Number(e.target.value))}
        aria-label={`选择 ${task.title} 的历史版本`}
      >
        {versions.map((ver) => (
          <option key={ver} value={ver}>
            v{ver}
            {ver === task.current_version ? "（当前）" : ""}
          </option>
        ))}
      </select>
      <button
        type="button"
        className="quiet-btn btn-xs"
        disabled={disabled || value === task.current_version}
        onClick={onRollback}
      >
        ↺ 回滚到 v{value}
      </button>
    </div>
  );
}
