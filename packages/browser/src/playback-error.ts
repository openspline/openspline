export class PlaybackError extends Error {
  constructor(message: string, readonly kind: 'transient' | 'credentials' | 'terminal') {
    super(message);
  }
}

export function responseError(status: number): PlaybackError {
  if (status === 401 || status === 403) {
    return new PlaybackError('Viewer credentials expired or are invalid. Request a new viewer link.', 'credentials');
  }
  if (status === 404 || status === 410) {
    return new PlaybackError('Avatar session ended. Start a new session to resume playback.', 'terminal');
  }
  const retryable = status === 408 || status === 409 || status === 429 || status >= 500;
  return new PlaybackError(`Playback request failed (HTTP ${status}).`, retryable ? 'transient' : 'terminal');
}
