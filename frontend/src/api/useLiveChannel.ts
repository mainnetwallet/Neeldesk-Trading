/**
 * React bindings for the live socket.
 *
 * `useLiveChannel(channel, onFrame)` subscribes for the lifetime of the calling
 * component and unsubscribes on unmount. Handlers are kept in a ref so a re-render
 * never resubscribes.
 */

import { useEffect, useRef, useState } from 'react';
import type { WsServerFrame } from '../types';
import { getLiveClient, type ConnectionStatus, type LiveFrameMeta, type LiveClient } from './live';

export interface UseLiveChannelOptions {
  enabled?: boolean;
  client?: LiveClient;
}

/**
 * Subscribe to one live channel (e.g. `depth:BTCUSDT`, `tape:BTCUSDT`, `status`).
 * The handler receives every coalesced frame for that channel.
 */
export function useLiveChannel(
  channel: string | null,
  onFrame: (frame: WsServerFrame, meta: LiveFrameMeta) => void,
  options: UseLiveChannelOptions = {},
): void {
  const { enabled = true, client } = options;
  const handlerRef = useRef(onFrame);
  handlerRef.current = onFrame;

  useEffect(() => {
    if (!enabled || !channel) return;
    const live = client ?? getLiveClient();
    live.connect();
    const release = live.subscribe(channel);
    const off = live.onFrame((frame, meta) => {
      if (meta.channel !== channel) return;
      handlerRef.current(frame, meta);
    });
    return () => {
      off();
      release();
    };
  }, [channel, enabled, client]);
}

/** Connection status for the top bar's socket indicator. */
export function useConnectionStatus(client?: LiveClient): ConnectionStatus {
  const [status, setStatus] = useState<ConnectionStatus>('idle');
  useEffect(() => {
    const live = client ?? getLiveClient();
    const off = live.onStatus(setStatus);
    live.connect();
    return off;
  }, [client]);
  return status;
}

/**
 * Subscribe to several channels at once and expose their last frames.
 * Used by the Desk page to keep the depth/tape/chart panels fed without each panel
 * owning a socket.
 */
export function useLiveFrames(
  channels: string[],
  options: UseLiveChannelOptions = {},
): { frames: Record<string, WsServerFrame>; receivedAt: Record<string, number>; status: ConnectionStatus } {
  const { enabled = true, client } = options;
  const live = client ?? getLiveClient();
  const [frames, setFrames] = useState<Record<string, WsServerFrame>>({});
  const [receivedAt, setReceivedAt] = useState<Record<string, number>>({});
  const status = useConnectionStatus(client);
  const key = channels.join('|');

  useEffect(() => {
    if (!enabled) return;
    live.connect();
    const releases = channels.map((c) => live.subscribe(c));
    const off = live.onFrame((frame, meta) => {
      if (!channelSet.has(meta.channel)) return;
      setFrames((prev) => ({ ...prev, [meta.channel]: frame }));
      setReceivedAt((prev) => ({ ...prev, [meta.channel]: meta.receivedAt }));
    });
    const channelSet = new Set(key.split('|').filter(Boolean));
    return () => {
      off();
      releases.forEach((r) => r());
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, enabled, live]);

  return { frames, receivedAt, status };
}