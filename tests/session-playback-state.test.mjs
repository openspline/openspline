import assert from 'node:assert/strict';
import {after, test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act} from 'react';

const {window} = new JSDOM();
globalThis.window = window;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
for (const name of ['document', 'customElements', 'HTMLElement', 'EventTarget', 'Event', 'CustomEvent', 'AbortController']) {
  globalThis[name] = window[name];
}
after(() => window.close());

const {createRoot} = await import('react-dom/client');
const {AvatarConnection} = await import('../packages/browser/dist/index.js');
const {registerAvatarElement} = await import('../packages/browser/dist/element.js');
const {Avatar} = await import('../packages/react/dist/index.js');
registerAvatarElement();

const session = id => ({id, url: 'https://example.test', token: 'viewer'});
const update = callback => act(async () => { callback(); });

function mockConnections(t) {
  const connections = new Map();
  t.mock.method(AvatarConnection.prototype, 'connect', async function () {
    const pending = Promise.withResolvers();
    const connection = {
      pending,
      plays: [],
      closed: false,
      status: state => {
        this.state = state;
        this.dispatchEvent(new CustomEvent('statechange', {detail: state}));
      },
      block: () => this.dispatchEvent(new Event('autoplayblocked')),
      error: message => this.dispatchEvent(Object.assign(new CustomEvent('error', {detail: message}), {code: 'playback'}))
    };
    connections.set(this.session.id, connection);
    try {
      await pending.promise;
      connection.status('ready');
    } catch (error) {
      connection.status('error');
      connection.error(error.message);
      throw error;
    }
  });
  t.mock.method(AvatarConnection.prototype, 'play', function () {
    const pending = Promise.withResolvers();
    connections.get(this.session.id).plays.push(pending);
    return pending.promise;
  });
  t.mock.method(AvatarConnection.prototype, 'close', function () {
    const connection = connections.get(this.session.id);
    connection.closed = true;
    connection.status('disconnected');
  });
  return connections;
}

function mount(t, kind) {
  const host = document.body.appendChild(document.createElement('div'));
  const states = [];
  const errors = [];
  const onStateChange = value => states.push(value);
  const onError = (message, code) => errors.push([message, code]);
  let ui, show, teardown;
  if (kind === 'custom element') {
    const avatar = host.appendChild(document.createElement('openspline-avatar'));
    avatar.addEventListener('statechange', event => onStateChange(event.detail));
    avatar.addEventListener('avatarerror', event => onError(event.detail, event.code));
    ui = avatar.shadowRoot;
    show = id => { avatar.session = session(id); };
    teardown = () => avatar.remove();
  } else {
    const root = createRoot(host);
    ui = host;
    show = id => root.render(React.createElement(Avatar, {session: session(id), onStateChange, onError}));
    teardown = () => root.unmount();
  }
  let removed = false;
  async function remove() {
    if (removed) return;
    removed = true;
    await update(teardown);
  }
  t.after(async () => {
    await remove();
    host.remove();
  });
  return {
    show: id => update(() => show(id)),
    remove,
    status: () => ui.querySelector('[role="status"]')?.textContent,
    button: () => ui.querySelector('button:not([hidden])'),
    states,
    errors
  };
}

for (const kind of ['custom element', 'React player']) {
  test(`${kind} clears old playback controls and ignores late results on session switches`, async t => {
    const connections = mockConnections(t);
    const player = mount(t, kind);
    await player.show('old');
    const previous = connections.get('old');
    await update(() => {
      previous.error('Previous session error');
      previous.block();
    });
    assert.equal(player.status(), 'Previous session error');
    assert.ok(player.button());
    assert.deepEqual(player.errors, [['Previous session error', 'playback']]);
    await update(() => {
      player.button().click();
      player.button().click();
    });
    assert.equal(previous.plays.length, 2);

    await player.show('new');
    assert.equal(previous.closed, true);
    assert.equal(player.status(), 'connecting');
    assert.equal(player.button(), null);
    assert.ok(!player.states.includes('disconnected'));

    const current = connections.get('new');
    await update(() => current.pending.resolve());
    assert.equal(player.status(), 'ready');

    await update(() => {
      previous.block();
      previous.pending.reject(new Error('Late connection error'));
    });
    assert.equal(player.status(), 'ready');
    assert.equal(player.button(), null);
    assert.deepEqual(player.errors, [['Previous session error', 'playback']]);

    await update(() => current.block());
    assert.ok(player.button());
    await update(() => {
      previous.plays[0].resolve();
      previous.plays[1].reject(new Error('Late playback error'));
    });
    assert.ok(player.button());
    assert.equal(player.status(), 'ready');
    await update(() => player.button().click());
    await update(() => current.plays[0].resolve());
    assert.equal(player.button(), null);
  });

  test(`${kind} ignores pending connect and playback results after removal`, async t => {
    const connections = mockConnections(t);
    const player = mount(t, kind);
    await player.show('removed');
    const previous = connections.get('removed');
    await update(() => previous.block());
    await update(() => player.button().click());

    const states = [...player.states];
    await player.remove();
    assert.equal(previous.closed, true);
    await update(() => {
      previous.pending.resolve();
      previous.plays[0].reject(new Error('Playback settled after removal'));
      previous.error('Connection error after removal');
      previous.block();
    });
    assert.deepEqual(player.states, states);
    assert.deepEqual(player.errors, []);
    assert.equal(player.button(), null);
    if (kind === 'custom element') assert.equal(player.status(), 'Ready to connect');
  });
}
