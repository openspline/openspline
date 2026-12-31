import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {once} from 'node:events';
import {WebSocketServer} from 'ws';
import {AvatarSession, ConnectionError, Openspline} from '../packages/node/dist/index.js';

async function publisher(t) {
  const server = createServer();
  const wss = new WebSocketServer({server});
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const client = new Openspline({url:`http://127.0.0.1:${server.address().port}`,viewerTimeout:10000});
  client.request = async () => {};
  const avatar = new AvatarSession(client,{id:'synthetic',publisher_token:'test'});
  const connection = once(wss, 'connection');
  await avatar.connect();
  const [ws] = await connection;
  t.after(async () => {
    await avatar.close();
    for (const socket of wss.clients) socket.terminate();
    await new Promise(resolve => wss.close(resolve));
    await new Promise(resolve => server.close(resolve));
  });
  return {avatar,ws,client};
}

test('viewer waits resolve concurrently, time out and reset on disconnect', {timeout:3000}, async t => {
  const {avatar,ws} = await publisher(t);
  await assert.rejects(avatar.waitForViewer(10), /Playback destination did not connect/);
  const waiting = [avatar.waitForViewer(),avatar.waitForViewer()];
  ws.send(JSON.stringify({type:'viewer_ready'}));
  await Promise.all(waiting);
  await avatar.waitForViewer(10);
  let stop;
  const disconnected = new Promise(resolve => {stop=avatar.on(event => {
    if(event.type==='viewer_disconnected'){stop();resolve();}
  });});
  ws.send(JSON.stringify({type:'viewer_disconnected'}));
  await disconnected;
  await assert.rejects(avatar.waitForViewer(10), /Playback destination did not connect/);
});

for (const terminal of ['close','publisher loss']) {
  test(`${terminal} promptly releases concurrent waits and rejects later waits`, {timeout:3000}, async t => {
    const {avatar,ws} = await publisher(t);
    const waiting = [avatar.waitForViewer(),avatar.waitForViewer()];
    const rejected = Promise.all(waiting.map(p => assert.rejects(p,ConnectionError)));
    if(terminal==='close') await avatar.close();
    else ws.terminate();
    await rejected;
    await assert.rejects(avatar.waitForViewer(),ConnectionError);
  });
}

test('ready session rejects wait after explicit close', {timeout:3000}, async t => {
  const {avatar,ws} = await publisher(t);
  const ready = avatar.waitForViewer();
  ws.send(JSON.stringify({type:'viewer_ready'}));
  await ready;
  await avatar.close();
  await assert.rejects(avatar.waitForViewer(),ConnectionError);
});

test('close releases waits before HTTP cleanup finishes', {timeout:3000}, async t => {
  const {avatar,client} = await publisher(t);
  let finish;
  client.request = () => new Promise(resolve => {finish=resolve;});
  const rejected = assert.rejects(avatar.waitForViewer(),ConnectionError);
  const closing = avatar.close();
  try {
    await rejected;
    await assert.rejects(avatar.waitForViewer(),ConnectionError);
  } finally {
    finish();
    await closing;
  }
});

test('invalid publisher message releases pending waits', {timeout:3000}, async t => {
  const {avatar,ws} = await publisher(t);
  const rejected = assert.rejects(avatar.waitForViewer(),ConnectionError);
  ws.send('not JSON');
  await rejected;
  await assert.rejects(avatar.waitForViewer(),ConnectionError);
});
