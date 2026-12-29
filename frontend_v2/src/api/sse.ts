import { ROUTES, SSE_FRAME_TYPES } from "./contract";
import type {
  EventRecord,
  ProjectOverview,
  SseFrameType,
  SseLayerSyncPayload,
  SseStreamDeltaPayload,
} from "./types";

export type SseConnectionMode =
  | "idle"
  | "connecting"
  | "leader"
  | "follower"
  | "reconnecting";

export interface SseHandlers {
  onOverview: (overview: ProjectOverview) => void;
  onLayerSync: (payload: SseLayerSyncPayload) => void;
  onEvent: (record: EventRecord) => void;
  onStreamDelta: (delta: SseStreamDeltaPayload) => void;
  onConnectionChange?: (mode: SseConnectionMode) => void;
}

type ChannelMsg =
  | { type: "ping"; tab_id: string }
  | {
      type: "leader_alive";
      tab_id: string;
      last_overview: ProjectOverview | null;
    }
  | { type: "leader_claim"; tab_id: string }
  | { type: "leader_hb"; tab_id: string }
  | { type: "leader_bye"; tab_id: string }
  | {
      type: "frame";
      tab_id: string;
      frame_type: SseFrameType;
      data: unknown;
    };

const VALID_FRAME_SET = new Set<string>(SSE_FRAME_TYPES);

/**
 * Single-project SSE manager with HTTP/1.1 6-connection exhaustion protection.
 * Uses BroadcastChannel("gamecraft-sse-" + projectId) leader election so
 * multiple same-origin tabs (/, /architecture, /screen) share ONE EventSource.
 */
export class ProjectSseClient {
  private readonly projectId: string;
  private readonly handlers: SseHandlers;
  private readonly tabId: string;

  private channel: BroadcastChannel | null = null;
  private eventSource: EventSource | null = null;
  private isLeader = false;
  private disposed = false;
  private lastOverview: ProjectOverview | null = null;
  private lastLeaderSeenAt = 0;

  private electionTimer: number | null = null;
  private heartbeatTimer: number | null = null;
  private watchdogTimer: number | null = null;
  private reconnectTimer: number | null = null;
  private reconnectAttempts = 0;

  private readonly handleUnload = () => {
    this.close();
  };

  constructor(projectId: string, handlers: SseHandlers) {
    this.projectId = projectId;
    this.handlers = handlers;
    this.tabId = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  }

  public start(): void {
    if (this.disposed) return;
    this.handlers.onConnectionChange?.("connecting");
    window.addEventListener("beforeunload", this.handleUnload);
    window.addEventListener("pagehide", this.handleUnload);

    if (typeof BroadcastChannel !== "undefined") {
      try {
        this.channel = new BroadcastChannel(`gamecraft-sse-${this.projectId}`);
        this.channel.onmessage = (ev: MessageEvent<ChannelMsg>) => {
          this.onChannelMessage(ev.data);
        };
      } catch {
        this.channel = null;
      }
    }

    if (this.channel) {
      this.startElection(180);
    } else {
      this.becomeLeader();
    }
  }

  public close(): void {
    if (this.disposed) return;
    this.disposed = true;
    window.removeEventListener("beforeunload", this.handleUnload);
    window.removeEventListener("pagehide", this.handleUnload);

    this.clearTimers();

    if (this.isLeader && this.channel) {
      try {
        this.channel.postMessage({
          type: "leader_bye",
          tab_id: this.tabId,
        } satisfies ChannelMsg);
      } catch {
        // ignore channel closed errors
      }
    }

    this.closeEventSource();

    if (this.channel) {
      try {
        this.channel.close();
      } catch {
        // ignore
      }
      this.channel = null;
    }

    this.isLeader = false;
    this.handlers.onConnectionChange?.("idle");
  }

