/* global window */
(function (global) {
  'use strict';

  const SPEC = global.SIEGE_SPEC;
  const {
    GAME_PHASE,
    ENEMY_TYPE,
    FORMATION,
    FORMATION_CONFIG,
    DIALOGUES,
    TUTORIAL_BEATS,
    REPLAY_MODIFIER,
    MODIFIER_CONFIG,
    ACTS,
    TUNING
  } = SPEC;

  function clamp(v, lo, hi) {
    return v < lo ? lo : v > hi ? hi : v;
  }

  function createSiegeEngine(callbacks) {
    const cb = callbacks || {};

    function emit(eventId, payload) {
      const ev = { eventId, t: Number(engine.runElapsedSec.toFixed(3)), payload: payload || {} };
      if (cb.onEvent) cb.onEvent(ev);
    }

    let nextUid = 1;

    const engine = {
      phase: GAME_PHASE.BRIEFING,
      modifierId: REPLAY_MODIFIER.NONE,
      pendingModifierId: REPLAY_MODIFIER.NONE,
      selectedPlan: null,
      actIndex: 0,
      runNumber: 0,

      codexOpen: false,
      dialogue: null,
      dialogueBlipAccum: 0,

      tutorialStep: 0,
      tutorialDone: false,
      tutorialFlags: {},

      runElapsedSec: 0,
      actElapsedSec: 0,
      briefingTimer: 0,
      hitstopTimer: 0,
      invertFlashTimer: 0,
      screenShakeTimer: 0,
      screenShakeMag: 0,
      deathFreezeTimer: 0,
      deathCause: '',
      deathDetail: '',

      cameraX: 0,
      transition: null,
      activeSeal: null,

      // Player entity (沈骁) with 3-Armor survivability!
      player: {
        x: 180,
        vx: 0,
        facing: 1,
        aimDir: 1,
        hp: TUNING.playerMaxHp,
        maxHp: TUNING.playerMaxHp,
        hurtFlash: 0,
        slashTimer: 0,
        slashCooldown: 0,
        slashHitIds: [],
        rollTimer: 0,
        rollCooldown: 0,
        rollDir: 1,
        invulnTimer: 0,
        isPushingRam: false,
        alive: true,
        walkPhase: 0,
        afterimages: []
      },

      torchLit: true,
      torchToggleCooldown: 0,
      torchAimX: 460,

      // Siege Battering Ram (Core Payload / 载重!)
      ram: {
        x: 1500,
        captured: false,
        vx: 0,
        wheelAngle: 0,
        durability: TUNING.ramMaxDurability,
        maxDurability: TUNING.ramMaxDurability,
        hitFlash: 0,
        burningTimer: 0,
        stunTimer: 0, // Wheel-shock halt from unparried Giant Fist slam!
        inTar: false, // Slowed to 0.38x when rolling through Boss burning tar pools!
        blockedByEnemy: false,
        effectiveManpower: 0,
        chargeSparksTimer: 0
      },

      allies: [],
      formation: FORMATION.ESCORT,
      stealthExposed: true,
      exposedTimer: 0,
      commandRings: [],
      savedAlliesCount: TUNING.startingAllies,

      enemies: [],
      barricades: [],
      cage: null,
      arrows: [],
      oilBarrels: [], // Boss right-hand lobbed fire-oil barrels (bat back into Giant's face!)
      meteors: [], // Boss chasm-slam falling burning stones (sprint past with Siege Ram!)
      tarPools: [], // Sticky burning oil-tar zones on cobblestones -> slows Ram to 0.38x!
      ironSpikes: [], // Boss dropped glowing iron road-wedge -> HALTS Ram until chopped (2 hits)!
      slashArcs: [],
      particles: [],
      corpses: [],

      bossActive: false,
      bossIntroPlayed: false,
      bossDownPlayed: false,
      bossPhaseDialogues: {},

      waveTimer: 6.5,
      waveCount: 0,
      waveTier: 1,
      saboteurAnnounced: false,
      victoryEndingPending: false,

      input: {
        left: false,
        right: false,
        mouseWorldX: 480,
        mouseActive: false
      },

      telemetry: null,

      getModifier() {
        return MODIFIER_CONFIG[this.modifierId] || MODIFIER_CONFIG.NONE;
      },

      getAct() {
        return ACTS[this.actIndex] || ACTS[0];
      },

      getBoss() {
        return this.enemies.find((e) => e.type === ENEMY_TYPE.SIEGE_BREAKER) || null;
      },

      getActiveTutorialBeat() {
        if (this.actIndex !== 0 || this.tutorialDone || this.phase !== GAME_PHASE.PLAYING) return null;
        return TUTORIAL_BEATS[this.tutorialStep] || null;
      },

      // --- Theater Dialogue Controls ---
      queueDialogue(lines, onComplete) {
        if (!lines || !lines.length) {
          if (onComplete) onComplete();
          return;
        }
        this.dialogue = {
          lines: lines.slice(),
          idx: 0,
          charPos: 0,
          doneTyping: false,
          onComplete: onComplete || null
        };
        this.dialogueBlipAccum = 0;
        emit('EVT_DIALOGUE_LINE', { speaker: lines[0].speaker });
      },

      advanceDialogue() {
        if (!this.dialogue) return false;
        const cur = this.dialogue.lines[this.dialogue.idx];
        if (!this.dialogue.doneTyping) {
          this.dialogue.charPos = cur.text.length;
          this.dialogue.doneTyping = true;
          return true;
        }
        this.dialogue.idx += 1;
        if (this.dialogue.idx >= this.dialogue.lines.length) {
          const cbFn = this.dialogue.onComplete;
          this.dialogue = null;
          if (cbFn) cbFn();
          return true;
        }
        this.dialogue.charPos = 0;
        this.dialogue.doneTyping = false;
        this.dialogueBlipAccum = 0;
        emit('EVT_DIALOGUE_LINE', { speaker: this.dialogue.lines[this.dialogue.idx].speaker });
        return true;
      },

      skipDialogue() {
        if (!this.dialogue) return false;
        const cbFn = this.dialogue.onComplete;
        this.dialogue = null;
        if (cbFn) cbFn();
        return true;
      },

      setCodexOpen(open) {
        this.codexOpen = Boolean(open);
        emit('EVT_UI_CLICK', { codexOpen: this.codexOpen });
      },

      toggleCodex() {
        this.setCodexOpen(!this.codexOpen);
      },

      resetRun(modId) {
        const key = modId && MODIFIER_CONFIG[modId] ? modId : this.pendingModifierId || REPLAY_MODIFIER.NONE;
        this.modifierId = key;
        this.pendingModifierId = key;
        this.runNumber += 1;
        this.runElapsedSec = 0;
        this.briefingTimer = 0;
        this.selectedPlan = null;
        this.savedAlliesCount = TUNING.startingAllies;
        this.phase = GAME_PHASE.BRIEFING;
        this.dialogue = null;
        this.codexOpen = false;
        this.victoryEndingPending = false;

        this.telemetry = {
          planChosen: null,
          kills: 0,
          parryKills: 0,
          enemyBlockedUs: 0,
          arrowDeflects: 0,
          arrowDeflectKills: 0,
          arrowsSavedAllies: 0,
          saboteursStopped: 0,
          saboteurHits: 0,
          backstabs: 0,
          litSec: 0,
          darkSec: 0,
          playerPushSec: 0,
          circleSec: 0,
          snakeSec: 0,
          stealthSec: 0,
          stealthKills: 0,
          snakeKills: 0,
          formationSwitches: 0,
          alliesDeployed: 0,
          alliesRecalled: 0,
          alliesLostCombat: 0,
          alliesLostArrows: 0,
          alliesAbandoned: 0,
          alliesRescued: 0,
          bossSealsBroken: 0,
          barrelsReflected: 0,
          bossFistBreaks: 0,
          retries: 0,
          sealCount: 0,
          wavesSurvived: 0
        };

        this._loadAct(0, true);
        emit('EVT_RUN_START', { modifier: key });
      },

      _loadAct(idx, freshAllies) {
        this.actIndex = clamp(idx, 0, ACTS.length - 1);
        const act = this.getAct();
        const mod = this.getModifier();
        this.actElapsedSec = 0;
        this.hitstopTimer = 0;
        this.invertFlashTimer = 0;
        this.deathFreezeTimer = 0;
        this.deathCause = '';
        this.deathDetail = '';
        this.saboteurAnnounced = this.actIndex >= 2;
        this.commandRings = [];
        this.oilBarrels = [];
        this.meteors = [];
        this.tarPools = [];
        this.ironSpikes = [];
        this.bossActive = false;
        this.bossIntroPlayed = false;
        this.bossDownPlayed = false;
        this.bossPhaseDialogues = {};
        this.victoryEndingPending = false;

        this.tutorialStep = 0;
        this.tutorialDone = this.actIndex !== 0;
        this.tutorialFlags = {
          combatShown: false,
          formShown: false,
          seizeShown: false,
          pursuitShown: false
        };

        if (this.selectedPlan === 'DARK_CIRCLE') {
          this.torchLit = false;
          this.formation = FORMATION.CIRCLE;
        } else if (this.selectedPlan === 'FIRE_SNAKE') {
          this.torchLit = true;
          this.formation = FORMATION.SNAKE;
        } else {
          this.torchLit = this.actIndex === 0 ? true : this.torchLit;
          this.formation = FORMATION.ESCORT;
        }
        this.stealthExposed = this.torchLit;
        this.exposedTimer = this.torchLit ? TUNING.stealthCooldownSec : 0;

        // Player (3 Armor normally, 1 in ONE_LIFE ironman!)
        this.player.x = 180;
        this.player.vx = 0;
        this.player.facing = 1;
        this.player.aimDir = 1;
        this.player.maxHp = mod.ironman ? 1 : TUNING.playerMaxHp;
        this.player.hp = this.player.maxHp;
        this.player.hurtFlash = 0;
        this.player.slashTimer = 0;
        this.player.slashCooldown = 0;
        this.player.slashHitIds = [];
        this.player.rollTimer = 0;
        this.player.rollCooldown = 0;
        this.player.invulnTimer = 0;
        this.player.isPushingRam = false;
        this.player.alive = true;
        this.player.afterimages = [];
        this.torchAimX = this.player.x + 260;

        // Ram
        this.ram.x = act.ramStartX;
        this.ram.captured = !act.ramLockedAtStart;
        this.ram.vx = 0;
        this.ram.durability = TUNING.ramMaxDurability;
        this.ram.maxDurability = TUNING.ramMaxDurability;
        this.ram.hitFlash = 0;
        this.ram.burningTimer = 0;
        this.ram.stunTimer = 0;
        this.ram.inTar = false;
        this.ram.blockedByEnemy = false;
        this.ram.effectiveManpower = 0;

        // Soldiers (carry over min 3 on act start so player always has squad momentum)
        const allyCount = freshAllies ? TUNING.startingAllies : Math.max(3, this.savedAlliesCount);
        this.allies = [];
        for (let i = 0; i < allyCount; i++) {
          this.allies.push(this._makeAlly(i, Math.max(60, (this.ram.captured ? this.ram.x : this.player.x) - 48 - i * 24)));
        }

        this.enemies = act.enemies.map((ed) => this._makeEnemy(ed.type, ed.x, ed.yOffset || 0, ed));
        this.barricades = act.barricades.map((b) => ({
          uid: nextUid++,
          x: b.x,
          hp: b.hp,
          maxHp: b.hp,
          heavy: Boolean(b.heavy),
          hitFlash: 0,
          broken: false
        }));
        this.cage = act.cage
          ? { uid: nextUid++, x: act.cage.x, rescued: false, bonusAllies: act.cage.bonusAllies || 2 }
          : null;

        this.arrows = [];
        this.slashArcs = [];
        this.particles = [];
        this.corpses = [];

        this.waveCount = 0;
        this.waveTier = this.actIndex + 1;
        this.waveTimer = this.ram.captured ? 5.2 : 999;
        this.cameraX = 0;
      },

      _makeAlly(slotIdx, x) {
        return {
          uid: nextUid++,
          slotIdx,
          x,
          facing: 1,
          state: 'PUSHING',
          hp: TUNING.allyMaxHp,
          maxHp: TUNING.allyMaxHp,
          atkCooldown: 0.2 + Math.random() * 0.4,
          recallTimer: 0,
          hitFlash: 0,
          clashAnim: 0,
          walkPhase: slotIdx * 0.9,
          engagedEnemyUid: null
        };
      },

      _makeEnemy(type, x, yOffset, extra) {
        const meta = extra || {};
        const isBoss = type === ENEMY_TYPE.SIEGE_BREAKER;
        const isSaboteur = type === ENEMY_TYPE.SABOTEUR;
        const isPursuer = type === ENEMY_TYPE.PURSUER;
        return {
          uid: nextUid++,
          type,
          x,
          yOffset: yOffset || 0,
          vx: 0,
          facing: meta.initialFacing !== undefined ? meta.initialFacing : isPursuer ? 1 : -1,
          hp: isBoss ? TUNING.bossMaxSeals : isPursuer ? 1.5 : 1,
          maxHp: isBoss ? TUNING.bossMaxSeals : isPursuer ? 1.5 : 1,
          shieldBroken: false,
          state: 'IDLE',
          stateTimer: 0,
          comboCount: 0,
          cooldown: type === ENEMY_TYPE.ARCHER ? 1.5 + Math.random() * 0.8 : 0.35,
          hitFlash: 0,
          walkPhase: Math.random() * 6,
          turnDelay: 0,
          patrolHomeX: x,
          patrolTimer: meta.tutorialTag === 'STEALTH' ? 6.5 : 2.2 + Math.random() * 1.8,
          tutorialTag: meta.tutorialTag || null,
          alertPopTimer: 0,
          alerted: isPursuer || isSaboteur || isBoss,
          hasHitPlayer: false,
          aimTargetKind: 'PLAYER',
          aimTargetUid: null,
          aimTargetX: x,
          aimTargetY: -36,
          // Dead-Cells-Giant style Background Colossus limbs!
          riseProgress: isBoss ? 0 : 1, // Smoothly rises out of chasm on intro!
          bossCycleTimer: 1.0,
          bossPatternIdx: 0,
          leftFist: isBoss
            ? { x: x - 110, y: -230, targetX: x - 110, state: 'IDLE', timer: 0, hitFlash: 0 }
            : null,
          rightHand: isBoss
            ? { x: x + 130, y: -230, state: 'IDLE', timer: 0, lobRemaining: 0 }
            : null,
          alive: true
        };
      },

      // --- Tactical Controls ---
      setPlanIntent(planId) {
        if (this.phase !== GAME_PHASE.BRIEFING) return;
        this.selectedPlan = planId;
        this.telemetry.planChosen = planId;
        if (planId === 'DARK_CIRCLE') {
          this.torchLit = false;
          this.formation = FORMATION.CIRCLE;
          this.stealthExposed = false;
          this.exposedTimer = 0;
        } else if (planId === 'FIRE_SNAKE') {
          this.torchLit = true;
          this.formation = FORMATION.SNAKE;
          this.stealthExposed = true;
        } else if (planId === 'HOLD_SACRIFICE') {
          this.torchLit = true;
          this.formation = FORMATION.ESCORT;
        }
        emit('EVT_UI_CLICK', { planId });
      },

      setPendingModifier(modId) {
        if (!MODIFIER_CONFIG[modId]) return;
        this.pendingModifierId = modId;
        emit('EVT_UI_CLICK', { modId });
      },

      startPlayingFromBriefing() {
        if (this.phase !== GAME_PHASE.BRIEFING) return;
        this.codexOpen = false;
        this.phase = GAME_PHASE.PLAYING;
        this._stampSeal('巧取', this.getAct().shortName, true);
        if (this.actIndex === 0) {
          this.queueDialogue(DIALOGUES.ACT1_OPEN);
        }
        emit('EVT_ACT_START', { actIndex: this.actIndex });
      },

      retryCheckpointOrRestart(forceFullRestart) {
        if (this.phase === GAME_PHASE.BRIEFING) {
          this.startPlayingFromBriefing();
          return;
        }
        this.codexOpen = false;
        this.dialogue = null;
        const mod = this.getModifier();
        if (forceFullRestart || this.phase === GAME_PHASE.VICTORY || mod.ironman) {
          this._startTransition('GATE_SLIT', 0.48, () => {
            this.resetRun(this.pendingModifierId);
            this.phase = GAME_PHASE.PLAYING;
            this.queueDialogue(DIALOGUES.ACT1_OPEN);
          }, mod.ironman ? '一命重开' : '重整再战');
          return;
        }
        this.telemetry.retries += 1;
        this._startTransition('COLOR_SWEEP', 0.36, () => {
          this._loadAct(this.actIndex, this.actIndex === 0);
          this.phase = GAME_PHASE.PLAYING;
        }, '瞬返本幕');
      },

      onAttack(aimDirOverride) {
        if (this.codexOpen) return;
        if (this.dialogue) {
          this.advanceDialogue();
          return;
        }
        if (this.phase === GAME_PHASE.BRIEFING) {
          this.startPlayingFromBriefing();
          return;
        }
        if (this.phase === GAME_PHASE.DEAD) {
          if (this.deathFreezeTimer <= 0) this.retryCheckpointOrRestart(false);
          return;
        }
        if (this.phase !== GAME_PHASE.PLAYING || this.transition || !this.player.alive) return;
        if (this.player.slashCooldown > 0) return;
        if (this.player.rollTimer > 0.08) return;
        this.player.rollTimer = 0;
        this.player.isPushingRam = false;

        const dir = aimDirOverride === -1 || aimDirOverride === 1 ? aimDirOverride : this.player.facing;
        this.player.facing = dir;
        this.player.aimDir = dir;
        this.player.slashTimer = TUNING.slashDuration;
        this.player.slashCooldown = TUNING.slashCooldown;
        this.player.slashHitIds = [];
        this.player.vx = dir * (this.torchLit ? TUNING.slashLitLunge : TUNING.slashDarkLunge);

        this.slashArcs.push({
          x: this.player.x + dir * (this.torchLit ? 32 : 28),
          y: -34,
          dir,
          angle: (Math.random() - 0.5) * 0.42,
          life: 0,
          maxLife: 0.19,
          isDeflect: false,
          scale: this.torchLit ? 1.0 : 0.94
        });
        emit('EVT_SLASH', { dir, lit: this.torchLit });
        this._evaluatePlayerSlash();
      },

      onRoll(dirOverride) {
        if (this.codexOpen) return;
        if (this.dialogue) {
          this.advanceDialogue();
          return;
        }
        if (this.phase === GAME_PHASE.BRIEFING) {
          this.startPlayingFromBriefing();
          return;
        }
        if (this.phase === GAME_PHASE.DEAD) {
          if (this.deathFreezeTimer <= 0) this.retryCheckpointOrRestart(false);
          return;
        }
        if (this.phase !== GAME_PHASE.PLAYING || this.transition || !this.player.alive) return;
        if (this.player.rollCooldown > 0 || this.player.rollTimer > 0) return;

        let dir = dirOverride;
        if (!dir) {
          if (this.input.left && !this.input.right) dir = -1;
          else if (this.input.right && !this.input.left) dir = 1;
          else dir = this.player.facing;
        }
        this.player.facing = dir;
        this.player.rollDir = dir;
        this.player.rollTimer = TUNING.rollDuration;
        // Dark Mode grants faster Shadow-Step roll cooldown!
        this.player.rollCooldown = this.torchLit ? TUNING.rollCooldownLit : TUNING.rollCooldownDark;
        this.player.invulnTimer = Math.max(this.player.invulnTimer, TUNING.rollDuration + 0.06);
        this.player.slashTimer = 0;
        this.player.isPushingRam = false;
        this._spawnParticles(this.torchLit ? 'dust' : 'ink', this.player.x, -12, 9);
        emit('EVT_ROLL', { dir });
      },

      onToggleTorch() {
        if (this.codexOpen || this.dialogue) return;
        if (this.phase !== GAME_PHASE.PLAYING || this.transition || !this.player.alive) return;
        if (this.torchToggleCooldown > 0) return;
        this.torchLit = !this.torchLit;
        this.torchToggleCooldown = TUNING.torchFlickerCooldown;
        if (this.torchLit) {
          this.stealthExposed = true;
          this.exposedTimer = TUNING.stealthCooldownSec;
        } else {
          // Fast transition into Dark Stealth! Instant if no enemy is looking directly at you!
          const seenNow = this.enemies.some(
            (e) => e.alive && e.type !== ENEMY_TYPE.SIEGE_BREAKER && this._canEnemySeeX(e, this.player.x)
          );
          if (!seenNow) {
            this.stealthExposed = false;
            this.exposedTimer = 0;
          } else {
            this.exposedTimer = TUNING.stealthCooldownSec;
          }
        }
        this._spawnParticles(this.torchLit ? 'ember' : 'dust', this.player.x + this.player.facing * 20, -44, 10);
        emit('EVT_TORCH_TOGGLE', { lit: this.torchLit });
      },

      setFormation(formId) {
        if (this.codexOpen || this.dialogue) return;
        if (this.phase !== GAME_PHASE.PLAYING || this.transition || !this.player.alive) return;
        if (!FORMATION_CONFIG[formId] || this.formation === formId) return;
        this.formation = formId;
        this.telemetry.formationSwitches += 1;
        const ringX = formId === FORMATION.ESCORT && this.ram.captured ? this.ram.x : this.player.x;
        this.commandRings.push({
          x: ringX,
          radius: 18,
          maxRadius: formId === FORMATION.SNAKE ? 145 : 116,
          color: formId === FORMATION.SNAKE ? SPEC.PALETTE.vermilionBright : SPEC.PALETTE.blade,
          life: 0,
          maxLife: 0.52
        });
        if (formId === FORMATION.SNAKE) {
          for (let i = 0; i < this.allies.length; i++) {
            if (this.allies[i].state === 'ENGAGED') {
              this.allies[i].state = 'PUSHING';
              this.allies[i].recallTimer = 0.7;
            }
          }
        }
        emit('EVT_FORMATION_CHANGE', { formation: formId });
      },

      cycleFormation() {
        const order = [FORMATION.ESCORT, FORMATION.CIRCLE, FORMATION.SNAKE];
        const next = order[(order.indexOf(this.formation) + 1) % order.length];
        this.setFormation(next);
      },

      onDeployAlly() {
        if (this.codexOpen || this.dialogue) return;
        if (this.phase !== GAME_PHASE.PLAYING || this.transition || !this.player.alive) return;
        const candidate = this.allies.find((a) => a.state === 'PUSHING' || a.state === 'RECALLING');
        if (!candidate) return;
        candidate.state = 'HOLDING';
        const anchorX = clamp(this.player.x - 10, 70, this.getAct().length - 90);
        candidate.x = anchorX;
        candidate.facing = -1;
        this.telemetry.alliesDeployed += 1;
        this.commandRings.push({
          x: anchorX,
          radius: 12,
          maxRadius: 72,
          color: SPEC.PALETTE.ember,
          life: 0,
          maxLife: 0.48
        });
        this._spawnParticles('dust', candidate.x, 0, 10);
        emit('EVT_ALLY_DEPLOY', { uid: candidate.uid, x: candidate.x });
      },

      onRecallAllies() {
        if (this.codexOpen || this.dialogue) return;
        if (this.phase !== GAME_PHASE.PLAYING || this.transition || !this.player.alive) return;
        let count = 0;
        for (let i = 0; i < this.allies.length; i++) {
          const a = this.allies[i];
          if (a.state === 'HOLDING' || a.state === 'ENGAGED') {
            a.state = 'RECALLING';
            a.recallTimer = 1.65;
            a.engagedEnemyUid = null;
            count += 1;
          }
        }
        this.commandRings.push({
          x: this.player.x,
          radius: 16,
          maxRadius: 185,
          color: SPEC.PALETTE.blade,
          life: 0,
          maxLife: 0.52
        });
        if (count > 0) {
          this.telemetry.alliesRecalled += count;
          emit('EVT_ALLY_RECALL', { count });
        } else {
          emit('EVT_FORMATION_CHANGE', { formation: this.formation });
        }
      },

      getSoldierCounts() {
        let pushing = 0;
        let holding = 0;
        let engaged = 0;
        let dead = 0;
        for (let i = 0; i < this.allies.length; i++) {
          const st = this.allies[i].state;
          if (st === 'PUSHING' || st === 'RECALLING') pushing++;
          else if (st === 'HOLDING') holding++;
          else if (st === 'ENGAGED') engaged++;
          else dead++;
        }
        return { pushing, holding, engaged, dead, alive: pushing + holding + engaged, total: this.allies.length };
      },

      // --- Visual FX Helpers ---
      _startTransition(form, durationSec, onMidpoint, label) {
        this.transition = {
          form,
          elapsed: 0,
          duration: Math.min(0.95, Math.max(0.32, durationSec)),
          midpointDone: false,
          onMidpoint: onMidpoint || null,
          label: label || ''
        };
        emit('EVT_SCENE_CUT', { form, label });
      },

      _stampSeal(text, subtext, heavy) {
        this.telemetry.sealCount += 1;
        this.activeSeal = {
          text,
          subtext: subtext || '',
          elapsed: 0,
          duration: 0.34,
          holdSec: heavy ? 0.65 : 0.42,
          heavy: Boolean(heavy)
        };
        this.screenShakeTimer = heavy ? 0.2 : 0.1;
        this.screenShakeMag = heavy ? 8 : 4;
        emit('EVT_SEAL_STAMP', { text, heavy: Boolean(heavy) });
      },

      _spawnParticles(kind, x, y, count, dirBias) {
        const bias = dirBias || 0;
        for (let i = 0; i < count; i++) {
          const ang = -Math.PI + Math.random() * Math.PI * 1.4;
          const spd = kind === 'ember' ? 45 + Math.random() * 140 : 95 + Math.random() * 270;
          this.particles.push({
            kind,
            x,
            y,
            vx: Math.cos(ang) * spd + bias * 140,
            vy: Math.sin(ang) * spd - (kind === 'ember' ? 100 : 75),
            size: kind === 'wood' ? 6 + Math.random() * 8 : kind === 'ink' ? 3 + Math.random() * 5 : 2.5 + Math.random() * 4,
            rot: Math.random() * Math.PI * 2,
            vrot: (Math.random() - 0.5) * 14,
            life: 0,
            maxLife: kind === 'ember' ? 0.42 + Math.random() * 0.45 : 0.28 + Math.random() * 0.34
          });
        }
      },

      _addCorpse(x, type, facing, isAlly) {
        this.corpses.push({
          x,
          type,
          isAlly: Boolean(isAlly),
          fallDir: x >= this.player.x ? 1 : -1
        });
        if (this.corpses.length > 28) this.corpses.shift();
      },

      // --- Act-1 Interactive Tutorial Director (Cleanly decoupled from character dialogues!) ---
      _updateAct1Tutorial() {
        if (this.actIndex !== 0 || this.tutorialDone || this.dialogue) return;
        const px = this.player.x;

        if (this.tutorialStep === 0) {
          const stealthGuard = this.enemies.find((e) => e.tutorialTag === 'STEALTH');
          if (!stealthGuard || !stealthGuard.alive || px > 660) {
            this.tutorialStep = 1;
            emit('EVT_TUTORIAL_DONE', { step: 0 });
          }
        } else if (this.tutorialStep === 1) {
          const deflectGuards = this.enemies.filter((e) => e.tutorialTag === 'DEFLECT' && e.alive);
          if (deflectGuards.length === 0 || px > 1060) {
            this.tutorialStep = 2;
            emit('EVT_TUTORIAL_DONE', { step: 1 });
          }
        } else if (this.tutorialStep === 2) {
          const switched = this.formation === FORMATION.CIRCLE || this.formation === FORMATION.SNAKE || this.telemetry.formationSwitches > 0;
          if ((switched && px > 1280) || px > 1380) {
            this.tutorialStep = 3;
            emit('EVT_TUTORIAL_DONE', { step: 2 });
          }
        } else if (this.tutorialStep === 3) {
          if (this.ram.captured) {
            this.tutorialStep = 4;
            emit('EVT_TUTORIAL_DONE', { step: 3 });
          }
        } else if (this.tutorialStep === 4) {
          if (this.telemetry.alliesDeployed > 0 || this.telemetry.alliesRecalled > 0 || this.ram.x > 2140) {
            this.tutorialStep = 5;
            this.tutorialDone = true;
            emit('EVT_TUTORIAL_DONE', { step: 4 });
          }
        }
      },

      // --- Main Fixed-Step Update ---
      update(rawDt) {
        const dt = Math.min(0.05, Math.max(0, rawDt));
        if (dt <= 0) return;

        if (this.codexOpen) return;

        if (this.invertFlashTimer > 0) this.invertFlashTimer = Math.max(0, this.invertFlashTimer - dt);
        if (this.screenShakeTimer > 0) this.screenShakeTimer = Math.max(0, this.screenShakeTimer - dt);
        if (this.torchToggleCooldown > 0) this.torchToggleCooldown = Math.max(0, this.torchToggleCooldown - dt);
        if (this.ram.hitFlash > 0) this.ram.hitFlash = Math.max(0, this.ram.hitFlash - dt);
        if (this.player.hurtFlash > 0) this.player.hurtFlash = Math.max(0, this.player.hurtFlash - dt);
        if (this.activeSeal) {
          this.activeSeal.elapsed += dt;
          if (this.activeSeal.elapsed >= this.activeSeal.duration + this.activeSeal.holdSec) {
            this.activeSeal = null;
          }
        }
        this._updateParticlesAndArcs(dt);

        if (this.dialogue) {
          const cur = this.dialogue.lines[this.dialogue.idx];
          if (!this.dialogue.doneTyping) {
            this.dialogue.charPos += dt * 48;
            this.dialogueBlipAccum += dt;
            if (this.dialogueBlipAccum >= 0.06) {
              this.dialogueBlipAccum = 0;
              emit('EVT_DIALOGUE_BLIP', { speaker: cur.speaker });
            }
            if (this.dialogue.charPos >= cur.text.length) {
              this.dialogue.charPos = cur.text.length;
              this.dialogue.doneTyping = true;
            }
          }
          this._updateCamera(dt);
          return;
        }

        if (this.hitstopTimer > 0) {
          this.hitstopTimer = Math.max(0, this.hitstopTimer - dt);
          return;
        }

        if (this.transition) {
          this.transition.elapsed += dt;
          if (!this.transition.midpointDone && this.transition.elapsed >= this.transition.duration * 0.46) {
            this.transition.midpointDone = true;
            if (this.transition.onMidpoint) this.transition.onMidpoint();
          }
          if (this.transition.elapsed >= this.transition.duration) {
            this.transition = null;
          }
          return;
        }

        if (this.phase === GAME_PHASE.BRIEFING) {
          this.briefingTimer += dt;
          this._updateCamera(dt);
          return;
        }

        if (this.phase === GAME_PHASE.DEAD) {
          if (this.deathFreezeTimer > 0) this.deathFreezeTimer = Math.max(0, this.deathFreezeTimer - dt);
          return;
        }

        if (this.phase !== GAME_PHASE.PLAYING) return;

        this.runElapsedSec += dt;
        this.actElapsedSec += dt;
        if (this.torchLit) this.telemetry.litSec += dt;
        else this.telemetry.darkSec += dt;
        if (this.formation === FORMATION.CIRCLE) this.telemetry.circleSec += dt;
        if (this.formation === FORMATION.SNAKE) this.telemetry.snakeSec += dt;
        if (!this.stealthExposed) this.telemetry.stealthSec += dt;

        // Fast 1.65s Stealth Recovery in Dark Mode!
        if (this.torchLit) {
          this.stealthExposed = true;
          this.exposedTimer = TUNING.stealthCooldownSec;
        } else if (this.exposedTimer > 0) {
          this.exposedTimer = Math.max(0, this.exposedTimer - dt);
          if (this.exposedTimer <= 0) {
            this.stealthExposed = false;
            for (let i = 0; i < this.enemies.length; i++) {
              const e = this.enemies[i];
              if (e.alive && e.type !== ENEMY_TYPE.SABOTEUR && e.type !== ENEMY_TYPE.SIEGE_BREAKER && Math.abs(e.x - this.player.x) > 190) {
                e.alerted = false;
                if (e.state === 'CHASE' || e.state === 'WINDUP') e.state = 'IDLE';
              }
            }
          }
        }

        for (let i = this.commandRings.length - 1; i >= 0; i--) {
          const r = this.commandRings[i];
          r.life += dt;
          r.radius = r.maxRadius * Math.min(1, r.life / (r.maxLife * 0.72));
          if (r.life >= r.maxLife) this.commandRings.splice(i, 1);
        }

        this._updatePlayer(dt);
        this._updateRamAndCapture(dt);
        this._updateAllies(dt);
        this._updateEnemies(dt);
        this._updateArrows(dt);
        this._updateOilBarrels(dt);
        this._updateMeteors(dt);
        this._updateBossHazards(dt);
        this._updateEndlessWaves(dt);
        this._updateAct1Tutorial();
        this._updateCamera(dt);
        this._checkActCompletion();
      },

      _updateParticlesAndArcs(dt) {
        for (let i = this.particles.length - 1; i >= 0; i--) {
          const p = this.particles[i];
          p.life += dt;
          if (p.life >= p.maxLife) {
            this.particles.splice(i, 1);
            continue;
          }
          p.x += p.vx * dt;
          p.y += p.vy * dt;
          p.vy += (p.kind === 'ember' ? -85 : 620) * dt;
          p.rot += p.vrot * dt;
        }
        for (let i = this.slashArcs.length - 1; i >= 0; i--) {
          this.slashArcs[i].life += dt;
          if (this.slashArcs[i].life >= this.slashArcs[i].maxLife) this.slashArcs.splice(i, 1);
        }
        for (let i = this.player.afterimages.length - 1; i >= 0; i--) {
          this.player.afterimages[i].life += dt;
          if (this.player.afterimages[i].life >= this.player.afterimages[i].maxLife) {
            this.player.afterimages.splice(i, 1);
          }
        }
      },

      _updatePlayer(dt) {
        const p = this.player;
        const act = this.getAct();

        if (p.slashCooldown > 0) p.slashCooldown = Math.max(0, p.slashCooldown - dt);
        if (p.rollCooldown > 0) p.rollCooldown = Math.max(0, p.rollCooldown - dt);
        if (p.invulnTimer > 0) p.invulnTimer = Math.max(0, p.invulnTimer - dt);

        const moveSpeed = this.torchLit ? TUNING.playerLitSpeed : TUNING.playerDarkSpeed;
        const rollSpeed = this.torchLit ? TUNING.rollLitSpeed : TUNING.rollDarkSpeed;
        p.isPushingRam = false;

        if (p.rollTimer > 0) {
          p.rollTimer = Math.max(0, p.rollTimer - dt);
          p.vx = p.rollDir * rollSpeed;
          p.afterimages.push({ x: p.x, facing: p.facing, life: 0, maxLife: 0.16 });
        } else if (p.slashTimer > 0) {
          p.slashTimer = Math.max(0, p.slashTimer - dt);
          p.vx *= Math.pow(0.025, dt);
          if (p.slashTimer > TUNING.slashDuration - TUNING.slashActiveEnd) {
            this._evaluatePlayerSlash();
          }
        } else {
          const move = (this.input.right ? 1 : 0) - (this.input.left ? 1 : 0);
          const nearRamRear =
            this.ram.captured &&
            p.x >= this.ram.x - TUNING.ramPushDist &&
            p.x <= this.ram.x + 42 &&
            this.input.right &&
            !this.input.left;

          if (nearRamRear) {
            p.isPushingRam = true;
            p.facing = 1;
            this.telemetry.playerPushSec += dt;
            const targetPushX = this.ram.x - 54;
            p.vx = p.x < targetPushX ? moveSpeed : Math.max(0, this.ram.vx);
            p.walkPhase += dt * (this.torchLit ? 12 : 9.5);
          } else {
            p.vx = move * moveSpeed;
            if (move !== 0) {
              p.facing = move;
              p.walkPhase += dt * (this.torchLit ? 13 : 11.5);
            }
          }
        }

        let nextX = clamp(p.x + p.vx * dt, 54, act.length - 70);
        if (p.rollTimer <= 0) {
          for (let i = 0; i < this.barricades.length; i++) {
            const b = this.barricades[i];
            if (b.broken) continue;
            if (p.x < b.x - 24 && nextX >= b.x - 24) nextX = b.x - 24;
            if (p.x > b.x + 24 && nextX <= b.x + 24) nextX = b.x + 24;
          }
        }
        p.x = nextX;

        if (this.input.mouseActive) {
          this.torchAimX = this.input.mouseWorldX;
          p.aimDir = this.input.mouseWorldX >= p.x ? 1 : -1;
        } else {
          this.torchAimX = p.x + p.facing * 240;
          p.aimDir = p.facing;
        }

        if (this.torchLit && Math.random() < dt * 10) {
          this._spawnParticles('ember', p.x + p.facing * 20, -48, 1);
        }
      },

      _healOneArmor() {
        if (this.player.hp < this.player.maxHp) {
          this.player.hp += 1;
        }
      },

      _evaluatePlayerSlash() {
        const p = this.player;
        const slashReach = this.torchLit ? TUNING.slashLitRange : TUNING.slashDarkRange;
        const reachMin = p.facing > 0 ? p.x - 24 : p.x - slashReach;
        const reachMax = p.facing > 0 ? p.x + slashReach : p.x + 24;

        // 1. BAT BACK GIANT'S FLYING FIRE-OIL BARRELS!
        for (let i = 0; i < this.oilBarrels.length; i++) {
          const b = this.oilBarrels[i];
          if (b.reflected) continue;
          const dx = b.x - (p.x + p.facing * 24);
          const dy = b.y - -46;
          if (dx * dx + dy * dy <= 165 * 165) {
            b.reflected = true;
            this.telemetry.barrelsReflected += 1;
            const boss = this.getBoss();
            if (boss && boss.alive) {
              const targetX = boss.x;
              const targetY = -200; // Flies straight UP into the Giant's glowing masked face in the chasm!
              const dxB = targetX - b.x;
              const dyB = targetY - b.y;
              const dist = Math.hypot(dxB, dyB) || 1;
              b.vx = (dxB / dist) * 840;
              b.vy = (dyB / dist) * 840;
            } else {
              b.vx = p.facing * 720;
              b.vy = -420;
            }
            this.hitstopTimer = TUNING.hitstopDeflect;
            this.invertFlashTimer = 0.055;
            this.screenShakeTimer = 0.18;
            this.screenShakeMag = 9;
            this.slashArcs.push({ x: b.x, y: b.y, dir: p.facing, angle: -0.35, life: 0, maxLife: 0.25, isDeflect: true, scale: 1.2 });
            this._spawnParticles('spark', b.x, b.y, 20, p.facing);
            this._spawnParticles('ember', b.x, b.y, 14, p.facing);
            emit('EVT_BARREL_REFLECT', { x: b.x, y: b.y });
          }
        }

        // 2. DEFLECT OR SHATTER GIANT BOSS'S LEFT IRON FIST!
        const boss = this.getBoss();
        if (boss && boss.alive && this.bossActive && boss.leftFist && !p.slashHitIds.includes(boss.uid)) {
          const lf = boss.leftFist;
          if (Math.abs(lf.x - p.x) <= 136) {
            if (lf.state === 'GLINT' || lf.state === 'SLAM') {
              p.slashHitIds.push(boss.uid);
              this.telemetry.parryKills += 1;
              this._healOneArmor();
              this.hitstopTimer = 0.15;
              this.invertFlashTimer = 0.065;
              this.screenShakeTimer = 0.22;
              this.screenShakeMag = 11;
              this.slashArcs.push({ x: lf.x, y: -48, dir: p.facing, angle: -0.35, life: 0, maxLife: 0.28, isDeflect: true, scale: 1.35 });
              this._spawnParticles('spark', lf.x, -48, 30, p.facing);
              emit('EVT_PARRY_DEFLECT', { enemyType: ENEMY_TYPE.SIEGE_BREAKER, x: lf.x });
              lf.state = 'STUCK_VULNERABLE';
              lf.y = -26;
              lf.timer = TUNING.bossFistStaggerSec;
              lf.hitFlash = 0.3;
              this._stampSeal('震拳', '', false);
            } else if (lf.state === 'STUCK_VULNERABLE') {
              p.slashHitIds.push(boss.uid);
              lf.state = 'RECOVER';
              lf.timer = 0.7;
              this._crackBossSeal(boss, 'FIST_BREAK');
            }
          }
        }

        // 3. DEFLECT INCOMING ARROWS
        for (let i = 0; i < this.arrows.length; i++) {
          const ar = this.arrows[i];
          if (ar.deflected) continue;
          const dx = ar.x - (p.x + p.facing * 24);
          const dy = ar.y - -36;
          if (dx * dx + dy * dy <= TUNING.deflectRadius * TUNING.deflectRadius) {
            ar.deflected = true;
            if (ar.targetKind === 'ALLY' || ar.targetKind === 'RAM') {
              this.telemetry.arrowsSavedAllies += 1;
            }
            const shooter = this.enemies.find((e) => e.uid === ar.ownerUid && e.alive);
            if (shooter) {
              const tx = shooter.x - ar.x;
              const ty = (shooter.yOffset - 36) - ar.y;
              const dist = Math.hypot(tx, ty) || 1;
              ar.vx = (tx / dist) * TUNING.deflectedArrowSpeed;
              ar.vy = (ty / dist) * TUNING.deflectedArrowSpeed;
            } else {
              ar.vx = -ar.vx * 1.65;
              ar.vy = -ar.vy * 1.65;
            }
            this.telemetry.arrowDeflects += 1;
            this.hitstopTimer = TUNING.hitstopDeflect;
            this.invertFlashTimer = 0.045;
            this.screenShakeTimer = 0.16;
            this.screenShakeMag = 8;
            this.slashArcs.push({ x: ar.x, y: ar.y, dir: p.facing, angle: 0, life: 0, maxLife: 0.24, isDeflect: true, scale: 1 });
            this._spawnParticles('spark', ar.x, ar.y, 18, p.facing);
            emit('EVT_ARROW_DEFLECT', { x: ar.x, y: ar.y });
          }
        }

        // 4. HIT, PARRY, OR DARK-SHADOW-ASSASSINATE FIELD ENEMIES!
        for (let i = 0; i < this.enemies.length; i++) {
          const e = this.enemies[i];
          if (!e.alive || e.type === ENEMY_TYPE.ARCHER || e.type === ENEMY_TYPE.SIEGE_BREAKER) continue;
          if (p.slashHitIds.includes(e.uid)) continue;

          // DARK SHADOW AMBUSH: Longer 146px reach on unalerted enemies in Dark Mode — ignores shields & guard!
          const distToE = Math.abs(e.x - p.x);
          const inDir = (e.x - p.x) * p.facing >= -20;
          if (!this.torchLit && !e.alerted && inDir && distToE <= TUNING.stealthAmbushRange) {
            p.slashHitIds.push(e.uid);
            // Sleek shadow-dash lunge right through target!
            p.afterimages.push({ x: p.x, facing: p.facing, life: 0, maxLife: 0.18 });
            p.x = clamp(e.x - p.facing * 24, 54, this.getAct().length - 70);
            this.telemetry.stealthKills += 1;
            this.telemetry.backstabs += 1;
            this._healOneArmor();
            this._killEnemy(e, 'STEALTH');
            continue;
          }

          if (e.x < reachMin - 20 || e.x > reachMax + 20) continue;
          p.slashHitIds.push(e.uid);

          const hittingFromFront = (p.x < e.x && e.facing < 0) || (p.x > e.x && e.facing > 0);

          // A. PERFECT DEFLECT COUNTER (heals 1 armor on slick parry!)
          if (e.state === 'GLINT' || e.state === 'STRIKE') {
            this.telemetry.parryKills += 1;
            this._healOneArmor();
            if (e.type === ENEMY_TYPE.SHIELD_KNIGHT && !hittingFromFront) this.telemetry.backstabs += 1;
            this.hitstopTimer = TUNING.hitstopDeflect;
            this.invertFlashTimer = 0.055;
            this.screenShakeTimer = 0.19;
            this.screenShakeMag = 10;
            this.slashArcs.push({ x: e.x, y: -38, dir: p.facing, angle: -0.35, life: 0, maxLife: 0.26, isDeflect: true, scale: 1.1 });
            this._spawnParticles('spark', e.x, -38, 22, p.facing);
            emit('EVT_PARRY_DEFLECT', { enemyType: e.type, x: e.x });
            this._killEnemy(e, 'PARRY');
            continue;
          }

          // B. SHIELD KNIGHT frontal block
          if (e.type === ENEMY_TYPE.SHIELD_KNIGHT && !e.shieldBroken && hittingFromFront) {
            this.telemetry.enemyBlockedUs += 1;
            e.hitFlash = 0.14;
            p.vx = -p.facing * 180;
            this.screenShakeTimer = 0.08;
            this.screenShakeMag = 4;
            this._spawnParticles('spark', e.x + e.facing * 20, -34, 12, -p.facing);
            emit('EVT_SHIELD_CLANG', { x: e.x });
            continue;
          }

          // C. HALBERDIER frontal parry & generous glint riposte
          if (e.type === ENEMY_TYPE.HALBERDIER && hittingFromFront && (e.state === 'IDLE' || e.state === 'CHASE')) {
            this.telemetry.enemyBlockedUs += 1;
            e.hitFlash = 0.14;
            p.vx = -p.facing * 180;
            e.state = 'WINDUP';
            e.stateTimer = 0.42;
            e.comboCount = 1;
            e.hasHitPlayer = false;
            this.screenShakeTimer = 0.09;
            this.screenShakeMag = 4.5;
            this._spawnParticles('spark', e.x + e.facing * 18, -38, 14, -p.facing);
            emit('EVT_ENEMY_PARRY_YOU', { x: e.x });
            continue;
          }

          // D. Clean kill
          if (!hittingFromFront && (e.type === ENEMY_TYPE.SHIELD_KNIGHT || e.type === ENEMY_TYPE.HALBERDIER)) {
            this.telemetry.backstabs += 1;
          }
          if (e.type === ENEMY_TYPE.SABOTEUR) {
            this.telemetry.saboteursStopped += 1;
          }
          this._killEnemy(e, 'SLASH');
        }

        // 5. CHOP BARRICADES
        for (let i = 0; i < this.barricades.length; i++) {
          const b = this.barricades[i];
          if (b.broken || p.slashHitIds.includes(b.uid)) continue;
          if (b.x >= reachMin - 18 && b.x <= reachMax + 18) {
            p.slashHitIds.push(b.uid);
            b.hp -= 1;
            b.hitFlash = 0.16;
            this._spawnParticles('wood', b.x, -26, 14, p.facing);
            if (b.hp <= 0) {
              b.broken = true;
              this.hitstopTimer = 0.05;
              this.screenShakeTimer = 0.12;
              this.screenShakeMag = 5;
            }
            emit('EVT_WOOD_CHOP', { broken: b.broken });
          }
        }

        // 5B. CHOP BOSS DROPPED IRON ROAD-WEDGE SPIKES (2 hits clears Ram halt!)
        for (let i = this.ironSpikes.length - 1; i >= 0; i--) {
          const sp = this.ironSpikes[i];
          if (sp.falling || p.slashHitIds.includes(sp.uid)) continue;
          if (sp.x >= reachMin - 24 && sp.x <= reachMax + 24) {
            p.slashHitIds.push(sp.uid);
            sp.hp -= 1;
            sp.hitFlash = 0.18;
            this._spawnParticles('spark', sp.x, -26, 18, p.facing);
            emit('EVT_SHIELD_CLANG', { x: sp.x });
            if (sp.hp <= 0) {
              this._spawnParticles('spark', sp.x, -30, 26, p.facing);
              this._spawnParticles('ember', sp.x, -24, 12, p.facing);
              this.ironSpikes.splice(i, 1);
              this.hitstopTimer = 0.06;
              this.screenShakeTimer = 0.14;
              this.screenShakeMag = 6;
            }
          }
        }

        // 6. BREAK ACT-2 RESCUE CAGE
        if (this.cage && !this.cage.rescued && !p.slashHitIds.includes(this.cage.uid)) {
          if (this.cage.x >= reachMin - 24 && this.cage.x <= reachMax + 24) {
            p.slashHitIds.push(this.cage.uid);
            this.cage.rescued = true;
            const bonus = this.cage.bonusAllies || 2;
            this.telemetry.alliesRescued += bonus;
            this._spawnParticles('wood', this.cage.x, -34, 24, p.facing);
            for (let k = 0; k < bonus; k++) {
              this.allies.push(this._makeAlly(this.allies.length, this.cage.x - k * 24));
            }
            this._stampSeal('救出工兵', `+${bonus}`, false);
            emit('EVT_ALLY_RESCUE', { count: bonus });
          }
        }

        // 7. ACT-1 SEIZE RAM CHAINS
        if (!this.ram.captured && Math.abs(this.ram.x - (p.x + p.facing * 20)) <= 116) {
          this._captureSiegeRam();
        }
      },

      _crackBossSeal(boss, style) {
        if (!boss || !boss.alive) return;
        boss.hp = Math.max(0, boss.hp - 1);
        this.telemetry.bossSealsBroken += 1;
        if (style === 'FIST_BREAK') this.telemetry.bossFistBreaks += 1;
        boss.hitFlash = 0.4;
        this.hitstopTimer = 0.15;
        this.invertFlashTimer = 0.075;
        this.screenShakeTimer = 0.30;
        this.screenShakeMag = 13;
        this._spawnParticles('spark', boss.x, -180, 34, 1);
        this._spawnParticles('ember', boss.x, -170, 24, 1);
        this._spawnParticles('crimson', boss.x, -160, 18, 1);
        // Shattering a Giant Seal blasts apart any planted Iron Road-Wedge Spikes!
        this.ironSpikes = [];
        emit('EVT_BOSS_SEAL_BREAK', { hp: boss.hp, style });

        if (boss.hp <= 0) {
          boss.alive = false;
          this.oilBarrels = [];
          this.meteors = [];
          this.tarPools = [];
          this.ironSpikes = [];
          this.bossDownPlayed = true;
          this.telemetry.kills += 1;
          this._stampSeal('巨监坠渊', '', true);
          this.queueDialogue(DIALOGUES.ACT3_BOSS_DOWN);
          return;
        }

        this._stampSeal('碎印', `${boss.hp}/${boss.maxHp}`, false);
        if (boss.hp === 2 && !this.bossPhaseDialogues.p2) {
          this.bossPhaseDialogues.p2 = true;
          this.queueDialogue(DIALOGUES.ACT3_BOSS_P2);
        } else if (boss.hp === 1 && !this.bossPhaseDialogues.p3) {
          this.bossPhaseDialogues.p3 = true;
          this.queueDialogue(DIALOGUES.ACT3_BOSS_P3);
        }
      },

      _killEnemy(e, style) {
        e.alive = false;
        this.telemetry.kills += 1;
        this.hitstopTimer = style === 'PARRY' ? TUNING.hitstopDeflect : TUNING.hitstopKill;
        this.screenShakeTimer = style === 'PARRY' ? 0.18 : 0.10;
        this.screenShakeMag = style === 'PARRY' ? 9 : 4.5;
        this._spawnParticles('ink', e.x, e.yOffset - 36, 16, this.player.facing);
        this._spawnParticles('crimson', e.x, e.yOffset - 38, 9, this.player.facing);
        if (e.type === ENEMY_TYPE.SABOTEUR) {
          this._spawnParticles('ember', e.x, -30, 14, this.player.facing);
        }
        this._addCorpse(e.x, e.type, e.facing, false);
        emit('EVT_KILL', { enemyType: e.type, style });
      },

      _captureSiegeRam() {
        if (this.ram.captured) return;
        this.ram.captured = true;
        this.waveTimer = 4.2;
        this._spawnParticles('spark', this.ram.x, -30, 24);
        this._stampSeal('夺械', '', true);
        if (this.actIndex === 0 && !this.tutorialFlags.pursuitShown) {
          this.tutorialFlags.pursuitShown = true;
          this.tutorialStep = 4;
          this.queueDialogue(DIALOGUES.ACT1_SEIZE);
        }
        emit('EVT_SEIZE_COMPLETE', { x: this.ram.x });
      },

      _damageRam(amount, reasonText) {
        if (!this.ram.captured || this.phase !== GAME_PHASE.PLAYING) return;
        this.ram.durability = Math.max(0, this.ram.durability - amount);
        this.ram.hitFlash = 0.28;
        this.screenShakeTimer = 0.22;
        this.screenShakeMag = 9;
        this._spawnParticles('wood', this.ram.x, -38, 16, -0.5);
        emit('EVT_RAM_HIT', { durability: this.ram.durability });
        if (this.ram.durability <= 0) {
          this._killPlayer('载重损毁', reasonText || '攻城木锤彻底损毁，破城失败。');
        }
      },

      _damagePlayer(dmg, causeTitle, detail) {
        const p = this.player;
        if (!p.alive || this.phase !== GAME_PHASE.PLAYING || p.invulnTimer > 0) return;
        p.hp = Math.max(0, p.hp - dmg);
        p.hurtFlash = 0.45;
        this.screenShakeTimer = 0.22;
        this.screenShakeMag = 9;
        this._spawnParticles('crimson', p.x, -36, 16);

        if (p.hp > 0) {
          p.invulnTimer = TUNING.playerHurtInvuln;
          this.hitstopTimer = 0.06;
          emit('EVT_ALLY_HIT', { playerHurt: true, hp: p.hp });
          return;
        }
        this._killPlayer(causeTitle, detail);
      },

      _updateRamAndCapture(dt) {
        const act = this.getAct();
        const ram = this.ram;

        if (!ram.captured) {
          const nearbyGuards = this.enemies.filter(
            (e) => e.alive && e.type !== ENEMY_TYPE.ARCHER && Math.abs(e.x - ram.x) < 260
          );
          if (nearbyGuards.length === 0 && Math.abs(this.player.x - ram.x) < 120) {
            this._captureSiegeRam();
          }
          ram.vx = 0;
          return;
        }

        // Act 3 Background Giant Boss rises from the chasm!
        if (act.hasBoss && !this.bossIntroPlayed && (ram.x >= (act.bossTriggerX || 980) || this.player.x >= 1120)) {
          this.bossActive = true;
          this.bossIntroPlayed = true;
          const boss = this.getBoss();
          if (boss && boss.alive) {
            boss.x = clamp(ram.x + 210, 1180, act.length - 200);
            boss.riseProgress = 0.15;
            boss.bossCycleTimer = 0.9;
          }
          this.screenShakeTimer = 0.40;
          this.screenShakeMag = 11;
          emit('EVT_BOSS_SLAM', { intro: true });
          this.queueDialogue(DIALOGUES.ACT3_BOSS_INTRO);
        }

        if (ram.burningTimer > 0) {
          ram.burningTimer = Math.max(0, ram.burningTimer - dt);
          if (Math.random() < dt * 14) {
            this._spawnParticles('ember', ram.x + (Math.random() - 0.5) * 70, -64, 1);
          }
        }
        if (ram.stunTimer > 0) {
          ram.stunTimer = Math.max(0, ram.stunTimer - dt);
        }

        // Check if Ram is rolling through a sticky burning Oil-Tar Pool -> slows to 0.38x!
        ram.inTar = this.tarPools.some((tp) => Math.abs(ram.x - tp.x) <= tp.halfW + 32);

        // Ram smashing across Giant's STUCK_VULNERABLE fist cracks a Boss Iron Seal when moving fast!
        const boss = this.getBoss();
        if (boss && boss.alive && boss.leftFist && boss.leftFist.state === 'STUCK_VULNERABLE' && ram.vx > 80) {
          if (Math.abs(boss.leftFist.x - ram.x) < 76) {
            boss.leftFist.state = 'RECOVER';
            boss.leftFist.timer = 0.7;
            this._crackBossSeal(boss, 'FIST_BREAK');
          }
        }

        // Check Boss Iron Road-Wedge Spike halting Ram right ahead!
        const blockedBySpike = this.ironSpikes.some((sp) => !sp.falling && sp.x > ram.x && sp.x - ram.x < 94);

        // IMPORTANT: Background Giant Boss torso NEVER blocks the gate; only choppable Iron Spikes / enemies / wheel stun do!
        const blockers = this.enemies.filter(
          (e) =>
            e.alive &&
            ((e.type === ENEMY_TYPE.PURSUER && Math.abs(e.x - (ram.x - 62)) < 50) ||
              (e.type === ENEMY_TYPE.SHIELD_KNIGHT && e.x > ram.x && e.x - ram.x < 96))
        );
        ram.blockedByEnemy = blockers.length > 0 || blockedBySpike || ram.stunTimer > 0;

        let blockedByBarricade = false;
        for (let i = 0; i < this.barricades.length; i++) {
          const b = this.barricades[i];
          if (b.broken) continue;
          if (b.x > ram.x && b.x - ram.x < 92) {
            if (!b.heavy && this.torchLit && ram.effectiveManpower >= 2.0) {
              b.broken = true;
              this.screenShakeTimer = 0.16;
              this.screenShakeMag = 7;
              this._spawnParticles('wood', b.x, -28, 22, 1);
              emit('EVT_WOOD_CHOP', { broken: true, ramCrush: true });
            } else {
              blockedByBarricade = true;
            }
          }
        }

        let soldierPushPower = 0;
        if (this.formation !== FORMATION.SNAKE) {
          const fMult = this.formation === FORMATION.CIRCLE ? TUNING.circlePushMult : 1.0;
          for (let i = 0; i < this.allies.length; i++) {
            const a = this.allies[i];
            if (a.state === 'PUSHING' && Math.abs(a.x - ram.x) <= 165) {
              soldierPushPower += TUNING.ramSoldierManpower * fMult;
            }
          }
        }
        const playerPushPower = this.player.isPushingRam ? TUNING.ramPlayerManpower : 0;
        const manpower = playerPushPower + soldierPushPower;
        ram.effectiveManpower = manpower;

        if (!ram.blockedByEnemy && !blockedByBarricade && manpower > 0) {
          const unitSpd = this.torchLit ? TUNING.ramLitUnitSpeed : TUNING.ramDarkUnitSpeed;
          const cap = this.torchLit ? TUNING.ramMaxSpeedLit : TUNING.ramMaxSpeedDark;
          const surgeMult = this.bossDownPlayed ? 1.4 : 1.0;
          const tarSlow = ram.inTar ? 0.38 : 1.0;
          ram.vx = Math.min(cap * surgeMult, manpower * unitSpd * surgeMult) * tarSlow;
          ram.x = clamp(ram.x + ram.vx * dt, 100, act.length - 60);
          ram.wheelAngle += (ram.vx * dt) / 22;

          if (ram.inTar && Math.random() < dt * 12) {
            this._spawnParticles('ink', ram.x - 30 + Math.random() * 60, 0, 1, -0.4);
          }
          if (this.torchLit && ram.vx > 60) {
            ram.chargeSparksTimer += dt;
            if (ram.chargeSparksTimer >= 0.08) {
              ram.chargeSparksTimer = 0;
              this._spawnParticles('ember', ram.x + 56, -42, 2, -0.5);
              this._spawnParticles('dust', ram.x - 42, 0, 1, -1);
            }
          }
        } else {
          ram.vx = 0;
        }
      },

      _updateAllies(dt) {
        const act = this.getAct();
        const form = this.formation;
        const activeFormAllies = this.allies.filter((x) => x.state === 'PUSHING' || x.state === 'RECALLING');

        for (let i = 0; i < this.allies.length; i++) {
          const a = this.allies[i];
          if (a.state === 'DEAD') continue;
          if (a.atkCooldown > 0) a.atkCooldown = Math.max(0, a.atkCooldown - dt);
          if (a.hitFlash > 0) a.hitFlash = Math.max(0, a.hitFlash - dt);
          if (a.clashAnim > 0) a.clashAnim = Math.max(0, a.clashAnim - dt);
          if (a.recallTimer > 0) a.recallTimer = Math.max(0, a.recallTimer - dt);

          if (this.ram.captured && a.state === 'ENGAGED' && this.ram.x - a.x > TUNING.allyDropOffDist) {
            a.state = 'DEAD';
            this.telemetry.alliesAbandoned += 1;
            this._stampSeal('掉队', '', false);
            emit('EVT_ALLY_FALL', { x: a.x, abandoned: true });
            continue;
          }

          const rank = Math.max(0, activeFormAllies.indexOf(a));
          let slotX = this.player.x - 44 - rank * 22;
          let slotFacing = this.player.facing;
          if (form === FORMATION.ESCORT) {
            slotX = this.ram.captured ? this.ram.x - 52 - rank * 20 : this.player.x - 46 - rank * 22;
            slotFacing = 1;
          } else if (form === FORMATION.CIRCLE) {
            const side = rank % 2 === 0 ? -1 : 1;
            const ringStep = Math.floor(rank / 2);
            slotX = clamp(this.player.x + side * (26 + ringStep * 20), 45, act.length - 65);
            slotFacing = side;
          } else if (form === FORMATION.SNAKE) {
            const trailDir = -this.player.facing;
            slotX = clamp(this.player.x + trailDir * (42 + rank * 38), 45, act.length - 65);
            slotFacing = this.player.facing;
          }

          if (a.state === 'RECALLING') {
            const diff = slotX - a.x;
            if (Math.abs(diff) <= 22 || a.recallTimer <= 0) {
              a.state = 'PUSHING';
            } else {
              a.x = clamp(a.x + Math.sign(diff) * 350 * dt, 40, act.length - 75);
              a.facing = diff >= 0 ? 1 : -1;
              a.walkPhase += dt * 14;
            }
            continue;
          }

          if (a.state === 'PUSHING') {
            const diff = slotX - a.x;
            const moveBase =
              form === FORMATION.SNAKE
                ? (this.torchLit ? 370 : 340) * TUNING.snakeSpeedMult
                : form === FORMATION.CIRCLE
                  ? this.torchLit ? 430 : 390
                  : this.torchLit ? 320 : 275;

            if (Math.abs(diff) > 8) {
              const spd = Math.min(moveBase, Math.abs(diff) * 5.2 + 95);
              a.x = clamp(a.x + Math.sign(diff) * spd * dt, 40, act.length - 75);
              a.facing = form === FORMATION.SNAKE ? this.player.facing : diff >= 0 ? 1 : -1;
              a.walkPhase += dt * (form === FORMATION.SNAKE ? 16 : 11);
            } else {
              a.facing = slotFacing;
            }

            if (form === FORMATION.SNAKE) {
              const target = this.enemies.find(
                (e) => e.alive && e.type !== ENEMY_TYPE.ARCHER && e.type !== ENEMY_TYPE.SIEGE_BREAKER && Math.abs(e.x - a.x) <= 70
              );
              if (target && a.atkCooldown <= 0) {
                a.atkCooldown = 0.52;
                a.clashAnim = 0.24;
                target.hitFlash = 0.16;
                target.alerted = true;
                target.vx = this.player.facing * 220;
                this._spawnParticles('spark', (a.x + target.x) * 0.5, -34, 12, this.player.facing);
                this.slashArcs.push({
                  x: a.x + this.player.facing * 26,
                  y: -32,
                  dir: this.player.facing,
                  angle: 0,
                  life: 0,
                  maxLife: 0.14,
                  isDeflect: false,
                  scale: 0.62
                });
                emit('EVT_ALLY_CLASH', { x: a.x });
                target.hp -= TUNING.snakeBurstDmg;
                if (target.hp <= 0) {
                  target.alive = false;
                  this.telemetry.kills += 1;
                  this.telemetry.snakeKills += 1;
                  if (target.type === ENEMY_TYPE.SABOTEUR) this.telemetry.saboteursStopped += 1;
                  this._spawnParticles('ink', target.x, -34, 12, this.player.facing);
                  this._addCorpse(target.x, target.type, target.facing, false);
                }
              }
            } else if (form === FORMATION.CIRCLE) {
              const target = this.enemies.find(
                (e) => e.alive && e.type !== ENEMY_TYPE.ARCHER && e.type !== ENEMY_TYPE.SIEGE_BREAKER && e.alerted && Math.abs(e.x - a.x) <= 58
              );
              if (target && a.atkCooldown <= 0) {
                a.atkCooldown = 0.82;
                a.clashAnim = 0.20;
                target.hitFlash = 0.14;
                this._spawnParticles('spark', (a.x + target.x) * 0.5, -34, 8);
                emit('EVT_ALLY_CLASH', { x: a.x });
                target.hp -= target.type === ENEMY_TYPE.SABOTEUR ? 1.0 : 0.5;
                if (target.hp <= 0) {
                  target.alive = false;
                  this.telemetry.kills += 1;
                  if (target.type === ENEMY_TYPE.SABOTEUR) this.telemetry.saboteursStopped += 1;
                  this._spawnParticles('ink', target.x, -32, 10, a.facing);
                  this._addCorpse(target.x, target.type, target.facing, false);
                }
              }
            } else {
              const threat = this.enemies.find(
                (e) =>
                  e.alive &&
                  e.alerted &&
                  e.type !== ENEMY_TYPE.ARCHER &&
                  e.type !== ENEMY_TYPE.SABOTEUR &&
                  e.type !== ENEMY_TYPE.SIEGE_BREAKER &&
                  Math.abs(e.x - a.x) <= TUNING.allyEntangleRange
              );
              if (threat && a.recallTimer <= 0) {
                a.state = 'ENGAGED';
                a.engagedEnemyUid = threat.uid;
                a.facing = threat.x >= a.x ? 1 : -1;
                continue;
              }
            }
          } else if (a.state === 'ENGAGED' || a.state === 'HOLDING') {
            const target = this.enemies.find(
              (e) =>
                e.alive &&
                e.type !== ENEMY_TYPE.ARCHER &&
                e.type !== ENEMY_TYPE.SIEGE_BREAKER &&
                (a.state === 'HOLDING' || e.type !== ENEMY_TYPE.SABOTEUR) &&
                Math.abs(e.x - a.x) < 76
            );

            if (!target) {
              if (a.state === 'ENGAGED') {
                a.state = 'PUSHING';
                a.engagedEnemyUid = null;
              } else {
                a.facing = -1;
              }
              continue;
            }

            a.facing = target.x >= a.x ? 1 : -1;
            if (a.atkCooldown <= 0) {
              a.atkCooldown = a.state === 'HOLDING' ? 0.85 : 0.98;
              a.clashAnim = 0.22;
              target.hitFlash = 0.14;
              this._spawnParticles('spark', (a.x + target.x) * 0.5, -34, 9);
              emit('EVT_ALLY_CLASH', { x: a.x });

              const dmg = target.type === ENEMY_TYPE.SABOTEUR ? 1.0 : target.type === ENEMY_TYPE.SHIELD_KNIGHT ? 0.35 : 0.55;
              target.hp -= dmg;
              if (target.hp <= 0) {
                target.alive = false;
                this.telemetry.kills += 1;
                if (target.type === ENEMY_TYPE.SABOTEUR) this.telemetry.saboteursStopped += 1;
                this._spawnParticles('ink', target.x, -32, 10, a.facing);
                this._addCorpse(target.x, target.type, target.facing, false);
              }
            }
          }
        }
      },

      _damageAlly(ally, rawDmg, source) {
        if (!ally || ally.state === 'DEAD') return;
        let dmg = rawDmg;
        if (this.formation === FORMATION.CIRCLE && ally.state === 'PUSHING') {
          dmg *= source === 'ARROW' ? 0.25 : 0.45;
          this._spawnParticles('spark', ally.x, -42, 6);
          emit('EVT_SHIELD_CLANG', { x: ally.x });
        } else if (this.formation === FORMATION.SNAKE && ally.state === 'PUSHING' && source === 'ARROW') {
          dmg *= 1.15;
        } else if (source === 'MELEE' && ally.state === 'HOLDING') {
          dmg *= 0.50;
        }

        ally.hp -= dmg;
        ally.hitFlash = 0.24;
        this._spawnParticles(source === 'ARROW' ? 'crimson' : 'spark', ally.x, -34, 9);
        emit('EVT_ALLY_HIT', { hp: ally.hp, x: ally.x });

        if (ally.hp <= 0) {
          ally.state = 'DEAD';
          if (source === 'ARROW') this.telemetry.alliesLostArrows += 1;
          else this.telemetry.alliesLostCombat += 1;
          this._spawnParticles('crimson', ally.x, -34, 18);
          this._addCorpse(ally.x, 'ALLY', ally.facing, true);
          this._stampSeal('折损', '', false);
          emit('EVT_ALLY_FALL', { x: ally.x, source });
        }
      },

      _getEnemyVisionRange(e) {
        if (this.torchLit) return TUNING.visionLitRadius;
        if (e.type === ENEMY_TYPE.ARCHER) return TUNING.visionDarkArcher;
        return this.formation === FORMATION.CIRCLE ? TUNING.visionDarkCircleFront : TUNING.visionDarkFront;
      },

      _canEnemySeeX(e, targetX, isAlly) {
        const dx = targetX - e.x;
        const dist = Math.abs(dx);
        if (this.torchLit) return dist <= TUNING.visionLitRadius;
        // Archers are COMPLETELY BLIND when player is Dark Stealthed!
        if (e.type === ENEMY_TYPE.ARCHER && !this.stealthExposed) return false;
        const vr = this._getEnemyVisionRange(e);
        if (dist > vr) return false;
        const bumpDist = isAlly ? 16 : 26;
        if (dist <= bumpDist) return true;
        return dx * e.facing > 0;
      },

      _alertEnemy(e) {
        if (!e.alerted) {
          e.alerted = true;
          e.alertPopTimer = 1.0;
          emit('EVT_ENEMY_ALERT', { type: e.type, x: e.x });
        }
        this.stealthExposed = true;
        this.exposedTimer = TUNING.stealthCooldownSec;
      },

      // --- Dead-Cells-Giant Style Background Colossus Boss AI (Fierce Dual-Hand Combos + Gate Rage!) ---
      _updateGiantBoss(boss, dt) {
        if (!boss.alive || !this.bossActive) return;
        const act = this.getAct();
        const ram = this.ram;

        boss.riseProgress = Math.min(1, boss.riseProgress + dt * 1.6);

        const desiredTorsoX = clamp(ram.x + 175, 1120, act.length - 190);
        boss.x += (desiredTorsoX - boss.x) * Math.min(1, dt * 2.8);

        const lf = boss.leftFist;
        const rh = boss.rightHand;
        if (lf.hitFlash > 0) lf.hitFlash = Math.max(0, lf.hitFlash - dt);

        // Escalates into fierce Rage tempo when Seals break OR when player tries to rush final third of bridge!
        const phase = boss.maxHp - boss.hp + 1; // 1, 2, 3
        const gateRage = ram.x >= 2050;
        const intense = phase >= 2 || gateRage;
        const tempoRest = phase === 3 || gateRage ? 0.24 : phase === 2 ? 0.34 : 0.48;

        const idleLeftX = boss.x - 140;
        const idleLeftY = -215 + Math.sin(this.runElapsedSec * (intense ? 4.2 : 2.8)) * 10;
        const idleRightX = boss.x + 155;
        const idleRightY = -220 + Math.cos(this.runElapsedSec * (intense ? 3.8 : 2.5)) * 10;

        // Smooth idle hover for whichever hand is currently resting
        if (lf.state === 'IDLE') {
          lf.x += (idleLeftX - lf.x) * Math.min(1, dt * 5);
          lf.y += (idleLeftY - lf.y) * Math.min(1, dt * 5);
        }
        if (rh.state === 'IDLE') {
          rh.x += (idleRightX - rh.x) * Math.min(1, dt * 5);
          rh.y += (idleRightY - rh.y) * Math.min(1, dt * 5);
        }

        // Pattern Coordinator: launches fierce single OR DUAL-HAND TANDEM attacks!
        if (lf.state === 'IDLE' && rh.state === 'IDLE') {
          boss.bossCycleTimer -= dt;
          if (boss.bossCycleTimer <= 0) {
            const seq = intense
              ? ['SPIKE_DROP', 'DUAL_FIST_OIL', 'DUAL_FIST_METEOR', 'SPIKE_AND_FIST', 'OIL_VOLLEY']
              : ['SPIKE_DROP', 'FIST_SLAM', 'OIL_VOLLEY', 'DUAL_FIST_OIL', 'METEOR_RAIN'];
            const pick = seq[boss.bossPatternIdx % seq.length];
            boss.bossPatternIdx += 1;

            const launchFist = () => {
              lf.state = 'TRACKING';
              lf.timer = intense ? 0.62 : 0.74;
              const missOff = !this.torchLit ? (Math.random() > 0.5 ? 125 : -125) : 55;
              lf.targetX = clamp(ram.x + missOff, 140, act.length - 140);
            };
            const launchOil = (count) => {
              rh.state = 'LOB_WINDUP';
              rh.lobRemaining = count;
              rh.timer = 0.50;
            };
            const launchMeteors = () => {
              rh.state = 'METEOR_WINDUP';
              rh.timer = 0.48;
            };
            const launchSpike = () => {
              // Drops a glowing Iron Road-Wedge Spike right ahead of the Siege Ram to HALT it!
              if (this.ironSpikes.length === 0) {
                rh.state = 'SPIKE_WINDUP';
                rh.timer = 0.52;
              } else {
                launchOil(intense ? 2 : 1);
              }
            };

            if (pick === 'FIST_SLAM') {
              launchFist();
            } else if (pick === 'OIL_VOLLEY') {
              launchOil(intense ? 3 : 2);
            } else if (pick === 'METEOR_RAIN') {
              launchMeteors();
            } else if (pick === 'SPIKE_DROP') {
              launchSpike();
            } else if (pick === 'SPIKE_AND_FIST') {
              // Halts Ram ahead with Iron Road-Wedge Spike while Left Fist hunts the stalled Ram!
              launchSpike();
              launchFist();
            } else if (pick === 'DUAL_FIST_OIL') {
              launchFist();
              launchOil(intense ? 2 : 1);
            } else if (pick === 'DUAL_FIST_METEOR') {
              launchFist();
              launchMeteors();
            }
          }
          return;
        }

        // --- LEFT GIANT FIST STATE MACHINE ---
        if (lf.state === 'TRACKING') {
          const aimX = !this.torchLit ? lf.targetX : clamp(ram.x + ram.vx * 0.52, 140, act.length - 140);
          lf.targetX += (aimX - lf.targetX) * Math.min(1, dt * 5.6);
          lf.x += (lf.targetX - lf.x) * Math.min(1, dt * 8.5);
          lf.y += (-225 - lf.y) * Math.min(1, dt * 7);
          lf.timer -= dt;
          if (lf.timer <= 0) {
            lf.state = 'GLINT';
            lf.timer = intense ? 0.46 : 0.52; // Tighter, exhilarating Katana-ZERO deflect window!
            emit('EVT_ENEMY_GLINT', { type: boss.type, x: lf.x });
          }
        } else if (lf.state === 'GLINT') {
          lf.y += (-262 - lf.y) * Math.min(1, dt * 9);
          lf.timer -= dt;
          if (lf.timer <= 0) {
            lf.state = 'SLAM';
            lf.timer = 0.16;
            lf.y = -24;
            this.screenShakeTimer = 0.36;
            this.screenShakeMag = 14;
            this._spawnParticles('spark', lf.x, -8, 32);
            this._spawnParticles('dust', lf.x, 0, 24);
            emit('EVT_BOSS_SLAM', { x: lf.x });

            // Heavy unparried impact shoves the Ram backward, STUNS its wheels for 1.6s, and deals serious durability damage!
            if (Math.abs(lf.x - ram.x) < 88) {
              ram.x = Math.max(120, ram.x - 38);
              ram.stunTimer = 1.6;
              this._damageRam(TUNING.bossFistRamDmg, '铁砧巨拳重砸震退并卡死了攻城木锤——刃光瞬间弹反巨拳或提前躲开红框！');
            }
            if (this.player.alive && Math.abs(lf.x - this.player.x) < 72) {
              this._damagePlayer(1, '巨拳震落', '巨拳落点闪星光时左键弹反，或翻滚脱出红框！');
            }
          }
        } else if (lf.state === 'SLAM') {
          lf.timer -= dt;
          if (lf.timer <= 0) {
            // Brief natural ground-stuck window (1.45s); parrying gives the full 2.8s stagger!
            lf.state = 'STUCK_VULNERABLE';
            lf.timer = 1.45;
          }
        } else if (lf.state === 'STUCK_VULNERABLE') {
          lf.y = -24;
          lf.timer -= dt;
          if (lf.timer <= 0) {
            lf.state = 'RECOVER';
            lf.timer = 0.42;
          }
        } else if (lf.state === 'RECOVER') {
          lf.x += (idleLeftX - lf.x) * Math.min(1, dt * 7.5);
          lf.y += (idleLeftY - lf.y) * Math.min(1, dt * 7.5);
          lf.timer -= dt;
          if (lf.timer <= 0) {
            lf.state = 'IDLE';
            boss.bossCycleTimer = tempoRest;
          }
        }

        // --- RIGHT GIANT HAND STATE MACHINE ---
        if (rh.state === 'LOB_WINDUP') {
          rh.x += (idleRightX - rh.x) * Math.min(1, dt * 6);
          rh.y += (-272 - rh.y) * Math.min(1, dt * 7);
          rh.timer -= dt;
          if (rh.timer <= 0) {
            const startX = rh.x;
            const startY = rh.y + 10;
            const missOff = !this.torchLit ? (Math.random() > 0.5 ? 135 : -135) : 35;
            const targetX = clamp(ram.x + missOff, 140, act.length - 120);
            const targetY = -42;
            const flightT = intense ? 0.96 : 1.06;
            const vx = (targetX - startX) / flightT;
            const vy = (targetY - startY - 0.5 * TUNING.bossBarrelGravity * flightT * flightT) / flightT;
            this.oilBarrels.push({
              uid: nextUid++,
              x: startX,
              y: startY,
              vx,
              vy,
              rot: 0,
              reflected: false,
              life: 0,
              ownerUid: boss.uid
            });
            emit('EVT_BARREL_LOB', { x: startX });
            rh.lobRemaining -= 1;
            if (rh.lobRemaining > 0) {
              rh.timer = 0.56;
            } else {
              rh.state = 'IDLE';
              boss.bossCycleTimer = tempoRest;
            }
          }
        } else if (rh.state === 'METEOR_WINDUP') {
          rh.x += (idleRightX - rh.x) * Math.min(1, dt * 6);
          rh.y += (-145 - rh.y) * Math.min(1, dt * 8);
          rh.timer -= dt;
          if (rh.timer <= 0) {
            // Slams chasm parapet, dropping 5 fast burning meteors across the bridge!
            this.screenShakeTimer = 0.28;
            this.screenShakeMag = 10;
            emit('EVT_BOSS_SLAM', { meteor: true });
            const base = clamp(ram.x + 110, 240, act.length - 280);
            [-220, -110, 0, 110, 220].forEach((off, idx) => {
              this.meteors.push({
                uid: nextUid++,
                x: clamp(base + off, 140, act.length - 120),
                y: -460 - idx * 68,
                vy: 470,
                warnTimer: 0.56 + idx * 0.14
              });
            });
            rh.state = 'IDLE';
            boss.bossCycleTimer = tempoRest + 0.1;
          }
        } else if (rh.state === 'SPIKE_WINDUP') {
          rh.x += (idleRightX - rh.x) * Math.min(1, dt * 6);
          rh.y += (-278 - rh.y) * Math.min(1, dt * 7);
          rh.timer -= dt;
          if (rh.timer <= 0) {
            const dropX = clamp(ram.x + 148, 220, act.length - 175);
            this.ironSpikes.push({
              uid: nextUid++,
              x: dropX,
              y: -360,
              vy: 960,
              falling: true,
              hp: 2,
              maxHp: 2,
              hitFlash: 0,
              life: 0,
              maxLife: 14.0 // Auto-shatters after 14s as hard anti-softlock safety net!
            });
            emit('EVT_BARREL_LOB', { x: dropX });
            rh.state = 'IDLE';
            boss.bossCycleTimer = tempoRest;
          }
        }
      },

      _spawnTarPool(x) {
        const clampedX = clamp(x, 140, this.getAct().length - 140);
        this.tarPools.push({
          uid: nextUid++,
          x: clampedX,
          halfW: 84,
          life: 0,
          maxLife: 9.5
        });
        if (this.tarPools.length > 4) this.tarPools.shift();
      },

      _updateBossHazards(dt) {
        // 1. Tick burning sticky Tar Pools (slow Ram to 0.38x!)
        for (let i = this.tarPools.length - 1; i >= 0; i--) {
          const tp = this.tarPools[i];
          tp.life += dt;
          if (Math.random() < dt * 7) {
            this._spawnParticles('ember', tp.x + (Math.random() - 0.5) * tp.halfW * 1.6, -4, 1);
          }
          if (tp.life >= tp.maxLife) this.tarPools.splice(i, 1);
        }

        // 2. Tick falling & planted Iron Road-Wedge Spikes (halt Ram until chopped 2x!)
        for (let i = this.ironSpikes.length - 1; i >= 0; i--) {
          const sp = this.ironSpikes[i];
          if (sp.hitFlash > 0) sp.hitFlash = Math.max(0, sp.hitFlash - dt);
          if (sp.falling) {
            sp.y += sp.vy * dt;
            if (sp.y >= 0) {
              sp.y = 0;
              sp.falling = false;
              this.screenShakeTimer = 0.24;
              this.screenShakeMag = 9;
              this._spawnParticles('spark', sp.x, -12, 22);
              this._spawnParticles('dust', sp.x, 0, 14);
              emit('EVT_BOSS_SLAM', { spike: true });
            }
          } else {
            sp.life += dt;
            if (sp.life >= sp.maxLife) {
              this._spawnParticles('spark', sp.x, -24, 14);
              this.ironSpikes.splice(i, 1);
            }
          }
        }
      },

      _updateMeteors(dt) {
        const ram = this.ram;
        for (let i = this.meteors.length - 1; i >= 0; i--) {
          const m = this.meteors[i];
          if (m.warnTimer > 0) {
            m.warnTimer = Math.max(0, m.warnTimer - dt);
            continue;
          }
          m.y += m.vy * dt;
          m.vy += 420 * dt;
          if (Math.random() < dt * 20) this._spawnParticles('ember', m.x, m.y, 1);

          if (m.y >= -6) {
            this._spawnParticles('ember', m.x, -12, 20);
            this._spawnParticles('dust', m.x, 0, 12);
            emit('EVT_SABOTEUR_BOOM', { x: m.x });
            if (ram.captured && Math.abs(m.x - ram.x) < 64) {
              this._damageRam(TUNING.bossMeteorRamDmg, '断桥落火石砸毁了攻城木锤——看准红圈落点急行穿出！');
            }
            if (this.player.alive && Math.abs(m.x - this.player.x) < 42) {
              this._damagePlayer(1, '火石坠击', '看准地面红圈落点翻滚或急行闪避！');
            }
            this.meteors.splice(i, 1);
          }
        }
      },

      _updateOilBarrels(dt) {
        const ram = this.ram;
        const boss = this.getBoss();

        for (let i = this.oilBarrels.length - 1; i >= 0; i--) {
          const b = this.oilBarrels[i];
          b.life += dt;
          b.x += b.vx * dt;
          b.y += b.vy * dt;
          if (!b.reflected) {
            b.vy += TUNING.bossBarrelGravity * dt;
          }
          b.rot += (b.reflected ? 16 : -8) * dt;

          if (Math.random() < dt * 24) {
            this._spawnParticles('ember', b.x, b.y - 8, 1);
          }

          if (b.reflected) {
            // Homing check against Giant Boss's towering masked head in the background!
            if (boss && boss.alive && Math.hypot(b.x - boss.x, b.y - -200) < 92) {
              this.oilBarrels.splice(i, 1);
              emit('EVT_SABOTEUR_BOOM', { x: boss.x });
              this._crackBossSeal(boss, 'BARREL_RETURN');
              continue;
            }
            if (b.y < -420 || b.y > 20 || b.life > 2.2) {
              this._spawnParticles('ember', b.x, b.y, 18);
              this.oilBarrels.splice(i, 1);
            }
            continue;
          }

          if (ram.captured && Math.abs(b.x - ram.x) < 68 && b.y > -76 && b.y < 14) {
            this.oilBarrels.splice(i, 1);
            ram.burningTimer = 4.5;
            this._spawnTarPool(ram.x + 25); // Unreflected barrel spills sticky burning tar slowing Ram!
            this._spawnParticles('ember', ram.x, -46, 26);
            this._spawnParticles('wood', ram.x, -40, 18);
            emit('EVT_SABOTEUR_BOOM', { x: ram.x });
            this._damageRam(TUNING.bossBarrelRamDmg, '火油桶炸毁了攻城木锤——飞临车前时左键劈返直轰巨监面门！');
            continue;
          }

          if (b.y > 14 || b.life > 3.2) {
            this._spawnTarPool(b.x); // Missed oil barrel spills sticky burning tar pool on cobblestones!
            this._spawnParticles('ember', b.x, 0, 14);
            emit('EVT_SABOTEUR_BOOM', { x: b.x });
            this.oilBarrels.splice(i, 1);
          }
        }
      },

      _updateEnemies(dt) {
        const act = this.getAct();
        const mod = this.getModifier();
        const p = this.player;
        const ram = this.ram;

        for (let i = 0; i < this.enemies.length; i++) {
          const e = this.enemies[i];
          if (!e.alive) continue;
          if (e.hitFlash > 0) e.hitFlash = Math.max(0, e.hitFlash - dt);
          if (e.cooldown > 0) e.cooldown = Math.max(0, e.cooldown - dt);
          if (e.alertPopTimer > 0) e.alertPopTimer = Math.max(0, e.alertPopTimer - dt);

          // 0. Dead-Cells-Giant style Background Colossus Boss!
          if (e.type === ENEMY_TYPE.SIEGE_BREAKER) {
            this._updateGiantBoss(e, dt);
            continue;
          }

          // 1. SABOTEUR
          if (e.type === ENEMY_TYPE.SABOTEUR) {
            if (!ram.captured) continue;
            if (!this.saboteurAnnounced && Math.abs(e.x - p.x) < 540) {
              this.saboteurAnnounced = true;
              this.queueDialogue(DIALOGUES.ACT2_SABOTEUR);
            }
            const blocker = this.allies.find((a) => a.state === 'HOLDING' && Math.abs(a.x - e.x) < 58);
            if (blocker) {
              if (e.cooldown <= 0) {
                e.cooldown = 1.25;
                this._damageAlly(blocker, 1.3, 'MELEE');
              }
              continue;
            }
            const dxRam = ram.x - e.x;
            e.facing = dxRam >= 0 ? 1 : -1;
            const sabSpd = 195 * mod.waveMult;
            e.x += e.facing * sabSpd * dt;
            e.walkPhase += dt * 15;
            if (Math.random() < dt * 12) {
              this._spawnParticles('ember', e.x - e.facing * 10, -46, 1);
            }
            if (Math.abs(dxRam) < 62) {
              e.alive = false;
              this.telemetry.saboteurHits += 1;
              ram.burningTimer = 4.5;
              this._spawnParticles('ember', ram.x, -45, 28);
              this._spawnParticles('wood', ram.x, -40, 18);
              emit('EVT_SABOTEUR_BOOM', { x: ram.x });
              this._stampSeal('火油炸车', '', false);
              this._damageRam(1.5, '纵火工兵炸毁了攻城木锤——须提前截杀或按 [F] 留死士阻拦！');
            }
            continue;
          }

          // 2. PARAPET ARCHER (Completely blind when player is Dark Stealthed!)
          if (e.type === ENEMY_TYPE.ARCHER) {
            if (!e.alerted && e.state === 'IDLE') {
              e.patrolTimer -= dt;
              if (e.patrolTimer <= 0) {
                e.facing = -e.facing;
                e.patrolTimer = 2.6 + Math.random() * 1.4;
              }
            }
            const targets = [];
            if (p.alive && this._canEnemySeeX(e, p.x)) {
              targets.push({ kind: 'PLAYER', uid: 0, x: p.x, y: -36 });
            }
            for (let k = 0; k < this.allies.length; k++) {
              const a = this.allies[k];
              if (a.state !== 'DEAD' && this._canEnemySeeX(e, a.x, true)) {
                targets.push({ kind: 'ALLY', uid: a.uid, x: a.x, y: -34 });
              }
            }
            if (act.fireArrows && ram.captured && this._canEnemySeeX(e, ram.x)) {
              targets.push({ kind: 'RAM', uid: 0, x: ram.x, y: -52 });
            }

            if (e.state === 'IDLE') {
              if (targets.length > 0 && e.cooldown <= 0) {
                this._alertEnemy(e);
                const chosen = targets[Math.floor(Math.random() * targets.length)];
                e.aimTargetKind = chosen.kind;
                e.aimTargetUid = chosen.uid;
                e.aimTargetX = chosen.x;
                e.aimTargetY = chosen.y;
                e.facing = chosen.x >= e.x ? 1 : -1;
                e.state = 'WINDUP';
                e.stateTimer = mod.id === 'NIGHT_STORM' ? 0.78 : 0.96;
                emit('EVT_BOW_DRAW', { x: e.x });
              }
            } else if (e.state === 'WINDUP') {
              let liveX = e.aimTargetX;
              if (e.aimTargetKind === 'PLAYER') liveX = p.x;
              else if (e.aimTargetKind === 'RAM') liveX = ram.x;
              else {
                const a = this.allies.find((x) => x.uid === e.aimTargetUid && x.state !== 'DEAD');
                if (a) liveX = a.x;
              }
              if (!this._canEnemySeeX(e, liveX)) {
                e.state = 'IDLE';
                e.cooldown = 0.7;
                continue;
              }
              e.aimTargetX += (liveX - e.aimTargetX) * Math.min(1, dt * 6.5);
              e.facing = e.aimTargetX >= e.x ? 1 : -1;
              e.stateTimer -= dt;
              if (e.stateTimer <= 0) {
                this._fireArrow(e, act.fireArrows);
                e.state = 'IDLE';
                e.cooldown = mod.id === 'NIGHT_STORM' ? 1.9 : 2.4;
              }
            }
            continue;
          }

          // 3. MELEE ENEMIES
          if (e.state === 'STUNNED') {
            e.x += e.vx * dt;
            e.vx *= Math.pow(0.05, dt);
            e.stateTimer -= dt;
            if (e.stateTimer <= 0) e.state = 'IDLE';
            continue;
          }

          const allyTarget = this.allies.find(
            (a) => (a.state === 'HOLDING' || a.state === 'ENGAGED') && Math.abs(a.x - e.x) < 70
          );

          if (allyTarget && Math.abs(p.x - e.x) > 85) {
            e.facing = allyTarget.x >= e.x ? 1 : -1;
            if (e.state === 'IDLE' || e.state === 'CHASE') {
              if (e.cooldown <= 0) {
                e.state = 'WINDUP';
                e.stateTimer = 0.52;
                e.hasHitPlayer = false;
              }
            } else {
              e.stateTimer -= dt;
              if (e.state === 'WINDUP' && e.stateTimer <= 0) {
                e.state = 'GLINT';
                e.stateTimer = 0.40;
              } else if (e.state === 'GLINT' && e.stateTimer <= 0) {
                e.state = 'IDLE';
                e.cooldown = 1.1;
                const dmg = e.type === ENEMY_TYPE.HALBERDIER ? 1.2 : 0.9;
                this._damageAlly(allyTarget, dmg, 'MELEE');
              }
            }
            continue;
          }

          if (e.type === ENEMY_TYPE.PURSUER) {
            const distPlayer = Math.abs(p.x - e.x);
            const distRam = ram.x - 58 - e.x;
            const seesUs = this._canEnemySeeX(e, p.x) || this._canEnemySeeX(e, ram.x);
            if (seesUs) this._alertEnemy(e);
            const pursueSpd = (!this.stealthExposed && !seesUs ? 56 : this.torchLit ? 164 : 112) * mod.waveMult;

            if (distPlayer < 92 && (e.state === 'IDLE' || e.state === 'CHASE') && e.cooldown <= 0) {
              e.facing = p.x >= e.x ? 1 : -1;
              e.state = 'WINDUP';
              e.stateTimer = 0.46;
              e.hasHitPlayer = false;
            } else if (e.state === 'IDLE' || e.state === 'CHASE') {
              if (distRam > 20) {
                e.facing = 1;
                e.x += pursueSpd * dt;
                e.walkPhase += dt * 10;
                e.state = 'CHASE';
              } else if (e.cooldown <= 0) {
                e.cooldown = 1.65;
                this._damageRam(0.8, '后方追兵贴车砸毁攻城木锤——须按 [F] 留死士断后或熄火甩脱！');
                return;
              }
            } else {
              this._tickEnemyMeleeStates(e, dt, 0.48, 98);
            }
            continue;
          }

          const dx = p.x - e.x;
          const dist = Math.abs(dx);

          if (e.state === 'IDLE' || e.state === 'CHASE') {
            let spotted = this._canEnemySeeX(e, p.x);
            if (!spotted && ram.captured && this._canEnemySeeX(e, ram.x)) spotted = true;
            if (!spotted) {
              for (let k = 0; k < this.allies.length; k++) {
                const a = this.allies[k];
                if (a.state !== 'DEAD' && this._canEnemySeeX(e, a.x, true)) {
                  spotted = true;
                  break;
                }
              }
            }
            if (spotted) this._alertEnemy(e);
            if (!e.alerted) {
              e.patrolTimer -= dt;
              if (e.patrolTimer <= 0) {
                e.facing = -e.facing;
                e.patrolTimer = e.tutorialTag === 'STEALTH' ? 4.5 : 2.8 + Math.random() * 1.6;
              }
              continue;
            }

            const desiredFace = dx >= 0 ? 1 : -1;
            if (e.type === ENEMY_TYPE.SHIELD_KNIGHT && desiredFace !== e.facing) {
              if (e.turnDelay <= 0) e.turnDelay = 0.56;
              e.turnDelay -= dt;
              if (e.turnDelay <= 0) {
                e.facing = desiredFace;
                e.turnDelay = 0;
              }
            } else {
              e.facing = desiredFace;
              e.turnDelay = 0;
            }

            const engageDist = e.type === ENEMY_TYPE.ASSASSIN ? 195 : 110;

            if (dist <= engageDist && e.cooldown <= 0) {
              e.state = 'WINDUP';
              e.hasHitPlayer = false;
              e.comboCount = 1;
              if (e.type === ENEMY_TYPE.ASSASSIN) e.vx = -e.facing * 180;
              e.stateTimer = e.type === ENEMY_TYPE.ASSASSIN ? 0.44 : e.type === ENEMY_TYPE.SHIELD_KNIGHT ? 0.56 : 0.50;
              emit('EVT_ENEMY_WINDUP', { type: e.type, x: e.x });
            } else if (dist > engageDist - 12) {
              const spd = e.type === ENEMY_TYPE.ASSASSIN ? 200 : e.type === ENEMY_TYPE.SHIELD_KNIGHT ? 100 : 130;
              e.x += e.facing * spd * dt;
              e.walkPhase += dt * 10;
              e.state = 'CHASE';
            }
          } else {
            const glintDur = e.type === ENEMY_TYPE.ASSASSIN ? 0.44 : 0.54; // Friendly Katana-ZERO parry window!
            const hitRange = e.type === ENEMY_TYPE.ASSASSIN ? 145 : 104;
            this._tickEnemyMeleeStates(e, dt, glintDur, hitRange);
          }
        }
      },

      _tickEnemyMeleeStates(e, dt, glintDuration, strikeRange) {
        const p = this.player;
        e.stateTimer -= dt;

        if (e.state === 'WINDUP') {
          if (e.type === ENEMY_TYPE.ASSASSIN && Math.abs(e.vx) > 5) {
            e.x += e.vx * dt;
            e.vx *= Math.pow(0.05, dt);
          }
          if (e.stateTimer <= 0) {
            e.state = 'GLINT';
            e.stateTimer = glintDuration;
            emit('EVT_ENEMY_GLINT', { type: e.type, x: e.x });
          }
        } else if (e.state === 'GLINT') {
          if (e.stateTimer <= 0) {
            e.state = 'STRIKE';
            e.stateTimer = 0.14;
            e.vx = e.type === ENEMY_TYPE.ASSASSIN ? e.facing * 500 : e.facing * 125;
            emit('EVT_ENEMY_STRIKE', { type: e.type });
          }
        } else if (e.state === 'STRIKE') {
          e.x += e.vx * dt;
          e.vx *= Math.pow(0.08, dt);

          const inFront = (p.x - e.x) * e.facing >= -18;
          if (!e.hasHitPlayer && p.alive && p.invulnTimer <= 0 && inFront && Math.abs(p.x - e.x) <= strikeRange) {
            e.hasHitPlayer = true;
            const labelMap = {
              HALBERDIER: '重戟斩落',
              SHIELD_KNIGHT: '铁盾撞杀',
              ASSASSIN: '暗雾突刺',
              PURSUER: '追兵穿心'
            };
            this._damagePlayer(
              1,
              labelMap[e.type] || '接敌折戟',
              '刃尖闪光瞬间左键弹反（可回 1 护甲），或空格翻滚绕背击杀！'
            );
            return;
          }

          for (let k = 0; k < this.allies.length; k++) {
            const a = this.allies[k];
            if (a.state === 'PUSHING' && Math.abs(a.x - e.x) < 55 && e.stateTimer < 0.05) {
              this._damageAlly(a, 0.9, 'MELEE');
            }
          }

          if (e.stateTimer <= 0) {
            e.state = 'RECOVER';
            e.stateTimer = 0.52;
            e.cooldown = e.type === ENEMY_TYPE.ASSASSIN ? 0.92 : 0.82;
          }
        } else if (e.state === 'RECOVER') {
          if (e.stateTimer <= 0) e.state = 'IDLE';
        }
      },

      _fireArrow(archer, isFire) {
        const sx = archer.x + archer.facing * 14;
        const sy = archer.yOffset - 28;
        const dx = archer.aimTargetX - sx;
        const dy = archer.aimTargetY - sy;
        const dist = Math.hypot(dx, dy) || 1;
        this.arrows.push({
          uid: nextUid++,
          x: sx,
          y: sy,
          vx: (dx / dist) * TUNING.arrowSpeed,
          vy: (dy / dist) * TUNING.arrowSpeed,
          deflected: false,
          isFire: Boolean(isFire),
          ownerUid: archer.uid,
          targetKind: archer.aimTargetKind,
          targetUid: archer.aimTargetUid,
          life: 0
        });
        emit('EVT_ARROW_FIRE', { x: sx, y: sy, isFire: Boolean(isFire) });
      },

      _updateArrows(dt) {
        const p = this.player;
        const ram = this.ram;

        for (let i = this.arrows.length - 1; i >= 0; i--) {
          const ar = this.arrows[i];
          ar.life += dt;
          ar.x += ar.vx * dt;
          ar.y += ar.vy * dt;

          if (ar.isFire && Math.random() < dt * 24) {
            this._spawnParticles('ember', ar.x, ar.y, 1);
          }

          if (ar.life > 3.2 || ar.y > 14 || ar.y < -420) {
            if (ar.y > 14) this._spawnParticles('dust', ar.x, 0, 5);
            this.arrows.splice(i, 1);
            continue;
          }

          if (ar.deflected) {
            let hit = false;
            for (let k = 0; k < this.enemies.length; k++) {
              const e = this.enemies[k];
              if (!e.alive || e.type === ENEMY_TYPE.SIEGE_BREAKER) continue;
              if (Math.hypot(ar.x - e.x, ar.y - (e.yOffset - 32)) < 46) {
                this.telemetry.arrowDeflectKills += 1;
                this._killEnemy(e, 'PARRY');
                hit = true;
                break;
              }
            }
            if (hit) this.arrows.splice(i, 1);
            continue;
          }

          if (p.alive && p.invulnTimer <= 0 && Math.hypot(ar.x - p.x, ar.y - -36) < 25) {
            const shieldGuard =
              this.formation === FORMATION.CIRCLE
                ? this.allies.find((a) => a.state === 'PUSHING' && Math.abs(a.x - p.x) < 76)
                : null;
            if (shieldGuard) {
              this._damageAlly(shieldGuard, 1.0, 'ARROW');
              this.arrows.splice(i, 1);
              continue;
            }
            this.arrows.splice(i, 1);
            this._damagePlayer(
              1,
              ar.isFire ? '火箭穿甲' : '弩箭穿甲',
              '箭矢临身左键劈返，或按 Q 熄火进入暗夜——弩手将彻底失明！'
            );
            return;
          }

          let hitAlly = false;
          for (let k = 0; k < this.allies.length; k++) {
            const a = this.allies[k];
            if (a.state === 'DEAD') continue;
            if (Math.hypot(ar.x - a.x, ar.y - -34) < 26) {
              this._damageAlly(a, 1.0, 'ARROW');
              this.arrows.splice(i, 1);
              hitAlly = true;
              break;
            }
          }
          if (hitAlly) continue;

          if (ar.isFire && ram.captured && Math.abs(ar.x - ram.x) < 56 && ar.y > -72 && ar.y < -12) {
            this.arrows.splice(i, 1);
            ram.burningTimer = 3.5;
            this._spawnParticles('ember', ar.x, ar.y, 12);
            this._damageRam(0.4, '城垛火箭引燃攻城木锤——按 Q 熄火即可令弩手失明！');
          }
        }
      },

      _updateEndlessWaves(dt) {
        const act = this.getAct();
        if (!this.ram.captured) return;
        const mod = this.getModifier();

        this.waveTier = Math.min(4, this.actIndex + 1 + Math.floor(this.actElapsedSec / 26));
        const activePursuers = this.enemies.filter((e) => e.alive && (e.type === ENEMY_TYPE.PURSUER || e.type === ENEMY_TYPE.SABOTEUR)).length;
        // Fierce pincer encirclement on Act-3 Boss bridge (up to 5 active pursuers/saboteurs!)
        const cap = 5;
        if (activePursuers >= cap) return;

        // Huge Dark Mode Stealth Payoff: wave escalation drops to 0.05x (virtually halted!)
        const stealthFactor = this.stealthExposed ? TUNING.exposedWaveFactor : TUNING.stealthWaveFactor;
        const bossPace = this.bossActive && !this.bossDownPlayed ? (this.ram.x >= 2050 ? 1.32 : 1.12) : 1.0;
        const intensity = mod.waveMult * stealthFactor * bossPace * (1 + (this.waveTier - 1) * 0.14);
        this.waveTimer -= dt * intensity;
        if (this.waveTimer <= 0) {
          this.waveTimer = act.baseWaveInterval;
          this.waveCount += 1;
          this.telemetry.wavesSurvived += 1;

          const rearX = Math.max(20, Math.min(this.ram.x - 420, this.cameraX - 45));
          this.enemies.push(this._makeEnemy(ENEMY_TYPE.PURSUER, rearX, 0));
          if (this.waveTier >= 2 || this.bossActive) {
            this.enemies.push(this._makeEnemy(ENEMY_TYPE.PURSUER, rearX - 54, 0));
          }
          // Pincer encirclement from AHEAD as well (Saboteurs & bridge ambushers!)
          if (act.saboteursEnabled && (this.bossActive || this.waveCount % 2 === 0)) {
            const fromFront = this.ram.x < act.length - 520 && (this.bossActive || Math.random() > 0.45);
            const sx = fromFront ? Math.min(act.length - 160, this.cameraX + 1310) : rearX - 96;
            this.enemies.push(this._makeEnemy(ENEMY_TYPE.SABOTEUR, sx, 0));
          }
          emit('EVT_WAVE_SPAWN', { waveTier: this.waveTier, waveCount: this.waveCount });
        }
      },

      _killPlayer(causeTitle, detail) {
        if (!this.player.alive || this.phase !== GAME_PHASE.PLAYING) return;
        this.player.alive = false;
        this.player.hp = 0;
        this.phase = GAME_PHASE.DEAD;
        this.deathCause = causeTitle;
        this.deathDetail = detail;
        this.deathFreezeTimer = 0.34;
        this.invertFlashTimer = 0.08;
        this.screenShakeTimer = 0.25;
        this.screenShakeMag = 11;
        this._spawnParticles('crimson', this.player.x, -36, 26);
        this._stampSeal(causeTitle, '', true);
        emit('EVT_PLAYER_DEAD', { cause: causeTitle });
      },

      _checkActCompletion() {
        const act = this.getAct();
        if (!this.ram.captured || this.victoryEndingPending) return;
        // Core Victory Condition: Siege Ram reaches the Gate (works whether Boss is slain OR outraced via 急行!)
        if (this.ram.x >= act.length - 145) {
          this.savedAlliesCount = Math.max(2, this.getSoldierCounts().alive);
          if (this.actIndex < ACTS.length - 1) {
            const nextIdx = this.actIndex + 1;
            this._stampSeal('破关', ACTS[nextIdx].shortName, true);
            this._startTransition(
              'GATE_SLIT',
              0.75,
              () => {
                this._loadAct(nextIdx, false);
                this.phase = GAME_PHASE.PLAYING;
                if (nextIdx === 1) {
                  this.queueDialogue(DIALOGUES.ACT2_OPEN);
                }
              },
              ACTS[nextIdx].shortName
            );
          } else {
            this.victoryEndingPending = true;
            this.oilBarrels = [];
            this.meteors = [];
            this.screenShakeTimer = 0.40;
            this.screenShakeMag = 14;
            this._spawnParticles('wood', act.length - 40, -60, 38, 1);
            this._spawnParticles('ember', act.length - 40, -60, 26, 1);
            this._stampSeal('破城', '', true);
            emit('EVT_VICTORY', { elapsed: this.runElapsedSec });

            const aliveCount = this.getSoldierCounts().alive;
            const epilogue = aliveCount > 0 ? DIALOGUES.VICTORY_SURVIVED : DIALOGUES.VICTORY_ALONE;
            this.queueDialogue(epilogue, () => {
              this.phase = GAME_PHASE.VICTORY;
            });
          }
        }
      },

      _updateCamera(dt) {
        const act = this.getAct();
        let focusX = this.player.x + this.player.facing * 135;
        const boss = this.getBoss();
        if (this.bossActive && boss && boss.alive) {
          focusX = (this.ram.x + this.player.x) * 0.5 + 140;
        }
        const targetCam = clamp(focusX - 520, 0, Math.max(0, act.length - 1280));
        this.cameraX += (targetCam - this.cameraX) * Math.min(1, dt * 6.5);
      },

      buildVictoryReport() {
        const t = this.telemetry;
        const totalTime = t.litSec + t.darkSec + 0.01;
        const litPct = Math.round((t.litSec / totalTime) * 100);
        const sc = this.getSoldierCounts();
        const totalCasualties = t.alliesLostCombat + t.alliesLostArrows + t.alliesAbandoned;
        const mod = this.getModifier();

        let sealTitle = '破阵突围';
        if (totalCasualties === 0 && t.retries === 0) sealTitle = '全师破城';
        else if (t.bossSealsBroken >= 3) sealTitle = '弑巨破门';
        else if (t.bossSealsBroken === 0 && litPct >= 55) sealTitle = '疾行破城';
        else if (litPct <= 45) sealTitle = '暗夜影袭';
        else if (totalCasualties >= 3) sealTitle = '血路孤车';

        return {
          sealTitle,
          timeStr: this.formatTime(this.runElapsedSec),
          modLabel: mod.label,
          kills: t.kills,
          parryKills: t.parryKills,
          stealthKills: t.stealthKills,
          arrowDeflects: t.arrowDeflects,
          bossSealsBroken: t.bossSealsBroken,
          barrelsReflected: t.barrelsReflected,
          bossFistBreaks: t.bossFistBreaks,
          aliveAllies: sc.alive,
          totalAllies: sc.total,
          litPct,
          darkPct: 100 - litPct,
          retries: t.retries
        };
      },

      formatTime(sec) {
        const s = Math.max(0, Math.floor(sec));
        const m = Math.floor(s / 60);
        const r = s % 60;
        return `${m}:${r < 10 ? '0' : ''}${r}`;
      }
    };

    engine.resetRun(REPLAY_MODIFIER.NONE);
    return engine;
  }

  global.createSiegeEngine = createSiegeEngine;
})(window);
