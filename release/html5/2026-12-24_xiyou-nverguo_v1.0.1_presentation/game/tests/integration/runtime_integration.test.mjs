// 集成测试：加载真实 SYS-001 / SYS-002 系统声明原文件与 generated 索引，
// 构造纯运行时核心，注入开局事件并喂入输入序列，断言共享状态真实变化
// 与叙事/美术/音频反馈由索引解析选出。失败以非零退出码结束。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { createRuntimeCore, resolveIndexPath } from '../../src/modules/gdd-m01/runtime_core.js';
import { adaptInputs } from '../../src/modules/input_handler.js';
import { deriveGameStatus } from '../../src/modules/renderer.js';

const here = dirname(fileURLToPath(import.meta.url));
const gameRoot = resolve(here, '..', '..');

function loadJson(rel) {
  return JSON.parse(readFileSync(resolve(gameRoot, rel), 'utf8'));
}

// 真实声明原文件（禁止内嵌自造声明）。
const sys001 = loadJson('src/systems/sys-001/sys-001_system.json');
const sys002 = loadJson('src/systems/sys-002/sys-002_system.json');
const narrativeIndex = loadJson('src/generated/narrative_index.json');
const artIndex = loadJson('src/generated/art_index.json');
const audioIndex = loadJson('src/generated/audio_index.json');
const modulesRegistry = loadJson('src/generated/modules_registry.json');

assert.equal(sys001.req_id, 'SYS-001');
assert.equal(sys002.req_id, 'SYS-002');
assert.ok(Array.isArray(sys001.transitions) && sys001.transitions.length > 0);
assert.ok(Array.isArray(sys002.transitions) && sys002.transitions.length > 0);
assert.ok(Array.isArray(modulesRegistry.modules) && modulesRegistry.modules.length >= 1);

const generated = { narrative: narrativeIndex, art: artIndex, audio: audioIndex, modules: modulesRegistry };

function makeCore() {
  return createRuntimeCore({ systems: [sys001, sys002], generated });
}

const narrativeIds = new Set(narrativeIndex.items.map((i) => i.line_id));
const artIds = new Set(artIndex.items.map((i) => i.asset_id));
const audioIds = new Set(audioIndex.items.map((i) => i.asset_id));

function assertFeedbackFromIndex(feedback) {
  for (const line of feedback.narrative) assert.ok(narrativeIds.has(line.line_id), 'narrative from index');
  for (const item of feedback.art) assert.ok(artIds.has(item.asset_id), 'art from index');
  for (const item of feedback.audio) assert.ok(audioIds.has(item.asset_id), 'audio from index');
}

// ---- 场景一：开局饮水事件 -> 印记升档 + 索引反馈闭环 ----
{
  const core = makeCore();
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 0);
  assert.equal(core.state.ST_COURT_SUSPICION, 20);
  const before = core.state.ST_WATER_CURSE_STAGE;
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  // SYS-001 drink_river_water_first_stain: ST_WATER_CURSE_STAGE 0 -> 1
  assert.equal(core.state.ST_WATER_CURSE_STAGE, before + 1);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 1);
  const fb = core.getFeedback();
  assert.ok(fb.narrative.length > 0, 'narrative selected after drink event');
  assert.ok(fb.art.length > 0, 'art selected for stage 1');
  assert.ok(fb.audio.length > 0, 'audio selected after drink event');
  assertFeedbackFromIndex(fb);
  // 重复初始化不重复注入：再次调用开局注入不改变状态。
  const stageAfter = core.state.ST_WATER_CURSE_STAGE;
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, stageAfter);
}

