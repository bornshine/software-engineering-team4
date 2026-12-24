/* global window */
(function (global) {
  'use strict';

  const SPEC = global.SIEGE_SPEC;
  const { GAME_PHASE } = SPEC;

  /**
   * Upgraded Procedural Medieval Action Soundscape ("木铁纸弓火")
   * - Zero external files (100% offline local HTML)
   * - Crisp Katana-ZERO style combat audio: blade slash, enemy glint shing,
   *   metallic deflect/arrow-return ring, tower-shield clang, wood splinter,
   *   torch whoosh/crackle, ally sword clashes, commander recall whistle,
   *   and adaptive 3-act medieval war-drum + bowed-string BGM!
   */
  function createSiegeAudio() {
    let ctx = null;
    let masterGain = null;
    let bgmBus = null;
    let sfxBus = null;
    let noiseBuffer = null;
    let droneGain = null;
    let droneFilter = null;
    let torchNoiseGain = null;

    let muted = false;
    let unlocked = false;
    let drumAccum = 0;
    let beatStep = 0;
    let wheelAccum = 0;

    function ensureContext() {
      if (ctx) {
        if (ctx.state === 'suspended') ctx.resume().catch(() => {});
        return true;
      }
      const AC = global.AudioContext || global.webkitAudioContext;
      if (!AC) return false;
      try {
        ctx = new AC();
        masterGain = ctx.createGain();
        masterGain.gain.value = muted ? 0.0001 : 0.85;
        masterGain.connect(ctx.destination);

        bgmBus = ctx.createGain();
        bgmBus.gain.value = 0.85;
        bgmBus.connect(masterGain);

        sfxBus = ctx.createGain();
        sfxBus.gain.value = 1.0;
        sfxBus.connect(masterGain);

        const sr = ctx.sampleRate;
        noiseBuffer = ctx.createBuffer(1, sr * 2, sr);
        const ch = noiseBuffer.getChannelData(0);
        for (let i = 0; i < ch.length; i++) ch[i] = Math.random() * 2 - 1;

        setupAmbientLayers();
        unlocked = true;
        return true;
      } catch (e) {
        return false;
      }
    }

    function setupAmbientLayers() {
      // 1. Subtle torch fire crackle/rush ambient (audible when torchLit == true!)
      const fireSrc = ctx.createBufferSource();
      fireSrc.buffer = noiseBuffer;
      fireSrc.loop = true;
      const fireFilter = ctx.createBiquadFilter();
      fireFilter.type = 'bandpass';
      fireFilter.frequency.value = 520;
      fireFilter.Q.value = 1.1;
      torchNoiseGain = ctx.createGain();
      torchNoiseGain.gain.value = 0.0001;
      fireSrc.connect(fireFilter);
      fireFilter.connect(torchNoiseGain);
      torchNoiseGain.connect(bgmBus);
      fireSrc.start();

      // 2. Medieval bowed low string drone (D-minor fifths: D2 + A2 + F3)
      droneFilter = ctx.createBiquadFilter();
      droneFilter.type = 'lowpass';
      droneFilter.frequency.value = 420;
      droneFilter.Q.value = 2.2;

      droneGain = ctx.createGain();
      droneGain.gain.value = 0.0001;

      const osc1 = ctx.createOscillator();
      osc1.type = 'sawtooth';
      osc1.frequency.value = 73.42;
      const osc2 = ctx.createOscillator();
      osc2.type = 'triangle';
      osc2.frequency.value = 110.0;
      const osc3 = ctx.createOscillator();
      osc3.type = 'sawtooth';
      osc3.frequency.value = 174.61;
      const g3 = ctx.createGain();
      g3.gain.value = 0.26;

      osc1.connect(droneFilter);
      osc2.connect(droneFilter);
      osc3.connect(g3);
      g3.connect(droneFilter);
      droneFilter.connect(droneGain);
      droneGain.connect(bgmBus);
      osc1.start();
      osc2.start();
      osc3.start();
    }

    function playWarDrum(accent, pitchScale) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      const hz = (accent ? 88 : 66) * (pitchScale || 1);
      o.type = 'sine';
      o.frequency.setValueAtTime(hz * 1.5, now);
      o.frequency.exponentialRampToValueAtTime(hz * 0.65, now + 0.16);
      g.gain.setValueAtTime(0.001, now);
      g.gain.linearRampToValueAtTime(accent ? 0.3 : 0.18, now + 0.007);
      g.gain.exponentialRampToValueAtTime(0.0008, now + (accent ? 0.3 : 0.2));
      o.connect(g);
      g.connect(bgmBus);
      o.start(now);
      o.stop(now + 0.34);
    }

    function playSlashWhoosh() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const n = ctx.createBufferSource();
      n.buffer = noiseBuffer;
      const f = ctx.createBiquadFilter();
      f.type = 'bandpass';
      f.frequency.setValueAtTime(2400, now);
      f.frequency.exponentialRampToValueAtTime(520, now + 0.12);
      f.Q.value = 1.6;
      const g = ctx.createGain();
      g.gain.setValueAtTime(0.001, now);
      g.gain.linearRampToValueAtTime(0.28, now + 0.015);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.14);
      n.connect(f);
      f.connect(g);
      g.connect(sfxBus);
      n.start(now);
      n.stop(now + 0.16);
    }

    // Crisp metallic blade glint cue ("叮!" — tells player enemy strike is parryable with ZERO text popup!)
    function playEnemyGlint() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      [1580, 2460].forEach((hz, idx) => {
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = 'triangle';
        o.frequency.setValueAtTime(hz, now);
        o.frequency.exponentialRampToValueAtTime(hz * 1.06, now + 0.14);
        g.gain.setValueAtTime(0.001, now);
        g.gain.linearRampToValueAtTime(idx === 0 ? 0.17 : 0.09, now + 0.008);
        g.gain.exponentialRampToValueAtTime(0.0008, now + 0.18);
        o.connect(g);
        g.connect(sfxBus);
        o.start(now);
        o.stop(now + 0.2);
      });
    }

    // Katana-ZERO style resonant steel deflect / arrow-return chime!
    function playDeflectClang(isArrow) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      // 1-beat BGM dip for pure impact weight
      if (bgmBus) {
        bgmBus.gain.cancelScheduledValues(now);
        bgmBus.gain.setValueAtTime(0.85, now);
        bgmBus.gain.linearRampToValueAtTime(0.18, now + 0.012);
        bgmBus.gain.linearRampToValueAtTime(0.85, now + 0.28);
      }
      const freqs = isArrow ? [1180, 1890, 2940, 4100] : [920, 1480, 2320, 3260];
      freqs.forEach((hz, i) => {
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = i % 2 === 0 ? 'triangle' : 'sawtooth';
        o.frequency.setValueAtTime(hz, now);
        o.frequency.exponentialRampToValueAtTime(hz * 0.94, now + 0.42);
        g.gain.setValueAtTime(0.001, now);
        g.gain.linearRampToValueAtTime(0.24 / (i + 1), now + 0.004);
        g.gain.exponentialRampToValueAtTime(0.0006, now + 0.44 - i * 0.05);
        o.connect(g);
        g.connect(sfxBus);
        o.start(now);
        o.stop(now + 0.48);
      });
      // Sub punch
      const sub = ctx.createOscillator();
      const sg = ctx.createGain();
      sub.type = 'sine';
      sub.frequency.setValueAtTime(140, now);
      sub.frequency.exponentialRampToValueAtTime(42, now + 0.14);
      sg.gain.setValueAtTime(0.42, now);
      sg.gain.exponentialRampToValueAtTime(0.001, now + 0.16);
      sub.connect(sg);
      sg.connect(sfxBus);
      sub.start(now);
      sub.stop(now + 0.18);
    }

    function playShieldClang() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      [420, 680, 1090].forEach((hz, i) => {
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = 'square';
        const f = ctx.createBiquadFilter();
        f.type = 'bandpass';
        f.frequency.value = hz;
        f.Q.value = 3;
        o.frequency.value = hz;
        g.gain.setValueAtTime(0.16 / (i + 1), now);
        g.gain.exponentialRampToValueAtTime(0.001, now + 0.18);
        o.connect(f);
        f.connect(g);
        g.connect(sfxBus);
        o.start(now);
        o.stop(now + 0.2);
      });
    }

    function playKillImpact() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = 'sine';
      o.frequency.setValueAtTime(160, now);
      o.frequency.exponentialRampToValueAtTime(45, now + 0.11);
      g.gain.setValueAtTime(0.36, now);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.13);
      o.connect(g);
      g.connect(sfxBus);
      o.start(now);
      o.stop(now + 0.15);

      const n = ctx.createBufferSource();
      n.buffer = noiseBuffer;
      const f = ctx.createBiquadFilter();
      f.type = 'highpass';
      f.frequency.value = 1400;
      const ng = ctx.createGain();
      ng.gain.setValueAtTime(0.24, now);
      ng.gain.exponentialRampToValueAtTime(0.001, now + 0.12);
      n.connect(f);
      f.connect(ng);
      ng.connect(sfxBus);
      n.start(now);
      n.stop(now + 0.14);
    }

    function playWoodSplinter(heavy) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const n = ctx.createBufferSource();
      n.buffer = noiseBuffer;
      const f = ctx.createBiquadFilter();
      f.type = 'bandpass';
      f.frequency.value = heavy ? 420 : 760;
      f.Q.value = 1.6;
      const g = ctx.createGain();
      g.gain.setValueAtTime(heavy ? 0.42 : 0.25, now);
      g.gain.exponentialRampToValueAtTime(0.001, now + (heavy ? 0.24 : 0.15));
      n.connect(f);
      f.connect(g);
      g.connect(sfxBus);
      n.start(now);
      n.stop(now + 0.26);
    }

    function playTorchToggle(lit) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const n = ctx.createBufferSource();
      n.buffer = noiseBuffer;
      const f = ctx.createBiquadFilter();
      f.type = 'bandpass';
      f.frequency.setValueAtTime(lit ? 260 : 1200, now);
      f.frequency.exponentialRampToValueAtTime(lit ? 1100 : 220, now + 0.22);
      f.Q.value = 1.2;
      const g = ctx.createGain();
      g.gain.setValueAtTime(0.001, now);
      g.gain.linearRampToValueAtTime(0.32, now + 0.03);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.24);
      n.connect(f);
      f.connect(g);
      g.connect(sfxBus);
      n.start(now);
      n.stop(now + 0.26);
    }

    function playBowTwang(isDraw) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = 'sawtooth';
      const f = ctx.createBiquadFilter();
      f.type = 'bandpass';
      f.frequency.value = isDraw ? 780 : 1450;
      f.Q.value = 3.5;
      o.frequency.setValueAtTime(isDraw ? 190 : 320, now);
      o.frequency.exponentialRampToValueAtTime(isDraw ? 260 : 140, now + 0.12);
      g.gain.setValueAtTime(isDraw ? 0.11 : 0.2, now);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.14);
      o.connect(f);
      f.connect(g);
      g.connect(sfxBus);
      o.start(now);
      o.stop(now + 0.16);
    }

    function playWhistleRecall() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = 'sine';
      o.frequency.setValueAtTime(980, now);
      o.frequency.linearRampToValueAtTime(1320, now + 0.09);
      o.frequency.linearRampToValueAtTime(1120, now + 0.22);
      g.gain.setValueAtTime(0.001, now);
      g.gain.linearRampToValueAtTime(0.16, now + 0.02);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.26);
      o.connect(g);
      g.connect(sfxBus);
      o.start(now);
      o.stop(now + 0.28);
    }

    function playWarHorn() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const o = ctx.createOscillator();
      const f = ctx.createBiquadFilter();
      const g = ctx.createGain();
      o.type = 'sawtooth';
      o.frequency.setValueAtTime(146.8, now);
      o.frequency.linearRampToValueAtTime(138.6, now + 0.45);
      f.type = 'lowpass';
      f.frequency.value = 460;
      g.gain.setValueAtTime(0.001, now);
      g.gain.linearRampToValueAtTime(0.14, now + 0.08);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.52);
      o.connect(f);
      f.connect(g);
      g.connect(sfxBus);
      o.start(now);
      o.stop(now + 0.55);
    }

    function playSaboteurBoom() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const sub = ctx.createOscillator();
      const sg = ctx.createGain();
      sub.type = 'sine';
      sub.frequency.setValueAtTime(130, now);
      sub.frequency.exponentialRampToValueAtTime(28, now + 0.34);
      sg.gain.setValueAtTime(0.58, now);
      sg.gain.exponentialRampToValueAtTime(0.001, now + 0.38);
      sub.connect(sg);
      sg.connect(sfxBus);
      sub.start(now);
      sub.stop(now + 0.4);
      playWoodSplinter(true);
      playTorchToggle(true);
    }

    function playFormationOrder(formation) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      // Thronefall-style crisp tactile wooden/iron drill signal distinct per formation!
      const notes =
        formation === 'SNAKE'
          ? [330, 440, 587.3] // Ascending spear-charge triad (E4 -> A4 -> D5)
          : formation === 'CIRCLE'
            ? [293.7, 220] // Firm heavy shield-lock drop (D4 -> A3)
            : [261.6, 329.6]; // Steady marching escort double-tap (C4 -> E4)

      notes.forEach((hz, idx) => {
        const t0 = now + idx * 0.055;
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = formation === 'CIRCLE' ? 'triangle' : 'sawtooth';
        const f = ctx.createBiquadFilter();
        f.type = 'lowpass';
        f.frequency.value = formation === 'SNAKE' ? 1850 : 950;
        o.frequency.setValueAtTime(hz, t0);
        g.gain.setValueAtTime(0.001, t0);
        g.gain.linearRampToValueAtTime(0.15, t0 + 0.01);
        g.gain.exponentialRampToValueAtTime(0.0008, t0 + 0.16);
        o.connect(f);
        f.connect(g);
        g.connect(sfxBus);
        o.start(t0);
        o.stop(t0 + 0.18);
      });
      if (formation === 'CIRCLE') {
        playShieldClang();
      } else {
        playWoodSplinter(false);
      }
    }

    function playEnemyAlert() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      // Sharp low-to-high tense plucked string + woodblock "!" alarm chime
      [440, 622.25].forEach((hz, idx) => {
        const t0 = now + idx * 0.045;
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = 'triangle';
        o.frequency.setValueAtTime(hz, t0);
        o.frequency.exponentialRampToValueAtTime(hz * 1.03, t0 + 0.14);
        g.gain.setValueAtTime(0.001, t0);
        g.gain.linearRampToValueAtTime(idx === 0 ? 0.14 : 0.19, t0 + 0.006);
        g.gain.exponentialRampToValueAtTime(0.0008, t0 + 0.22);
        o.connect(g);
        g.connect(sfxBus);
        o.start(t0);
        o.stop(t0 + 0.24);
      });
    }

    function playStealthSlice() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      // Hushed razor-sharp dark-stealth backstab slice (distinct from loud combat kill!)
      const n = ctx.createBufferSource();
      n.buffer = noiseBuffer;
      const f = ctx.createBiquadFilter();
      f.type = 'highpass';
      f.frequency.setValueAtTime(2800, now);
      f.frequency.exponentialRampToValueAtTime(900, now + 0.14);
      const g = ctx.createGain();
      g.gain.setValueAtTime(0.001, now);
      g.gain.linearRampToValueAtTime(0.24, now + 0.01);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.15);
      n.connect(f);
      f.connect(g);
      g.connect(sfxBus);
      n.start(now);
      n.stop(now + 0.17);
    }

    function playDialogueBlip(speaker) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const baseHz = speaker === 'BOSS' ? 128 : speaker === 'VETERAN' ? 315 : 235;
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = speaker === 'BOSS' ? 'sawtooth' : 'triangle';
      const f = ctx.createBiquadFilter();
      f.type = 'lowpass';
      f.frequency.value = speaker === 'BOSS' ? 420 : 1200;
      o.frequency.setValueAtTime(baseHz * (0.94 + Math.random() * 0.12), now);
      g.gain.setValueAtTime(0.001, now);
      g.gain.linearRampToValueAtTime(speaker === 'BOSS' ? 0.1 : 0.075, now + 0.005);
      g.gain.exponentialRampToValueAtTime(0.0008, now + 0.048);
      o.connect(f);
      f.connect(g);
      g.connect(sfxBus);
      o.start(now);
      o.stop(now + 0.055);
    }

    function playTutorialChime() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      [523.25, 659.25, 783.99].forEach((hz, idx) => {
        const t0 = now + idx * 0.065;
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = 'triangle';
        o.frequency.value = hz;
        g.gain.setValueAtTime(0.001, t0);
        g.gain.linearRampToValueAtTime(0.14, t0 + 0.01);
        g.gain.exponentialRampToValueAtTime(0.0008, t0 + 0.24);
        o.connect(g);
        g.connect(sfxBus);
        o.start(t0);
        o.stop(t0 + 0.26);
      });
    }

    function playBossSlam() {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const sub = ctx.createOscillator();
      const sg = ctx.createGain();
      sub.type = 'sine';
      sub.frequency.setValueAtTime(115, now);
      sub.frequency.exponentialRampToValueAtTime(24, now + 0.36);
      sg.gain.setValueAtTime(0.62, now);
      sg.gain.exponentialRampToValueAtTime(0.001, now + 0.42);
      sub.connect(sg);
      sg.connect(sfxBus);
      sub.start(now);
      sub.stop(now + 0.45);
      // Anvil metallic overtone ring
      [340, 610, 990].forEach((hz, i) => {
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = 'triangle';
        o.frequency.value = hz;
        g.gain.setValueAtTime(0.14 / (i + 1), now);
        g.gain.exponentialRampToValueAtTime(0.0008, now + 0.48);
        o.connect(g);
        g.connect(sfxBus);
        o.start(now);
        o.stop(now + 0.5);
      });
    }

    function playBarrelReflect() {
      playDeflectClang(true);
      playTorchToggle(true);
    }

    function playSealStamp(heavy) {
      if (!ctx || muted) return;
      const now = ctx.currentTime;
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = 'sine';
      o.frequency.setValueAtTime(heavy ? 110 : 94, now);
      o.frequency.exponentialRampToValueAtTime(34, now + 0.2);
      g.gain.setValueAtTime(heavy ? 0.54 : 0.34, now);
      g.gain.exponentialRampToValueAtTime(0.001, now + 0.3);
      o.connect(g);
      g.connect(sfxBus);
      o.start(now);
      o.stop(now + 0.32);

      // Short metal anchor ring
      const m = ctx.createOscillator();
      const mg = ctx.createGain();
      m.type = 'triangle';
      m.frequency.value = 760;
      mg.gain.setValueAtTime(heavy ? 0.13 : 0.07, now + 0.01);
      mg.gain.exponentialRampToValueAtTime(0.0008, now + 0.28);
      m.connect(mg);
      mg.connect(sfxBus);
      m.start(now + 0.01);
      m.stop(now + 0.3);
    }

    return {
      unlock() {
        ensureContext();
      },
      isMuted() {
        return muted;
      },
      toggleMute() {
        muted = !muted;
        if (ctx && masterGain) {
          masterGain.gain.setTargetAtTime(muted ? 0.0001 : 0.85, ctx.currentTime, 0.03);
        }
        return muted;
      },
      handleEvent(ev) {
        if (!unlocked) return;
        const id = ev.eventId;
        const p = ev.payload || {};
        if (id === 'EVT_SLASH') playSlashWhoosh();
        else if (id === 'EVT_ROLL') playTorchToggle(false);
        else if (id === 'EVT_ENEMY_GLINT') playEnemyGlint();
        else if (id === 'EVT_PARRY_DEFLECT') playDeflectClang(false);
        else if (id === 'EVT_ARROW_DEFLECT') playDeflectClang(true);
        else if (id === 'EVT_SHIELD_CLANG' || id === 'EVT_ENEMY_PARRY_YOU') playShieldClang();
        else if (id === 'EVT_SABOTEUR_BOOM') playSaboteurBoom();
        else if (id === 'EVT_DIALOGUE_BLIP') playDialogueBlip(p.speaker);
        else if (id === 'EVT_TUTORIAL_DONE') playTutorialChime();
        else if (id === 'EVT_BARREL_LOB') playTorchToggle(true);
        else if (id === 'EVT_BARREL_REFLECT') playBarrelReflect();
        else if (id === 'EVT_BOSS_SLAM') playBossSlam();
        else if (id === 'EVT_BOSS_SEAL_BREAK') {
          playDeflectClang(false);
          playBossSlam();
        }
        else if (id === 'EVT_FORMATION_CHANGE' || id === 'EVT_TURTLE_TOGGLE') playFormationOrder(p.formation || 'ESCORT');
        else if (id === 'EVT_ENEMY_ALERT') playEnemyAlert();
        else if (id === 'EVT_WAVE_SPAWN') playWarHorn();
        else if (id === 'EVT_ALLY_FALL') playWarDrum(true, 0.72);
        else if (id === 'EVT_KILL') {
          if (p.style === 'STEALTH') playStealthSlice();
          else playKillImpact();
        }
        else if (id === 'EVT_WOOD_CHOP' || id === 'EVT_RAM_HIT') playWoodSplinter(Boolean(p.broken || id === 'EVT_RAM_HIT'));
        else if (id === 'EVT_TORCH_TOGGLE') playTorchToggle(Boolean(p.lit));
        else if (id === 'EVT_BOW_DRAW') playBowTwang(true);
        else if (id === 'EVT_ARROW_FIRE') playBowTwang(false);
        else if (id === 'EVT_ALLY_DEPLOY') playWoodSplinter(false);
        else if (id === 'EVT_ALLY_RECALL') playWhistleRecall();
        else if (id === 'EVT_ALLY_CLASH') playShieldClang();
        else if (id === 'EVT_ALLY_HIT') playWoodSplinter(false);
        else if (id === 'EVT_SEAL_STAMP') playSealStamp(Boolean(p.heavy));
        else if (id === 'EVT_PLAYER_DEAD') {
          playKillImpact();
          playSealStamp(true);
        } else if (id === 'EVT_VICTORY') {
          playWoodSplinter(true);
          playSealStamp(true);
        }
      },
      update(engine, dt) {
        if (!unlocked || !ctx || muted) return;
        const now = ctx.currentTime;

        // Torch fire rush sound only when torchLit in active play
        if (torchNoiseGain) {
          const targetFire = engine.phase === GAME_PHASE.PLAYING && engine.torchLit ? 0.048 : 0.0001;
          torchNoiseGain.gain.setTargetAtTime(targetFire, now, 0.12);
        }

        // Adaptive low bowed string tension by Act, Ram capture & Stealth exposure
        if (droneGain && droneFilter) {
          const isStealth = engine.phase === GAME_PHASE.PLAYING && !engine.stealthExposed && !engine.torchLit;
          let gTarget = 0.025;
          let cTarget = 340;
          if (engine.phase === GAME_PHASE.PLAYING) {
            if (isStealth) {
              gTarget = 0.042;
              cTarget = 255;
            } else {
              gTarget = engine.ram.captured ? 0.095 + engine.actIndex * 0.02 : 0.055;
              cTarget = (engine.torchLit ? 540 : 360) + engine.actIndex * 90;
            }
          }
          droneGain.gain.setTargetAtTime(gTarget, now, 0.2);
          droneFilter.frequency.setTargetAtTime(cTarget, now, 0.18);
        }

        // Driving medieval war drum pulse (pauses gently during Codex/Dialogue; intensifies in Boss fight!)
        if (engine.phase === GAME_PHASE.PLAYING && !engine.codexOpen && !engine.dialogue) {
          const isStealth = !engine.stealthExposed && !engine.torchLit;
          const bossBoost = engine.bossActive && !engine.bossDownPlayed ? 0.09 : 0;
          const interval = isStealth
            ? 0.92
            : Math.max(0.24, 0.62 - engine.actIndex * 0.08 - (engine.torchLit && engine.ram.captured ? 0.1 : 0) - bossBoost);
          drumAccum += dt;
          if (drumAccum >= interval) {
            drumAccum -= interval;
            beatStep = (beatStep + 1) % 4;
            playWarDrum(!isStealth && beatStep === 0, isStealth ? 0.78 : 1 + engine.actIndex * 0.05 + (bossBoost > 0 ? 0.08 : 0));
          }

          // Wooden siege wheel rumble proportional to ram speed!
          if (engine.ram.vx > 10) {
            wheelAccum += dt * (engine.ram.vx / 60);
            if (wheelAccum >= 0.34) {
              wheelAccum = 0;
              playWoodSplinter(false);
            }
          }
        }
      }
    };
  }

  global.createSiegeAudio = createSiegeAudio;
})(window);
