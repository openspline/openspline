const defaultCodes = {
    transient: 'connection',
    credentials: 'credentials',
    terminal: 'playback'
};
export class PlaybackError extends Error {
    kind;
    code;
    /** `kind` decides whether the player retries; `code` tells the application why playback stopped. */
    constructor(message, kind, code = defaultCodes[kind]) {
        super(message);
        this.kind = kind;
        this.code = code;
    }
}
export function playbackErrorEvent(type, detail, code) {
    return Object.assign(new CustomEvent(type, { detail }), { code });
}
export function responseError(status) {
    if (status === 401 || status === 403) {
        return new PlaybackError('Viewer credentials expired or are invalid. Request a new viewer link.', 'credentials');
    }
    if (status === 404 || status === 410) {
        return new PlaybackError('Avatar session ended. Start a new session to resume playback.', 'terminal', 'session_ended');
    }
    const retryable = status === 408 || status === 409 || status === 429 || status >= 500;
    return new PlaybackError(`Playback request failed (HTTP ${status}).`, retryable ? 'transient' : 'terminal');
}
