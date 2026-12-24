/* global window, document */
(function (global) {
  'use strict';

  const SPEC = global.SIEGE_SPEC;
  const { GAME_PHASE, FORMATION, CHARACTERS, TUTORIAL_BEATS, MODIFIER_CONFIG } = SPEC;

  // Crisp woodblock SVG portraits for Theater Dialogue Box
  const PORTRAIT_SVGS = {
    CAPTAIN: `<svg viewBox="0 0 64 64"><rect width="64" height="64" fill="#181613"/><path d="M18 58c2-12 6-18 14-18s12 6 14 18z" fill="#0D0C0A"/><path d="M16 32L28 12l16 8 4 12-30 2z" fill="#0D0C0A" stroke="#F7F0DF" stroke-width="1.8"/><path d="M24 14L8 22l12 4z" fill="#DC3026"/><rect x="33" y="24" width="9" height="3" fill="#F7F0DF"/><path d="M46 14L26 52" stroke="#F7F0DF" stroke-width="2.2"/></svg>`,
    VETERAN: `<svg viewBox="0 0 64 64"><rect width="64" height="64" fill="#181613"/><path d="M16 58c2-11 7-16 16-16s14 5 16 16z" fill="#484E56"/><path d="M14 28L32 13l18 15H14z" fill="#484E56" stroke="#E8DFCC" stroke-width="1.8"/><circle cx="32" cy="34" r="9" fill="#D9CCB3"/><rect x="26" y="31" width="4" height="2.5" fill="#171512"/><rect x="34" y="31" width="4" height="2.5" fill="#171512"/><path d="M26 39h12" stroke="#171512" stroke-width="2"/><rect x="44" y="30" width="10" height="26" fill="#262A30" stroke="#E29E52" stroke-width="1.6"/></svg>`,
    BOSS: `<svg viewBox="0 0 64 64"><rect width="64" height="64" fill="#1A1110"/><path d="M12 58L18 36h28l6 22z" fill="#262A30" stroke="#DC3026" stroke-width="1.8"/><path d="M18 38L16 18l8-10 8 10 8-10 8 10-2 20z" fill="#0D0C0A" stroke="#E29E52" stroke-width="1.8"/><rect x="22" y="25" width="7" height="3.5" fill="#DC3026"/><rect x="35" y="25" width="7" height="3.5" fill="#DC3026"/><path d="M24 34h16" stroke="#E29E52" stroke-width="2"/></svg>`
  };

  // Minimalist SVG glyphs for Soldier Roster Pips (zero text inside pips!)
  const PIP_ICONS = {
    ESCORT: `<svg viewBox="0 0 20 20"><path d="M2 12l3-6h10l3 6H2zm4 5a2 2 0 1 0 0-4 2 2 0 0 0 0 4zm8 0a2 2 0 1 0 0-4 2 2 0 0 0 0 4z"/></svg>`,
    CIRCLE: `<svg viewBox="0 0 20 20"><path d="M10 2L3 5v5c0 4.2 3 7.8 7 8.8 4-1 7-4.6 7-8.8V5l-7-3z"/></svg>`,
    SNAKE: `<svg viewBox="0 0 20 20"><path d="M2 11h11v3l5-4-5-4v3H2v2z"/></svg>`,
    HOLDING: `<svg viewBox="0 0 20 20"><path d="M5 2h2v16H5V2zm2 1h10l-3 4 3 4H7V3z"/></svg>`,
    ENGAGED: `<svg viewBox="0 0 20 20"><path d="M4 3l13 13-1.5 1.5L2.5 4.5 4 3zm12 0l1.5 1.5-13 13L3 16 16 3z"/></svg>`,
    DEAD: `<svg viewBox="0 0 20 20"><path d="M5 5l10 10M15 5L5 15" stroke="currentColor" stroke-width="2.2" fill="none"/></svg>`
  };

  const PATH_FLAME = 'M12 2c2.5 3.6 5.5 6.4 5.5 10.2A5.5 5.5 0 0 1 6.5 12.2C6.5 9.2 8.4 6.7 10 4.8c.2 1.8 1.2 2.9 2.3 3.2C11.4 5.8 11.4 3.8 12 2z';
  const PATH_MOON = 'M19.5 14.5A8 8 0 0 1 9.5 4.5a7.5 7.5 0 1 0 10 10z';
  const PATH_EYE_OPEN = 'M2 12s3.8-6 10-6 10 6 10 6-3.8 6-10 6-10-6-10-6zm10 3a3 3 0 1 0 0-6 3 3 0 0 0 0 6z';
  const PATH_EYE_CLOSED = 'M3 10.5C5.2 13.6 8.3 15 12 15s6.8-1.4 9-4.5l-1.5-1.1C17.6 12 15 13 12 13s-5.6-1-7.5-3.6L3 10.5z';
  const PATH_AUDIO_ON = 'M3 9v6h4l5 5V4L7 9H3zm13.5 3A4.5 4.5 0 0 0 14 7.97v8.05c1.48-.73 2.5-2.25 2.5-4.02z';
  const PATH_AUDIO_OFF = 'M3 9v6h4l5 5V4L7 9H3zm12 1l4 4m0-4l-4 4';

  function boot() {
    const canvas = document.getElementById('battlefield');
    const hudTop = document.getElementById('hud-top');
    const hudAct = document.getElementById('hud-act');
    const hudPlayerHp = document.getElementById('hud-player-hp');
    const btnTorch = document.getElementById('btn-torch');
    const icoTorchPath = document.getElementById('ico-torch-path');
    const hudStealth = document.getElementById('hud-stealth');
    const icoEyePath = document.getElementById('ico-eye-path');
    const hudClock = document.getElementById('hud-clock');
    const hudProgressFill = document.getElementById('hud-progress-fill');
    const hudRamMarker = document.getElementById('hud-ram-marker');
    const hudRamHp = document.getElementById('hud-ram-hp');
    const hudBossBar = document.getElementById('hud-boss-bar');
    const hudBossSeals = document.getElementById('hud-boss-seals');
    const hudRoster = document.getElementById('hud-roster');
    const formButtons = Array.from(document.querySelectorAll('.form-btn'));
    const btnCodex = document.getElementById('btn-codex');
    const btnMute = document.getElementById('btn-mute');
    const icoMutePath = document.getElementById('ico-mute-path');
    const btnReset = document.getElementById('btn-reset');

    const titleOverlay = document.getElementById('title-overlay');
    const planCards = Array.from(document.querySelectorAll('.plan-card'));
    const btnStart = document.getElementById('btn-start');
    const btnOpenCodexTitle = document.getElementById('btn-open-codex-title');

    const tutorialPill = document.getElementById('tutorial-pill');
    const tutDots = document.getElementById('tut-dots');
    const tutKeys = document.getElementById('tut-keys');
    const tutHint = document.getElementById('tut-hint');

    const dialogueBox = document.getElementById('dialogue-box');
    const dlgPortrait = document.getElementById('dlg-portrait');
    const dlgName = document.getElementById('dlg-name');
    const dlgTitle = document.getElementById('dlg-title');
    const dlgText = document.getElementById('dlg-text');
    const btnDlgNext = document.getElementById('btn-dlg-next');
    const btnDlgSkip = document.getElementById('btn-dlg-skip');

    const codexModal = document.getElementById('codex-modal');
    const btnCloseCodex = document.getElementById('btn-close-codex');

    const deathBanner = document.getElementById('death-banner');
    const deathTitle = document.getElementById('death-title');
    const deathDetail = document.getElementById('death-detail');
    const btnRewind = document.getElementById('btn-rewind');
    const btnFullRestart = document.getElementById('btn-full-restart');

    const settleOverlay = document.getElementById('settle-overlay');
    const settleSeal = document.getElementById('settle-seal');
    const settleTitle = document.getElementById('settle-title');
    const settleMeta = document.getElementById('settle-meta');
    const mKills = document.getElementById('m-kills');
    const mKillsSub = document.getElementById('m-kills-sub');
    const mBossGems = document.getElementById('m-boss-gems');
    const mBossSub = document.getElementById('m-boss-sub');
    const mAlliesIcons = document.getElementById('m-allies-icons');
    const mAlliesSub = document.getElementById('m-allies-sub');
    const mLitBar = document.getElementById('m-lit-bar');
    const mDarkBar = document.getElementById('m-dark-bar');
    const mLightSub = document.getElementById('m-light-sub');
    const modGrid = document.getElementById('mod-grid');
    const btnVictoryReplay = document.getElementById('btn-victory-replay');

    const audio = global.createSiegeAudio();
    const renderer = global.createSiegeRenderer(canvas);
    const engine = global.createSiegeEngine({
      onEvent(ev) {
        audio.handleEvent(ev);
      }
    });

    const modKeys = ['NONE', 'NIGHT_STORM', 'IRON_PURSUIT', 'ONE_LIFE'];
    const modButtons = {};
    modKeys.forEach((k) => {
      const cfg = MODIFIER_CONFIG[k];
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'mod-btn' + (k === 'NONE' ? ' selected' : '');
      b.textContent = cfg.label;
      b.title = cfg.desc;
      b.addEventListener('click', () => {
        audio.unlock();
        engine.setPendingModifier(k);
        syncModButtons();
      });
      modGrid.appendChild(b);
      modButtons[k] = b;
    });

    function syncModButtons() {
      modKeys.forEach((k) => {
        modButtons[k].classList.toggle('selected', k === engine.pendingModifierId);
      });
    }

    function syncPlanCards() {
      planCards.forEach((c) => {
        c.classList.toggle('selected', c.dataset.plan === engine.selectedPlan);
      });
    }

    let victoryRenderedRun = -1;
    let lastRosterSig = '';
    let lastRamHpSig = '';
    let lastPlayerHpSig = '';
    let lastBossSig = '';
    let lastTutSig = '';
    let lastDlgSpeaker = '';

    planCards.forEach((c) => {
      c.addEventListener('click', () => {
        audio.unlock();
        engine.setPlanIntent(c.dataset.plan);
        syncPlanCards();
      });
    });

    btnStart.addEventListener('click', () => {
      audio.unlock();
      engine.startPlayingFromBriefing();
    });

    btnOpenCodexTitle.addEventListener('click', () => {
      audio.unlock();
      engine.setCodexOpen(true);
    });

    btnCodex.addEventListener('click', () => {
      audio.unlock();
      engine.toggleCodex();
    });

    btnCloseCodex.addEventListener('click', () => {
      audio.unlock();
      engine.setCodexOpen(false);
    });

    btnTorch.addEventListener('click', () => {
      audio.unlock();
      engine.onToggleTorch();
    });

    formButtons.forEach((b) => {
      b.addEventListener('click', () => {
        audio.unlock();
        engine.setFormation(b.dataset.form);
      });
    });

    btnMute.addEventListener('click', () => {
      audio.unlock();
      const muted = audio.toggleMute();
      icoMutePath.setAttribute('d', muted ? PATH_AUDIO_OFF : PATH_AUDIO_ON);
      icoMutePath.setAttribute('stroke', muted ? 'currentColor' : 'none');
    });

    btnReset.addEventListener('click', () => {
      audio.unlock();
      victoryRenderedRun = -1;
      engine.resetRun(engine.pendingModifierId);
      syncPlanCards();
    });

    dialogueBox.addEventListener('click', (e) => {
      if (e.target === btnDlgSkip) return;
      audio.unlock();
      engine.advanceDialogue();
    });

    btnDlgNext.addEventListener('click', (e) => {
      e.stopPropagation();
      audio.unlock();
      engine.advanceDialogue();
    });

    btnDlgSkip.addEventListener('click', (e) => {
      e.stopPropagation();
      audio.unlock();
      engine.skipDialogue();
    });

    btnRewind.addEventListener('click', () => {
      audio.unlock();
      engine.retryCheckpointOrRestart(false);
    });

    btnFullRestart.addEventListener('click', () => {
      audio.unlock();
      victoryRenderedRun = -1;
      engine.retryCheckpointOrRestart(true);
    });

    btnVictoryReplay.addEventListener('click', () => {
      audio.unlock();
      victoryRenderedRun = -1;
      engine.retryCheckpointOrRestart(true);
    });

    canvas.addEventListener('mousemove', (e) => {
      const rect = canvas.getBoundingClientRect();
      engine.input.mouseActive = true;
      engine.input.mouseWorldX = renderer.screenToWorldX(e.clientX - rect.left, engine);
    });

    canvas.addEventListener('mousedown', (e) => {
      audio.unlock();
      if (engine.codexOpen) return;
      if (engine.dialogue) {
        engine.advanceDialogue();
        return;
      }
      const rect = canvas.getBoundingClientRect();
      const worldX = renderer.screenToWorldX(e.clientX - rect.left, engine);
      engine.input.mouseActive = true;
      engine.input.mouseWorldX = worldX;
      const aimDir = worldX >= engine.player.x ? 1 : -1;

      if (e.button === 0) engine.onAttack(aimDir);
      else if (e.button === 2) engine.onRoll(aimDir);
    });

    canvas.addEventListener('contextmenu', (e) => e.preventDefault());

    global.addEventListener('keydown', (e) => {
      audio.unlock();
      const code = e.code;

      if (
        code === 'Space' ||
        code === 'Tab' ||
        code === 'ArrowLeft' ||
        code === 'ArrowRight' ||
        code === 'ArrowUp' ||
        code === 'ArrowDown'
      ) {
        e.preventDefault();
      }

      if (code === 'KeyA' || code === 'ArrowLeft') engine.input.left = true;
      if (code === 'KeyD' || code === 'ArrowRight') engine.input.right = true;
      if (e.repeat) return;

      // Codex Modal Toggle
      if (code === 'Tab' || code === 'KeyH') {
        engine.toggleCodex();
        return;
      }
      if (engine.codexOpen) {
        if (code === 'Escape' || code === 'Enter' || code === 'Space') engine.setCodexOpen(false);
        return;
      }

      // Theater Dialogue Advance / Skip
      if (engine.dialogue) {
        if (code === 'Escape') engine.skipDialogue();
        else if (code === 'Space' || code === 'Enter' || code === 'KeyJ') engine.advanceDialogue();
        return;
      }

      if (engine.phase === GAME_PHASE.BRIEFING) {
        if (code === 'Digit1') {
          engine.setPlanIntent('FIRE_SNAKE');
          syncPlanCards();
        } else if (code === 'Digit2') {
          engine.setPlanIntent('DARK_CIRCLE');
          syncPlanCards();
        } else if (code === 'Digit3') {
          engine.setPlanIntent('HOLD_SACRIFICE');
          syncPlanCards();
        } else if (code === 'Enter' || code === 'Space') {
          engine.startPlayingFromBriefing();
        }
        return;
      }

      if (engine.phase === GAME_PHASE.DEAD) {
        if (code === 'Space' || code === 'KeyR' || code === 'Enter') {
          engine.retryCheckpointOrRestart(false);
        }
        return;
      }

      if (engine.phase === GAME_PHASE.VICTORY) {
        if (code === 'Enter' || code === 'KeyR' || code === 'Space') {
          victoryRenderedRun = -1;
          engine.retryCheckpointOrRestart(true);
        }
        return;
      }

      if (code === 'Digit1') engine.setFormation(FORMATION.ESCORT);
      else if (code === 'Digit2') engine.setFormation(FORMATION.CIRCLE);
      else if (code === 'Digit3') engine.setFormation(FORMATION.SNAKE);
      else if (code === 'KeyV') engine.cycleFormation();
      else if (code === 'KeyJ') engine.onAttack();
      else if (code === 'Space' || code === 'ShiftLeft' || code === 'ShiftRight' || code === 'KeyK') engine.onRoll();
      else if (code === 'KeyQ') engine.onToggleTorch();
      else if (code === 'KeyF') engine.onDeployAlly();
      else if (code === 'KeyG') engine.onRecallAllies();
      else if (code === 'KeyR') engine.retryCheckpointOrRestart(false);
    });

    global.addEventListener('keyup', (e) => {
      if (e.code === 'KeyA' || e.code === 'ArrowLeft') engine.input.left = false;
      if (e.code === 'KeyD' || e.code === 'ArrowRight') engine.input.right = false;
    });

    global.addEventListener('blur', () => {
      engine.input.left = false;
      engine.input.right = false;
    });

    function syncHUD() {
      const act = engine.getAct();
      const showHud = engine.phase !== GAME_PHASE.BRIEFING && !engine.dialogue;
      hudTop.classList.toggle('hidden', !showHud);

      hudAct.textContent = act.code;
      hudAct.title = act.name;
      hudClock.textContent = engine.formatTime(engine.runElapsedSec);

      // Player 3-Armor Diamond Gems (pure icon, zero text!)
      const pHpSig = `${engine.player.hp}/${engine.player.maxHp}`;
      if (pHpSig !== lastPlayerHpSig) {
        lastPlayerHpSig = pHpSig;
        hudPlayerHp.innerHTML = '';
        for (let i = 0; i < engine.player.maxHp; i++) {
          const g = document.createElement('span');
          g.className = 'hp-gem' + (i >= engine.player.hp ? ' lost' : '');
          hudPlayerHp.appendChild(g);
        }
      }

      // Torch Icon State
      btnTorch.className = 'icon-btn torch ' + (engine.torchLit ? 'lit' : 'dark');
      icoTorchPath.setAttribute('d', engine.torchLit ? PATH_FLAME : PATH_MOON);

      // Stealth Eye Icon State
      hudStealth.className = 'icon-badge ' + (!engine.stealthExposed ? 'hidden-mode' : 'exposed');
      hudStealth.title = !engine.stealthExposed ? '暗夜隐匿 · 追兵暂缓' : '行踪暴露 · 追兵压境';
      icoEyePath.setAttribute('d', !engine.stealthExposed ? PATH_EYE_CLOSED : PATH_EYE_OPEN);

      // Formation Toggle Highlight
      formButtons.forEach((b) => {
        b.classList.toggle('active', b.dataset.form === engine.formation);
      });

      // Payload Route Progress & 8 Durability Pips
      const span = Math.max(1, act.length - 125 - act.ramStartX);
      const prog = !engine.ram.captured
        ? 0
        : Math.max(0, Math.min(100, ((engine.ram.x - act.ramStartX) / span) * 100));
      hudProgressFill.style.width = `${prog.toFixed(1)}%`;
      hudProgressFill.classList.toggle('lit', engine.torchLit && engine.ram.captured);
      hudRamMarker.style.left = `${prog.toFixed(1)}%`;

      const ramSig = `${engine.ram.captured ? 1 : 0}:${Math.ceil(engine.ram.durability)}:${engine.ram.maxDurability}`;
      if (ramSig !== lastRamHpSig) {
        lastRamHpSig = ramSig;
        hudRamHp.innerHTML = '';
        for (let i = 0; i < engine.ram.maxDurability; i++) {
          const pip = document.createElement('span');
          if (!engine.ram.captured) pip.className = 'ram-hp-pip locked';
          else if (i < Math.ceil(engine.ram.durability)) {
            pip.className = 'ram-hp-pip ' + (engine.ram.durability <= 3 ? 'low' : 'on');
          } else {
            pip.className = 'ram-hp-pip';
          }
          hudRamHp.appendChild(pip);
        }
      }

      // Boss 3-Seal Emblem Bar
      const boss = engine.getBoss();
      const showBoss = Boolean(engine.bossActive && boss && boss.alive && showHud);
      hudBossBar.classList.toggle('hidden', !showBoss);
      if (showBoss) {
        const bSig = `${boss.hp}/${boss.maxHp}`;
        if (bSig !== lastBossSig) {
          lastBossSig = bSig;
          hudBossSeals.innerHTML = '';
          for (let i = 0; i < boss.maxHp; i++) {
            const g = document.createElement('span');
            g.className = 'boss-seal-gem' + (i >= boss.hp ? ' broken' : '');
            hudBossSeals.appendChild(g);
          }
        }
      }

      // Iconic Soldier Roster Pips
      const sig = engine.allies.map((a) => `${a.state[0]}${engine.formation[0]}`).join(',');
      if (sig !== lastRosterSig) {
        lastRosterSig = sig;
        hudRoster.innerHTML = '';
        engine.allies.forEach((a) => {
          const el = document.createElement('span');
          if (a.state === 'DEAD') {
            el.className = 'soldier-pip dead';
            el.innerHTML = PIP_ICONS.DEAD;
          } else if (a.state === 'HOLDING') {
            el.className = 'soldier-pip holding';
            el.innerHTML = PIP_ICONS.HOLDING;
          } else if (a.state === 'ENGAGED') {
            el.className = 'soldier-pip engaged';
            el.innerHTML = PIP_ICONS.ENGAGED;
          } else if (engine.formation === FORMATION.CIRCLE) {
            el.className = 'soldier-pip circle';
            el.innerHTML = PIP_ICONS.CIRCLE;
          } else if (engine.formation === FORMATION.SNAKE) {
            el.className = 'soldier-pip snake';
            el.innerHTML = PIP_ICONS.SNAKE;
          } else {
            el.className = 'soldier-pip';
            el.innerHTML = PIP_ICONS.ESCORT;
          }
          hudRoster.appendChild(el);
        });
      }

      // Act-1 Interactive Tutorial Floating Pill (vanishes after Act 1 or during Dialogue!)
      const beat = !engine.dialogue && !engine.codexOpen ? engine.getActiveTutorialBeat() : null;
      tutorialPill.classList.toggle('hidden', !beat);
      if (beat) {
        const tSig = `${engine.tutorialStep}`;
        if (tSig !== lastTutSig) {
          lastTutSig = tSig;
          tutDots.innerHTML = '';
          for (let i = 0; i < TUTORIAL_BEATS.length; i++) {
            const d = document.createElement('span');
            d.className = 'tut-dot ' + (i < engine.tutorialStep ? 'done' : i === engine.tutorialStep ? 'active' : '');
            tutDots.appendChild(d);
          }
          tutKeys.textContent = beat.keys;
          tutHint.textContent = beat.hint;
        }
      }

      // Theater Dialogue Box
      const dlg = engine.dialogue;
      dialogueBox.classList.toggle('hidden', !dlg || engine.codexOpen);
      if (dlg) {
        const line = dlg.lines[dlg.idx];
        const ch = CHARACTERS[line.speaker] || CHARACTERS.CAPTAIN;
        if (line.speaker !== lastDlgSpeaker) {
          lastDlgSpeaker = line.speaker;
          dlgPortrait.innerHTML = PORTRAIT_SVGS[line.speaker] || PORTRAIT_SVGS.CAPTAIN;
          dlgName.textContent = ch.name;
          dlgName.style.color = ch.accent;
          dlgTitle.textContent = ch.title;
        }
        dlgText.textContent = line.text.slice(0, Math.floor(dlg.charPos));
        btnDlgNext.textContent = dlg.doneTyping
          ? dlg.idx >= dlg.lines.length - 1
            ? '结束 ▸'
            : '继续 ▾'
          : '快进 ▸';
      }

      // Overlays
      titleOverlay.classList.toggle('hidden', engine.phase !== GAME_PHASE.BRIEFING);
      codexModal.classList.toggle('hidden', !engine.codexOpen);

      const isDead = engine.phase === GAME_PHASE.DEAD;
      deathBanner.classList.toggle('hidden', !isDead);
      if (isDead) {
        deathTitle.textContent = `【${engine.deathCause || '折戟'}】`;
        deathDetail.textContent = engine.deathDetail;
        btnRewind.textContent = engine.getModifier().ironman ? '一命重开（空格 / R）' : '瞬返本幕（空格 / R）';
      }

      const isWin = engine.phase === GAME_PHASE.VICTORY;
      settleOverlay.classList.toggle('hidden', !isWin);
      if (isWin && victoryRenderedRun !== engine.runNumber) {
        victoryRenderedRun = engine.runNumber;
        const rep = engine.buildVictoryReport();
        const st = rep.sealTitle;
        settleSeal.innerHTML = st.length === 4 ? `${st.slice(0, 2)}<br/>${st.slice(2)}` : st;
        settleTitle.textContent = st;

        settleMeta.innerHTML = `<span class="meta-chip">${rep.timeStr}</span><span class="meta-chip">${rep.modLabel}</span><span class="meta-chip">瞬返 ${rep.retries}</span>`;

        mKills.textContent = String(rep.kills);
        mKillsSub.textContent = `弹反 ${rep.parryKills} · 影袭 ${rep.stealthKills}`;

        mBossGems.innerHTML = '';
        for (let i = 0; i < 3; i++) {
          const g = document.createElement('span');
          g.className = 's-gem' + (i >= rep.bossSealsBroken ? ' intact' : '');
          mBossGems.appendChild(g);
        }
        mBossSub.textContent =
          rep.bossSealsBroken >= 3
            ? `轰渊 · 返桶 ${rep.barrelsReflected}`
            : rep.bossSealsBroken === 0
              ? '急行破门'
              : `碎印 ${rep.bossSealsBroken}/3 · 返桶 ${rep.barrelsReflected}`;

        mAlliesIcons.innerHTML = '';
        for (let i = 0; i < rep.totalAllies; i++) {
          const d = document.createElement('span');
          const alive = i < rep.aliveAllies;
          d.className = 'ally-dot' + (alive ? '' : ' dead');
          d.innerHTML = alive ? PIP_ICONS.CIRCLE : PIP_ICONS.DEAD;
          mAlliesIcons.appendChild(d);
        }
        mAlliesSub.textContent = `${rep.aliveAllies} / ${rep.totalAllies}`;

        mLitBar.style.width = `${rep.litPct}%`;
        mDarkBar.style.width = `${rep.darkPct}%`;
        mLightSub.textContent = `${rep.litPct}% / ${rep.darkPct}%`;

        syncModButtons();
      }
    }

    let lastTs = 0;
    function loop(ts) {
      if (!lastTs) lastTs = ts;
      const dt = Math.min(0.05, (ts - lastTs) / 1000);
      lastTs = ts;

      engine.update(dt);
      audio.update(engine, dt);
      renderer.render(engine);
      syncHUD();

      global.requestAnimationFrame(loop);
    }

    renderer.resize();
    global.addEventListener('resize', renderer.resize);
    syncPlanCards();
    syncModButtons();
    syncHUD();
    global.requestAnimationFrame(loop);

    global.__SIEGE_GAME__ = { engine, audio, renderer, SPEC };
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})(window);
