const SESSION_ID_KEY = "ollive_session_id";
const SESSION_TOKEN_KEY = "ollive_session_token";

export interface SessionCredentials {
  sessionId: string;
  sessionToken: string;
}

function generateRandomHex(byteLength: number): string {
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    const bytes = new Uint8Array(byteLength);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return `${Date.now().toString(16)}${Math.random().toString(16).slice(2)}`.padEnd(
    byteLength * 2,
    "0"
  );
}

function generateSessionId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `sess_${crypto.randomUUID()}`;
  }
  return `sess_${generateRandomHex(16)}`;
}

export function getOrCreateSession(): SessionCredentials | null {
  if (typeof window === "undefined") {
    return null;
  }
  let sessionId = window.localStorage.getItem(SESSION_ID_KEY) || "";
  let sessionToken = window.localStorage.getItem(SESSION_TOKEN_KEY) || "";
  if (!sessionId || sessionToken.length < 16) {
    sessionId = generateSessionId();
    sessionToken = generateRandomHex(24);
    window.localStorage.setItem(SESSION_ID_KEY, sessionId);
    window.localStorage.setItem(SESSION_TOKEN_KEY, sessionToken);
  }
  return { sessionId, sessionToken };
}
