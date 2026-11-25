/* Optional browser UI cues. Speech playback has its own audio path. */
const SFX_CUES = {
  startup: {label: 'Startup', takes: [
    ['startup-full', 'Full boot'], ['startup-boot', 'Short boot'], ['startup-ready', 'Ready']
  ]},
  send: {label: 'Message sent', takes: [['send-click', 'Click']]},
  clear: {label: 'Chat cleared', takes: [['chat-clear-swish', 'Swish']]},
  tool: {label: 'Tool started', takes: [
    ['tool-tick', 'Light tick'], ['tool-chime', 'Tool chime']
  ]},
  reply: {label: 'Reply ready', takes: [
    ['reply-chime', 'Soft chime'], ['reply-alternate', 'Alternate chime'], ['reply-soft', 'Quiet tone']
  ]}
};
const TOOL_CUE_INTERVAL_MS = 350;

class JarvisSoundEffects {
  constructor(getPlaybackScale) {
    this.getPlaybackScale = getPlaybackScale;
    const saved = Utils.storage.get('soundEffectsEnabled');
    this.preference = typeof saved === 'boolean' ? saved : null;
    this.serverDefault = null;
    const volume = Utils.storage.get('soundEffectsVolume', 30);
    this.volume = Number.isFinite(volume) ? Math.min(100, Math.max(0, volume)) : 30;
    this.buffers = new Map();
    this.loading = new Map();
    this.lastToolCueAt = -Infinity;
    this.previewRequest = 0;
    this._bindControls();

    const onGesture = event => {
      if (event.isTrusted && !event.repeat && (!this.bootHandled || this.context?.state !== 'running')
          && (this.enabled || (this.preference === null && this.serverDefault === null))
          && !event.target?.closest?.('#setting-sound-effects, #preview-sound-effect')) {
        void this._unlock().then(() => this._startBoot());
      }
    };
    window.addEventListener('click', onGesture, true);
    window.addEventListener('keydown', onGesture, true);
    document.addEventListener('visibilitychange', () => this.refreshLevel());
  }

  get enabled() {
    return this.preference ?? (this.serverDefault === true);
  }

  setServerDefault(enabled) {
    this.serverDefault = enabled === true;
    if (this.toggle) this.toggle.checked = this.enabled;
    if (this.enabled) void this._startBoot();
    else if (!this.previewing) this._stop();
  }

  _bindControls() {
    const toggle = document.getElementById('setting-sound-effects');
    const volume = document.getElementById('setting-sound-effects-volume');
    const value = document.getElementById('sound-effects-volume-value');
    const samples = document.getElementById('setting-sound-effects-sample');
    const status = document.getElementById('sound-effects-preview-status');
    const preview = document.getElementById('preview-sound-effect');

    if (!toggle || !volume || !value || !samples || !status || !preview) return;

    this.toggle = toggle;
    toggle.checked = this.enabled;
    volume.value = this.volume;
    value.textContent = `${this.volume}%`;
    for (const {label, takes} of Object.values(SFX_CUES)) {
      const group = document.createElement('optgroup');
      group.label = label;
      for (const [file, name] of takes) group.append(new Option(name, file));
      samples.append(group);
    }

    toggle.addEventListener('change', () => {
      this.preference = toggle.checked;
      Utils.storage.set('soundEffectsEnabled', this.preference);
      if (this.preference) void this._unlock().then(() => this._startBoot());
      else {
        this.previewRequest += 1;
        this._stop();
      }
    });
    volume.addEventListener('input', () => {
      this.volume = volume.valueAsNumber;
      value.textContent = `${this.volume}%`;
      Utils.storage.set('soundEffectsVolume', this.volume);
      this.refreshLevel();
    });
    preview.addEventListener('click', async () => {
      const request = ++this.previewRequest;
      this.bootHandled = true;
      status.textContent = '';
      const file = samples.value;
      const unlocked = await this._unlock();
      if (unlocked && this.enabled) this._preload();
      const buffer = unlocked ? await this._load(file) : null;
      if (this.previewRequest !== request) return;
      if (!buffer) status.textContent = 'This sound couldn’t be played.';
      else if (!this._playBuffer(buffer, true)) {
        status.textContent = this.volume === 0 ? 'Turn up the effects volume to preview.'
          : 'Pause microphone capture to preview.';
      }
    });
  }

  async _unlock() {
    const Context = window.AudioContext || window.webkitAudioContext;
    if (!Context) return false;
    try {
      if (!this.context) {
        this.context = new Context();
        this.gain = this.context.createGain();
        this.gain.connect(this.context.destination);
        this.refreshLevel();
      }
      if (this.context.state !== 'running') await this.context.resume();
      return this.context.state === 'running';
    } catch {
      return false;
    }
  }

  _load(file) {
    if (this.buffers.has(file)) return Promise.resolve(this.buffers.get(file));
    if (!this.loading.has(file)) {
      this.loading.set(file, fetch(`/assets/sounds/${file}.mp3`)
        .then(response => {
          if (!response.ok) throw new Error('Sound unavailable');
          return response.arrayBuffer();
        })
        .then(bytes => this.context.decodeAudioData(bytes))
        .then(buffer => {
          this.buffers.set(file, buffer);
          return buffer;
        })
        .catch(() => null)
        .finally(() => this.loading.delete(file)));
    }
    return this.loading.get(file);
  }

  _preload() {
    if (this.preloaded) return;
    this.preloaded = true;
    for (const {takes} of Object.values(SFX_CUES)) {
      for (const [file] of takes) void this._load(file);
    }
  }

  async _startBoot() {
    if (!this.enabled || this.context?.state !== 'running') return;
    this._preload();
    if (this.bootHandled) return;
    this.bootHandled = true;
    if (!this.refreshLevel()) return;
    const [file] = SFX_CUES.startup.takes[0];
    const buffer = await this._load(file);
    if (this.enabled && buffer && !this.source) this._playBuffer(buffer);
  }

  play(cue) {
    if (!this.enabled || this.previewing || this.context?.state !== 'running') return;
    const [file] = SFX_CUES[cue].takes[0];
    const buffer = this.buffers.get(file);
    if (!buffer) return;
    const now = performance.now();
    if (cue === 'tool' && (this.source || now - this.lastToolCueAt < TOOL_CUE_INTERVAL_MS)) return;
    if (this._playBuffer(buffer) && cue === 'tool') this.lastToolCueAt = now;
  }

  refreshLevel() {
    const level = document.hidden ? 0 : this.getPlaybackScale() * this.volume / 100;
    if (this.gain) this.gain.gain.value = level;
    if (!level) this._stop();
    return level;
  }

  _playBuffer(buffer, preview = false) {
    if (this.context.state !== 'running' || !this.refreshLevel()) return false;
    this._stop();
    const source = this.context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gain);
    source.onended = () => {
      if (this.source === source) {
        this.source = null;
        this.previewing = false;
      }
      source.disconnect();
    };
    try {
      source.start();
    } catch {
      source.disconnect();
      return false;
    }
    this.source = source;
    this.previewing = preview;
    return true;
  }

  _stop() {
    if (!this.source) return;
    const source = this.source;
    this.source = null;
    this.previewing = false;
    source.onended = null;
    source.stop();
    source.disconnect();
  }
}

window.JarvisSoundEffects = JarvisSoundEffects;
