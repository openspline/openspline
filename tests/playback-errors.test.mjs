import assert from 'node:assert/strict';
import test from 'node:test';
import {AvatarConnection, PlaybackError} from '../packages/browser/dist/index.js';
import {registerAvatarElement} from '../packages/browser/dist/element.js';

const session = {id: 'avatar', url: 'https://example.test', token: 'viewer'};
const retries = [500, 1000, 2000, 4000, 8000, 8000, 8000, 8000];
const flush = () => new Promise(resolve => setImmediate(resolve));

function mockGlobals(t, globals) {
  for (const [key, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
    t.after(() => {
      if (original) Object.defineProperty(globalThis, key, original);
      else delete globalThis[key];
    });
  }
}

function setup(t, transport, refreshViewer) {
  t.mock.timers.enable({apis: ['setTimeout']});
  const connection = new AvatarConnection({...session, transport}, {muted: false}, refreshViewer);
  const errors = [];
  connection.addEventListener('error', event => errors.push(event));
  t.after(() => connection.close());
  return {connection, errors};
}

/** Every attempt ends the same way: an HTTP status for WebRTC, a close code for WebSocket. */
const transports = {
  webrtc(t, {status, offline}) {
    t.mock.method(globalThis, 'fetch', async () => {
      if (offline) throw new TypeError('Failed to fetch');
      return new Response(null, {status});
    });
  },
  websocket(t, {close}) {
    class Socket {
      static OPEN = 1;
      constructor() { setImmediate(() => this.onclose?.({code: close})); }
      send() {}
      close() {}
    }
    mockGlobals(t, {WebSocket: Socket, document: {createElement: () => ({})}});
  }
};

const failures = [
  {name: 'invalid credentials', code: 'credentials', message: /Viewer credentials/, status: 401, close: 4401},
  {name: 'a closed session', code: 'session_ended', message: /session ended/, status: 404, close: 4404},
  {name: 'a refused connection', code: 'playback', message: /Playback/, status: 400, close: 4400},
  {name: 'a server failure', code: 'connection', message: /Could not reconnect/, status: 503, close: 1011, retried: true},
  {name: 'a network failure', code: 'connection', message: /Could not reconnect/, offline: true, close: 1006, retried: true}
];

for (const transport of Object.keys(transports)) {
  for (const {name, code, message, retried, ...failure} of failures) {
    test(`${transport} reports ${name} as ${code}`, async t => {
      const {connection, errors} = setup(t, transport);
      transports[transport](t, failure);
      const connecting = connection.connect();
      if (transport === 'webrtc' && !retried) {
        await assert.rejects(connecting, error => error instanceof PlaybackError && error.code === code);
      } else {
        await connecting;
      }
      await flush();
      if (retried) {
        for (const delay of retries) {
          assert.deepEqual(errors, []);
          t.mock.timers.tick(delay);
          await flush();
          await flush();
        }
      }
      assert.equal(connection.state, 'error');
      assert.equal(errors.length, 1);
      assert.equal(errors[0].code, code);
      assert.equal(typeof errors[0].detail, 'string');
      assert.match(errors[0].detail, message);
    });
  }

  for (const [name, refreshViewer] of [
    ['is denied', async () => { throw Object.assign(new Error('Denied'), {status: 403}); }],
    ['returns no token', async () => ({token: ''})]
  ]) {
    test(`${transport} still reports credentials when their renewal ${name}`, async t => {
      const {connection, errors} = setup(t, transport, refreshViewer);
      transports[transport](t, {status: 401, close: 4401});
      await connection.connect();
      await flush();
      assert.equal(connection.state, 'reconnecting');
      t.mock.timers.tick(retries[0]);
      await flush();
      assert.equal(errors.length, 1);
      assert.equal(errors[0].code, 'credentials');
    });
  }
}

test('the custom element passes the message and the code on', async t => {
  const elements = new Map();
  const parts = {};
  class Element extends EventTarget {
    isConnected = true;
    attachShadow() {
      return {querySelector: selector => parts[selector] ??= {}};
    }
  }
  mockGlobals(t, {
    window: globalThis,
    HTMLElement: Element,
    customElements: {get: name => elements.get(name), define: (name, type) => elements.set(name, type)}
  });
  transports.webrtc(t, {status: 401});
  registerAvatarElement();
  const avatar = new (elements.get('openspline-avatar'))();
  const errors = [];
  avatar.addEventListener('avatarerror', event => errors.push(event));
  avatar.session = session;
  await flush();
  assert.equal(errors.length, 1);
  assert.equal(errors[0].code, 'credentials');
  assert.match(errors[0].detail, /Request a new viewer link/);
  assert.equal(parts['[role=status]'].textContent, errors[0].detail);
});
