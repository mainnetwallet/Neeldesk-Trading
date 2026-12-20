/**
 * NEELDESK — live WebSocket client (`WS /ws/live`, contract §9).
 *
 * Protocol:
 *   client → server  {"type":"subscribe","channels":[…]} / {"type":"unsubscribe",…} / {"type":"ping"}
 *   server → client  newline-delimited JSON frames, coalesced to ≤ 1 frame / 500 ms / channel.
 *
 * Behaviour required by the spec:
 *   • auto-reconnect with exponential backoff + jitter (capped);
 *   • reference-counted channel subscriptions shared by every component;
 *   • coalesced delivery: at most one state update per animation frame per channel, so a
 *     burst of depth frames cannot thrash React;
 *   • complete teardown on unmount — no timers, listeners or sockets are leaked;
 *   • while the socket is down the last payload is retained and marked stale by consumers
 *     (the server also keeps sending `quality.stale = true`), so no old number looks live.
 */

import type { WsClientFrame, WsServerFrame } from '../types';
import { createMockSocket, mockEnabled } from './mock';

export type ConnectionStatus = 'idle' | 'connecting' | 'open' | 'closed' | 'error';

export interface LiveFrameMeta {
  /** Client receive time (ms epoch). */
  receivedAt: number;
  channel: string;
}

export type FrameHandler = (frame: WsServerFrame, meta: LiveFrameMeta) => void;
export type StatusHandler = (status: ConnectionStatus) => void;

const MAX_BACKOFF_MS = 30_000;
const BASE_BACKOFF_MS = 500;
const PING_INTERVAL_MS = 20_000;
const PONG_TIMEOUT_MS = 45_000;
const COALESCE_MS = 120;

interface SocketLike {
  readyState: number;
  send(data: string): void;
  close(code?: number, reason?: string): void;
  addEventListener(type: string, listener: (ev: unknown) => void): void;
  removeEventListener(type: string, listener: (ev: unknown) => void): void;
}

