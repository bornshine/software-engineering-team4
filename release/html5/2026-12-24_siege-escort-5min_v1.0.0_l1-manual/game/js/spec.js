/* global window */
(function (global) {
  'use strict';

  const PALETTE = {
    ink: '#171512',
    inkDeep: '#0D0C0A',
    paper: '#E8DFCC',
    paperWarm: '#D9CCB3',
    paperDark: '#BCAE92',
    iron: '#484E56',
    ironDark: '#262A30',
    ironLight: '#737B84',
    straw: '#6D593A',
    strawLight: '#917852',
    vermilion: '#BA251E',
    vermilionBright: '#DC3026',
    blade: '#F7F0DF',
    ember: '#E29E52'
  };

  const GAME_PHASE = {
    BRIEFING: 'BRIEFING',
    PLAYING: 'PLAYING',
    DEAD: 'DEAD',
    VICTORY: 'VICTORY'
  };

  const ENEMY_TYPE = {
    HALBERDIER: 'HALBERDIER',
    SHIELD_KNIGHT: 'SHIELD_KNIGHT',
    ARCHER: 'ARCHER',
    ASSASSIN: 'ASSASSIN',
    SABOTEUR: 'SABOTEUR',
    PURSUER: 'PURSUER',
    SIEGE_BREAKER: 'SIEGE_BREAKER' // Act 3 Dead-Cells-Giant style Background Colossus: 铁砧·霍恩
  };

  const FORMATION = {
    ESCORT: 'ESCORT',
    CIRCLE: 'CIRCLE',
    SNAKE: 'SNAKE'
  };

  const FORMATION_CONFIG = {
    ESCORT: {
      id: 'ESCORT',
      key: '1',
      label: '护车推阵',
      shortDesc: '贴车全力推运（推力最大）'
    },
    CIRCLE: {
      id: 'CIRCLE',
      key: '2',
      label: '环身圆阵',
      shortDesc: '360°举盾护主·防箭隐蔽'
    },
    SNAKE: {
      id: 'SNAKE',
      key: '3',
      label: '一字长蛇',
      shortDesc: '单列疾冲穿刺·七进七出'
    }
  };

  const CHARACTERS = {
    CAPTAIN: {
      id: 'CAPTAIN',
      name: '沈骁',
      title: '破城营先锋',
      accent: '#DC3026'
    },
    VETERAN: {
      id: 'VETERAN',
      name: '老栓',
      title: '铁盾营老卒',
      accent: '#E29E52'
    },
    BOSS: {
      id: 'BOSS',
      name: '铁砧·霍恩',
      title: '断桥巨监',
      accent: '#BA251E'
    }
  };

  // Pure in-character story dialogue ONLY (ultra-concise 1-2 lines, ZERO tutorial keybindings inside speech!)
  const DIALOGUES = {
    ACT1_OPEN: [
      { speaker: 'VETERAN', text: '前头就是器械场。守军刚换岗。' },
      { speaker: 'CAPTAIN', text: '熄灯。别惊动钟楼。' }
    ],
    ACT1_SEIZE: [
      { speaker: 'VETERAN', text: '铁链断了！警钟响了，后头来人了！' },
      { speaker: 'CAPTAIN', text: '车不停。冲出内门！' }
    ],
    ACT2_OPEN: [
      { speaker: 'VETERAN', text: '长街封死了……西段暗渠还关着两个弟兄。' },
      { speaker: 'CAPTAIN', text: '顺手救出来。一个不落。' }
    ],
    ACT2_SABOTEUR: [
      { speaker: 'BOSS', text: '拿不回？那就连人带车烧成灰。' },
      { speaker: 'VETERAN', text: '疯子！他们背着火油冲车来了！' }
    ],
    ACT3_BOSS_INTRO: [
      { speaker: 'BOSS', text: '这台木锤，是我亲手锻的铁箍。' },
      { speaker: 'BOSS', text: '我不杀你。我只在桥上把它砸成碎木。' },
      { speaker: 'CAPTAIN', text: '老栓，车别停。他砸，我挡。' }
    ],
    ACT3_BOSS_P2: [
      { speaker: 'BOSS', text: '……敢拿我的火油反轰我？' }
    ],
    ACT3_BOSS_P3: [
      { speaker: 'BOSS', text: '休想越过断桥半步！！' }
    ],
    ACT3_BOSS_DOWN: [
      { speaker: 'BOSS', text: '……终究是它送我下渊。' },
      { speaker: 'CAPTAIN', text: '全军推车，撞门！' }
    ],
    VICTORY_SURVIVED: [
      { speaker: 'VETERAN', text: '城门开了！！队长，咱送进来了！' },
      { speaker: 'CAPTAIN', text: '天亮了。' }
    ],
    VICTORY_ALONE: [
      { speaker: 'CAPTAIN', text: '老栓……木锤送进城门了。' }
    ]
  };

  // Interactive Act-1 Tutorial Beats (pure gameplay tutorial, cleanly separated from character dialogue!)
  const TUTORIAL_BEATS = [
    {
      id: 'STEALTH',
      keys: 'Q 熄火 · 空格影步 · 左键影袭',
      hint: '暗夜翻滚更快，绕到红线视野背后可长距影袭一击秒杀'
    },
    {
      id: 'DEFLECT',
      keys: '左键弹反 · 空格绕背',
      hint: '敌人刃尖闪星光瞬间出刀弹反（回 1 甲），或翻滚绕过塔盾'
    },
    {
      id: 'FORMATION',
      keys: '2 圆阵 · 3 长蛇',
      hint: '按 [2] 举盾挡箭护主，按 [3] 一字长蛇随主将疾冲穿刺'
    },
    {
      id: 'SEIZE_PUSH',
      keys: '左键斩链 · 1 护车 · D 亲推',
      hint: '斩链夺车！炽火全速急行，熄火零箭雨低追兵稳健偷运'
    },
    {
      id: 'HOLD_RALLY',
      keys: 'F 插旗断后 · G 吹哨集结',
      hint: '按 [F] 留死士卡住追兵，脱身后按 [G] 召回全军冲出内门'
    }
  ];

  const REPLAY_MODIFIER = {
    NONE: 'NONE',
    NIGHT_STORM: 'NIGHT_STORM',
    IRON_PURSUIT: 'IRON_PURSUIT',
    ONE_LIFE: 'ONE_LIFE'
  };

  const MODIFIER_CONFIG = {
    NONE: {
      id: 'NONE',
      label: '常规突围',
      desc: '3 格护甲容错、标准波次，折戟可瞬返本幕检查点',
      waveMult: 1.0,
      fogRadiusMult: 1.0,
      ironman: false
    },
    NIGHT_STORM: {
      id: 'NIGHT_STORM',
      label: '浓墨盲夜',
      desc: '暗夜月光更窄、弩手装填快 20%，考验明暗切灯节奏',
      waveMult: 1.08,
      fogRadiusMult: 0.82,
      ironman: false
    },
    IRON_PURSUIT: {
      id: 'IRON_PURSUIT',
      label: '铁骑无尽',
      desc: '追兵与纵火工兵增速 30%，步步考验断后与急行取舍',
      waveMult: 1.3,
      fogRadiusMult: 1.0,
      ironman: false
    },
    ONE_LIFE: {
      id: 'ONE_LIFE',
      label: '一命孤军',
      desc: '仅 1 格护甲且无检查点回溯，三幕一气呵成硬核挑战',
      waveMult: 1.12,
      fogRadiusMult: 0.94,
      ironman: true
    }
  };

  const PLAN_INTENTS = [
    {
      id: 'FIRE_SNAKE',
      label: '炽火急行',
      brief: '亮火 [3] 长蛇疾冲清道，切 [1] 全速飙车冲关'
    },
    {
      id: 'DARK_CIRCLE',
      label: '暗夜影袭',
      brief: '熄火 [2] 圆阵零箭雨偷运，影步绕背长距一击必杀'
    },
    {
      id: 'HOLD_SACRIFICE',
      label: '立旗断后',
      brief: '窄口 [F] 死士断后卡追兵，[G] 吹哨灵活召回'
    }
  ];

  const ACTS = [
    {
      id: 0,
      code: '壹',
      name: '第一幕 · 巧取夺械',
      shortName: '巧取夺械',
      length: 2480,
      ramStartX: 1500,
      ramLockedAtStart: true,
      fireArrows: false,
      saboteursEnabled: false,
      hasBoss: false,
      baseWaveInterval: 9.5,
      barricades: [
        { x: 1180, hp: 1, heavy: false },
        { x: 2020, hp: 2, heavy: true }
      ],
      cage: null,
      enemies: [
        { type: 'HALBERDIER', x: 520, initialFacing: 1, tutorialTag: 'STEALTH' },
        { type: 'HALBERDIER', x: 840, initialFacing: -1, tutorialTag: 'DEFLECT' },
        { type: 'SHIELD_KNIGHT', x: 960, initialFacing: -1, tutorialTag: 'DEFLECT' },
        { type: 'ARCHER', x: 1260, yOffset: -200, initialFacing: -1, tutorialTag: 'FORMATION' },
        { type: 'HALBERDIER', x: 1380, initialFacing: -1, tutorialTag: 'FORMATION' },
        { type: 'SHIELD_KNIGHT', x: 1850, initialFacing: -1 },
        { type: 'ARCHER', x: 2120, yOffset: -200, initialFacing: -1 }
      ]
    },
    {
      id: 1,
      code: '贰',
      name: '第二幕 · 豪夺长街',
      shortName: '豪夺长街',
      length: 3420,
      ramStartX: 300,
      ramLockedAtStart: false,
      fireArrows: false,
      saboteursEnabled: true,
      hasBoss: false,
      baseWaveInterval: 8.2,
      barricades: [
        { x: 920, hp: 1, heavy: false },
        { x: 1780, hp: 2, heavy: true },
        { x: 2620, hp: 2, heavy: true }
      ],
      cage: { x: 1520, rescued: false, bonusAllies: 2 },
      enemies: [
        { type: 'HALBERDIER', x: 720 },
        { type: 'ARCHER', x: 940, yOffset: -200 },
        { type: 'ASSASSIN', x: 1120 },
        { type: 'SHIELD_KNIGHT', x: 1380 },
        { type: 'ARCHER', x: 1620, yOffset: -200 },
        { type: 'HALBERDIER', x: 1920 },
        { type: 'ASSASSIN', x: 2160 },
        { type: 'ARCHER', x: 2340, yOffset: -200 },
        { type: 'SHIELD_KNIGHT', x: 2520 },
        { type: 'SABOTEUR', x: 2780 },
        { type: 'HALBERDIER', x: 2960 },
        { type: 'ARCHER', x: 3100, yOffset: -200 }
      ]
    },
    {
      id: 2,
      code: '叁',
      name: '第三幕 · 断桥巨监',
      shortName: '断桥巨监',
      length: 3320,
      ramStartX: 280,
      ramLockedAtStart: false,
      fireArrows: true,
      saboteursEnabled: true,
      hasBoss: true,
      bossTriggerX: 980,
      baseWaveInterval: 5.0,
      // Escalating bridge barricades (final gate-approach heavy iron barricade takes 3 chops!)
      barricades: [
        { x: 820, hp: 1, heavy: false },
        { x: 1520, hp: 2, heavy: true },
        { x: 2140, hp: 2, heavy: true },
        { x: 2740, hp: 3, heavy: true }
      ],
      cage: null,
      // Fierce bridgehead encirclement under the Giant!
      enemies: [
        { type: 'HALBERDIER', x: 640 },
        { type: 'ARCHER', x: 880, yOffset: -205 },
        { type: 'SABOTEUR', x: 1020 },
        { type: 'HALBERDIER', x: 1590 },
        { type: 'ARCHER', x: 1740, yOffset: -205 },
        { type: 'ASSASSIN', x: 1890 },
        { type: 'SHIELD_KNIGHT', x: 2210 },
        { type: 'ASSASSIN', x: 2360 },
        { type: 'ARCHER', x: 2480, yOffset: -205 },
        { type: 'SABOTEUR', x: 2660 },
        { type: 'SHIELD_KNIGHT', x: 2810 },
        { type: 'ARCHER', x: 2880, yOffset: -205 },
        { type: 'HALBERDIER', x: 2920 },
        { type: 'SABOTEUR', x: 2990 },
        // Dead-Cells-Giant style Background Colossus: looms BEHIND bridge, NEVER blocks gate!
        { type: 'SIEGE_BREAKER', x: 1520 }
      ]
    }
  ];

  // Fairer difficulty + Genuinely Strong Dark Mode (Shadow Assassin & Stealth Escort!)
  const TUNING = {
    // Player 3-Armor survivability (1 in ONE_LIFE ironman!)
    playerMaxHp: 3,
    playerHurtInvuln: 1.15,

    // LIT = High-Speed Rush & Wide Cleave vs DARK = Agile Shadow-Step Assassin & Silent Zero-Wave Escort!
    playerLitSpeed: 325,
    playerDarkSpeed: 298, // Fast, responsive shadow stride — NO sluggish mud feel!
    rollLitSpeed: 520,
    rollDarkSpeed: 590, // Shadow-step roll is FASTER & snappier in Dark Mode!
    rollDuration: 0.23,
    rollCooldownLit: 0.50,
    rollCooldownDark: 0.34, // Faster shadow-step cadence in Dark Mode!
    slashDuration: 0.20,
    slashActiveEnd: 0.13,
    slashCooldown: 0.28, // Snappy, responsive Katana ZERO cadence!
    slashLitRange: 122,
    slashDarkRange: 112,
    stealthAmbushRange: 146, // Long-lunge SHADOW ASSASSINATION on unalerted enemies in Dark Mode!
    slashLitLunge: 375,
    slashDarkLunge: 310,
    deflectRadius: 142,
    hitstopKill: 0.07,
    hitstopDeflect: 0.115,

    // Siege Ram (12 durability notches; Lit = Full Sprint Rush, Dark = Smooth 72% Silent Cruise!)
    ramLitUnitSpeed: 32,
    ramDarkUnitSpeed: 23, // 72% of Lit speed — combined with zero archers & 5% waves, Dark Escort is genuinely potent!
    ramMaxSpeedLit: 205, // True thrilling "开急行飙车" speed!
    ramMaxSpeedDark: 144,
    ramPlayerManpower: 1.6,
    ramSoldierManpower: 1.0,
    ramPushDist: 108,
    ramMaxDurability: 12,

    // Torch / Moonlight Fog of War (clean moonlight silhouette in Dark Mode, never blinding pitch black!)
    torchLitRadius: 520,
    torchDarkRadius: 248,
    torchFlickerCooldown: 0.18,

    // Squad Soldiers (more durable & responsive!)
    startingAllies: 5,
    allyMaxHp: 6,
    allyEntangleRange: 58,
    allyDropOffDist: 620,

    // Enemy Vision & Strong Dark Stealth Payoff
    visionDarkFront: 124,
    visionDarkCircleFront: 92,
    visionDarkArcher: 148,
    visionLitRadius: 540,
    stealthCooldownSec: 1.65, // Drop back into STEALTH in just 1.65s when dark & unseen!
    stealthWaveFactor: 0.05, // Almost ZERO wave buildup while stealthed in darkness!
    exposedWaveFactor: 1.38, // Blazing Torch pulls heavy pursuit pressure!

    circlePushMult: 0.72,
    snakeSpeedMult: 1.38,
    snakeBurstDmg: 1.25,

    arrowSpeed: 540,
    deflectedArrowSpeed: 940,

    // Dead-Cells-Giant style Background Colossus Boss (铁砧·霍恩 — fierce finale!)
    bossMaxSeals: 3,
    bossFistStaggerSec: 2.8,
    bossFistRamDmg: 2.0,
    bossBarrelRamDmg: 2.0,
    bossMeteorRamDmg: 1.5,
    bossBarrelGravity: 780
  };

  global.SIEGE_SPEC = {
    PALETTE,
    GAME_PHASE,
    ENEMY_TYPE,
    FORMATION,
    FORMATION_CONFIG,
    CHARACTERS,
    DIALOGUES,
    TUTORIAL_BEATS,
    REPLAY_MODIFIER,
    MODIFIER_CONFIG,
    PLAN_INTENTS,
    ACTS,
    TUNING
  };
})(window);