// ---- 场景二：NAR-002 疑心区间叙事在非端点值必须命中（previous_feedback 修复点）----
{
  const core = makeCore();
  // 初始 ST_COURT_SUSPICION=20 落在 NAR-002 低疑心区间 [0,39] 内部（非端点）。
  const fb = core.refreshFeedback();
  const nar002Lines = fb.narrative.filter((l) => l.req_id === 'NAR-002');
  assert.ok(nar002Lines.length > 0, 'NAR-002 state_condition resolves at non-endpoint suspicion=20');
  assertFeedbackFromIndex(fb);
  // 呈递有效证物：SYS-002 valid_proof 使疑心 -15（20 -> 5），仍在低区间。
  const beforeSuspicion = core.state.ST_COURT_SUSPICION;
  core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'valid_proof' }]);
  assert.equal(core.state.ST_COURT_SUSPICION, beforeSuspicion - 15);
  assert.equal(core.state.ST_COURT_SUSPICION, 5);
  const fb2 = core.getFeedback();
  assert.ok(fb2.narrative.filter((l) => l.req_id === 'NAR-002').length > 0, 'NAR-002 still resolves at suspicion=5');
  // 伪造证物：bad_forged 使疑心 +25（5 -> 30），仍为非端点区间值。
  core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'bad_forged' }]);
  assert.equal(core.state.ST_COURT_SUSPICION, 30);
  const fb3 = core.getFeedback();
  assert.ok(fb3.narrative.filter((l) => l.req_id === 'NAR-002').length > 0, 'NAR-002 resolves at suspicion=30');
  assertFeedbackFromIndex(fb3);
}

// ---- 场景三：SYS-001 破咒 transitions 语义（方向以声明原文为准）----
{
  const core = makeCore();
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 1);
  assert.equal(core.state.curseLocked, false);
  // spring_sample_break_curse: on_input IN_SPRING_SAMPLE_SAMPLE, when curseLocked=false
  // set_state ST_WATER_CURSE_STAGE=0, curseLocked=true, emit EVT_BREAK_CURSE
  core.feedRawInputs([{ id: 'IN_SPRING_SAMPLE_SAMPLE' }]);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 0);
  assert.equal(core.state.curseLocked, true);
  assert.ok(core.state.__lastEvents.includes('EVT_BREAK_CURSE'), 'break curse event emitted');
  assert.ok(core.firedTransitions.includes('spring_sample_break_curse'));
  // 锁定后再次取样不再触发破咒迁移。
  const firedCount = core.firedTransitions.filter((t) => t === 'spring_sample_break_curse').length;
  core.feedRawInputs([{ id: 'IN_SPRING_SAMPLE_SAMPLE' }]);
  assert.equal(core.firedTransitions.filter((t) => t === 'spring_sample_break_curse').length, firedCount);
  const fb = core.getFeedback();
  assert.ok(fb.art.some((a) => a.binds && a.binds.state_id === 'ST_WATER_CURSE_STAGE' && a.binds.value === 0), 'stage0 art bound after break');
  assertFeedbackFromIndex(fb);
}

// ---- 场景四：SYS-002 阶段推进与钳制 ----
{
  const core = makeCore();
  const dayBefore = core.state.currentDay;
  core.feedRawInputs([{ id: 'IN_ADVANCE_PHASE_SWITCH_PHASE' }]);
  assert.notEqual(core.state.phase + ':' + core.state.currentDay, 'day:' + dayBefore, 'phase/day advances');
  // 钳制下界：连续 valid_proof 使疑心不低于 0。
  for (let i = 0; i < 10; i += 1) {
    core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'valid_proof' }]);
  }
  assert.equal(core.state.ST_COURT_SUSPICION, 0);
  // 钳制上界：连续 bad_forged 使疑心不高于 100。
  for (let i = 0; i < 10; i += 1) {
    core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'bad_forged' }]);
  }
  assert.equal(core.state.ST_COURT_SUSPICION, 100);
  const fb = core.getFeedback();
  assert.ok(fb.narrative.filter((l) => l.req_id === 'NAR-002').length > 0, 'NAR-002 resolves at high suspicion');
  assertFeedbackFromIndex(fb);
}

// ---- 场景五：输入适配 seq 单调递增且由状态推导 ----
{
  const core = makeCore();
  const results = core.feedRawInputs([
    { id: 'IN_CONCEAL_DISGUISE' },
    { id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'valid_proof' },
    { id: 'IN_ADVANCE_PHASE_SWITCH_PHASE' },
  ]);
  assert.equal(results.length, 3);
  for (let i = 1; i < results.length; i += 1) {
    assert.ok(results[i].seq > results[i - 1].seq, 'seq strictly increasing');
  }
  assert.equal(results[results.length - 1].seq, core.state.seq);
  const adapted = adaptInputs([{ id: 'IN_CONCEAL_DISGUISE', seq: 7 }]);
  assert.deepEqual(adapted, [{ input: 'IN_CONCEAL_DISGUISE', seq: 7 }]);
}

