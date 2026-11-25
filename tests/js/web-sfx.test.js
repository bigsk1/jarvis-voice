const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const client = path.join(__dirname, '../../jarvis-web/client');
const sfxSource = fs.readFileSync(path.join(client, 'js/sfx.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

function setup(initial = {}, missingControls = []) {
  const saved = new Map(Object.entries(initial));
  const events = new Map();
  const controls = new Map();
  const requests = [];
  const sounds = [];
  let now = 0;
  let scale = 1;
  const gain = {gain: {value: 0}, connect() {}};
  const context = {
    state: 'suspended',
    resume() { this.state = 'running'; },
    createGain: () => gain,
    decodeAudioData: async file => file,
    createBufferSource() {
      return {
        connect(output) { assert.equal(output, gain); },
        disconnect() {},
        start() { sounds.push(this); },
        stop() { this.stopped = true; }
      };
    }
  };
  function element() {
    const handlers = new Map();
    return {
      addEventListener: (name, handler) => handlers.set(name, handler),
      fire: name => handlers.get(name)(),
      append() {}
    };
  }
  function control(id) {
    if (missingControls.includes(id)) return null;
    if (!controls.has(id)) controls.set(id, element());
    return controls.get(id);
  }
  const sandbox = {
    window: {
      AudioContext: function () { return context; },
      addEventListener: (name, handler) => events.set(name, handler),
    },
    document: {getElementById: control, createElement: element, addEventListener() {}},
    Utils: {storage: {
      get: (key, fallback) => saved.get(key) ?? fallback,
      set: (key, value) => saved.set(key, value),
    }},
    Option: class {},
    performance: {now: () => now},
    fetch: async url => {
      requests.push(url);
      const file = path.basename(url);
      assert.ok(fs.existsSync(path.join(client, 'assets/sounds', file)), file);
      return {ok: true, arrayBuffer: async () => file};
    },
  };
  vm.runInNewContext(sfxSource, sandbox);
  const effects = new sandbox.window.JarvisSoundEffects(() => scale);
  return {
    effects, sandbox, control, context, gain, requests, sounds, saved,
    tick: elapsed => { now += elapsed; },
    scale: value => { scale = value; effects.refreshLevel(); },
    gesture: (type = 'click', isTrusted = true) => events.get(type)({isTrusted}),
  };
}

test('sound engine starts and accepts the server default with missing settings markup', async () => {
  const controls = [
    'setting-sound-effects', 'setting-sound-effects-volume', 'sound-effects-volume-value',
    'setting-sound-effects-sample', 'sound-effects-preview-status', 'preview-sound-effect'
  ];
  for (const missing of [controls, ...controls.map(id => [id])]) {
    const h = setup({}, missing);
    h.effects.setServerDefault(true);
    h.gesture();
    await flush();
    assert.deepEqual(h.sounds.map(sound => sound.buffer), ['startup-full.mp3'], missing.join(', '));
    h.effects.setServerDefault(false);
    assert.equal(h.sounds[0].stopped, true);
  }
});

test('trusted activation and server bootstrap can arrive in either order', async () => {
  for (const defaultFirst of [true, false]) {
    const h = setup();
    if (defaultFirst) h.effects.setServerDefault(true);
    h.gesture('click', false);
    await flush();
    assert.equal(h.requests.length, 0);
    h.gesture('keydown');
    await flush();
    if (!defaultFirst) {
      assert.equal(h.sounds.length, 0);
      h.effects.setServerDefault(true);
    }
    await flush();
    assert.deepEqual(h.sounds.map(sound => sound.buffer), ['startup-full.mp3']);
    assert.ok(h.requests.includes('/assets/sounds/startup-full.mp3'));
    assert.equal(h.effects.buffers.size, h.requests.length);
    assert.equal(h.requests.length, new Set(h.requests).size);
    h.gesture();
    h.effects.setServerDefault(true);
    await flush();
    assert.equal(h.sounds.length, 1);
  }
});

test('send and clear use their own cues', async () => {
  const h = setup({soundEffectsEnabled: true});
  h.gesture();
  await flush();
  h.effects.play('send');
  h.effects.play('clear');
  assert.deepEqual(h.sounds.map(sound => sound.buffer),
    ['startup-full.mp3', 'send-click.mp3', 'chat-clear-swish.mp3']);
});

test('browser off overrides the server while deliberate preview stays available', async () => {
  const h = setup({soundEffectsEnabled: false, soundEffectsVolume: 20});
  h.effects.setServerDefault(true);
  h.gesture();
  await flush();
  assert.equal(h.control('setting-sound-effects').checked, false);
  assert.equal(h.requests.length, 0);
  h.control('setting-sound-effects-sample').value = 'reply-soft';
  await h.control('preview-sound-effect').fire('click');
  assert.equal(h.gain.gain.value, 0.2);
  assert.deepEqual(h.sounds.map(sound => sound.buffer), ['reply-soft.mp3']);
  h.effects.play('reply');
  assert.equal(h.sounds.length, 1);
  const slider = h.control('setting-sound-effects-volume');
  slider.valueAsNumber = 55;
  slider.fire('input');
  assert.equal(h.saved.get('soundEffectsVolume'), 55);
  assert.equal(h.gain.gain.value, 0.55);
});

test('tool bursts are throttled and microphone capture cancels active cues and previews', async () => {
  const h = setup({soundEffectsEnabled: true});
  h.gesture();
  await flush();
  h.sounds.at(-1).onended();
  h.effects.play('tool');
  h.sounds.at(-1).onended();
  h.tick(349);
  h.effects.play('tool');
  assert.equal(h.sounds.length, 2);
  h.tick(1);
  h.effects.play('tool');
  assert.deepEqual(h.sounds.map(sound => sound.buffer), ['startup-full.mp3', 'tool-tick.mp3', 'tool-tick.mp3']);
  h.scale(0.25);
  assert.equal(h.gain.gain.value, 0.075);
  h.scale(0);
  assert.equal(h.sounds.at(-1).stopped, true);
  h.effects.play('send');
  h.control('setting-sound-effects-sample').value = 'reply-soft';
  await h.control('preview-sound-effect').fire('click');
  assert.equal(h.sounds.length, 3);
  assert.match(h.control('sound-effects-preview-status').textContent, /microphone/);
  h.scale(1);
  assert.equal(h.sounds.length, 3, 'No muted cues are replayed');
});

test('Talk ducks speech with the mic off and mutes before barge-in can arm', () => {
  const h = setup();
  const talkSource = fs.readFileSync(path.join(client, 'js/talk.js'), 'utf8');
  const Talk = vm.runInContext(talkSource + '\nTalkController;', h.sandbox);
  const talk = Object.create(Talk.prototype);
  const steps = [];
  talk.app = {sfx: {refreshLevel: () => steps.push(talk.soundEffectsScale)}};
  talk._render = () => {};
  const track = {set enabled(value) { steps.push(value); }};
  talk.session = {phase: 'speaking', stream: {getAudioTracks: () => [track]}};
  assert.equal(talk.soundEffectsScale, 0.25);
  talk.session.capture = {arm: () => steps.push('armed')};
  talk._armBarge(talk.session, {});
  assert.deepEqual(steps, [0, 'armed', true]);
  talk.session.phase = 'interrupting';
  assert.equal(talk.soundEffectsScale, 0);
});
