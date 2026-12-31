import { useEffect, useState } from "react";

interface CacheEntry<T> {
  value: T;
  ts: number;
}

class BoundedTtlCache<T = unknown> {
  private map = new Map<string, CacheEntry<T>>();

  constructor(
    private readonly maxEntries: number,
    private readonly defaultTtlMs: number,
  ) {}

  get<V = T>(key: string, ttlMs = this.defaultTtlMs): V | null {
    const entry = this.map.get(key);
    if (!entry) return null;
    if (ttlMs > 0 && Date.now() - entry.ts > ttlMs) {
      this.map.delete(key);
      return null;
    }
    // Refresh LRU position
    this.map.delete(key);
    this.map.set(key, entry);
    return entry.value as unknown as V;
  }

  set(key: string, value: T): void {
    if (this.map.has(key)) {
      this.map.delete(key);
    }
    this.map.set(key, { value, ts: Date.now() });
    while (this.map.size > this.maxEntries) {
      const oldestKey = this.map.keys().next().value;
      if (oldestKey === undefined) break;
      this.map.delete(oldestKey);
    }
  }

  deletePrefix(prefix: string): void {
    for (const key of Array.from(this.map.keys())) {
      if (key.startsWith(prefix)) {
        this.map.delete(key);
      }
    }
  }

  delete(key: string): void {
    this.map.delete(key);
  }

  clear(): void {
    this.map.clear();
  }
}

/** Per-tab list & filter snapshot cache (60s TTL, max 40 tabs/projects) */
export const tabCache = new BoundedTtlCache<unknown>(40, 60_000);

/** Document / design / playbook source content LRU cache (5 min TTL, max 80 docs) */
export const sourceCache = new BoundedTtlCache<{
  content: string;
  outline?: Array<{ title: string; changes: Array<{ title: string; change: string; reason: string }> }>;
}>(80, 5 * 60_000);

export function clearAllWorkbenchCaches(): void {
  tabCache.clear();
  sourceCache.clear();
}

export function useDebouncedValue<T>(value: T, delayMs = 280): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delayMs);
    return () => window.clearTimeout(timer);
  }, [value, delayMs]);
  return debounced;
}
