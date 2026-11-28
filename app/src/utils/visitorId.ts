export const VISITOR_ID_STORAGE_KEY = 'statguard_visitor_id';
const VISITOR_ID_PREFIX = 'vis_';

function createUuid(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function generateVisitorId(): string {
  return `${VISITOR_ID_PREFIX}${createUuid()}`;
}

export function isValidVisitorId(value: string | null | undefined): value is string {
  return typeof value === 'string' && /^vis_[a-zA-Z0-9_-]{6,}$/.test(value.trim());
}

export function getOrCreateVisitorId(): string {
  if (typeof window === 'undefined') {
    return generateVisitorId();
  }

  try {
    const queryVisitor = new URLSearchParams(window.location.search).get('visitor_id');
    if (isValidVisitorId(queryVisitor)) {
      const normalized = queryVisitor.trim();
      window.localStorage.setItem(VISITOR_ID_STORAGE_KEY, normalized);
      return normalized;
    }

    const existing = window.localStorage.getItem(VISITOR_ID_STORAGE_KEY);
    if (isValidVisitorId(existing)) {
      return existing.trim();
    }

    const fresh = generateVisitorId();
    window.localStorage.setItem(VISITOR_ID_STORAGE_KEY, fresh);
    return fresh;
  } catch {
    return generateVisitorId();
  }
}

export function rotateVisitorId(): string {
  const nextId = generateVisitorId();
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(VISITOR_ID_STORAGE_KEY, nextId);
      const url = new URL(window.location.href);
      if (url.searchParams.has('visitor_id')) {
        url.searchParams.set('visitor_id', nextId);
        window.history.replaceState({}, '', url.toString());
      }
    } catch {
      // Ignore storage/history failures in restricted browser contexts
    }
  }
  return nextId;
}
