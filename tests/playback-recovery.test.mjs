import assert from 'node:assert/strict';
import test from 'node:test';
import {AvatarConnection} from '../packages/browser/dist/index.js';

const session = {id: 'avatar', url: 'https://example.test', token: 'viewer'};
const flush = () => new Promise(resolve => setImmediate(resolve));

function setup(t, descriptor = session, refreshViewer) {
  t.mock.timers.enable({apis: ['setTimeout']});
  const video = {
    srcObject: null,
    paused: true,
    muted: false,
    async play() { this.paused = false; }
  };
  const connection = new AvatarConnection(descriptor, video, refreshViewer);
  const states = [];
  const errors = [];
  connection.addEventListener('statechange', e => states.push(e.detail));
  connection.addEventListener('error', e => errors.push(e.detail));
  t.after(() => connection.close());
  return {connection, video, states, errors};
}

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

function mockSockets(t) {
  const sockets = [];
  const contexts = [];
  const images = [];
  const makeTrack = () => ({stopped: false, stop() { this.stopped = true; }});
  class Socket {
    static OPEN = 1;
    readyState = 0;
    sent = [];
    constructor(url) { this.url = url; sockets.push(this); }
    open() { this.readyState = Socket.OPEN; this.onopen?.(); }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    message(body) { this.onmessage?.({data: JSON.stringify(body)}); }
    disconnect(code) { this.readyState = 3; this.onclose?.({code}); }
    close() { this.disconnect(1000); }
  }
  class AudioContext {
    state = 'running';
    destination = {};
    currentTime = 0;
    sources = [];
    constructor() { contexts.push(this); }
    async resume() {}
    async close() { this.state = 'closed'; }
    createBuffer(_channels, size, rate) {
      return {duration: size / rate, getChannelData: () => new Float32Array(size)};
    }
    createBufferSource() {
      const source = {
        stopped: false,
        connect() {},
        disconnect() {},
        start() {},
        stop() { this.stopped = true; }
      };
      this.sources.push(source);
      return source;
    }
  }
  mockGlobals(t, {
    WebSocket: Socket,
    AudioContext,
    document: {
      createElement() {
        const track = makeTrack();
        return {
          captureStream: () => ({getTracks: () => [track]}),
          getContext: () => ({drawImage() {}})
        };
      }
    },
    async createImageBitmap() {
      const image = {closed: false, close() { this.closed = true; }};
      images.push(image);
      return image;
    }
  });
  t.mock.method(globalThis, 'fetch', async () => new Response('portrait'));
  return {sockets, contexts, images};
}

async function readySocket(socket, epoch) {
  socket.open();
  socket.message({type: 'connected', epoch, heartbeat: true});
  await flush();
  assert.deepEqual(socket.sent.at(-1), {type: 'ready'});
  socket.message({type: 'playback_ready', epoch});
  await flush();
}

test('WebSocket recovers the same session and discards old audio and frames', async t => {
  const {connection, states, video} = setup(t, {...session, transport: 'websocket'});
  const {sockets, contexts, images} = mockSockets(t);
  await connection.connect();
  await readySocket(sockets[0], 0);
  const [oldTrack] = video.srcObject.getTracks();
  const media = {type: 'media', audio: btoa('\x00\x00'), image: btoa('frame'), samples: 1};
  sockets[0].message({...media, epoch: 0});
  await flush();
  assert.equal(contexts[0].sources.length, 1);

  sockets[0].disconnect(1006);
  assert.equal(connection.state, 'reconnecting');
  assert.equal(contexts[0].state, 'closed');
  assert.equal(contexts[0].sources[0].stopped, true);
  assert.equal(images[1].closed, true);
  assert.equal(oldTrack.stopped, true);
  assert.equal(video.srcObject, null);
  t.mock.timers.tick(499);
  assert.equal(sockets.length, 1);
  t.mock.timers.tick(1);
  await flush();

  assert.equal(sockets[1].url.href, sockets[0].url.href);
  await readySocket(sockets[1], 1);
  assert.deepEqual(sockets[1].sent[0], {token: 'viewer'});
  sockets[1].message({...media, epoch: 0});
  sockets[1].message({...media, epoch: 1});
  await flush();
  assert.equal(contexts[1].sources.length, 1);
  contexts[1].currentTime = 0.2;
  connection.socketPlayback.tick();
  assert.equal(images.at(-1).closed, true);
  assert.deepEqual(sockets[1].sent.at(-1), {type: 'played', samples: 1, epoch: 1});
  assert.deepEqual(states, ['connecting', 'ready', 'reconnecting', 'ready']);
});

