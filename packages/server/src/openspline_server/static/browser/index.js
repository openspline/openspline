import { PlaybackError, playbackErrorEvent, responseError } from './playback-error.js';
import { SocketPlayback } from './socket.js';
export { PlaybackError };
const retryDelays = [500, 1000, 2000, 4000, 8000, 8000, 8000, 8000];
export class AvatarConnection extends EventTarget {
    session;
    video;
    refreshViewer;
    state = 'idle';
    attempt;
    retryTimer;
    retries = 0;
    needsRefresh = false;
    refreshed = false;
    credentials;
    socketPlayback;
    channel;
    lastSamples = -1;
    readySent = false;
    constructor(session, video, refreshViewer) {
        super();
        this.session = session;
        this.video = video;
        this.refreshViewer = refreshViewer;
        this.credentials = { token: session.token, expires_at: session.expires_at };
    }
    status(state) {
        if (state === this.state && state !== 'reconnecting')
            return;
        this.state = state;
        this.emit('statechange', state);
    }
    emit(type, detail) {
        this.dispatchEvent(new CustomEvent(type, { detail }));
    }
    async connect() {
        if (this.attempt || this.retryTimer !== undefined)
            return;
        this.retries = 0;
        this.needsRefresh = false;
        this.refreshed = false;
        this.credentials = { token: this.session.token, expires_at: this.session.expires_at };
        await this.start(false);
    }
    async start(reconnecting) {
        const attempt = this.attempt = new AbortController();
        const { signal } = attempt;
        const timeout = setTimeout(() => this.fail(attempt, new PlaybackError('Avatar playback connection timed out.', 'transient')), 30000);
        signal.addEventListener('abort', () => clearTimeout(timeout), { once: true });
        const connected = () => {
            if (signal.aborted)
                return;
            clearTimeout(timeout);
            this.retries = 0;
            this.refreshed = false;
        };
        try {
            if (!reconnecting)
                this.status('connecting');
            if (signal.aborted)
                return;
            const { expires_at } = this.credentials;
            if (expires_at !== undefined && expires_at <= Date.now() / 1000)
                this.needsRefresh = true;
            if (this.needsRefresh) {
                if (!this.refreshViewer || this.refreshed)
                    throw responseError(401);
                const descriptor = { ...this.session, ...this.credentials };
                let credentials;
                try {
                    credentials = await this.refreshViewer(descriptor, signal);
                }
                catch (error) {
                    if (error && typeof error === 'object' && 'status' in error && typeof error.status === 'number') {
                        const failure = responseError(error.status);
                        throw failure.kind === 'credentials' ? new PlaybackError(failure.message, 'terminal', 'credentials') : failure;
                    }
                    throw new PlaybackError('Temporarily unable to refresh viewer access.', 'transient');
                }
                if (signal.aborted)
                    return;
                const { token, expires_at: expiry } = credentials ?? {};
                if (typeof token !== 'string' || !token.trim() ||
                    (expiry !== undefined && (!Number.isFinite(expiry) || expiry <= Date.now() / 1000))) {
                    throw new PlaybackError('The refreshed viewer credentials are invalid. Request a new viewer link.', 'terminal', 'credentials');
                }
                this.credentials = { token, expires_at: expiry };
                this.needsRefresh = false;
                this.refreshed = true;
            }
            const session = { ...this.session, ...this.credentials };
            if (session.transport === 'websocket') {
                const playback = this.socketPlayback = new SocketPlayback(session, this.video);
                signal.addEventListener('abort', () => playback.close(), { once: true });
                playback.addEventListener('connected', connected);
                playback.addEventListener('statechange', e => {
                    if (!signal.aborted)
                        this.status(e.detail);
                });
                playback.addEventListener('error', e => this.fail(attempt, e.detail));
                for (const type of ['autoplayblocked', 'turnend', 'event', 'media']) {
                    playback.addEventListener(type, e => {
                        if (!signal.aborted)
                            this.emit(type, e.detail);
                    });
                }
                await playback.connect();
            }
            else {
                await this.connectPeer(session, signal, connected, error => this.fail(attempt, error));
            }
        }
        catch (error) {
            if (signal.aborted)
                return;
            const failure = error instanceof PlaybackError
                ? error
                : new PlaybackError('Unable to connect to avatar playback.', 'transient');
            this.fail(attempt, failure);
            if (!reconnecting && this.state === 'error')
                throw failure;
        }
    }
    fail(attempt, error) {
        if (this.attempt !== attempt)
            return;
        this.stopAttempt();
        const refresh = error.kind === 'credentials' && !!this.refreshViewer && !this.refreshed;
        if (refresh)
            this.needsRefresh = true;
        if ((error.kind === 'transient' || refresh) && this.retries < retryDelays.length) {
            this.retryTimer = setTimeout(() => {
                this.retryTimer = undefined;
                void this.start(true);
            }, retryDelays[this.retries++]);
            this.status('reconnecting');
        }
        else {
            const message = error.kind === 'transient'
                ? 'Could not reconnect to avatar playback. Check your connection and reopen the viewer or start a new session.'
                : error.message;
            this.status('error');
            if (this.state === 'error')
                this.dispatchEvent(playbackErrorEvent('error', message, error.code));
        }
    }
    async connectPeer(session, signal, connected, fail) {
        const url = `${session.url}/v1/sessions/${session.id}`;
        const headers = { Authorization: `Bearer ${session.token}` };
        const ice = await fetch(`${url}/ice`, { headers, signal });
        if (!ice.ok)
            throw responseError(ice.status);
        const config = await ice.json();
        if (signal.aborted)
            return;
        const pc = new RTCPeerConnection(config);
        const stream = new MediaStream();
        const acknowledgments = new Set();
        let epoch = 0;
        let playoutDelay = 150;
        let disconnectTimer;
        let muteTimer;
        let mutedBeforeInterrupt = this.video.muted;
        let heartbeat;
        let stats;
        const clearAcknowledgments = () => {
            for (const timer of acknowledgments)
                clearTimeout(timer);
            acknowledgments.clear();
        };
        signal.addEventListener('abort', () => {
            clearTimeout(disconnectTimer);
            clearTimeout(muteTimer);
            if (muteTimer !== undefined)
                this.video.muted = mutedBeforeInterrupt;
            clearAcknowledgments();
            clearInterval(heartbeat);
            clearInterval(stats);
            pc.close();
            stream.getTracks().forEach(track => track.stop());
            if (this.video.srcObject === stream)
                this.video.srcObject = null;
        }, { once: true });
        this.video.srcObject = stream;
        this.video.playsInline = true;
        pc.addTransceiver('audio', { direction: 'recvonly' });
        pc.addTransceiver('video', { direction: 'recvonly' });
        pc.ontrack = ({ track }) => {
            if (signal.aborted)
                track.stop();
            else
                stream.addTrack(track);
        };
        const disconnected = () => fail(new PlaybackError('WebRTC playback disconnected.', 'transient'));
        pc.onconnectionstatechange = () => {
            if (signal.aborted)
                return;
            clearTimeout(disconnectTimer);
            if (pc.connectionState === 'failed' || pc.connectionState === 'closed')
                disconnected();
            if (pc.connectionState === 'disconnected')
                disconnectTimer = setTimeout(disconnected, 2000);
        };
        const channel = this.channel = pc.createDataChannel('openspline');
        channel.onclose = disconnected;
        channel.onerror = disconnected;
        channel.onopen = () => {
            if (signal.aborted)
                return;
            connected();
            channel.send(JSON.stringify({ type: 'ping' }));
            heartbeat = setInterval(() => {
                if (channel.readyState === 'open')
                    channel.send(JSON.stringify({ type: 'ping' }));
            }, 10000);
            if (!this.video.paused)
                this.markReady(channel);
        };
        channel.onmessage = ({ data }) => {
            if (signal.aborted)
                return;
            const event = JSON.parse(data);
            epoch = event.epoch ?? epoch;
            if (event.type === 'clock' && event.samples !== this.lastSamples) {
                this.lastSamples = event.samples;
                const timer = setTimeout(() => {
                    acknowledgments.delete(timer);
                    if (event.epoch === epoch && !this.video.paused && channel.readyState === 'open') {
                        channel.send(JSON.stringify({ type: 'played', samples: event.samples, epoch }));
                    }
                }, playoutDelay);
                acknowledgments.add(timer);
            }
            if (event.type === 'speaking')
                this.status('speaking');
            if (event.type === 'turn_end')
                this.emit('turnend', event);
            if (event.type === 'interrupted') {
                clearAcknowledgments();
                this.lastSamples = -1;
                if (muteTimer === undefined)
                    mutedBeforeInterrupt = this.video.muted;
                this.video.muted = true;
                clearTimeout(muteTimer);
                muteTimer = setTimeout(() => {
                    this.video.muted = mutedBeforeInterrupt;
                    muteTimer = undefined;
                }, playoutDelay + 60);
                if (this.readySent)
                    this.status('ready');
            }
            if (event.type === 'error')
                fail(new PlaybackError(event.message, 'terminal'));
            if (!signal.aborted)
                this.emit('event', event);
        };
        const offer = await pc.createOffer();
        if (signal.aborted)
            return;
        await pc.setLocalDescription(offer);
        await finishIceGathering(pc, signal);
        if (signal.aborted)
            return;
        const response = await fetch(`${url}/offer`, {
            method: 'POST',
            headers: { ...headers, 'Content-Type': 'application/json' },
            body: JSON.stringify(pc.localDescription),
            signal
        });
        if (!response.ok)
            throw responseError(response.status);
        const answer = await response.json();
        if (signal.aborted)
            return;
        await pc.setRemoteDescription(answer);
        if (signal.aborted)
            return;
        stats = setInterval(async () => {
            if (pc.connectionState !== 'connected')
                return;
            const reports = await pc.getStats().catch(() => undefined);
            reports?.forEach(report => {
                if (report.type === 'inbound-rtp' && report.kind === 'audio' && report.jitterBufferEmittedCount) {
                    playoutDelay = Math.min(500, Math.max(60, 1000 * report.jitterBufferDelay / report.jitterBufferEmittedCount + 40));
                }
            });
        }, 2000);
        await this.play().catch(() => {
            if (!signal.aborted)
                this.dispatchEvent(new Event('autoplayblocked'));
        });
    }
    markReady(channel) {
        if (this.channel !== channel || channel.readyState !== 'open' || this.readySent)
            return;
        channel.send(JSON.stringify({ type: 'ready' }));
        this.readySent = true;
        this.status('ready');
    }
    async play() {
        if (this.socketPlayback)
            return this.socketPlayback.play();
        const channel = this.channel;
        if (!channel)
            return;
        await this.video.play();
        if (this.channel !== channel)
            return;
        this.lastSamples = -1;
        this.markReady(channel);
    }
    createRecordingStream() {
        if (!this.socketPlayback)
            throw new Error('Recording requires WebSocket playback');
        return this.socketPlayback.createRecordingStream();
    }
    stopAttempt() {
        const attempt = this.attempt;
        this.attempt = undefined;
        this.socketPlayback = undefined;
        this.channel = undefined;
        this.lastSamples = -1;
        this.readySent = false;
        attempt?.abort();
    }
    close() {
        clearTimeout(this.retryTimer);
        this.retryTimer = undefined;
        this.stopAttempt();
        this.status('disconnected');
    }
}
function finishIceGathering(pc, signal) {
    if (pc.iceGatheringState === 'complete' || signal.aborted)
        return;
    return new Promise(resolve => {
        const finish = () => {
            pc.removeEventListener('icegatheringstatechange', check);
            signal.removeEventListener('abort', finish);
            resolve();
        };
        const check = () => { if (pc.iceGatheringState === 'complete')
            finish(); };
        pc.addEventListener('icegatheringstatechange', check);
        signal.addEventListener('abort', finish, { once: true });
    });
}
