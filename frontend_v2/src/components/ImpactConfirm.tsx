import { useCallback, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { apiClient } from "../api/client";
import type { ImpactPreview, ImpactPreviewRequest } from "../api/types";

interface PendingImpact {
  title: string;
  request: ImpactPreviewRequest;
  preview?: ImpactPreview;
  error?: string;
  resolve: (ok: boolean) => void;
}

function IdList({ ids, emptyText }: { ids?: string[]; emptyText: string }) {
  if (!ids || ids.length === 0) {
    return <span className="panel-sub" style={{ display: "inline", margin: 0 }}>{emptyText}</span>;
  }
  return (
    <>
      {ids.map((id) => (
        <span key={id} className="gov-chip">
          {id}
        </span>
      ))}
    </>
  );
}

/**
 * ST-07 impact-preview confirmation. Before any destructive / dirtying
 * submission the caller awaits confirmImpact(); the backend preview is shown
 * (affected nodes, invalidated approvals/reports, preserved results) and the
 * submission only proceeds when the human explicitly confirms.
 * If the preview itself cannot be loaded, confirmation is refused.
 */
export function useImpactConfirm(projectId: string | null) {
  const [pending, setPending] = useState<PendingImpact | null>(null);
  const pendingRef = useRef<PendingImpact | null>(null);

  const settle = useCallback((ok: boolean) => {
    const cur = pendingRef.current;
    pendingRef.current = null;
    setPending(null);
    cur?.resolve(ok);
  }, []);

  const confirmImpact = useCallback(
    async (request: ImpactPreviewRequest, title: string): Promise<boolean> => {
      if (!projectId) return false;
      const previous = pendingRef.current;
      if (previous) {
        pendingRef.current = null;
        previous.resolve(false);
      }
      try {
        const preview = await apiClient.previewImpact(projectId, request);
        return await new Promise<boolean>((resolve) => {
          const p: PendingImpact = { title, request, preview, resolve };
          pendingRef.current = p;
          setPending(p);
        });
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        return await new Promise<boolean>((resolve) => {
          const p: PendingImpact = { title, request, error: message, resolve };
          pendingRef.current = p;
          setPending(p);
        });
      }
    },
    [projectId]
  );

  let dialog: ReactNode = null;
  if (pending) {
    const preview = pending.preview;
    dialog = createPortal(
      <div className="studio-attn-backdrop is-impact-confirm" role="presentation">
        <div
          className={`studio-attn-card${pending.error ? " is-danger" : ""}`}
          role="dialog"
          aria-modal="true"
          aria-label={pending.title}
        >
          <div className="studio-attn-head">
            <div className="studio-attn-title">
              <span className="chip gold">影响预览确认</span>
              <span>{pending.title}</span>
            </div>
            <button type="button" className="studio-btn btn-xs" onClick={() => settle(false)}>
              取消
            </button>
          </div>
          <div className="studio-attn-body">
            {pending.error ? (
              <div className="studio-attn-item">
                <div className="err-banner">影响预览读取失败：{pending.error}</div>
                <div className="panel-sub" style={{ margin: 0 }}>
                  无法确认将受影响的范围，已阻止直接提交。请稍后重试，或先在治理面板核对当前状态。
                </div>
              </div>
            ) : preview ? (
              <>
                <div className="studio-attn-item">
                  <div className="warn-banner">
                    {preview.message || "该操作会使部分已合流切片、任务与旧审批报告失效，请确认影响范围后再提交。"}
                  </div>
                </div>
                <div className="studio-attn-item">
                  <div className="gov-item">
                    <div className="gov-item-head">
                      <strong>将重跑 / 标脏的切片（{preview.affected_node_ids?.length ?? 0}）</strong>
                    </div>
                    <div className="gov-chip-row">
                      <IdList ids={preview.affected_node_ids} emptyText="不会使任何切片标脏" />
                    </div>
                  </div>
                  <div className="gov-item">
                    <div className="gov-item-head">
                      <strong>将重跑 / 重新复核的任务（{preview.affected_task_ids?.length ?? 0}）</strong>
                    </div>
                    <div className="gov-chip-row">
                      <IdList ids={preview.affected_task_ids} emptyText="不会使任何任务失效" />
                    </div>
                  </div>
                  <div className="gov-item">
                    <div className="gov-item-head">
                      <strong>保留的成果（{preview.preserved_node_ids?.length ?? 0}）</strong>
                    </div>
                    <div className="gov-chip-row">
                      <IdList ids={preview.preserved_node_ids} emptyText="暂无已合流切片会被保留" />
                    </div>
                  </div>
                  <div className="gov-item">
                    <div className="gov-item-head">
                      <strong>将失效的旧审批 / 人工决定（{preview.invalidated_decisions?.length ?? 0}）</strong>
                    </div>
                    <div className="gov-chip-row">
                      <IdList ids={preview.invalidated_decisions} emptyText="无旧审批被作废" />
                    </div>
                  </div>
                  <div className="gov-item">
                    <div className="gov-item-head">
                      <strong>将失效的旧报告（{preview.invalidated_reports?.length ?? 0}）</strong>
                    </div>
                    <div className="gov-chip-row">
                      <IdList ids={preview.invalidated_reports} emptyText="无旧报告被作废" />
                    </div>
                  </div>
                  {(preview.release_will_invalidate || preview.requires_reconfirm) && (
                    <div className="warn-banner">
                      {preview.release_will_invalidate
                        ? "⚠ 本次操作会使已封版交付物 / 旧封版证据失效，需要重新终验与封版确认。"
                        : ""}
                      {preview.release_will_invalidate && preview.requires_reconfirm ? " " : ""}
                      {preview.requires_reconfirm
                        ? "提交后相关门禁需要重新由人确认，系统不会自动沿用旧审批。"
                        : ""}
                    </div>
                  )}
                </div>
              </>
            ) : null}
          </div>
          <div className="studio-attn-foot">
            <span className="panel-sub" style={{ margin: 0 }}>
              {pending.error
                ? "预览读取失败，本次提交已被阻止。"
                : "确认后将按上方影响范围提交，旧审批与旧报告会被明确标记失效。"}
            </span>
            <div className="studio-attn-actions">
              {pending.error ? (
                <button type="button" className="studio-btn primary" onClick={() => settle(false)}>
                  知道了
                </button>
              ) : (
                <>
                  <button type="button" className="studio-btn" onClick={() => settle(false)}>
                    取消
                  </button>
                  <button type="button" className="studio-btn primary" onClick={() => settle(true)}>
                    确认执行
                  </button>
                </>
              )}
            </div>
          </div>
        </div>
      </div>,
      document.body
    );
  }

  return { confirmImpact, dialog };
}