test('WebSocket retries temporary refresh failures and reports a closed session', async t => {
  const refreshes = [];
  const {connection, errors} = setup(t, {...session, transport: 'websocket'}, async descriptor => {
    refreshes.push(descriptor.id);
    if (refreshes.length === 1) throw new TypeError('Network unavailable');
    if (refreshes.length === 2) throw Object.assign(new Error('Service unavailable'), {status: 503});
    return {token: 'renewed'};
  });
  const {sockets} = mockSockets(t);
  await connection.connect();
  sockets[0].open();
  sockets[0].disconnect(4401);
  for (const delay of [500, 1000]) {
    t.mock.timers.tick(delay);
    await flush();
    assert.equal(connection.state, 'reconnecting');
    assert.equal(sockets.length, 1);
    assert.deepEqual(errors, []);
  }
  t.mock.timers.tick(2000);
  await flush();
  await readySocket(sockets[1], 1);
  assert.deepEqual(refreshes, [session.id, session.id, session.id]);
  assert.deepEqual(sockets[1].sent[0], {token: 'renewed'});

  sockets[1].disconnect(4404);
  t.mock.timers.tick(60000);
  assert.equal(connection.state, 'error');
  assert.match(errors[0], /Start a new session/);
  assert.equal(sockets.length, 2);
});

for (const status of [401, 403, 404]) {
  test(`viewer refresh stops on HTTP ${status}`, async t => {
    let refreshes = 0;
    const {connection, errors} = setup(t, {...session, expires_at: 1}, async () => {
      refreshes++;
      throw Object.assign(new Error('Refresh rejected'), {status});
    });
    const fetch = t.mock.method(globalThis, 'fetch');
    const message = status === 404 ? /Start a new session/ : /Request a new viewer link/;
    await assert.rejects(connection.connect(), message);
    t.mock.timers.tick(60000);
    assert.equal(connection.state, 'error');
    assert.equal(refreshes, 1);
    assert.match(errors[0], message);
    assert.equal(fetch.mock.callCount(), 0);
  });
}

test('invalid refreshed credentials stop recovery immediately', async t => {
  const {connection, errors} = setup(t, {...session, expires_at: 1}, async () => ({token: ' '}));
  const fetch = t.mock.method(globalThis, 'fetch');
  await assert.rejects(connection.connect(), /refreshed viewer credentials are invalid/);
  t.mock.timers.tick(60000);
  assert.equal(connection.state, 'error');
  assert.equal(errors.length, 1);
  assert.equal(fetch.mock.callCount(), 0);
});

test('WebRTC replaces a failed peer and ignores a short disconnected state', async t => {
  const {connection, states} = setup(t);
  const peers = [];
  class Channel {
    readyState = 'connecting';
    sent = [];
    send(raw) { this.sent.push(JSON.parse(raw)); }
    open() { this.readyState = 'open'; this.onopen(); }
  }
  class Peer {
    iceGatheringState = 'complete';
    connectionState = 'new';
    constructor() { peers.push(this); }
    addTransceiver() {}
    createDataChannel() { return this.channel = new Channel(); }
    async createOffer() { return {type: 'offer'}; }
    async setLocalDescription(description) { this.localDescription = description; }
    async setRemoteDescription() {}
    transition(state) { this.connectionState = state; this.onconnectionstatechange?.(); }
    close() { this.transition('closed'); }
  }
  class MediaStream {
    tracks = [];
    addTrack(track) { this.tracks.push(track); }
    getTracks() { return this.tracks; }
  }
  mockGlobals(t, {RTCPeerConnection: Peer, MediaStream});
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({}));

  await connection.connect();
  peers[0].channel.open();
  const track = {stopped: false, stop() { this.stopped = true; }};
  peers[0].ontrack({track});
  peers[0].transition('disconnected');
  t.mock.timers.tick(1000);
  peers[0].transition('connected');
  t.mock.timers.tick(2000);
  assert.equal(connection.state, 'ready');
  assert.equal(peers.length, 1);

  peers[0].transition('failed');
  assert.equal(track.stopped, true);
  assert.equal(peers[0].connectionState, 'closed');
  t.mock.timers.tick(500);
  await flush();
  peers[1].channel.open();
  assert.deepEqual(states, ['connecting', 'ready', 'reconnecting', 'ready']);
  const urls = fetch.mock.calls.map(call => call.arguments[0]);
  assert.deepEqual(urls.slice(2), urls.slice(0, 2));
});

test('expired credentials without a refresh handler stop before making a request', async t => {
  const {connection, errors} = setup(t, {...session, expires_at: 1});
  const fetch = t.mock.method(globalThis, 'fetch');
  await assert.rejects(connection.connect(), /Request a new viewer link/);
  assert.equal(connection.state, 'error');
  assert.equal(errors.length, 1);
  assert.equal(fetch.mock.callCount(), 0);
});

test('retries back off, stop after the budget, and can be cancelled by closing', async t => {
  const {connection, errors} = setup(t);
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(null, {status: 503}));
  await connection.connect();
  for (const [index, delay] of [500, 1000, 2000, 4000, 8000, 8000, 8000, 8000].entries()) {
    t.mock.timers.tick(delay - 1);
    assert.equal(fetch.mock.callCount(), index + 1);
    t.mock.timers.tick(1);
    await flush();
  }
  assert.equal(connection.state, 'error');
  assert.match(errors[0], /Could not reconnect/);
  assert.equal(fetch.mock.callCount(), 9);
  await connection.connect();
  connection.close();
  t.mock.timers.tick(60000);
  assert.equal(fetch.mock.callCount(), 10);
  assert.equal(connection.state, 'disconnected');
});
