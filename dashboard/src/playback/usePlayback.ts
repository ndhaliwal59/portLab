import { useEffect, useMemo, useRef, useState } from "react";
import type { TimelineEvent } from "../types";
import { visibleEvents, type PlaybackEvent } from "./gaps";
import { compressHighlights } from "./highlights";
import { deriveState, type DerivedState } from "./derive";

const TICK_MS = 100;

export function advanceClock(current: number, elapsed: number, speed: number, duration: number): number {
  return Math.min(duration, Math.max(0, current + elapsed * speed));
}

export interface Playback {
  clockMs: number;
  durationMs: number;
  playing: boolean;
  speed: number;
  events: PlaybackEvent[];
  visible: PlaybackEvent[];
  state: DerivedState;
  play: () => void;
  pause: () => void;
  seek: (value: number) => void;
  setSpeed: (value: number) => void;
}

export function usePlayback(timeline: TimelineEvent[]): Playback {
  const compression = useMemo(() => compressHighlights(timeline), [timeline]);
  const durationMs = compression.duration_ms;

  const [clockMs, setClockMs] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);
  const lastTick = useRef<number | null>(null);
  const initializedTimeline = useRef<TimelineEvent[] | null>(null);

  useEffect(() => {
    if (initializedTimeline.current === timeline) return;
    initializedTimeline.current = timeline;
    setPlaying(false);
    setClockMs(durationMs);
    lastTick.current = null;
  }, [timeline, durationMs]);

  useEffect(() => {
    setClockMs((current) => Math.min(current, durationMs));
  }, [durationMs]);

  useEffect(() => {
    if (!playing || durationMs <= 0) {
      lastTick.current = null;
      return;
    }
    const timer = window.setInterval(() => {
      const now = performance.now();
      const previous = lastTick.current ?? now;
      lastTick.current = now;
      setClockMs((current) => {
        const next = advanceClock(current, now - previous, speed, durationMs);
        if (next >= durationMs) {
          window.clearInterval(timer);
          setPlaying(false);
        }
        return next;
      });
    }, TICK_MS);
    return () => window.clearInterval(timer);
  }, [playing, speed, durationMs]);

  const visible = useMemo(
    () => visibleEvents(compression.events, clockMs),
    [compression.events, clockMs],
  );
  const state = useMemo(() => deriveState(visible), [visible]);

  const pause = () => setPlaying(false);
  const play = () => {
    if (durationMs <= 0) return;
    if (clockMs >= durationMs) setClockMs(0);
    lastTick.current = null;
    setPlaying(true);
  };
  const seek = (value: number) => {
    setClockMs(Math.max(0, Math.min(durationMs, value)));
  };
  return {
    clockMs,
    durationMs,
    playing,
    speed,
    events: compression.events,
    visible,
    state,
    play,
    pause,
    seek,
    setSpeed,
  };
}
