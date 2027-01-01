import assert from 'node:assert/strict';
import {once} from 'node:events';
import test from 'node:test';
import {WebSocketServer} from 'ws';
import {AvatarSession, ConnectionError, Openspline} from '../packages/node/dist/index.js';

async function connectedAvatar(t) {
  const server = new WebSocketServer({port: 0, host: '127.0.0.1'});
  await once(server, 'listening');
  const client = new Openspline({url: `http://127.0.0.1:${server.address().port}`, viewerTimeout: 60000});
  client.request = async () => {};
  const avatar = new AvatarSession(client, {id: 'avatar', publisher_token: 'publisher'});
  t.after(async () => {
    await avatar.close();
    for (const socket of server.clients) socket.terminate();
    await new Promise(resolve => server.close(resolve));
  });
  const connection = once(server, 'connection');
  await avatar.connect();
  const [publisher] = await connection;
  return {avatar, publisher, client};
}

function send(avatar, publisher, event) {
  return new Promise(resolve => {
    const unsubscribe = avatar.on(received => {
      if (received.type !== event.type) return;
      unsubscribe();
      resolve();
    });
    publisher.send(JSON.stringify(event));
  });
}

test('viewer wait resolves on readiness and can wait again after viewer disconnect', {timeout: 10000}, async t => {
  const {avatar, publisher} = await connectedAvatar(t);
  const first = avatar.waitForViewer();
  await send(avatar, publisher, {type: 'ready', viewer_ready: true});
  await first;
  assert.equal(avatar.viewerWaiters.size, 0);

  await send(avatar, publisher, {type: 'viewer_disconnected'});
  await assert.rejects(avatar.waitForViewer(1), error =>
    error instanceof ConnectionError && error.message === 'Playback destination did not connect'
  );
  assert.equal(avatar.viewerWaiters.size, 0);

  const pending = [avatar.waitForViewer(), avatar.waitForViewer()];
  await send(avatar, publisher, {type: 'error', code: 'inference', id: 'other-request'});
  assert.equal(avatar.viewerWaiters.size, 2);
  await send(avatar, publisher, {type: 'viewer_ready'});
  await Promise.all(pending);
  await avatar.close();
  await assert.rejects(avatar.waitForViewer(), ConnectionError);
});

test('closing the session rejects stream and file waits before HTTP cleanup finishes', {timeout: 10000}, async t => {
  const {avatar, client} = await connectedAvatar(t);
  let finishDelete;
  const deleting = new Promise(resolve => { finishDelete = resolve; });
  client.request = () => deleting;
  async function* source() {
    assert.fail('The audio source was read before playback was ready');
    yield Buffer.alloc(0);
  }
  const pending = [avatar.stream(source()), avatar.playFile('unread.wav')].map(wait =>
    assert.rejects(wait, error => error instanceof ConnectionError && error.code === 'connection')
  );
  const closing = avatar.close();
  try {
    await Promise.all(pending);
    await assert.rejects(avatar.waitForViewer(), /Session closed/);
    assert.equal(avatar.viewerWaiters.size, 0);
  } finally {
    finishDelete();
    await closing;
  }
});

test('publisher transport loss releases all waits and subsequent calls fail', {timeout: 10000}, async t => {
  const {avatar, publisher} = await connectedAvatar(t);
  const pending = [avatar.waitForViewer(), avatar.waitForViewer()].map(wait =>
    assert.rejects(wait, ConnectionError)
  );
  publisher.terminate();
  await Promise.all(pending);
  await assert.rejects(avatar.waitForViewer(), /Session connection closed/);
  assert.equal(avatar.viewerWaiters.size, 0);
});

test('a terminal publisher error releases readiness waits while the socket is open', {timeout: 10000}, async t => {
  const {avatar, publisher} = await connectedAvatar(t);
  const waiting = assert.rejects(avatar.waitForViewer(), error =>
    error instanceof ConnectionError && error.message === 'Inference stopped'
  );
  await send(avatar, publisher, {type: 'error', code: 'inference', message: 'Inference stopped'});
  await waiting;
  await assert.rejects(avatar.waitForViewer(), /Inference stopped/);
  assert.equal(avatar.viewerWaiters.size, 0);
});
