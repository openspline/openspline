import { AvatarConnection } from './index.js';
import { playbackErrorEvent } from './playback-error.js';
/** Explicit registration keeps imports safe in server rendering environments. */
export function registerAvatarElement(name = 'openspline-avatar') {
    if (typeof window === 'undefined' || customElements.get(name))
        return;
    class AvatarElement extends HTMLElement {
        connection;
        descriptor;
        connectionListeners;
        refreshViewer;
        video;
        status;
        button;
        constructor() {
            super();
            const shadow = this.attachShadow({ mode: 'open' });
            shadow.innerHTML = `<style>
      :host{display:block;--avatar-radius:20px;--avatar-background:#151715;--avatar-color:#eeeade;color:var(--avatar-color);font:13px ui-monospace,monospace}:host([hidden]){display:none}
      .frame{position:relative;aspect-ratio:1;background:var(--avatar-background);border-radius:var(--avatar-radius);overflow:hidden}video{width:100%;height:100%;object-fit:cover;display:block}.badge{position:absolute;left:16px;bottom:16px;background:#151715dd;padding:8px 12px;border-radius:30px;display:flex;gap:8px;align-items:center}.dot{width:6px;height:6px;border-radius:50%;background:#d3ee83}button{position:absolute;inset:0;margin:auto;width:160px;height:44px;border:0;border-radius:24px;background:#d3ee83;color:#172015;font:inherit;cursor:pointer}button[hidden]{display:none}video:focus-visible,button:focus-visible{outline:3px solid #d3ee83;outline-offset:-4px}
      </style><div class="frame"><video playsinline aria-label="Live avatar"></video><div class="badge"><i class="dot"></i><span role="status" aria-live="polite">Ready to connect</span></div><button hidden>Enable playback</button></div>`;
            this.video = shadow.querySelector('video');
            this.status = shadow.querySelector('[role=status]');
            this.button = shadow.querySelector('button');
            this.button.onclick = () => {
                const connection = this.connection;
                void connection?.play().then(() => {
                    if (this.connection === connection && connection.state !== 'reconnecting')
                        this.button.hidden = true;
                }).catch(() => {
                    if (this.connection === connection && connection.state !== 'reconnecting')
                        this.status.textContent = 'Playback is blocked';
                });
            };
        }
        set session(value) { this.descriptor = value; if (this.isConnected)
            this.start(); }
        get session() { return this.descriptor; }
        connectedCallback() { if (this.descriptor)
            this.start(); }
        disconnectedCallback() {
            this.closeConnection();
            this.button.hidden = true;
            this.status.textContent = 'Ready to connect';
        }
        closeConnection() {
            const connection = this.connection;
            this.connection = undefined;
            this.connectionListeners?.abort();
            this.connectionListeners = undefined;
            connection?.close();
        }
        start() {
            this.closeConnection();
            this.button.hidden = true;
            this.status.textContent = 'connecting';
            const connection = this.connection = new AvatarConnection(this.descriptor, this.video, this.refreshViewer);
            const listeners = this.connectionListeners = new AbortController();
            const options = { signal: listeners.signal };
            connection.addEventListener('statechange', e => {
                const state = e.detail;
                if (state === 'reconnecting' || state === 'ready' || state === 'error' || state === 'disconnected')
                    this.button.hidden = true;
                this.status.textContent = state;
                this.dispatchEvent(new CustomEvent('statechange', { detail: state }));
            }, options);
            connection.addEventListener('autoplayblocked', () => {
                this.button.hidden = false;
                this.dispatchEvent(new Event('autoplayblocked'));
            }, options);
            connection.addEventListener('error', e => {
                const { detail, code } = e;
                this.status.textContent = detail;
                this.dispatchEvent(playbackErrorEvent('avatarerror', detail, code));
            }, options);
            void connection.connect().catch(() => { });
        }
    }
    customElements.define(name, AvatarElement);
}
