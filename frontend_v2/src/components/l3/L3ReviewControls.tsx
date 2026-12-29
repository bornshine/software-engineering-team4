interface L3ReviewControlsProps {
  note: string;
  onNoteChange: (value: string) => void;
  onApprove: () => void;
  onReject: () => void;
  disabled: boolean;
}

export function L3ReviewControls({
  note,
  onNoteChange,
  onApprove,
  onReject,
  disabled,
}: L3ReviewControlsProps) {
  return (
    <div className="exec-feedback">
      <input
        type="text"
        value={note}
        onChange={(e) => onNoteChange(e.target.value)}
        placeholder="人工实物复核备注（可选，退回时作为返工反馈）…"
        aria-label="人工实物复核备注"
      />
      <div className="exec-actions" style={{ marginTop: 0 }}>
        <button
          type="button"
          className="quiet-btn danger-outline btn-xs"
          disabled={disabled}
          onClick={onReject}
        >
          ✕ 退回重做
        </button>
        <button
          type="button"
          className="primary-btn btn-xs"
          disabled={disabled}
          onClick={onApprove}
        >
          ✓ 批准通过
        </button>
      </div>
    </div>
  );
}