  private clearTimers(): void {
    if (this.electionTimer !== null) {
      window.clearTimeout(this.electionTimer);
      this.electionTimer = null;
    }
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
    if (this.watchdogTimer !== null) {
      window.clearInterval(this.watchdogTimer);
      this.watchdogTimer = null;
    }
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private startElection(waitMs: number): void {
    if (this.disposed || !this.channel) return;
    if (this.electionTimer !== null) {
      window.clearTimeout(this.electionTimer);
    }
    try {
      this.channel.postMessage({
        type: "ping",
        tab_id: this.tabId,
      } satisfies ChannelMsg);
    } catch {
      this.becomeLeader();
      return;
    }

    this.electionTimer = window.setTimeout(() => {
      this.electionTimer = null;
      if (this.disposed) return;
      if (!this.isLeader && Date.now() - this.lastLeaderSeenAt > waitMs) {
        this.becomeLeader();
      }
    }, waitMs);
  }

  private onChannelMessage(msg: ChannelMsg): void {
    if (this.disposed || !msg || msg.tab_id === this.tabId) return;

    switch (msg.type) {
      case "ping": {
        if (this.isLeader && this.channel) {
          this.channel.postMessage({
            type: "leader_alive",
            tab_id: this.tabId,
            last_overview: this.lastOverview,
          } satisfies ChannelMsg);
        }
        break;
      }
      case "leader_alive": {
        this.lastLeaderSeenAt = Date.now();
        if (this.isLeader) {
          // Tie-break deterministically by tabId so only one leader stays open
          if (msg.tab_id < this.tabId) {
            this.demoteToFollower();
          }
        } else {
          this.enterFollowerMode();
          if (msg.last_overview) {
            this.dispatchFrame("overview", msg.last_overview);
          }
        }
        break;
      }
      case "leader_claim": {
        this.lastLeaderSeenAt = Date.now();
        if (this.isLeader && msg.tab_id < this.tabId) {
          this.demoteToFollower();
        } else if (!this.isLeader) {
          this.enterFollowerMode();
        }
        break;
      }
      case "leader_hb": {
        this.lastLeaderSeenAt = Date.now();
        if (!this.isLeader) {
          this.enterFollowerMode();
        }
        break;
      }
      case "leader_bye": {
        if (!this.isLeader) {
          this.lastLeaderSeenAt = 0;
          const jitter = 60 + Math.floor(Math.random() * 140);
          this.startElection(jitter);
        }
        break;
      }
      case "frame": {
        this.lastLeaderSeenAt = Date.now();
        if (!this.isLeader && VALID_FRAME_SET.has(msg.frame_type)) {
          this.dispatchFrame(msg.frame_type, msg.data);
        }
        break;
      }
    }
  }

  private enterFollowerMode(): void {
    if (this.electionTimer !== null) {
      window.clearTimeout(this.electionTimer);
      this.electionTimer = null;
    }
    this.handlers.onConnectionChange?.("follower");

    if (this.watchdogTimer === null) {
      this.watchdogTimer = window.setInterval(() => {
        if (this.disposed || this.isLeader) return;
        if (Date.now() - this.lastLeaderSeenAt > 10500) {
          const jitter = 80 + Math.floor(Math.random() * 180);
          this.startElection(jitter);
        }
      }, 3500);
    }
  }

  private demoteToFollower(): void {
    this.isLeader = false;
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
    this.closeEventSource();
    this.enterFollowerMode();
  }

  private becomeLeader(): void {
    if (this.disposed || this.isLeader) return;
    this.isLeader = true;
    if (this.watchdogTimer !== null) {
      window.clearInterval(this.watchdogTimer);
      this.watchdogTimer = null;
    }
    if (this.channel) {
      try {
        this.channel.postMessage({
          type: "leader_claim",
          tab_id: this.tabId,
        } satisfies ChannelMsg);
      } catch {
        // ignore
      }
      this.heartbeatTimer = window.setInterval(() => {
        if (this.disposed || !this.isLeader || !this.channel) return;
        try {
          this.channel.postMessage({
            type: "leader_hb",
            tab_id: this.tabId,
          } satisfies ChannelMsg);
        } catch {
          // ignore
        }
      }, 4000);
    }

    this.openEventSource();
  }

  private openEventSource(): void {
    if (this.disposed || !this.isLeader) return;
    this.closeEventSource();

    const url = ROUTES.projectStream(this.projectId);
    const es = new EventSource(url);
    this.eventSource = es;

    es.onopen = () => {
      if (this.disposed) {
        es.close();
        return;
      }
      this.reconnectAttempts = 0;
      this.handlers.onConnectionChange?.("leader");
    };

    for (const frameType of SSE_FRAME_TYPES) {
      es.addEventListener(frameType, (ev: MessageEvent<string>) => {
        if (this.disposed) return;
        try {
          const parsed: unknown = JSON.parse(ev.data);
          this.dispatchFrame(frameType, parsed);
          if (this.isLeader && this.channel) {
            this.channel.postMessage({
              type: "frame",
              tab_id: this.tabId,
              frame_type: frameType,
              data: parsed,
            } satisfies ChannelMsg);
          }
        } catch {
          // ignore malformed keepalive payloads
        }
      });
    }

    es.onerror = () => {
      if (this.disposed || !this.isLeader) return;
      this.closeEventSource();
      this.handlers.onConnectionChange?.("reconnecting");
      this.reconnectAttempts += 1;
      const delay = Math.min(8000, 900 * Math.pow(1.5, this.reconnectAttempts - 1));
      if (this.reconnectTimer !== null) {
        window.clearTimeout(this.reconnectTimer);
      }
      this.reconnectTimer = window.setTimeout(() => {
        this.reconnectTimer = null;
        if (!this.disposed && this.isLeader) {
          this.openEventSource();
        }
      }, delay);
    };
  }

  private closeEventSource(): void {
    if (this.eventSource) {
      this.eventSource.close();
      this.eventSource = null;
    }
  }

  private dispatchFrame(frameType: SseFrameType, data: unknown): void {
    switch (frameType) {
      case "overview":
        if (data && typeof data === "object") {
          this.lastOverview = data as ProjectOverview;
          this.handlers.onOverview(this.lastOverview);
        }
        break;
      case "layer_sync":
        if (data && typeof data === "object") {
          this.handlers.onLayerSync(data as SseLayerSyncPayload);
        }
        break;
      case "event":
        if (data && typeof data === "object") {
          this.handlers.onEvent(data as EventRecord);
        }
        break;
      case "stream_delta":
        if (data && typeof data === "object") {
          this.handlers.onStreamDelta(data as SseStreamDeltaPayload);
        }
        break;
    }
  }
}