// ---- 场景六：存读档确定性与路径解析 ----
{
  const core = makeCore();
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'valid_proof' }]);
  const saved = core.save();
  const suspicionSaved = core.state.ST_COURT_SUSPICION;
  core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'bad_forged' }]);
  assert.notEqual(core.state.ST_COURT_SUSPICION, suspicionSaved);
  core.load(saved);
  assert.equal(core.state.ST_COURT_SUSPICION, suspicionSaved);
  // 读档后不重复注入开局事件。
  const stageSaved = core.state.ST_WATER_CURSE_STAGE;
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, stageSaved);

  assert.equal(resolveIndexPath('game/assets/art/art-001/art-001_stage0.svg'), './assets/art/art-001/art-001_stage0.svg');
  assert.equal(resolveIndexPath('game/../etc/passwd'), '');
  assert.equal(resolveIndexPath('/abs/path.svg'), '');
}

// ---- 场景七：终局状态推导 playing -> won / lost（发布门 real-entry 契约）----
{
  const core = makeCore();
  assert.equal(deriveGameStatus(core.state), 'ready');
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  assert.equal(deriveGameStatus(core.state), 'playing');
  // 真实核心流程：呈递有效证物压疑心至 0，再取样破咒 -> won。
  core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'valid_proof' }]);
  core.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'valid_proof' }]);
  assert.equal(core.state.ST_COURT_SUSPICION, 0);
  assert.equal(deriveGameStatus(core.state), 'playing');
  core.feedRawInputs([{ id: 'IN_SPRING_SAMPLE_SAMPLE' }]);
  assert.equal(core.state.curseLocked, true);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 0);
  assert.equal(deriveGameStatus(core.state), 'won');
  // 败局分支：疑心钳制到上界 100 -> lost。
  const loseCore = makeCore();
  loseCore.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  for (let i = 0; i < 4; i += 1) {
    loseCore.feedRawInputs([{ id: 'IN_SUBMIT_EVIDENCE_SUBMIT', mode: 'bad_forged' }]);
  }
  assert.equal(loseCore.state.ST_COURT_SUSPICION, 100);
  assert.equal(deriveGameStatus(loseCore.state), 'lost');
}

// ---- 场景八：IN_CONCEAL_DISGUISE 递增与算子 when_state（previous_feedback 修复点）----
{
  const core = makeCore();
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 1);
  // SYS-001 conceal_increment_stage 的 when_state 含算子对象 {"lt": 3}，
  // 必须真实触发：印记 1 -> 2。
  const beforeStage = core.state.ST_WATER_CURSE_STAGE;
  core.feedRawInputs([{ id: 'IN_CONCEAL_DISGUISE' }]);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, beforeStage + 1);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 2);
  assert.ok(core.firedTransitions.includes('conceal_increment_stage'), 'operator when_state transition fires');
  const fbMid = core.getFeedback();
  assert.ok(fbMid.art.some((a) => a.binds && a.binds.state_id === 'ST_WATER_CURSE_STAGE' && a.binds.value === 2), 'stage2 art bound after conceal');
  assertFeedbackFromIndex(fbMid);
  // 再隐匿一次：2 -> 3，抵达 lt 3 边界。
  core.feedRawInputs([{ id: 'IN_CONCEAL_DISGUISE' }]);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 3);
  // 已到 3：lt 3 不再满足，继续隐匿不得越过上界。
  const firedAtCap = core.firedTransitions.filter((t) => t === 'conceal_increment_stage').length;
  core.feedRawInputs([{ id: 'IN_CONCEAL_DISGUISE' }]);
  assert.equal(core.state.ST_WATER_CURSE_STAGE, 3);
  assert.equal(core.firedTransitions.filter((t) => t === 'conceal_increment_stage').length, firedAtCap);
  assert.equal(deriveGameStatus(core.state), 'lost');
  const fbCap = core.getFeedback();
  assert.ok(fbCap.art.some((a) => a.binds && a.binds.state_id === 'ST_WATER_CURSE_STAGE' && a.binds.value === 3), 'stage3 art bound at cap');
  assertFeedbackFromIndex(fbCap);
}

console.log('runtime_integration: all assertions passed');
