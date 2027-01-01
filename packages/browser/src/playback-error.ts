/**
 * Why playback stopped:
 * - `credentials`: the viewer credentials are invalid or expired.
 * - `session_ended`: the avatar session is closed or unknown.
 * - `connection`: the network or the server failed, and retries did not help.
 * - `playback`: playback was refused or failed for another reason.
 */
export type PlaybackErrorCode = 'credentials' | 'session_ended' | 'connection' | 'playback';

type Kind = 'transient' | 'credentials' | 'terminal';
const defaultCodes: Record<Kind, PlaybackErrorCode> = {
  transient: 'connection',
  credentials: 'credentials',
  terminal: 'playback'
};

export class PlaybackError extends Error {
  /** `kind` decides whether the player retries; `code` tells the application why playback stopped. */
  constructor(message: string, readonly kind: Kind, readonly code: PlaybackErrorCode = defaultCodes[kind]) {
    super(message);
  }
}

/** `detail` is the message to display. */
export type PlaybackErrorEvent = CustomEvent<string> & {readonly code: PlaybackErrorCode};

export function playbackErrorEvent(type: string, detail: string, code: PlaybackErrorCode): PlaybackErrorEvent {
  return Object.assign(new CustomEvent(type, {detail}), {code});
}

export function responseError(status: number): PlaybackError {
  if (status === 401 || status === 403) {
    return new PlaybackError('Viewer credentials expired or are invalid. Request a new viewer link.', 'credentials');
  }
  if (status === 404 || status === 410) {
    return new PlaybackError('Avatar session ended. Start a new session to resume playback.', 'terminal', 'session_ended');
  }
  const retryable = status === 408 || status === 409 || status === 429 || status >= 500;
  return new PlaybackError(`Playback request failed (HTTP ${status}).`, retryable ? 'transient' : 'terminal');
}