function resolveWsUrl(): string {
  const explicit = import.meta.env?.VITE_WS_URL as string | undefined;
  if (explicit) return explicit;
  if (typeof window === 'undefined') return 'ws://127.0.0.1:8420/ws/live';
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${window.location.host}/ws/live`;
}

/** Channel names a consumer may subscribe to (§9 subscribe example + dynamic channels). */
export function channelKey(channel: string): string {
  return channel;
}

export class LiveClient {
  private socket: SocketLike | null = null;
  private status: ConnectionStatus = 'idle';
  private readonly channelRefs = new Map<string, number>();
  private readonly frameHandlers = new Set<FrameHandler>();
  private readonly statusHandlers = new Set<StatusHandler>();
  private reconnectAttempt = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private pingTimer: ReturnType<typeof setInterval> | null = null;
  private lastPongAt = 0;
  private closedByUser = false;
  private pending: Map<string, WsServerFrame> = new Map();
  private flushTimer: ReturnType<typeof setTimeout> | null = null;
  private readonly url: string;

  constructor(url: string = resolveWsUrl()) {
    this.url = url;
  }

  /* ---- lifecycle ------------------------------------------------- */

  connect(): void {
    if (typeof window === 'undefined' && !mockEnabled()) return;
    if (this.socket && (this.socket.readyState === 0 || this.socket.readyState === 1)) return;
    this.closedByUser = false;
    this.setStatus('connecting');

    if (mockEnabled()) {
      const mock = createMockSocket();
      this.attach(mock);
      // Mirror the browser API surface we rely on.
      this.socket = mock as unknown as SocketLike;
      return;
    }

    let socket: WebSocket;
    try {
      socket = new WebSocket(this.url);
    } catch {
      this.setStatus('error');
      this.scheduleReconnect();
      return;
    }
    this.attach(socket);
    this.socket = socket;
  }

  private attach(socket: SocketLike): void {
    socket.addEventListener('open', this.handleOpen);
    socket.addEventListener('message', this.handleMessage);
    socket.addEventListener('close', this.handleClose);
    socket.addEventListener('error', this.handleError);
  }

  private detach(socket: SocketLike): void {
    socket.removeEventListener('open', this.handleOpen);
    socket.removeEventListener('message', this.handleMessage);
    socket.removeEventListener('close', this.handleClose);
    socket.removeEventListener('error', this.handleError);
  }

  disconnect(): void {
    this.closedByUser = true;
    this.clearTimers();
    this.pending.clear();
    const socket = this.socket;
    this.socket = null;
    if (socket) {
      this.detach(socket);
      try {
        socket.close();
      } catch {
        /* already closed */
      }
    }
    this.setStatus('closed');
  }

  /** Full teardown used by tests and app unmount. */
  destroy(): void {
    this.disconnect();
    this.frameHandlers.clear();
    this.statusHandlers.clear();
    this.channelRefs.clear();
  }

  private clearTimers(): void {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.pingTimer) clearInterval(this.pingTimer);
    if (this.flushTimer) clearTimeout(this.flushTimer);
    this.reconnectTimer = null;
    this.pingTimer = null;
    this.flushTimer = null;
  }

  private setStatus(status: ConnectionStatus): void {
    if (this.status === status) return;
    this.status = status;
    this.statusHandlers.forEach((h) => h(status));
  }

  getStatus(): ConnectionStatus {
    return this.status;
  }

  /* ---- socket events --------------------------------------------- */

  private handleOpen = (): void => {
    this.reconnectAttempt = 0;
    this.lastPongAt = Date.now();
    this.setStatus('open');
    const channels = [...this.channelRefs.keys()];
    if (channels.length > 0) this.send({ type: 'subscribe', channels });
    this.startPing();
  };

  private handleMessage = (ev: unknown): void => {
    const data = (ev as { data?: unknown }).data;
    if (typeof data !== 'string') return;
    // The server may batch frames newline-delimited per §9.
    for (const line of data.split('\n')) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      let frame: WsServerFrame;
      try {
        frame = JSON.parse(trimmed) as WsServerFrame;
      } catch {
        continue;
      }
      this.route(frame);
    }
  };

  private handleClose = (): void => {
    this.clearTimers();
    this.socket = null;
    this.setStatus('closed');
    if (!this.closedByUser) this.scheduleReconnect();
  };

  private handleError = (): void => {
    this.setStatus('error');
    // A close event follows; reconnection is scheduled there.
  };

  private route(frame: WsServerFrame): void {
    if (frame.type === 'pong') {
      this.lastPongAt = Date.now();
      return;
    }
    if (frame.type === 'error') {
      this.setStatus('error');
    }
    const channel = channelOf(frame);
    if (!channel) return;
    this.pending.set(channel, frame);
    this.scheduleFlush();
  }

  /** Coalesce: one flush per COALESCE_MS tick carrying only the newest frame per channel. */
  private scheduleFlush(): void {
    if (this.flushTimer) return;
    this.flushTimer = setTimeout(() => {
      this.flushTimer = null;
      const batch = this.pending;
      this.pending = new Map();
      const receivedAt = Date.now();
      batch.forEach((frame, channel) => {
        this.frameHandlers.forEach((h) => h(frame, { receivedAt, channel }));
      });
    }, COALESCE_MS);
  }

  private startPing(): void {
    if (this.pingTimer) clearInterval(this.pingTimer);
    this.pingTimer = setInterval(() => {
      if (Date.now() - this.lastPongAt > PONG_TIMEOUT_MS) {
        // Dead socket: force a reconnect rather than silently keeping a stale view.
        const socket = this.socket;
        this.socket = null;
        if (socket) {
          this.detach(socket);
          try {
            socket.close();
          } catch {
            /* noop */
          }
        }
        this.setStatus('error');
        this.scheduleReconnect();
        return;
      }
      this.send({ type: 'ping' });
    }, PING_INTERVAL_MS);
  }

  private scheduleReconnect(): void {
    if (this.closedByUser || this.reconnectTimer) return;
    const attempt = Math.min(this.reconnectAttempt, 8);
    const backoff = Math.min(MAX_BACKOFF_MS, BASE_BACKOFF_MS * 2 ** attempt);
    const jitter = Math.random() * 0.3 * backoff;
    this.reconnectAttempt += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, backoff + jitter);
  }

  private send(frame: WsClientFrame): void {
    const socket = this.socket;
    if (!socket || socket.readyState !== 1) return;
    try {
      socket.send(JSON.stringify(frame));
    } catch {
      /* the close handler will schedule a reconnect */
    }
  }

  /* ---- subscriptions --------------------------------------------- */

  /** Increment the refcount for `channel`; subscribes on the wire when first reference. */
  subscribe(channel: string): () => void {
    const current = this.channelRefs.get(channel) ?? 0;
    this.channelRefs.set(channel, current + 1);
    if (current === 0) {
      if (this.status === 'open') this.send({ type: 'subscribe', channels: [channel] });
      else if (this.status === 'idle') this.connect();
    }
    let released = false;
    return () => {
      if (released) return;
      released = true;
      const refs = this.channelRefs.get(channel) ?? 0;
      if (refs <= 1) {
        this.channelRefs.delete(channel);
        if (this.status === 'open' && this.listenerCountFor(channel) === 0) {
          this.send({ type: 'unsubscribe', channels: [channel] });
        }
      } else {
        this.channelRefs.set(channel, refs - 1);
      }
    };
  }

  private listenerCountFor(_channel: string): boolean {
    // Refcount only: once removed from channelRefs the channel is no longer wanted.
    return this.channelRefs.has(_channel);
  }

  onFrame(handler: FrameHandler): () => void {
    this.frameHandlers.add(handler);
    return () => {
      this.frameHandlers.delete(handler);
    };
  }

  onStatus(handler: StatusHandler): () => void {
    this.statusHandlers.add(handler);
    handler(this.status);
    return () => {
      this.statusHandlers.delete(handler);
    };
  }

  /** Test/ops visibility. */
  snapshot(): { status: ConnectionStatus; channels: string[] } {
    return { status: this.status, channels: [...this.channelRefs.keys()] };
  }
}

/** Map a server frame to the channel it belongs to (§9). */
export function channelOf(frame: WsServerFrame): string | null {
  switch (frame.type) {
    case 'status':
      return 'status';
    case 'market':
      return 'market';
    case 'positions':
      return 'positions';
    case 'orders':
      return 'orders';
    case 'fills':
      return 'fills';
    case 'execution':
      return 'execution';
    case 'logs':
      return 'logs';
    case 'meeting':
      return 'meetings';
    case 'depth':
      return `depth:${frame.symbol}`;
    case 'tape':
      return `tape:${frame.symbol}`;
    case 'chart':
      return `chart:${frame.symbol}:${frame.timeframe}`;
    default:
      return null;
  }
}

/* ------------------------------------------------------------------ */
/* Process-wide singleton                                              */
/* ------------------------------------------------------------------ */

let singleton: LiveClient | null = null;

export function getLiveClient(): LiveClient {
  if (!singleton) singleton = new LiveClient();
  return singleton;
}

/** Test hook: replace/destroy the singleton between unit tests. */
export function __setLiveClient(client: LiveClient | null): void {
  singleton?.destroy();
  singleton = client;
}