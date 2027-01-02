/* ============================================================================
   游策工作台 · L2/L3 多 Agent 实时实况聊天室（Agent Live Dialogue Room）
   - 视觉语言完全对齐 L1「沉静牌桌」右下角浮窗（#chat-shell）
   - 零假消息、零硬编码角色列表、零裸抛内部枚举/原始代码/哈希/堆栈
   - 仅在 Studio 切至 L2（制作排程）或 L3（执行产出）且有激活项目、无遮罩面板时展示
   - 独立模块：无需修改 studio_frontend/app.js
   ============================================================================ */
(() => {
  const SESSION_MIN_KEY = "rjgc_agent_chat_minimized_v1";
  const MAX_HISTORY_MESSAGES = 80;
  const INITIAL_L3_TAIL = 40;
  const INITIAL_L2_TAIL = 25;
  const MAX_L3_CATCHUP_PAGES = 5;
  const POLL_INTERVAL_MS = 3200;

  // 角色定义（仅作样式/中文称呼映射；实际花名册 100% 由真实事件与 executing[] 动态生成）
  const ROLE_DEFS = {
    dag_architect: {
      key: "dag_architect",
      name: "DAG 架构师",
      suit: "✦",
      layer: "L2",
      category: "produce",
      accent: "var(--p-narrative)",
      soft: "var(--p-narrative-soft)",
      border: "var(--p-narrative-border)",
    },
    orchestrator: {
      key: "orchestrator",
      name: "编排调度官",
      suit: "❖",
      layer: "L2",
      category: "review",
      accent: "var(--steel-text)",
      soft: "var(--steel-soft)",
      border: "rgba(123, 161, 183, 0.45)",
    },
    l2_qa: {
      key: "l2_qa",
      name: "L2 独立 QA",
      suit: "◎",
      layer: "L2",
      category: "review",
      accent: "var(--celadon-text)",
      soft: "var(--celadon-soft)",
      border: "rgba(108, 166, 158, 0.45)",
    },
    tech: {
      key: "tech",
      name: "技术架构 AI",
      suit: "★",
      layer: "L3",
      category: "produce",
      accent: "var(--steel-text)",
      soft: "var(--steel-soft)",
      border: "rgba(123, 161, 183, 0.45)",
    },
    system: {
      key: "system",
      name: "系统程序 AI",
      suit: "⬡",
      layer: "L3",
      category: "produce",
      accent: "var(--p-gameplay)",
      soft: "var(--p-gameplay-soft)",
      border: "var(--p-gameplay-border)",
    },
    narrative: {
      key: "narrative",
      name: "剧情叙事 AI",
      suit: "✦",
      layer: "L3",
      category: "produce",
      accent: "var(--p-narrative)",
      soft: "var(--p-narrative-soft)",
      border: "var(--p-narrative-border)",
    },
    art: {
      key: "art",
      name: "2D 美术 AI",
      suit: "◈",
      layer: "L3",
      category: "produce",
      accent: "var(--p-art)",
      soft: "var(--p-art-soft)",
      border: "var(--p-art-border)",
    },
    audio: {
      key: "audio",
      name: "音频声景 AI",
      suit: "♪",
      layer: "L3",
      category: "produce",
      accent: "var(--p-audio)",
      soft: "var(--p-audio-soft)",
      border: "var(--p-audio-border)",
    },
    screener: {
      key: "screener",
      name: "异构审校 AI",
      suit: "✓",
      layer: "L3",
      category: "review",
      accent: "var(--ok-text)",
      soft: "var(--ok-soft)",
      border: "rgba(108, 184, 140, 0.42)",
    },
    repair: {
      key: "repair",
      name: "自动修复 Agent",
      suit: "↻",
      layer: "L3",
      category: "review",
      accent: "var(--warn-text)",
      soft: "var(--warn-soft)",
      border: "rgba(207, 160, 88, 0.45)",
    },
    total_qa: {
      key: "total_qa",
      name: "总合流 QA",
      suit: "⛨",
      layer: "L3",
      category: "review",
      accent: "var(--celadon-text)",
      soft: "var(--celadon-soft)",
      border: "rgba(108, 166, 158, 0.45)",
    },
    model_pool: {
      key: "model_pool",
      name: "模型池调度",
      suit: "⚡",
      layer: "L3",
      category: "review",
      accent: "var(--warn-text)",
      soft: "var(--warn-soft)",
      border: "rgba(207, 160, 88, 0.45)",
    },
    human_director: {
      key: "human_director",
      name: "人类导演",
      suit: "♦",
      layer: "HUMAN",
      category: "review",
      accent: "var(--gold-bright)",
      soft: "var(--gold-soft)",
      border: "var(--gold-border)",
    },
  };

  // 内部枚举/代码 → 人话映射表（严格杜绝裸抛内部代码）
  const RAW_TOKEN_REPLACEMENTS = [
    [/exec-protocol\/v\d+/gi, "协作协议"],
    [/deterministic_fallback/gi, "规则兜底方案"],
    [/PENDING_GOD/g, "待人工复核"],
    [/TECH_REJECTED/g, "技术检查退回"],
    [/SCREEN_REJECTED/g, "审校退回"],
    [/MILESTONE_ACTIVE/g, "里程碑已激活"],
    [/REWORK_REQUESTED/g, "已申请返工"],
    [/NO_VERDICT/g, "未取得有效结论"],
    [/SUSPENDED_REQ_DEFECT/g, "待确认需求冲突"],
    [/E8_L2_QA_FAILED/g, "独立验收未通过"],
    [/TG-BOOTSTRAP-TECH/g, "技术底座任务组"],
    [/\bHTTP[_\s-]*401\b/gi, "密钥鉴权失败"],
    [/\bHTTP[_\s-]*429\b/gi, "请求频率受限"],
    [/\bERR_[A-Z0-9_]+\b/g, "流程异常"],
    [/\b[0-9a-f]{16,64}\b/gi, ""],
    [/\bTG-[A-Z0-9_-]+\b/g, "任务组"],
    [/\b(?:SYS|NAR|ART|AUD|TECH|XINTEG)(?:-LND)?-\d+[A-Z0-9_-]*\b/g, "当前任务"],
    [/\bQA-FINAL\b/g, "终局验收"],
    [/\b(?:EXECUTING|SUBMITTED|SCREENING|APPROVED|REJECTED|WAITING|CLAIMED)\b/g, ""],
  ];

  // 高频噪声 / 内部账本事件（直接跳过，保持实况室清爽可读）
  const SKIP_L3_EVENTS = new Set([
    "item_authorized",
    "exec_status",
    "execution_status_report",
    "execution_control",
    "part_completed",
    "total_expected_groups_set",
    "execution_integration_receipt",
    "candidate_invalidated",
    "candidate_ready",
    "total_package_superseded",
    "total_merge_notice",
    "authorization_auto_renewed",
    "dispatch_order",
  ]);

  const SKIP_L2_EVENTS = new Set([
    "L3_PROJECTION_ISSUE_DETECTED",
    "L3_PROJECTION_AUTO_RECOVERED",
    "PROJECT_STATE_CHANGED",
    "RUNNING_TASKS_CANCELLED",
    "CONSISTENCY_WARNING",
    "CRITERIA_CHANGE_ESCALATION_DEDUPED",
  ]);

  const TASK_PREFIX_ZH = [
    ["SYS-LND-", "叙事落地接入"],
    ["TECH-", "技术底座任务"],
    ["SYS-", "系统程序任务"],
    ["NAR-", "剧情叙事任务"],
    ["ART-", "美术资产任务"],
    ["AUD-", "音频声景任务"],
    ["XINTEG-", "跨模块联调检查点"],
  ];

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function looksLikeInternalCode(raw) {
    const s = String(raw || "").trim();
    if (!s) return true;
    if (/^[A-Z0-9_/-]+$/.test(s)) return true;
    if (/^(?:TG|SYS|NAR|ART|AUD|TECH|XINTEG|QA|ERR|G)[-_]/i.test(s) && !/[\u4e00-\u9fa5]/.test(s)) return true;
    if (/^[0-9a-f]{12,}$/i.test(s)) return true;
    return false;
  }

  function sanitizeHumanText(raw) {
    let text = String(raw ?? "").replace(/\r?\n+/g, " ").trim();
    if (!text) return "";
    // 阻断 Python/JS 堆栈与 JSON 对象原文
    if (/Traceback \(most recent call last\)|File ".*\.py", line \d+|\s+at\s+\S+\s+\(/i.test(text)) {
      return "执行过程中遇到技术异常，已记录待排查。";
    }
    if (text.startsWith("{") && text.endsWith("}")) {
      return "状态已同步更新。";
    }
    for (const [pattern, replacement] of RAW_TOKEN_REPLACEMENTS) {
      text = text.replace(pattern, replacement);
    }
    text = text.replace(/\s{2,}/g, " ").replace(/[（(]\s*[)）]/g, "").trim();
    if (text.length > 160) {
      text = `${text.slice(0, 157)}…`;
    }
    return text;
  }

  function inferDisciplineFromTaskId(taskId) {
    const id = String(taskId || "").toUpperCase();
    if (id.startsWith("TECH-")) return "tech";
    if (id.startsWith("NAR-")) return "narrative";
    if (id.startsWith("ART-")) return "art";
    if (id.startsWith("AUD-")) return "audio";
    if (id.startsWith("XINTEG-") || id === "QA-FINAL") return "total_qa";
    if (id.startsWith("SYS-")) return "system";
    return "";
  }

  function resolveRoleKeyByDiscipline(discipline, taskId = "") {
    const raw = String(discipline || "").toLowerCase().trim();
    if (raw === "tech" || raw === "architecture" || raw === "bootstrap") return "tech";
    if (raw === "system" || raw === "code" || raw === "gameplay" || raw === "programming") return "system";
    if (raw === "narrative" || raw === "story" || raw === "writing" || raw === "design") return "narrative";
    if (raw === "art" || raw === "visual" || raw === "2d" || raw === "ui") return "art";
    if (raw === "audio" || raw === "sound" || raw === "music" || raw === "sfx") return "audio";
    if (raw === "qa" || raw === "integration" || raw === "total_qa") return "total_qa";
    const inferred = inferDisciplineFromTaskId(taskId);
    if (inferred && ROLE_DEFS[inferred]) return inferred;
    return "system";
  }

  function roleDef(key) {
    return ROLE_DEFS[key] || ROLE_DEFS.orchestrator;
  }

  function resolveTaskLabel(taskId, payload = {}, taskTitleMap = null) {
    const tid = String(taskId || payload.task_id || "").trim();
    const mapTitle =
      taskTitleMap && typeof taskTitleMap.get === "function"
        ? taskTitleMap.get(tid)
        : taskTitleMap && typeof taskTitleMap === "object"
          ? taskTitleMap[tid]
          : "";
    const candidates = [mapTitle, payload.task_title, payload.title, payload.checkpoint_title];
    for (const c of candidates) {
      const cleaned = sanitizeHumanText(c);
      if (cleaned && !looksLikeInternalCode(cleaned)) {
        return `「${cleaned}」`;
      }
    }
    const upper = tid.toUpperCase();
    if (upper === "QA-FINAL") return "「终局总验收」";
    for (const [prefix, label] of TASK_PREFIX_ZH) {
      if (upper.startsWith(prefix)) return `「${label}」`;
    }
    return "「当前任务」";
  }

  function resolveGroupLabel(groupId, payload = {}, groupTitleMap = null) {
    const gid = String(groupId || payload.group_id || "").trim();
    const mapTitle =
      groupTitleMap && typeof groupTitleMap.get === "function"
        ? groupTitleMap.get(gid)
        : groupTitleMap && typeof groupTitleMap === "object"
          ? groupTitleMap[gid]
          : "";
    const candidates = [mapTitle, payload.group_title, payload.title];
    for (const c of candidates) {
      const cleaned = sanitizeHumanText(c);
      if (cleaned && !looksLikeInternalCode(cleaned)) {
        return `「${cleaned}」`;
      }
    }
    const upper = gid.toUpperCase();
    if (upper.includes("BOOTSTRAP") || upper.includes("TECH")) return "「技术底座任务组」";
    if (upper.includes("XINTEG")) return "「跨模块联调检查点」";
    return "「当前任务组」";
  }

  function shortModelName(raw) {
    const s = String(raw || "").trim();
    if (!s || /^https?:\/\//i.test(s) || s.length > 48) return "";
    const base = s.split("/").pop() || s;
    if (/^(?:sk-|key-|bearer)/i.test(base)) return "";
    return base.replace(/[^\w.:-]/g, "").slice(0, 32);
  }

  function friendlyAiFailureMessage(payload = {}) {
    const raw = `${payload.error_code || ""} ${payload.message || ""} ${payload.detail || ""}`.toLowerCase();
    if (raw.includes("401") || raw.includes("unauth") || raw.includes("api key") || raw.includes("invalid_api_key")) {
      return "模型密钥鉴权受限，已触发模型池自动切换备用健康模型。";
    }
    if (raw.includes("429") || raw.includes("rate") || raw.includes("quota") || raw.includes("limit")) {
      return "模型调用频率受限，已触发模型池自动切换备用健康模型继续推进。";
    }
    if (raw.includes("timeout") || raw.includes("timed out") || raw.includes("deadline")) {
      return "模型响应超时，已触发模型池自动切换备用健康模型重试。";
    }
    if (raw.includes("502") || raw.includes("503") || raw.includes("504") || raw.includes("overload")) {
      return "上游模型服务暂时繁忙，已触发模型池自动切换备用健康模型。";
    }
    return "模型调用受限，已触发模型池自动切换备用健康模型。";
  }

  function makeBubble({
    id,
    seq = 0,
    layer = "L3",
    roleKey,
    text,
    tag = "",
    model = "",
    kind = "bubble",
    at = "",
    groupId = "",
    taskId = "",
  }) {
    const def = roleDef(roleKey);
    const cleanText = sanitizeHumanText(text);
    if (!cleanText) return null;
    return {
      id: String(id || `${layer}:${seq}:${roleKey}:${cleanText.slice(0, 12)}`),
      seq: Number(seq || 0),
      layer,
      speaker_key: def.key,
      speaker_name: def.name,
      suit: def.suit,
      category: def.category,
      accent: def.accent,
      soft: def.soft,
      border: def.border,
      text: cleanText,
      tag: sanitizeHumanText(tag).slice(0, 12),
      model: shortModelName(model),
      kind,
      at: String(at || ""),
      group_id: String(groupId || ""),
      task_id: String(taskId || ""),
    };
  }

  function isHumanActor(ev, payload) {
    const actor = String(ev?.emitted_by || payload?.actor || ev?.actor || "").toLowerCase();
    return actor === "human_director" || actor === "human";
  }

  function isSameSubjectLabel(ev, ctx, payload) {
    const tid = payload.task_id || ev.task_id || "";
    if (tid) return resolveTaskLabel(tid, payload, ctx.taskTitleMap);
    if (payload.group_id) return resolveGroupLabel(payload.group_id, payload, ctx.groupTitleMap);
    return "「当前任务」";
  }

  function translateL3Event(ev, ctx = {}) {
    if (!ev || typeof ev !== "object") return null;
    const type = String(ev.event_type || ev.type || "").trim();
    if (!type || SKIP_L3_EVENTS.has(type)) return null;

    const payload = ev.payload && typeof ev.payload === "object" ? ev.payload : {};
    const seq = Number(ev.seq || 0);
    const at = ev.emitted_at || ev.at || "";
    const tid = String(payload.task_id || ev.task_id || "");
    const gid = String(payload.group_id || ev.group_id || "");
    const disc = String(payload.discipline || ev.discipline || "");
    const human = isHumanActor(ev, payload);
    const id = `L3:${ev.event_id || seq || `${type}:${gid}:${tid}`}`;
    const taskLabel = resolveTaskLabel(tid, payload, ctx.taskTitleMap);
    const groupLabel = resolveGroupLabel(gid, payload, ctx.groupTitleMap);
    const producerRole = resolveRoleKeyByDiscipline(disc, tid);
    const model = payload.model || payload.producer_model || payload.to_model || "";

    if (type === "artifact_state_changed") {
      const toState = String(payload.to_state || "").toUpperCase();
      if (toState === "EXECUTING") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: producerRole, model, at, groupId: gid, taskId: tid,
          tag: "制作中",
          text: `已接单，正在全力制作${taskLabel}。`,
        });
      }
      if (toState === "PENDING_GOD") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: "screener", at, groupId: gid, taskId: tid,
          tag: "待你审核",
          text: `${taskLabel}预检已通过，已递交人类导演复核把关。`,
        });
      }
      if (toState === "APPROVED") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: human ? "human_director" : "screener", at, groupId: gid, taskId: tid,
          tag: "已通过",
          text: human
            ? `已亲自复核并批准${taskLabel}，继续推进下一环节！`
            : `${taskLabel}已通过异构审校验收。`,
        });
      }
      if (toState === "SCREEN_REJECTED" || toState === "TECH_REJECTED" || toState === "REJECTED") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: human ? "human_director" : "screener", at, groupId: gid, taskId: tid,
          tag: "退回补修",
          text: human
            ? `已退回${taskLabel}，请按审阅意见调整后重交。`
            : `${taskLabel}未通过本轮审校，已退回制作角色补修。`,
        });
      }
      if (toState === "REWORK" || toState === "REWORK_REQUESTED") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: human ? "human_director" : "screener", at, groupId: gid, taskId: tid,
          tag: "返工",
          text: human
            ? `已要求${taskLabel}按新意见返工重做。`
            : `已为${taskLabel}安排新一轮返工修订。`,
        });
      }
      if (toState === "FAILED") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: "repair", at, groupId: gid, taskId: tid,
          tag: "受阻",
          text: `${taskLabel}本轮产出受阻，正在等待自动重试或人工处理。`,
        });
      }
      return null;
    }

    if (type === "repair_round") {
      const outcome = String(payload.outcome || "").toLowerCase();
      if (outcome === "not_needed") return null;
      const roundsCount = Array.isArray(payload.rounds) ? payload.rounds.length : Number(payload.calls || 0);
      if (outcome === "repaired") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: "repair", at, groupId: gid, taskId: tid,
          tag: "已自愈",
          text: `已完成${taskLabel}的局部自动修复${roundsCount > 0 ? `（共 ${roundsCount} 轮）` : ""}，重新提交审校。`,
        });
      }
      if (outcome === "escalated") {
        return makeBubble({
          id, seq, layer: "L3", roleKey: "repair", at, groupId: gid, taskId: tid,
          tag: "已升级",
          text: `${taskLabel}自动修复已达本轮上限，已标记并请求导演关注。`,
        });
      }
      return makeBubble({
        id, seq, layer: "L3", roleKey: "repair", at, groupId: gid, taskId: tid,
        tag: "修复中",
        text: `正在针对${taskLabel}执行自动诊断与局部修复。`,
      });
    }

    if (type === "ai_call_failed") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "model_pool", model, at, groupId: gid, taskId: tid,
        tag: "自动切模",
        text: friendlyAiFailureMessage(payload),
      });
    }

    if (type === "model_escalated") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "model_pool", model: payload.to_model || payload.new_model || model,
        at, groupId: gid, taskId: tid,
        tag: "能力升级",
        text: `已为${taskLabel}切换至更强模型继续攻克难点。`,
      });
    }

    if (type === "model_escalation_blocked") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "model_pool", at, groupId: gid, taskId: tid,
        tag: "保持当前",
        text: `${taskLabel}暂未触发模型升档，继续使用当前健康模型推进。`,
      });
    }

    if (type === "total_package_submitted") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "待合流",
        text: `已收到${groupLabel}交付包，开始执行总工程合流检查。`,
      });
    }

    if (type === "total_merge_verified") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "核验通过",
        text: `${groupLabel}已通过总工程集成核验。`,
      });
    }

    if (type === "total_package_merged") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "已合流",
        kind: "phase",
        text: `${groupLabel}已成功合入总工程主线`,
      });
    }

    if (type === "total_merge_rejected") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "合流退回",
        text: `${groupLabel}未通过总工程合流检查，已退回团队自动返工。`,
      });
    }

    if (type === "total_seam_verify_passed") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "接缝通过",
        text: "跨模块接缝核验全部通过，各模块接口顺利对齐。",
      });
    }

    if (type === "total_seam_verify_failed") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "接缝待修",
        text: "检测到跨模块接缝尚未对齐，已定位问题等待修复。",
      });
    }

    if (type === "total_completion_declared" || type === "total_accepted") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        kind: "phase",
        tag: "集结完毕",
        text: "全部必需任务组已合流完毕，准备进入终局总验收",
      });
    }

    if (type === "total_rejected") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "终检退回",
        text: "总工程终检发现待完善项，已退回对应模块继续打磨。",
      });
    }

    if (type === "qa_final_stage") {
      const stageRaw = String(payload.stage || "").trim().toLowerCase();
      const statusRaw = String(payload.status || "").trim().toLowerCase();
      const currentNum = Number(payload.current || 0);
      const totalNum = Number(payload.total || 0);
      const stepSuffix = currentNum > 0 && totalNum > 0 ? `（${currentNum}/${totalNum}）` : "";
      const stageDefaultZh = {
        build_smoke: "正在执行构建与启动冒烟",
        backfill: "正在复验回填历史合流包",
        real_entry: "正在执行真实入口与可玩性验收",
        l2_qa: "正在运行独立总 QA 模型终审",
      }[stageRaw] || "正在推进终检流程";
      const rawLabel = String(payload.label || payload.stage_label || "").trim();
      const cleanedLabel = rawLabel ? sanitizeHumanText(rawLabel) : "";
      let bodyText = cleanedLabel || stageDefaultZh;
      if (stepSuffix && !bodyText.includes(`${currentNum}/${totalNum}`)) {
        bodyText = `${bodyText}${stepSuffix}`;
      }
      const isMeaningfulGroup = Boolean(
        gid &&
        gid !== "__total__" &&
        groupLabel &&
        groupLabel !== "当前任务组" &&
        groupLabel !== "「当前任务组」"
      );
      if (isMeaningfulGroup && !bodyText.includes(groupLabel)) {
        bodyText = `${bodyText} · ${groupLabel}`;
      }
      const tag = statusRaw === "done" || statusRaw === "passed" || statusRaw === "completed"
        ? "终检阶段完成"
        : statusRaw === "failed" || statusRaw === "error"
          ? "终检阶段受阻"
          : "终检进度";
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag,
        text: bodyText,
      });
    }

    if (type === "qa_final_completed") {
      const passed = payload.passed === true || String(payload.verdict || "").toUpperCase() === "PASS";
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        kind: passed ? "phase" : "bubble",
        tag: passed ? "验收通过" : "待优化",
        text: passed
          ? "终局总验收已完成并顺利通过！"
          : "终局总验收已完成，部分指标需要继续完善。",
      });
    }

    if (type === "task_package_delivered") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "total_qa", at, groupId: gid, taskId: tid,
        tag: "已交付",
        text: `${groupLabel}已打包交付，同步等待合流与复验。`,
      });
    }

    if (type === "task_package_tech_result") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "l2_qa", at, groupId: gid, taskId: tid,
        tag: "检查回传",
        text: `已收到${groupLabel}的技术核验反馈。`,
      });
    }

    if (type === "project_review_result") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "l2_qa", at, groupId: gid, taskId: tid,
        tag: "复核结果",
        text: `已更新${groupLabel}的阶段性复核结论。`,
      });
    }

    if (type === "item_parked_for_human") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "screener", at, groupId: gid, taskId: tid,
        tag: "等待拍板",
        text: `${isSameSubjectLabel(ev, ctx, payload)}已暂停等待人类导演介入确认。`,
      });
    }

    if (type === "review_rejected") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: human ? "human_director" : "screener", at, groupId: gid, taskId: tid,
        tag: "已退回",
        text: human
          ? `已退回${taskLabel}并附修改意见，等待团队重做。`
          : `${taskLabel}审校未通过，已打回自动修订。`,
      });
    }

    if (type === "god_disposition") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "human_director", at, groupId: gid, taskId: tid,
        tag: "人工裁决",
        text: `已完成对${isSameSubjectLabel(ev, ctx, payload)}的人工裁决。`,
      });
    }

    if (type === "task_abandoned") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "human_director", at, groupId: gid, taskId: tid,
        tag: "已中止",
        text: `已确认中止${groupLabel}的当前尝试。`,
      });
    }

    if (type === "release_delivery_revoked") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "human_director", at, groupId: gid, taskId: tid,
        tag: "撤回交付",
        text: `已撤回${groupLabel}上一版合流交付，准备重新制作。`,
      });
    }

    if (type === "project_release_rework") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "human_director", at, groupId: gid, taskId: tid,
        tag: "封版返工",
        text: "已发起封版前返工，请团队按意见修订后再次验收。",
      });
    }

    if (type === "criteria_change_request") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "screener", at, groupId: gid, taskId: tid,
        tag: "标准微调",
        text: `已提交${taskLabel}的验收标准微调申请，等待导演审批。`,
      });
    }

    if (type === "authorization_renewal_escalated") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "orchestrator", at, groupId: gid, taskId: tid,
        tag: "授权提醒",
        text: `${groupLabel}执行授权接近期限，请留意续期进度。`,
      });
    }

    if (type === "delay_warning") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "orchestrator", at, groupId: gid, taskId: tid,
        tag: "耗时提示",
        text: `${isSameSubjectLabel(ev, ctx, payload)}耗时较长，仍在后台持续推进。`,
      });
    }

    if (type === "downstream_frozen") {
      const frozen = payload.downstream_frozen === true;
      return makeBubble({
        id, seq, layer: "L3", roleKey: "orchestrator", at, groupId: gid, taskId: tid,
        tag: frozen ? "暂缓下游" : "恢复下游",
        text: frozen
          ? `受${groupLabel}进度影响，下游依赖任务已暂缓启动。`
          : `${groupLabel}问题已缓解，下游任务已恢复排队。`,
      });
    }

    if (type === "execution_plan_revised") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "orchestrator", at, groupId: gid, taskId: tid,
        tag: "排程更新",
        text: "制作排程已更新，正在按最新计划继续调度。",
      });
    }

    if (type === "rework_review_invalidated") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "orchestrator", at, groupId: gid, taskId: tid,
        tag: "重置审校",
        text: `${groupLabel}进入返工，已清空旧版审校记录。`,
      });
    }

    if (type === "artifact_restored") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "orchestrator", at, groupId: gid, taskId: tid,
        tag: "恢复快照",
        text: `已恢复${taskLabel}的可用历史版本快照。`,
      });
    }

    if (type === "baseline_rebound") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "orchestrator", at, groupId: gid, taskId: tid,
        tag: "基线对齐",
        text: `${groupLabel}已重新对齐到最新工程基线。`,
      });
    }

    if (type === "autorun_retries_reset") {
      return makeBubble({
        id, seq, layer: "L3", roleKey: "human_director", at, groupId: gid, taskId: tid,
        tag: "重置重试",
        text: `已重置${groupLabel}的重试次数，准备重新推进。`,
      });
    }

    return null;
  }

  function translateL2Event(ev, ctx = {}) {
    if (!ev || typeof ev !== "object") return null;
    const type = String(ev.event_type || ev.type || "").trim();
    if (!type || SKIP_L2_EVENTS.has(type)) return null;

    const payload = ev.payload && typeof ev.payload === "object" ? ev.payload : {};
    const seq = Number(ev.seq || 0);
    const at = ev.occurred_at || ev.emitted_at || ev.at || "";
    const tid = String(ev.task_id || payload.task_id || "");
    const gid = String(payload.group_id || ev.group_id || "");
    const id = `L2:${seq || `${type}:${gid}:${tid}`}`;
    const groupLabel = resolveGroupLabel(gid, payload, ctx.groupTitleMap);
    const taskLabel = resolveTaskLabel(tid, payload, ctx.taskTitleMap);
    const human = isHumanActor(ev, payload);

    if (type === "PROJECT_LOADED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        kind: "phase",
        text: "策划方案已交接，准备拆解制作排程",
      });
    }

    if (type === "ARCHITECTURE_PLANNED") {
      const hasFallback = Boolean(payload.fallback_reason);
      return makeBubble({
        id, seq, layer: "L2", roleKey: "dag_architect", at,
        tag: hasFallback ? "规则兜底" : "建图完成",
        text: hasFallback
          ? "模型建图暂不可用，已临时用规则方案生成基础排程。"
          : "已完成模块拆分、依赖连线与联调检查点规划。",
      });
    }

    if (type === "DELTA_UPGRADE_APPLIED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "dag_architect", at,
        tag: "版本同步",
        text: "已吸收新版策划变更，受影响的任务组已重新排程。",
      });
    }

    if (type.startsWith("DESCOPING_")) {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "dag_architect", at,
        tag: "范围评估",
        text: "已结合当前工期与优先级完成范围调整评估。",
      });
    }

    if (type === "E1_GROUP_DISPATCHED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at, groupId: gid,
        tag: payload.resent ? "重新派单" : "已派单",
        text: payload.resent
          ? `已向执行团队重新同步${groupLabel}开工指令。`
          : `已向执行团队下发${groupLabel}开工指令，准备开干！`,
      });
    }

    if (type === "E1_GROUP_DISPATCH_FAILED") {
      const errCode = String(payload.code || "").trim();
      const rawDetail = String(payload.message || "").replace(/\s+/g, " ").trim();
      const detail = rawDetail.length > 140 ? `${rawDetail.slice(0, 140)}…` : rawDetail;
      const isChannelMismatch = errCode === "ERR_EXEC_CHANNEL" || detail.includes("不匹配");
      const text = isChannelMismatch
        ? `下发${groupLabel}开工指令失败：执行通道绑定不匹配${detail ? `（${detail}）` : ""}，请改用多项目 HTTP 通道或切换匹配项目。`
        : detail
          ? `下发${groupLabel}开工指令受阻（${detail}）${payload.retryable === false ? "。" : "，等待恢复重试。"}`
          : `下发${groupLabel}开工指令时遇到波动，正在等待恢复重试。`;
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at, groupId: gid,
        tag: isChannelMismatch ? "通道不匹配" : "派单受阻",
        text,
      });
    }

    if (type === "GATE_G1_CONFIRMED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "human_director", at,
        kind: "phase",
        tag: "技术栈定案",
        text: "技术栈已确认，正式进入排程与制作准备",
      });
    }

    if (type === "GATE_G2_DECIDED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "human_director", at, taskId: tid,
        tag: "场景拍板",
        text: `已对${tid ? taskLabel : "验收场景"}完成人工确认。`,
      });
    }

    if (type === "ACCEPTANCE_SCENARIOS_APPROVED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        kind: "phase",
        tag: "标准冻结",
        text: "验收考卷已冻结，各团队将严格按此标准交付",
      });
    }

    if (type === "SCENARIO_AUTHORED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, taskId: tid,
        tag: "考卷就绪",
        text: `已为${taskLabel}撰写完成独立验收场景。`,
      });
    }

    if (type === "SCENARIO_AUTHOR_FALLBACK") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, taskId: tid,
        tag: "备用生成",
        text: `${taskLabel}验收场景已通过备用方式补充完成。`,
      });
    }

    if (type === "SCENARIO_AUTHOR_FAILED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, taskId: tid,
        tag: "待补写",
        text: `${taskLabel}验收场景未能顺利生成，已记入待处理清单。`,
      });
    }

    if (type === "E8_DELIVERY_RECEIVED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, groupId: gid,
        tag: "收到交付",
        text: `已收到${groupLabel}交付回执，正在展开独立复验。`,
      });
    }

    if (type === "E8_MILESTONE_ACTIVE" || type === "E8_PASS" || type === "E8_APPROVED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, groupId: gid,
        tag: "独立通过",
        text: `${groupLabel}已通过独立复验，里程碑顺利点亮！`,
      });
    }

    if (type === "E8_FAIL" || type === "E8_REJECTED" || type === "E8_REWORK") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, groupId: gid,
        tag: "复验退回",
        text: `${groupLabel}独立复验发现待修项，已退回执行团队返工。`,
      });
    }

    if (type === "XINTEG_VERIFIED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, taskId: tid,
        tag: "联调通过",
        text: `${taskLabel}跨模块联调核验已完成。`,
      });
    }

    if (type === "SEAM_RECEIPT_REJECTED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at,
        tag: "接缝退回",
        text: "跨模块接缝回执未通过复核，已退回排查对齐。",
      });
    }

    if (type === "L2_SEAM_RERUN_DISAGREEMENT") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at,
        tag: "结果差异",
        text: "独立复跑接缝检查与执行层反馈存在差异，已标记待查。",
      });
    }

    if (type === "QA_FINAL_PASSED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at,
        kind: "phase",
        tag: "可封版",
        text: "独立终局总验收全部通过，等待人类导演封版发布！",
      });
    }

    if (type === "GATE_G3_CR_EXPORTED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at, taskId: tid,
        tag: "需求变更",
        text: "发现疑似需求冲突，已导出变更单提交策划确认。",
      });
    }

    if (type === "GATE_G4_RELEASED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "human_director", at,
        kind: "phase",
        tag: "正式发布",
        text: "人类导演已正式拍板封版发布！",
      });
    }

    if (type === "GATE_G4_REJECTED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "human_director", at,
        tag: "封版退回",
        text: "封版前发现需打磨之处，已退回相关任务组继续修订。",
      });
    }

    if (type === "GROUP_REWORK_SYNCED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at, groupId: gid,
        tag: "同步返工",
        text: `已向执行团队同步${groupLabel}的返工指令。`,
      });
    }

    if (type === "REWORK_CONVERGENCE_STOPPED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at, groupId: gid,
        tag: "返工收敛",
        text: `${groupLabel}多轮返工尚未收敛，已暂停并等待导演拍板。`,
      });
    }

    if (type === "BUDGET_EXHAUSTED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        tag: "预算保护",
        text: "已触达预算保护线，暂停派发新任务组等待确认。",
      });
    }

    if (type === "CRITERIA_CHANGE_ADJUDICATED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: human ? "human_director" : "orchestrator", at,
        tag: "标准裁决",
        text: "已对验收标准变更申请完成裁决。",
      });
    }

    if (type === "CRITERIA_CHANGE_REVIEWED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "l2_qa", at,
        tag: "标准复核",
        text: "已完成验收标准微调的等价性复核。",
      });
    }

    if (type === "CRITERIA_CHANGE_WITHDRAWN") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: human ? "human_director" : "orchestrator", at,
        tag: "撤回申请",
        text: "已撤回一条待处理的验收标准变更申请。",
      });
    }

    if (type === "CRITERIA_CHANGE_ESCALATED_L1") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        tag: "升级策划",
        text: "已将重大验收标准变更升级回策划层确认。",
      });
    }

    if (type === "CRITERIA_CHANGE_RESOLVED_BY_DELTA_RFC") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        tag: "已采纳",
        text: "策划新版变更已解决待审的验收标准调整项。",
      });
    }

    if (type === "CRITERIA_CHANGE_REJECTED_BY_DELTA_RFC") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        tag: "未采纳",
        text: "策划新版变更未采纳该项标准调整。",
      });
    }

    if (type === "L3_PROJECTION_ESCALATED") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        tag: "同步提示",
        text: "执行层状态同步延迟偏久，请留意连接状态。",
      });
    }

    if (type === "ORCHESTRATOR_ERROR") {
      return makeBubble({
        id, seq, layer: "L2", roleKey: "orchestrator", at,
        tag: "流程提示",
        text: "编排流程出现波动，请查看顶部状态提示。",
      });
    }

    return null;
  }

  function buildTypingBubbles(executingList = [], taskTitleMap = null) {
    if (!Array.isArray(executingList)) return [];
    const seen = new Set();
    const out = [];
    for (const item of executingList) {
      if (!item || typeof item !== "object") continue;
      const tid = String(item.task_id || "");
      const gid = String(item.group_id || "");
      const key = `${gid}:${tid}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const roleKey = resolveRoleKeyByDiscipline(item.discipline, tid);
      const label = resolveTaskLabel(tid, { title: item.title }, taskTitleMap);
      const def = roleDef(roleKey);
      out.push({
        id: `typing:${key}`,
        speaker_key: def.key,
        speaker_name: def.name,
        suit: def.suit,
        category: def.category,
        accent: def.accent,
        soft: def.soft,
        border: def.border,
        text: `正在制作${label}…`,
        group_id: gid,
        task_id: tid,
      });
    }
    return out;
  }

  function buildRoster(messages = [], executingList = []) {
    const map = new Map();
    const ensure = (roleKey) => {
      const def = roleDef(roleKey);
      if (!map.has(def.key)) {
        map.set(def.key, {
          key: def.key,
          name: def.name,
          suit: def.suit,
          layer: def.layer,
          category: def.category,
          accent: def.accent,
          soft: def.soft,
          border: def.border,
          isTyping: false,
          hasSpoken: false,
          count: 0,
          activeCount: 0,
        });
      }
      return map.get(def.key);
    };

    for (const msg of Array.isArray(messages) ? messages : []) {
      if (!msg || !msg.speaker_key) continue;
      const entry = ensure(msg.speaker_key);
      entry.hasSpoken = true;
      entry.count += 1;
    }

    for (const item of Array.isArray(executingList) ? executingList : []) {
      if (!item || typeof item !== "object") continue;
      const roleKey = resolveRoleKeyByDiscipline(item.discipline, item.task_id || "");
      const entry = ensure(roleKey);
      entry.isTyping = true;
      entry.activeCount += 1;
    }

    return Array.from(map.values()).sort((a, b) => {
      if (a.isTyping !== b.isTyping) return a.isTyping ? -1 : 1;
      if (a.activeCount !== b.activeCount) return b.activeCount - a.activeCount;
      return b.count - a.count;
    });
  }

  function shouldShowChatShell(ctx = {}) {
    const layer = String(ctx.activeLayer || "").toLowerCase();
    const pid = String(ctx.activeProjectId || "").trim();
    if (!pid) return false;
    if (layer !== "orchestrator" && layer !== "execution") return false;
    if (ctx.modelsOverlayOpen || ctx.pluginsOverlayOpen) return false;
    return true;
  }

  function filterMessages(messages = [], filter = "all") {
    if (!Array.isArray(messages)) return [];
    if (filter === "produce") return messages.filter((m) => m.category === "produce");
    if (filter === "review") return messages.filter((m) => m.category === "review");
    return messages;
  }

  function formatPillBadge(executingList = [], messageCount = 0) {
    const list = Array.isArray(executingList) ? executingList : [];
    if (list.length > 0) {
      const grpCount = new Set(list.map((e) => String(e?.group_id || e?.task_id || "")).filter(Boolean)).size;
      if (list.length > grpCount && grpCount > 0) {
        return `${grpCount} 组 · ${list.length} 项并行`;
      }
      if (list.length === 1) return "1 项制作中";
      return `${list.length} 组并行中`;
    }
    return messageCount > 0 ? `${messageCount}` : "待命";
  }

  const publicApi = {
    ROLE_DEFS,
    sanitizeHumanText,
    looksLikeInternalCode,
    resolveRoleKeyByDiscipline,
    resolveTaskLabel,
    resolveGroupLabel,
    translateL3Event,
    translateL2Event,
    buildTypingBubbles,
    buildRoster,
    shouldShowChatShell,
    filterMessages,
    formatPillBadge,
  };

  if (typeof globalThis !== "undefined") {
    globalThis.__studioAgentChat__ = publicApi;
  }

  // Node 测试环境到此为止，不触碰 DOM
  if (typeof document === "undefined" || typeof window === "undefined") {
    return;
  }

  /* ==========================================================================
     浏览器运行时控制器（挂载至 #agent-chat-shell）
     ========================================================================== */
  const state = {
    projectId: "",
    open: false,
    autoOpenedForPid: "",
    minimizedByUser: readSessionMinimized(),
    filter: "all", // "all" | "produce" | "review"
    lastL3Seq: 0,
    lastL2Seq: 0,
    l3LoadedOnce: false,
    l2LoadedOnce: false,
    messages: [],
    seenIds: new Set(),
    taskTitleMap: new Map(),
    groupTitleMap: new Map(),
    liveStatus: null,
    pollTimer: null,
    polling: false,
    shellVisible: false,
  };

  function readSessionMinimized() {
    try {
      return window.sessionStorage ? window.sessionStorage.getItem(SESSION_MIN_KEY) === "1" : false;
    } catch (_) {
      return false;
    }
  }

  function writeSessionMinimized(val) {
    try {
      if (window.sessionStorage) {
        if (val) window.sessionStorage.setItem(SESSION_MIN_KEY, "1");
        else window.sessionStorage.removeItem(SESSION_MIN_KEY);
      }
    } catch (_) {
      /* ignore */
    }
  }

  function readStudioContext() {
    const truth = globalThis.__studioUiTruth__?.getStudioState?.() || {};
    const hashParams = new URLSearchParams((window.location.hash || "").slice(1));
    const searchParams = new URLSearchParams(window.location.search || "");
    const activeTab = document.querySelector(".layer-tab.active");
    const activeLayer =
      truth.activeLayer ||
      activeTab?.dataset?.layer ||
      hashParams.get("layer") ||
      searchParams.get("layer") ||
      "deliberation";
    const activeProjectId =
      truth.activeProjectId ||
      hashParams.get("project") ||
      hashParams.get("project_id") ||
      searchParams.get("project") ||
      searchParams.get("project_id") ||
      "";
    const panelModels = document.getElementById("panel-models");
    const panelPlugins = document.getElementById("panel-plugins");
    const modelsOverlayOpen = Boolean(panelModels && !panelModels.classList.contains("hidden"));
    const pluginsOverlayOpen = Boolean(panelPlugins && !panelPlugins.classList.contains("hidden"));
    return { activeLayer, activeProjectId, modelsOverlayOpen, pluginsOverlayOpen };
  }

  function absorbTitlesFromLiveStatus(ls) {
    if (!ls || typeof ls !== "object") return;
    const lists = [ls.executing, ls.pending_reviews, ls.ai_errors];
    for (const arr of lists) {
      if (!Array.isArray(arr)) continue;
      for (const item of arr) {
        if (!item || typeof item !== "object") continue;
        if (item.task_id && item.title && !looksLikeInternalCode(item.title)) {
          state.taskTitleMap.set(String(item.task_id), String(item.title));
        }
      }
    }
    const groupLists = [ls.runnable_groups, ls.pending_group_reviews, ls.rejected_packages];
    for (const arr of groupLists) {
      if (!Array.isArray(arr)) continue;
      for (const g of arr) {
        if (!g || typeof g !== "object") continue;
        if (g.group_id && g.title && !looksLikeInternalCode(g.title)) {
          state.groupTitleMap.set(String(g.group_id), String(g.title));
        }
      }
    }
    if (ls.next_runnable?.group_id && ls.next_runnable?.title && !looksLikeInternalCode(ls.next_runnable.title)) {
      state.groupTitleMap.set(String(ls.next_runnable.group_id), String(ls.next_runnable.title));
    }
  }

  function absorbTitlesFromEvents(events = []) {
    for (const ev of events) {
      const p = ev?.payload;
      if (!p || typeof p !== "object") continue;
      const tid = p.task_id || ev.task_id;
      const tTitle = p.task_title || (tid ? p.title : "");
      if (tid && tTitle && !looksLikeInternalCode(tTitle)) {
        state.taskTitleMap.set(String(tid), String(tTitle));
      }
      if (p.group_id && p.group_title && !looksLikeInternalCode(p.group_title)) {
        state.groupTitleMap.set(String(p.group_id), String(p.group_title));
      }
    }
  }

  function sortAndTrimMessages() {
    state.messages.sort((a, b) => {
      const ta = a.at ? Date.parse(a.at) : NaN;
      const tb = b.at ? Date.parse(b.at) : NaN;
      if (Number.isFinite(ta) && Number.isFinite(tb) && ta !== tb) return ta - tb;
      if (a.layer !== b.layer) return a.layer === "L2" ? -1 : 1;
      return a.seq - b.seq;
    });
    if (state.messages.length > MAX_HISTORY_MESSAGES) {
      const dropped = state.messages.splice(0, state.messages.length - MAX_HISTORY_MESSAGES);
      for (const d of dropped) state.seenIds.delete(d.id);
    }
  }

  function pushTranslated(bubbles = []) {
    let added = 0;
    for (const b of bubbles) {
      if (!b || state.seenIds.has(b.id)) continue;
      state.seenIds.add(b.id);
      state.messages.push(b);
      added += 1;
    }
    if (added > 0) sortAndTrimMessages();
    return added;
  }

  function resetForProject(pid) {
    state.projectId = pid;
    state.lastL3Seq = 0;
    state.lastL2Seq = 0;
    state.l3LoadedOnce = false;
    state.l2LoadedOnce = false;
    state.messages = [];
    state.seenIds = new Set();
    state.taskTitleMap = new Map();
    state.groupTitleMap = new Map();
    state.liveStatus = null;
    state.autoOpenedForPid = "";
    const feedEl = document.getElementById("agent-chat-feed");
    if (feedEl?.dataset) {
      feedEl.dataset.hasRendered = "";
      feedEl.dataset.feedSig = "";
    }
    const rosterEl = document.getElementById("agent-chat-roster");
    if (rosterEl?.dataset) {
      rosterEl.dataset.rosterSig = "";
    }
  }

  function ensureShellMarkup() {
    const root = document.getElementById("agent-chat-shell");
    if (!root) return null;
    if (!root.dataset.mounted) {
      root.innerHTML = `
        <button id="agent-chat-pill" class="chat-pill" type="button" aria-expanded="false" aria-controls="agent-chat-window">
          <span class="chat-pill-dot" aria-hidden="true"></span>
          <span>💬 多 Agent 实况</span>
          <span id="agent-chat-pill-count" class="chat-pill-count">待命</span>
        </button>

        <section id="agent-chat-window" class="chat-window hidden" aria-label="多 Agent 实时协作实况室">
          <header class="chat-head">
            <div class="chat-head-left">
              <span class="chat-head-suit" aria-hidden="true">✦</span>
              <div>
                <strong>多 Agent 实况室</strong>
                <span id="agent-chat-head-sub" class="chat-head-sub">实时查看编排与执行团队在干什么</span>
              </div>
            </div>
            <div class="chat-head-tools">
              <button id="agent-chat-minimize" class="quiet-btn btn-xs" type="button" title="收起实况窗">−</button>
            </div>
          </header>

          <div class="agent-chat-filter-bar" role="tablist" aria-label="消息筛选">
            <button type="button" class="agent-chat-filter active" data-ac-filter="all" role="tab" aria-selected="true">全部</button>
            <button type="button" class="agent-chat-filter" data-ac-filter="produce" role="tab" aria-selected="false">制作</button>
            <button type="button" class="agent-chat-filter" data-ac-filter="review" role="tab" aria-selected="false">审校合流</button>
            <span id="agent-chat-progress-hint" class="agent-chat-progress-hint"></span>
          </div>

          <div id="agent-chat-roster" class="chat-roster" aria-label="参与角色花名册"></div>

          <div id="agent-chat-feed" class="chat-feed" aria-live="polite"></div>
        </section>
      `;
      root.dataset.mounted = "1";

      const pill = document.getElementById("agent-chat-pill");
      const minBtn = document.getElementById("agent-chat-minimize");
      if (pill) {
        pill.addEventListener("click", () => {
          state.open = true;
          state.minimizedByUser = false;
          writeSessionMinimized(false);
          render(true);
        });
      }
      if (minBtn) {
        minBtn.addEventListener("click", () => {
          state.open = false;
          state.minimizedByUser = true;
          writeSessionMinimized(true);
          render(false);
        });
      }
      root.addEventListener("click", (ev) => {
        const btn = ev.target.closest?.("[data-ac-filter]");
        if (!btn) return;
        const next = btn.dataset.acFilter || "all";
        if (next === state.filter) return;
        state.filter = next;
        render(true);
      });
    }
    return root;
  }

  function renderBubbleTime(atStr) {
    if (!atStr) return "";
    const d = new Date(atStr);
    if (Number.isNaN(d.getTime())) return "";
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  }

  function setTextIfChanged(el, nextText) {
    if (!el) return false;
    const text = String(nextText ?? "");
    if (el.textContent === text) return false;
    el.textContent = text;
    return true;
  }

  function setAttrIfChanged(el, name, nextVal) {
    if (!el || typeof el.setAttribute !== "function") return false;
    const val = String(nextVal ?? "");
    const cur = typeof el.getAttribute === "function" ? el.getAttribute(name) : null;
    if (cur === val) return false;
    el.setAttribute(name, val);
    return true;
  }

  function applyRoleVars(el, role) {
    if (!el || !el.style || !role) return;
    if (typeof el.style.setProperty === "function") {
      el.style.setProperty("--role-accent", role.accent || "");
      el.style.setProperty("--role-soft", role.soft || "");
      el.style.setProperty("--role-border", role.border || "");
    } else {
      el.style["--role-accent"] = role.accent || "";
      el.style["--role-soft"] = role.soft || "";
      el.style["--role-border"] = role.border || "";
    }
  }

  function createRosterItemElement(entry) {
    const span = document.createElement("span");
    span.dataset.roleKey = entry.key;
    updateRosterItemElement(span, entry);
    return span;
  }

  function updateRosterItemElement(el, entry) {
    if (el.dataset.rosterItemSig === entry.sig) return false;
    el.className = entry.cls;
    if (entry.isEmpty) {
      if (el.title) el.title = "";
      el.textContent = entry.label;
    } else {
      el.title = entry.title;
      applyRoleVars(el, entry.role);
      el.textContent = entry.label;
    }
    el.dataset.rosterItemSig = entry.sig;
    return true;
  }

  function reconcileRoster(rosterEl, roster) {
    if (!rosterEl) return false;
    const entries =
      roster.length === 0
        ? [
            {
              key: "__empty__",
              isEmpty: true,
              cls: "chat-avatar",
              title: "",
              label: "暂无活跃成员",
              sig: "empty|暂无活跃成员",
            },
          ]
        : roster.map((r) => {
            const cls = `chat-avatar${r.isTyping ? " typing" : ""}${r.hasSpoken ? " spoken" : ""} agent-role-chip`;
            const title = r.isTyping
              ? `${r.name}（工作中 · ${r.activeCount} 项）`
              : `${r.name}（已发言 ${r.count} 次）`;
            const label = `${r.suit} ${r.name}`;
            const sig = [cls, title, label, r.accent, r.soft, r.border].join("|");
            return { key: r.key, isEmpty: false, cls, title, label, role: r, sig };
          });

    const wholeSig = entries.map((e) => `${e.key}=${e.sig}`).join("\n");
    const existingChildren = Array.from(rosterEl.children || []);
    if (rosterEl.dataset.rosterSig === wholeSig && existingChildren.length === entries.length) {
      return false;
    }

    const existingByKey = new Map();
    for (const child of existingChildren) {
      const k = child?.dataset?.roleKey;
      if (k) existingByKey.set(k, child);
      else if (typeof child.remove === "function") child.remove();
    }

    const nextKeys = new Set(entries.map((e) => e.key));
    for (const [k, node] of existingByKey.entries()) {
      if (!nextKeys.has(k)) {
        if (typeof node.remove === "function") node.remove();
        else if (typeof rosterEl.removeChild === "function") rosterEl.removeChild(node);
        existingByKey.delete(k);
      }
    }

    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i];
      let node = existingByKey.get(entry.key);
      if (node) {
        updateRosterItemElement(node, entry);
      } else {
        node = createRosterItemElement(entry);
      }
      const curAtIdx = rosterEl.children[i];
      if (curAtIdx !== node) {
        if (curAtIdx && typeof rosterEl.insertBefore === "function") {
          rosterEl.insertBefore(node, curAtIdx);
        } else {
          rosterEl.appendChild(node);
        }
      }
    }

    rosterEl.dataset.rosterSig = wholeSig;
    return true;
  }

  function buildFeedEntries(messages, executing, filter, taskTitleMap) {
    const filtered = filterMessages(messages, filter);
    const entries = [];
    let lastLayer = "";
    for (const m of filtered) {
      if (m.layer && m.layer !== lastLayer) {
        const label = m.layer === "L2" ? "02 制作排程 · 编排动态" : "03 执行产出 · 团队实况";
        entries.push({
          key: `divider:${m.layer}:${m.id}`,
          kind: "divider",
          label,
          sig: `divider|${label}`,
        });
        lastLayer = m.layer;
      }
      if (m.kind === "phase") {
        const text = `${m.suit} ${m.text}`;
        entries.push({
          key: `msg:${m.id}`,
          kind: "phase",
          text,
          sig: `phase|${text}`,
        });
      } else {
        const hhmm = renderBubbleTime(m.at);
        entries.push({
          key: `msg:${m.id}`,
          kind: "bubble",
          data: m,
          hhmm,
          sig: [
            "bubble",
            m.speaker_name,
            m.suit,
            m.model || "",
            m.tag || "",
            hhmm,
            m.text,
            m.accent,
            m.soft,
            m.border,
          ].join("|"),
        });
      }
    }

    const typingList = filter === "review" ? [] : buildTypingBubbles(executing, taskTitleMap);
    for (const t of typingList) {
      entries.push({
        key: `typing:${t.id}`,
        kind: "typing",
        data: t,
        sig: ["typing", t.speaker_name, t.suit, t.text, t.accent, t.soft, t.border].join("|"),
      });
    }

    if (entries.length === 0) {
      const emptyText =
        filter === "all"
          ? "暂无可展示的团队协作动态。派发任务组或启动制作后，各 AI 角色会在这里实时汇报进度。"
          : "当前筛选条件下暂无动态，可切回「全部」查看。";
      entries.push({
        key: `empty:${filter}`,
        kind: "empty",
        text: emptyText,
        sig: `empty|${emptyText}`,
      });
    }
    return entries;
  }

  function createFeedEntryElement(entry) {
    const el = document.createElement("div");
    el.dataset.chatKey = entry.key;
    el.dataset.chatKind = entry.kind;
    if (entry.kind === "divider") {
      el.className = "chat-step-divider";
      const span = document.createElement("span");
      el.appendChild(span);
    } else if (entry.kind === "phase") {
      el.className = "chat-phase";
      const span = document.createElement("span");
      el.appendChild(span);
    } else if (entry.kind === "empty") {
      el.className = "agent-chat-empty";
    } else if (entry.kind === "bubble") {
      el.className = "chat-bubble-row";
      const avatar = document.createElement("div");
      avatar.className = "chat-bubble-avatar agent-role-avatar";
      const bubble = document.createElement("div");
      bubble.className = "chat-bubble";
      const meta = document.createElement("div");
      meta.className = "chat-bubble-meta";
      const strong = document.createElement("strong");
      const modelChip = document.createElement("span");
      modelChip.className = "chat-model-chip";
      const tagChip = document.createElement("span");
      tagChip.className = "chat-tag-chip";
      const timeSpan = document.createElement("span");
      timeSpan.className = "agent-chat-time";
      meta.appendChild(strong);
      meta.appendChild(modelChip);
      meta.appendChild(tagChip);
      meta.appendChild(timeSpan);
      const body = document.createElement("div");
      body.className = "chat-bubble-text";
      bubble.appendChild(meta);
      bubble.appendChild(body);
      el.appendChild(avatar);
      el.appendChild(bubble);
    } else if (entry.kind === "typing") {
      el.className = "chat-bubble-row is-typing";
      const avatar = document.createElement("div");
      avatar.className = "chat-bubble-avatar agent-role-avatar typing";
      const bubble = document.createElement("div");
      bubble.className = "chat-bubble typing";
      const meta = document.createElement("div");
      meta.className = "chat-bubble-meta";
      const strong = document.createElement("strong");
      const workingChip = document.createElement("span");
      workingChip.className = "chat-tag-chip agent-working-chip";
      workingChip.textContent = "制作中";
      const dots = document.createElement("span");
      dots.className = "chat-typing-dots";
      dots.setAttribute("aria-label", "正在制作");
      for (let i = 0; i < 3; i++) dots.appendChild(document.createElement("i"));
      meta.appendChild(strong);
      meta.appendChild(workingChip);
      meta.appendChild(dots);
      const body = document.createElement("div");
      body.className = "chat-bubble-text";
      bubble.appendChild(meta);
      bubble.appendChild(body);
      el.appendChild(avatar);
      el.appendChild(bubble);
    }
    updateFeedEntryElement(el, entry);
    return el;
  }

  function updateFeedEntryElement(el, entry) {
    if (el.dataset.chatSig === entry.sig) return false;
    if (entry.kind === "divider") {
      const span = el.children[0];
      if (span) span.textContent = entry.label;
    } else if (entry.kind === "phase") {
      const span = el.children[0];
      if (span) span.textContent = entry.text;
    } else if (entry.kind === "empty") {
      el.textContent = entry.text;
    } else if (entry.kind === "bubble") {
      const m = entry.data;
      applyRoleVars(el, m);
      const avatar = el.children[0];
      const bubble = el.children[1];
      const meta = bubble?.children?.[0];
      const body = bubble?.children?.[1];
      if (avatar) avatar.textContent = m.suit;
      if (meta) {
        const strong = meta.children[0];
        const modelChip = meta.children[1];
        const tagChip = meta.children[2];
        const timeSpan = meta.children[3];
        if (strong) strong.textContent = m.speaker_name;
        if (modelChip) {
          modelChip.textContent = m.model || "";
          modelChip.classList.toggle("hidden", !m.model);
        }
        if (tagChip) {
          tagChip.textContent = m.tag || "";
          tagChip.classList.toggle("hidden", !m.tag);
        }
        if (timeSpan) {
          timeSpan.textContent = entry.hhmm || "";
          timeSpan.classList.toggle("hidden", !entry.hhmm);
        }
      }
      if (body) body.textContent = m.text;
    } else if (entry.kind === "typing") {
      const t = entry.data;
      applyRoleVars(el, t);
      const avatar = el.children[0];
      const bubble = el.children[1];
      const meta = bubble?.children?.[0];
      const body = bubble?.children?.[1];
      if (avatar) avatar.textContent = t.suit;
      if (meta?.children?.[0]) meta.children[0].textContent = t.speaker_name;
      if (body) body.textContent = t.text;
    }
    el.dataset.chatSig = entry.sig;
    return true;
  }

  function reconcileFeed(feedEl, entries) {
    if (!feedEl) return { addedCount: 0, changed: false };
    const wholeSig = entries.map((e) => `${e.key}=${e.sig}`).join("\n");
    const existingChildren = Array.from(feedEl.children || []);
    if (feedEl.dataset.feedSig === wholeSig && existingChildren.length === entries.length) {
      return { addedCount: 0, changed: false };
    }

    const existingByKey = new Map();
    for (const child of existingChildren) {
      const k = child?.dataset?.chatKey;
      if (k) existingByKey.set(k, child);
      else if (typeof child.remove === "function") child.remove();
    }

    const nextKeys = new Set(entries.map((e) => e.key));
    let changed = false;
    for (const [k, node] of existingByKey.entries()) {
      if (!nextKeys.has(k)) {
        if (typeof node.remove === "function") node.remove();
        else if (typeof feedEl.removeChild === "function") feedEl.removeChild(node);
        existingByKey.delete(k);
        changed = true;
      }
    }

    let addedCount = 0;
    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i];
      let node = existingByKey.get(entry.key);
      if (node && node.dataset.chatKind === entry.kind) {
        if (updateFeedEntryElement(node, entry)) changed = true;
      } else {
        if (node) {
          if (typeof node.remove === "function") node.remove();
          else if (typeof feedEl.removeChild === "function") feedEl.removeChild(node);
        }
        node = createFeedEntryElement(entry);
        if (entry.kind === "bubble" || entry.kind === "phase" || entry.kind === "typing") {
          addedCount += 1;
        }
        changed = true;
      }
      const curAtIdx = feedEl.children[i];
      if (curAtIdx !== node) {
        if (curAtIdx && typeof feedEl.insertBefore === "function") {
          feedEl.insertBefore(node, curAtIdx);
        } else {
          feedEl.appendChild(node);
        }
        changed = true;
      }
    }

    feedEl.dataset.feedSig = wholeSig;
    return { addedCount, changed };
  }

  function render(forceScroll = false) {
    const ctx = readStudioContext();
    const visible = shouldShowChatShell(ctx);
    state.shellVisible = visible;
    const root = ensureShellMarkup();
    if (!root) return;

    if (!visible) {
      root.classList.add("hidden");
      return;
    }
    root.classList.remove("hidden");

    const pill = document.getElementById("agent-chat-pill");
    const win = document.getElementById("agent-chat-window");
    const countEl = document.getElementById("agent-chat-pill-count");
    const rosterEl = document.getElementById("agent-chat-roster");
    const feedEl = document.getElementById("agent-chat-feed");
    const subEl = document.getElementById("agent-chat-head-sub");
    const progEl = document.getElementById("agent-chat-progress-hint");

    const executing = Array.isArray(state.liveStatus?.executing) ? state.liveStatus.executing : [];
    const isLive = executing.length > 0;
    const badgeText = formatPillBadge(executing, state.messages.length);

    if (pill) {
      pill.classList.toggle("hidden", state.open);
      pill.classList.toggle("is-live", isLive);
      setAttrIfChanged(pill, "aria-expanded", state.open ? "true" : "false");
    }
    setTextIfChanged(countEl, badgeText);
    if (win) win.classList.toggle("hidden", !state.open);

    const nextSub = isLive
      ? `正在并行推进 · ${badgeText}`
      : state.messages.length > 0
        ? "实时查看编排与执行团队动态"
        : "等待编排与执行团队开工";
    setTextIfChanged(subEl, nextSub);

    const merged = Number(state.liveStatus?.merged_groups || 0);
    const total = Number(state.liveStatus?.total_groups || 0);
    setTextIfChanged(progEl, total > 0 ? `已合流 ${merged}/${total}` : "");

    root.querySelectorAll("[data-ac-filter]").forEach((btn) => {
      const active = btn.dataset.acFilter === state.filter;
      btn.classList.toggle("active", active);
      setAttrIfChanged(btn, "aria-selected", active ? "true" : "false");
    });

    if (!state.open) return;

    const roster = buildRoster(state.messages, executing);
    reconcileRoster(rosterEl, roster);

    if (feedEl) {
      const firstRender = !feedEl.dataset.hasRendered;
      const wasNearBottom =
        firstRender || feedEl.scrollHeight - feedEl.scrollTop - feedEl.clientHeight < 64;

      const entries = buildFeedEntries(state.messages, executing, state.filter, state.taskTitleMap);
      const { addedCount } = reconcileFeed(feedEl, entries);

      feedEl.dataset.hasRendered = "1";
      if (forceScroll || firstRender || (wasNearBottom && addedCount > 0)) {
        feedEl.scrollTop = feedEl.scrollHeight;
      }
    }
  }

  async function fetchLiveStatus(pid) {
    try {
      const resp = await fetch(`/execution/api/projects/${encodeURIComponent(pid)}/live-status`);
      if (!resp.ok) return null;
      return await resp.json();
    } catch (_) {
      return null;
    }
  }

  async function fetchL3Events(pid) {
    const collected = [];
    let cursor = state.lastL3Seq;
    const maxPages = state.l3LoadedOnce ? 2 : MAX_L3_CATCHUP_PAGES;
    try {
      for (let i = 0; i < maxPages; i++) {
        const resp = await fetch(
          `/execution/api/projects/${encodeURIComponent(pid)}/execution/events?since_seq=${encodeURIComponent(cursor)}`
        );
        if (!resp.ok) break;
        const data = await resp.json();
        const batch = Array.isArray(data?.events) ? data.events : [];
        if (batch.length === 0) break;
        collected.push(...batch);
        const batchMax = batch.reduce((m, e) => Math.max(m, Number(e?.seq || 0)), cursor);
        if (batchMax <= cursor) break;
        cursor = batchMax;
        if (batch.length < 100) break;
      }
      if (cursor > state.lastL3Seq) state.lastL3Seq = cursor;
      state.l3LoadedOnce = true;
    } catch (_) {
      /* ignore transient fetch failures */
    }
    return collected;
  }

  async function fetchL2Events(pid) {
    try {
      const resp = await fetch(
        `/orchestrator/api/projects/${encodeURIComponent(pid)}/events?since_seq=${encodeURIComponent(state.lastL2Seq)}`
      );
      if (!resp.ok) return [];
      const data = await resp.json();
      const batch = Array.isArray(data?.events) ? data.events : [];
      const maxSeq = batch.reduce((m, e) => Math.max(m, Number(e?.seq || 0)), state.lastL2Seq);
      if (maxSeq > state.lastL2Seq) state.lastL2Seq = maxSeq;
      state.l2LoadedOnce = true;
      return batch;
    } catch (_) {
      return [];
    }
  }

  async function pollOnce() {
    if (document.hidden) return;
    const ctx = readStudioContext();
    const visible = shouldShowChatShell(ctx);
    if (!visible) {
      state.shellVisible = false;
      render(false);
      return;
    }

    const pid = String(ctx.activeProjectId || "").trim();
    if (pid !== state.projectId) {
      resetForProject(pid);
    }

    if (state.polling) return;
    state.polling = true;
    try {
      const isInitialL3 = !state.l3LoadedOnce;
      const isInitialL2 = !state.l2LoadedOnce;
      const [ls, l3Raw, l2Raw] = await Promise.all([
        fetchLiveStatus(pid),
        fetchL3Events(pid),
        fetchL2Events(pid),
      ]);

      // 若在请求期间切换了项目，丢弃过期响应
      if (pid !== state.projectId) return;

      if (ls) {
        state.liveStatus = ls;
        absorbTitlesFromLiveStatus(ls);
      }
      absorbTitlesFromEvents(l3Raw);
      absorbTitlesFromEvents(l2Raw);

      const titleCtx = { taskTitleMap: state.taskTitleMap, groupTitleMap: state.groupTitleMap };
      let l3Bubbles = l3Raw.map((e) => translateL3Event(e, titleCtx)).filter(Boolean);
      let l2Bubbles = l2Raw.map((e) => translateL2Event(e, titleCtx)).filter(Boolean);

      if (isInitialL3 && l3Bubbles.length > INITIAL_L3_TAIL) {
        l3Bubbles = l3Bubbles.slice(-INITIAL_L3_TAIL);
      }
      if (isInitialL2 && l2Bubbles.length > INITIAL_L2_TAIL) {
        l2Bubbles = l2Bubbles.slice(-INITIAL_L2_TAIL);
      }

      pushTranslated(l2Bubbles);
      pushTranslated(l3Bubbles);

      // 首次检测到项目有并行执行中任务，且用户本会话未手动收起时，自动展开实况室
      const execList = Array.isArray(state.liveStatus?.executing) ? state.liveStatus.executing : [];
      if (execList.length > 0 && state.autoOpenedForPid !== pid && !state.minimizedByUser) {
        state.open = true;
        state.autoOpenedForPid = pid;
      }

      render(false);
    } finally {
      state.polling = false;
    }
  }

  function syncVisibilityAndPoll() {
    render(false);
    const ctx = readStudioContext();
    if (shouldShowChatShell(ctx)) {
      void pollOnce();
    }
  }

  function boot() {
    ensureShellMarkup();
    render(false);

    window.addEventListener("hashchange", () => syncVisibilityAndPoll());
    document.addEventListener("click", (ev) => {
      if (ev.target.closest?.(".layer-tab, #btn-studio-models, #btn-studio-plugins, #links-list button")) {
        setTimeout(syncVisibilityAndPoll, 30);
      }
    });

    // 监听 Studio 遮罩面板（模型中心/插件中心）开关，避免改动 app.js
    const mo = new MutationObserver(() => {
      render(false);
    });
    for (const id of ["panel-models", "panel-plugins"]) {
      const el = document.getElementById(id);
      if (el) mo.observe(el, { attributes: true, attributeFilter: ["class"] });
    }

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) syncVisibilityAndPoll();
    });

    void pollOnce();
    state.pollTimer = setInterval(() => {
      void pollOnce();
    }, POLL_INTERVAL_MS);
  }

  if (typeof globalThis !== "undefined" && globalThis.__studioAgentChat__) {
    globalThis.__studioAgentChat__._runtime = {
      state,
      render,
      pollOnce,
      pushTranslated,
      resetForProject,
      buildFeedEntries,
      reconcileFeed,
      reconcileRoster,
      ensureShellMarkup,
    };
  }

  boot();
})();
