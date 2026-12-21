from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Dict, List, Optional

from .base import AdapterResponse


def _short_topic(seed: str, project_name: str = "") -> str:
    # 优先使用提炼出的干净项目名（避开 proj-xxxx 兜底 ID）
    name = project_name.strip()
    if name and not re.match(r"^proj-[0-9a-f]{4,}$", name, re.IGNORECASE):
        return name[:12]
    cleaned = re.sub(r"\s+", " ", seed.strip())
    m_title = re.search(r"[《「“]([^》」”]{2,12})[》」”]", cleaned)
    if m_title:
        return m_title.group(1)
    cleaned = re.sub(r"^(我想做一款|想做一款|我想做一个|想做一个|我想做|想做|做一个|做一款|一款|一个|关于)", "", cleaned).strip()
    # 按标点截断到第一个自然短语，避免出现半截“2D 独立…”
    first_clause = re.split(r"[，,。！？；;\s]", cleaned)[0].strip()
    candidate = first_clause if 2 <= len(first_clause) <= 12 else cleaned[:10]
    return candidate or "这个题材"


def _is_nverguo(seed: str, project_id: str) -> bool:
    blob = f"{seed} {project_id}".lower()
    return any(k in blob for k in ("女儿国", "子母河", "西游", "nverguo", "xiyou"))


class MockRuntimeAdapter:
    """
    确定性、零外部依赖的高保真仿真底座：
    - 离线演示 / CI 单测 / 无 API Key 体验全流程时启用；
    - 根据用户输入的 seed_idea 与抽到的纯角度词动态组装可玩内容，
      对内置演示题材（西游·女儿国）与任意自定义灵感均能跑通 Step 0~5 及 Delta RFC。
    """

    mode = "mock"

    def __init__(self, role: str, *, provider: str = "mock", model: str = "mock-v2.1") -> None:
        self.role = role
        self.provider = provider
        self.model = model

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
    ) -> AdapterResponse:
        started = time.perf_counter()
        handler = getattr(self, f"_handle_{task_kind}", None)
        if handler is None:
            return AdapterResponse(
                ok=False,
                error_message=f"MockRuntimeAdapter 未实现任务类型: {task_kind}",
                provider=self.provider,
                model=self.model,
            )
        payload = handler(user_payload)
        return AdapterResponse(
            ok=True,
            payload=payload,
            raw_text="",
            provider=self.provider,
            model=self.model,
            calls_used=1,
            runtime_sec=round(time.perf_counter() - started, 4),
        )

    # ---- Step 0 路径 B：自然语言轻量提取（严格 source_quote 原文子串 + 自动判断是否发散） ----
    def _handle_step0_parse_nl(self, data: Dict[str, Any]) -> Dict[str, Any]:
        para = str(data.get("raw_paragraph", "")).strip()
        chunks = [c.strip() for c in re.split(r"[。！？\n；;]", para) if c.strip()]
        seed = chunks[0] if chunks else para[:40]
        # 轻量提炼默认项目名（优先找书名号/引号内名称，否则取首句短语）
        m_title = re.search(r"[《「“]([^》」”]{2,14})[》」”]", para)
        suggested_name = m_title.group(1) if m_title else re.sub(r"^(想做|做一个|一款|关于|一个)", "", seed).strip()[:10]
        anchors = []
        if chunks:
            anchors.append({"key": "core_premise", "value": chunks[0][:40], "source_quote": chunks[0]})
        if len(chunks) > 1:
            anchors.append({"key": "tone_or_constraint", "value": chunks[1][:40], "source_quote": chunks[1]})
        negatives: List[str] = []
        for c in chunks:
            if any(w in c for w in ("不要", "禁止", "别做成", "拒绝", "不想")):
                negatives.append(c[:28])
        # 自动判断最适合的 1~2 个主导维度（叙事 / 玩法 / 美术 / 音频任意组合）
        pillar_rules = {
            "narrative": ("剧情", "故事", "叙事", "悬疑", "对话", "结局", "角色", "推理", "记忆", "人物", "权谋", "真相", "怪谈", "情感"),
            "gameplay": ("玩法", "机制", "策略", "卡牌", "经营", "战斗", "解谜", "肉鸽", "roguelike", "模拟", "资源", "潜行", "动作", "循环", "闯关", "建造"),
            "art": ("美术", "画风", "水墨", "像素", "视觉", "光影", "手绘", "美学", "色彩", "剪影", "氛围", "插画", "风格化", "涂鸦"),
            "audio": ("音乐", "音效", "节奏", "声音", "音游", "声景", "听觉", "旋律", "节拍", "鼓点", "乐器"),
        }
        lower = para.lower()
        scores = {p: sum(1 for kw in kws if kw in lower) for p, kws in pillar_rules.items()}
        order = ["gameplay", "narrative", "art", "audio"]
        ranked = sorted(order, key=lambda p: (-scores[p], order.index(p)))
        if scores[ranked[0]] == 0:
            rec_pillars = ["gameplay", "narrative"]
        elif scores[ranked[1]] > 0:
            rec_pillars = [ranked[0], ranked[1]]
        else:
            second = "gameplay" if ranked[0] != "gameplay" else "narrative"
            rec_pillars = [ranked[0], second]

        # 自动判断是否需要发散：灵感已写清核心玩法、循环与边界（字数 >= 95 或 >= 4 句）走 refine，否则走 diverge 思维风暴
        ideation_mode = "refine" if (len(chunks) >= 4 or len(para) >= 95) else "diverge"
        return {
            "seed_idea": seed,
            "suggested_project_name": suggested_name,
            "negatives": negatives,
            "explicit_anchors": anchors,
            "open_slots_for_step1": ["核心玩法切入", "爽点与代价", "节奏钩子"],
            "recommended_ideation_mode": ideation_mode,
            "recommended_lead_pillars": rec_pillars,
        }

    # ---- Step 1A：纯角度思维风暴抽卡（每张卡给真正不同玩法方向 + 自然一段话完整 pitch） ----
    def _handle_step1_draw_card(self, data: Dict[str, Any]) -> Dict[str, Any]:
        seed = str(data.get("seed_idea", ""))
        project_id = str(data.get("project_id", ""))
        project_name = str(data.get("project_name", ""))
        angle = data.get("angle", {})
        angle_id = str(angle.get("angle_id", "ANG-01"))
        angle_name = str(angle.get("name", "反客为主"))
        is_wild = bool(angle.get("is_wildcard", False))
        reroll = int(data.get("reroll_count", 0))
        refine_variant = data.get("refine_variant")

        topic = _short_topic(seed, project_name)
        if refine_variant == "faithful":
            return {
                "title": f"忠于原设 · {topic[:6]}",
                "card_role_hint": "main",
                "pitch": f"紧扣「{topic}」原设定，删掉冗余枝节，打磨成一个上手即懂的核心循环。",
                "core_verb": f"围绕「{topic}」原有核心动作做高频即时反馈循环",
                "tension_tradeoff": "保守求稳会错过关键窗口，激进推进则直接放大失误风险",
                "angle_hook": "100% 忠于原始脑洞，把体验密度压到最高",
            }

        # 8 大维度 × 40 视角全品类思维风暴库（每张卡一句 24~38 字高密度玩法点子，绝不雷同！）
        brainstorm_bank: Dict[str, Dict[str, str]] = {
            # ---- 1. 空间与物理 ----
            "ANG-01": {
                "title": "空间折纸通路",
                "role": "main",
                "pitch": f"把「{topic}」的地图做成可折叠折纸，折起房间让隔绝通路瞬间接通，折错也会压碎退路。",
                "verb": "拖拽折叠 2D 场景边角，把原本不相连的走廊、机关或角色瞬间拼到同一平面",
                "cost": "每次折叠都会挤压原有地形，把障碍藏起来的同时也可能堵死唯一出口",
                "hook": "空间拓扑直接变成玩具，每一次对折都有眼前一亮的解谜顿悟感",
            },
            "ANG-02": {
                "title": "踩影切光地形",
                "role": "main",
                "pitch": "影子变成可踩踏的实体路面，拖动光源就能凭空造桥或融化敌人掩体，黑处最安全也最危险。",
                "verb": "搬动灯盏与遮挡物实时改变投影形状，踩着影子跨越深渊或割裂追兵视线",
                "cost": "拉长影子铺路会同时放大怪物藏身的暗区，光源耗尽便瞬间失去所有落脚点",
                "hook": "美术光影直接就是核心关卡机制，2D 剪影质感极省资产又惊艳",
            },
            "ANG-03": {
                "title": "异形网格拼装",
                "role": "main",
                "pitch": f"围绕「{topic}」把能力与道具塞进有限异形格子，相邻摆放触发连锁增幅或互斥爆炸。",
                "verb": "在局间旋转拼接不同形状的道具与词条模块，利用相邻羁绊构建强力连招",
                "cost": "强力物件体积大且带负面相邻效果，塞得太贪会让整套构建当场过载",
                "hook": "类似背包整理+构筑的魔性整理癖爽感，上手一秒就停不下来",
            },
            "ANG-04": {
                "title": "有限墨水画地",
                "role": "main",
                "pitch": "用有限墨水直接在画面上画桥、画墙或画陷阱，墨水既当画笔又当生命值，画越多越脆弱。",
                "verb": "按住鼠标在 2D 场景中手绘临时地形、挡板或传导线条，实时改写物理路径",
                "cost": "墨水与自身耐久共享同一条槽，画得太奔放会直接让自己陷入一碰就碎的境地",
                "hook": "手绘自由度拉满，同一关一百个玩家能画出完全不同的骚操作解法",
            },
            # ---- 2. 动作与节奏 ----
            "ANG-05": {
                "title": "踩拍一动一杀",
                "role": "main",
                "pitch": "移动、交互与敌人出招全卡在音乐鼓点上，踩准节拍连击翻倍，抢拍漏拍立刻破防。",
                "verb": "跟着动态配乐的节拍格同步移动、交互或闪避，连续踩点叠加倍率与连段",
                "cost": "一旦节奏一乱就会连续吃招掉倍率，越紧张越考验稳住呼吸踩准拍子",
                "hook": "把普通操作升维成极度洗脑的韵律心流，音频本身就是玩法核心",
            },
            "ANG-06": {
                "title": "一击决胜弹反",
                "role": "main",
                "pitch": "取消漫长刮痧血条，敌我皆极脆，全部爽感压在看穿前摇、极限弹反的一瞬秒杀。",
                "verb": "观察对手细微起手动作，在零点几秒窗口内按下精确弹反直接反杀破局",
                "cost": "早按或晚按零点一秒就会立刻重伤重来，没有靠装备硬抗容错的余地",
                "hook": "干脆利落的刀口舔血快感，打通一关只需几十秒却让人肾上腺素飙升",
            },
            "ANG-07": {
                "title": "双体镜像同操",
                "role": "main",
                "pitch": "同一套按键同时控制屏幕里两个独立角色，彼此同步移动互相掩护，救一个易坑另一个。",
                "verb": "用单套方向与动作键同步操控左右两具分身，协同踩开关、包夹敌人并避开陷阱",
                "cost": "左脑顾着躲左边的机关，右边的分身可能正一头撞进陷阱，极富反差手忙脚乱感",
                "hook": "最简单的操作键位生出双倍脑洞协作，双主角情感羁绊直接写进手感里",
            },
            "ANG-08": {
                "title": "蓄力弹珠撞击",
                "role": "main",
                "pitch": "放弃常规走路，靠拖拽蓄力把自己或物件弹射出去，借墙壁反弹和连锁撞击一杆清场。",
                "verb": "拉弓蓄力瞄准角度发射，触发台球式连续撞击、击碎障碍并触发机关连锁",
                "cost": "力度太大撞歪会直接弹进危险区，贪极限多段反弹往往一着不慎全盘落空",
                "hook": "物理碰撞反馈极其解压，一发打出五连弹射清屏的成就感爆棚",
            },
            # ---- 3. 时间与循环 ----
            "ANG-09": {
                "title": "与过去自己配合",
                "role": "main",
                "pitch": "每轮倒流都会留下上一轮自己的残影，新旧自己配合踩开关、传道具，撞上自己会悖论。",
                "verb": "录下第一轮走位后回溯时间，与忠实重放的过去残影分工配合解开多人机关",
                "cost": "行动轨迹一旦与过去的自己发生矛盾或互相挡路，整条时间线会瞬间崩塌重来",
                "hook": "一个人玩出双人成行的惊艳脑洞，看着三个自己无缝配合极具魔法感",
            },
            "ANG-10": {
                "title": "倒叙逆推惨案",
                "role": "main",
                "pitch": f"「{topic}」开局就是最坏结局，你把时间一幕幕往回倒，靠修补前因硬把悲剧改写过来。",
                "verb": "从终局残骸出发逐段倒带回溯，拔除引爆链上的关键诱因并观察后续多米诺改写",
                "cost": "抹掉一个坏因常会意外破坏原本救命的巧合，牵一发而动全身",
                "hook": "打破正叙惯性，自带极强悬疑钩子，玩家每倒回一分钟都在不断反转认知",
            },
            "ANG-11": {
                "title": "极限死线循环",
                "role": "main",
                "pitch": f"把「{topic}」压进 7 天死线循环，行动点永远不够，每次重开都带走情报破局。",
                "verb": "在严格倒计时内排布有限行动点，记住规律与密码并在重置后走通最优路线",
                "cost": "每多探一条暗线就少一次保命机会，时间归零即强制清算残局",
                "hook": "极强紧迫感把平缓题材拧成高密度棋局，每一轮重开都明显比上一轮更聪明",
            },
            "ANG-12": {
                "title": "动静同频时间",
                "role": "rule_mutator",
                "pitch": "你不动世界就绝对静止，你每走一步所有弹幕与危机同步推进一格，把动作玩成策略棋。",
                "verb": "利用静止时间冷静观察全场轨迹，走一步算三步在枪林弹雨中优雅穿行",
                "cost": "一旦迈出错误一步，所有危险会瞬间合围无处可逃，手快反而死得最快",
                "hook": "手残也能玩出动作大片感，兼具实时演出张力与回合制烧脑深度",
            },
            # ---- 4. 构筑与变异 ----
            "ANG-13": {
                "title": "词条嫁接炼金",
                "role": "main",
                "pitch": "把场景物件的属性词条拆下来贴给别处——给铁门贴「易碎」、给毒药贴「治愈」破关。",
                "verb": "从世界物件中剥离形容词或规则标签，自由嫁接到其他物体或角色身上改写性质",
                "cost": "拆走原有属性会让原物件失控（如拆走地板的「坚固」），随时反噬自己",
                "hook": "类似文字炼金术的无限脑洞玩具，每个荒诞组合都能引发意想不到的喜剧或神解法",
            },
            "ANG-14": {
                "title": "生态链培育清场",
                "role": "main",
                "pitch": "不亲自上手打架，靠投放与杂交小型生物利用食物链相生相克清理关卡，失衡会反噬。",
                "verb": "向微缩场景投放不同习性的生物群落并催化变异，借捕食与共生链达成关卡目标",
                "cost": "天敌失控繁殖会反过来吃光你的资源与庇护所，生态雪崩只需两回合",
                "hook": "微观沙盒生态极度迷人，看着自己培育的小生态链自动运转成就感极强",
            },
            "ANG-15": {
                "title": "脚下场地即卡组",
                "role": "rule_mutator",
                "pitch": "没有固定技能栏，你踩过的地砖与随手捡的环境碎屑直接决定下一回合摸到什么牌。",
                "verb": "通过走位刻意经过特定地形来实时组装下一轮手牌，边移动边动态改写牌库",
                "cost": "为了凑强力环境牌常要主动踏入险地，走错路线手牌立刻变成一堆废纸",
                "hook": "把走位探索和卡牌构筑揉成一体，每张地图都是全新的卡组构筑谜题",
            },
            "ANG-16": {
                "title": "宿敌记忆进化",
                "role": "rule_mutator",
                "pitch": "没彻底解决的对手会记住你的惯用招式，带着针对性变异与旧仇在后续关卡卷土重来。",
                "verb": "应对持续学习并进化出抗性的宿敌，不断变换套路并在其成型前寻找致命破绽",
                "cost": "逃跑或放过弱敌会养出专克自己的噩梦级宿敌，但强行斩草除根又极耗资源",
                "hook": "每个玩家都会养出独一无二的死对头，叙事记忆点与复玩性直接拉满",
            },
            # ---- 5. 经营与社会 ----
            "ANG-17": {
                "title": "黑市供需操控",
                "role": "main",
                "pitch": f"围绕「{topic}」靠放假消息、囤货与制造稀缺操纵黑市价格，不费一兵一卒用经济拖垮对手。",
                "verb": "在各地商路低买高卖、散布流言抬价或抛售砸盘，用资本杠杆瓦解敌对势力",
                "cost": "泡沫吹太大一旦崩盘会先烧穿自己的本金，并引来各方联合反扑",
                "hook": "把硬碰硬变成极其上头的商战做空快感，算准行情一波暴富极度解压",
            },
            "ANG-18": {
                "title": "活体建筑扩张",
                "role": "main",
                "pitch": "你扩建的店铺、堡垒或载具像活物一样有脾气，房间摆错邻居会互相排斥甚至吞噬客人。",
                "verb": "自由拼接扩建功能房间，照顾不同房间的嗜好与邻接关系维持整座建筑运转",
                "cost": "贪心塞满高收益房间会激怒建筑引发内部暴走，被迫拆掉核心区止损",
                "hook": "模拟建造自带奇幻生命感，每次扩建都像在驯养一只会呼吸的庞然大物",
            },
            "ANG-19": {
                "title": "流言骨牌布子",
                "role": "flavor_plugin",
                "pitch": "每回合只放一句风声或送错一封信，看次日众人立场像多米诺骨牌连锁倾倒替你清障。",
                "verb": "向关键节点投放线索或微扰动，预判并串联多角色次日的连锁站队反应",
                "cost": "链式反应一旦失控会反向烧到你自己头上，必须提前预留阻断暗手",
                "hook": "轻操作撬动大格局，提前三步布子一朝引爆的策略成就感极强",
            },
            "ANG-20": {
                "title": "规则漏洞套利",
                "role": "main",
                "pitch": "世界定下几条荒诞死板的铁律，专靠卡红线拿规矩 A 对冲规矩 B，用太狠会被打补丁。",
                "verb": "组合利用硬性规章相互抵消，在违规红线 1 毫米处套利破局",
                "cost": "漏洞用得太露骨会触发次日加严审查，把自己的后路彻底封死",
                "hook": "把枯燥设定变成可交互的规则解谜玩具，每次卡出骚操作都让人拍桌",
            },
            # ---- 6. 心理与博弈 ----
            "ANG-21": {
                "title": "双盲心理牌局",
                "role": "rule_mutator",
                "pitch": "互不见底牌的心理博弈，抛半真半假的试探读微反应，早亮被反制、晚亮被收割。",
                "verb": "每回合向对手抛出诱饵信息、观察反应破绽并决定是否当场掀开底牌",
                "cost": "虚张声势被拆穿会瞬间崩盘，但一直打明牌又永远抢不到主动权",
                "hook": "核心乐趣不在拼数值，而在「我猜你以为我在骗你」的心理拉扯",
            },
            "ANG-22": {
                "title": "三轨走钢丝",
                "role": "rule_mutator",
                "pitch": "信任、资源、理智三项互相牵制，每次抉择顾此失彼，冲顶或归零都会立刻翻车。",
                "verb": "每回合在带双向副作用的抉择卡中取舍，维持三项核心指标不越上下限",
                "cost": "不存在完美最优解，救活最危险的短板往往会把另一项推向爆表",
                "hook": "上手零门槛却极度上头，每次选择都能立刻看见清晰因果回响",
            },
            "ANG-23": {
                "title": "将错就错演戏",
                "role": "flavor_plugin",
                "pitch": "开局全员把你错认成危险大人物，顺着冒充套情报，穿帮前选时机亲手掀桌。",
                "verb": "根据不同对象维护或故意露馅假身份人设，用错位威慑换取关键筹码",
                "cost": "撒一个谎就得用三个更夸张的谎去圆，穿帮前必须决定何时反手掀桌",
                "hook": "自带极强戏剧冲突与喜剧/悬疑双张力，每句台词都一语双关",
            },
            "ANG-24": {
                "title": "只改记录不下手",
                "role": "main",
                "pitch": "不能直接动手，只能偷偷改写档案两字或调换桌物，靠制造巧合诱导角色改命。",
                "verb": "在事件发生前微调场景物件位置或改写关键档案字词，间接诱导角色行为链",
                "cost": "改动痕迹太明显会被角色察觉异常并锁死信任，改太轻又扭转不了悲剧",
                "hook": "从直接操控变成「蝴蝶效应造巧合」，推理与叙事爽感彻底拉满",
            },
            # ---- 7. 视角与叙事 ----
            "ANG-25": {
                "title": "非人物件视角",
                "role": "main",
                "pitch": f"在「{topic}」里不扮演人，而是扮演一把旧钥匙、一盏路灯或流浪猫，冷眼见证并微调人间。",
                "verb": "以极有限的非人互动能力（眨灯、滚落、蹭腿）在不同过客手中流转并暗中牵线",
                "cost": "无法开口解释，只能眼睁睁看着人类误解你的暗示，每一次流转都不可逆",
                "hook": "极其独特的温柔与疏离视角，把常见题材瞬间拍出宫崎骏或短篇寓言气质",
            },
            "ANG-26": {
                "title": "群像接力轮演",
                "role": "main",
                "pitch": "同一场风波每章换一名角色视角重演，上一章你为自保埋下的坑，下一章换人亲手踩。",
                "verb": "轮流扮演立场迥异的多位当事人重走同一时段，拼合全貌并尽量保住所有人",
                "cost": "替前一位角色抢占先机常会直接堵死下一位角色的生路，处处是因果回旋镖",
                "hook": "罗生门式群像魅力爆表，前后互为因果的恍然大悟感极其过瘾",
            },
            "ANG-27": {
                "title": "一方特写桌面",
                "role": "main",
                "pitch": f"砍掉跑图，把「{topic}」缩到一张特写桌面，靠查验旧物、批注盖章悄悄改写外界。",
                "verb": "在固定 2D 特写桌面上亲手查验、拼接、批注或盖章处理每日送达的物件与文书",
                "cost": "看漏一个微小破绽就会引发连锁事故，逐字细查又会耗尽当日时限",
                "hook": "极简特写沉浸感拉满，2D 美术资源极省却细节手感爆棚",
            },
            "ANG-28": {
                "title": "表里双界切换",
                "role": "main",
                "pitch": "一键在温馨表世界与残酷里世界间瞬间切换，借两界物件与地形的错位解谜过关。",
                "verb": "随时按切换键翻转世界表里两面，利用里世界的残骸搭桥或在表世界躲避怪物",
                "cost": "切进里世界太久会留下污染侵蚀表世界，把原本安全的避风港也变成险地",
                "hook": "一套关卡双倍美术反差冲击，一秒切换画风与配乐的震撼感无敌",
            },
            # ---- 8. 感官与元游戏 ----
            "ANG-29": {
                "title": "声波雷达听觉玩",
                "role": "main",
                "pitch": "画面漆黑极简，全靠拍手回声与脚步声纹勾勒空间轮廓，发声越大看得越清也越招怪。",
                "verb": "主动敲击物体或发出声波点亮周围 2D 线稿轮廓，靠听声辨位潜行与导航",
                "cost": "每一次回声定位都会把自己的坐标暴露给循声而来的猎手，盲走又易撞墙",
                "hook": "声音与极简线条融为一体，耳机党一秒沦陷的极致感官沉浸体验",
            },
            "ANG-30": {
                "title": "色彩改写物理",
                "role": "main",
                "pitch": "给场景物件刷上不同颜色立刻改写物理法则——涂红变弹、涂蓝冻结、涂白隐形穿墙。",
                "verb": "采集有限颜料喷涂在地面、敌人或机关上，组合不同颜色属性改变碰撞与通行规则",
                "cost": "颜料覆盖旧色且总量稀缺，胡乱泼色会把关键落脚点染成致命滑梯",
                "hook": "视觉配色即游戏语言，无需文字教程看颜色就懂规则，辨识度拉满",
            },
            "ANG-31": {
                "title": "把界面当物理道具",
                "role": "main",
                "pitch": "血条、对话框和暂停键都是可拖拽实体，能拆下来当桥踩、当盾挡或剪开字句改规则。",
                "verb": "直接抓起 UI 栏位、提示气泡或按钮拖进场景充当踏板、挡板或拼字改写法则",
                "cost": "拆走血条或菜单会让你暂时失去对应界面功能，甚至连暂停都按不出来",
                "hook": "打破第四面墙的惊艳元游戏脑洞，在视频平台自带极强传播爆点",
            },
            "ANG-32": {
                "title": "遗忘拼图重建",
                "role": "rule_mutator",
                "pitch": "你会不断忘掉刚学过的规则与人名，必须靠在日记上剪贴碎片把真相拼回来。",
                "verb": "在记忆褪色前撕下关键画面与字条贴进有限日记格，靠残留线索反推当下处境",
                "cost": "日记页数有限，留下新秘密就必须亲手撕掉一段旧记忆，越玩越难分辨真伪",
                "hook": "把「遗忘」从剧情台词做成真实可交互的界面缺失体验，后劲极强",
            },
            # ---- 8 个高反差野生突变 ----
            "WILD-01": {
                "title": "重力随情绪翻转",
                "role": "rule_mutator",
                "pitch": "角色恐慌或场景失控会直接翻转物理重力方向，天花板秒变地面，逼你借失控走捷径。",
                "verb": "主动诱发或平复情绪波动来翻转重力方向，把掉下来的吊灯与天花板变成通道",
                "cost": "情绪太稳走不到高处暗门，情绪失控又会让整场物体乱飞砸伤自己",
                "hook": "把情绪数值做成肉眼可见的物理天翻地覆，演出张力爆棚",
            },
            "WILD-02": {
                "title": "静止才有视野",
                "role": "rule_mutator",
                "pitch": "只要你开始移动世界就陷入盲区，唯有冒着被追上的风险停下站定才能看清前路。",
                "verb": "在「停下观察记路」与「盲走冲刺换位」之间卡节奏，与追兵玩木头人式心理战",
                "cost": "停太久会被背后逼近的危机追上，不停又可能一头扎进死胡同或陷阱",
                "hook": "反直觉的「动即盲、静即明」规则，把最朴素的走迷宫玩出心跳飙升感",
            },
            "WILD-03": {
                "title": "预知但不能直说",
                "role": "rule_mutator",
                "pitch": "你能提前看见 3 步后的惨剧预演，却无法直接开口阻止，只能靠悄悄布局诱导避险。",
                "verb": "读取未来几回合的灾难残影，在不被察觉的前提下挪动道具或改写时机化解死局",
                "cost": "硬改未来往往把灾难转移到另一位无辜角色身上，救谁弃谁极度煎熬",
                "hook": "宿命感与解谜爽感交织，每步都在跟既定命运抢时间",
            },
            "WILD-04": {
                "title": "把缺陷当大招",
                "role": "rule_mutator",
                "pitch": "把最致命的诅咒做成最强主动技，越借用越能暴力破关，但会永久吞噬正常结局。",
                "verb": "主动透支自身的诅咒/缺陷槽发动破格能力，强行改写当下死局",
                "cost": "短时间爽感极高，但腐蚀条一旦过半便永久改写后续规则与关系网",
                "hook": "负状态不再是烦人 debuff，而是让人明知有毒还忍不住想按的诱惑按钮",
            },
            "WILD-05": {
                "title": "反坐庄家位",
                "role": "main",
                "pitch": f"反过来扮演「{topic}」背后的考官或守门人，亲手布题审客，放错人会反噬自己。",
                "verb": f"在「{topic}」中反向扮演规则执行者/幕后考官，摆放障碍、审查来客并决定放行与否",
                "cost": "暗中帮人会留下违规把柄，完全冷血按规矩办事又会错失真正能改局的关键人物",
                "hook": "主角视角一键翻转成幕后操盘者，同一题材瞬间变出黑色幽默与掌控感",
            },
            "WILD-06": {
                "title": "故意输掉换筹码",
                "role": "rule_mutator",
                "pitch": "主动卖破绽认输让对手放松警惕，把这次吃瘪打包成高倍率底牌下一局掀翻全场。",
                "verb": "在常规对局中主动卖血或故意失手，换取对手松懈状态与高倍率反制底牌",
                "cost": "卖过头直接血线见底真输掉，必须把控好「假装崩溃」的精准刀口",
                "hook": "颠覆传统只求赢的直觉，绝境卖绽再一击翻盘的爽感令人上瘾",
            },
            "WILD-07": {
                "title": "敌手的笨拙善意",
                "role": "flavor_plugin",
                "pitch": "一路刁难你的最大反派其实在用极端方式保护你，每次逼迫都藏着救命暗号。",
                "verb": "从对手充满敌意的压迫招式中逆向解读隐藏提醒，决定对抗还是顺势配合",
                "cost": "误把真杀意当提醒会当场翻车，一味反抗又会亲手撞进幕后大坑",
                "hook": "彻底反套路的角色关系反转，极容易在独立游戏圈引发自来水讨论",
            },
            "WILD-08": {
                "title": "会撒谎的仪器",
                "role": "rule_mutator",
                "pitch": "你最依赖的核心工具本身有私心、会随局势骗你，边靠它干活边反推哪句在撒谎。",
                "verb": "交叉比对不可靠核心工具的读数与环境蛛丝马迹，反推工具何时在说谎",
                "cost": "盲信工具会被它亲手送进陷阱，完全弃用又失去最关键的探测手段",
                "hook": "把 UI 和工具本身变成有性格的博弈对手，玩家一秒就能记住这款游戏",
            },
        }

        item = brainstorm_bank.get(angle_id)
        upstream_list = data.get("upstream_locked_pillars") or []
        upstream_tag = ""
        if upstream_list:
            first_cards = upstream_list[0].get("locked_cards") or []
            if first_cards:
                upstream_tag = str(first_cards[0].get("title", "")).strip()
            elif upstream_list[0].get("locked_summary"):
                upstream_tag = str(upstream_list[0]["locked_summary"]).strip()[:14]

        if item:
            # 同一角度只有当本维度全耗尽回绕时才加变式角标
            suffix = f"·变式{reroll}" if reroll >= 6 else ""
            pitch_txt = item["pitch"]
            hook_txt = item["hook"]
            if upstream_tag:
                pitch_txt = f"呼应「{upstream_tag}」：{pitch_txt}"
                hook_txt = f"与前置「{upstream_tag}」基调一致；{hook_txt}"
            return {
                "title": f"{item['title']}{suffix}",
                "pitch": pitch_txt,
                "card_role_hint": item["role"],
                "core_verb": item["verb"],
                "tension_tradeoff": item["cost"],
                "angle_hook": hook_txt,
            }

        pillar = str(data.get("pillar", "gameplay"))
        angle_dim = str(angle.get("dimension", "")).strip()
        prompt_hint = str(angle.get("prompt_hint", "")).strip()
        short_hint = prompt_hint.split("：")[-1].rstrip("。") if prompt_hint else angle_name
        suffix = f"·变式{reroll}" if reroll >= 4 else ""
        up_prefix = f"承接「{upstream_tag[:8]}」：" if upstream_tag else ""
        topic_s = topic[:6]

        def _fit_pitch(txt: str) -> str:
            return txt if len(txt) <= 44 else (txt[:43].rstrip("，、：；") + "。")

        if pillar == "narrative":
            return {
                "title": f"{angle_name[:12]}{suffix}",
                "pitch": _fit_pitch(f"{up_prefix}以「{angle_name}」写「{topic_s}」：{short_hint[:24]}。"),
                "card_role_hint": "rule_mutator" if is_wild else "main",
                "core_verb": f"叙事结构与视角（{angle_dim or '叙事'}）：以「{angle_name}」组织文本层次与人物视点",
                "tension_tradeoff": f"核心戏剧冲突：{short_hint[:48]}，逼迫角色在体面伪装与刺穿真相之间撕裂站队",
                "angle_hook": f"纯粹叙事锋芒：通过「{angle_name}」留下强烈讽刺与重读余味",
            }
        if pillar == "art":
            return {
                "title": f"{angle_name[:12]}{suffix}",
                "pitch": _fit_pitch(f"{up_prefix}「{topic_s}」走「{angle_name}」视觉：{short_hint[:22]}。"),
                "card_role_hint": "rule_mutator" if is_wild else "main",
                "core_verb": f"视觉语言与媒介（{angle_dim or '美术'}）：{short_hint[:56]}",
                "tension_tradeoff": "色板与视觉反差：大面积低饱和压抑基底配高饱和警示单色，极低资产量拉满辨识度",
                "angle_hook": f"第一眼记忆符号：以「{angle_name}」形成独树一帜的 2D 风格化美学标签",
            }
        if pillar == "audio":
            return {
                "title": f"{angle_name[:12]}{suffix}",
                "pitch": _fit_pitch(f"{up_prefix}「{topic_s}」用「{angle_name}」声景：{short_hint[:22]}。"),
                "card_role_hint": "rule_mutator" if is_wild else "main",
                "core_verb": f"配器与声场设计（{angle_dim or '音频'}）：{short_hint[:56]}",
                "tension_tradeoff": "听觉反差与留白：模块化轻轨分层叠加，用突兀静音或反讽配器放大心理压迫",
                "angle_hook": f"过耳难忘听觉符号：用「{angle_name}」建立无需画面也能识别的声音印记",
            }

        return {
            "title": f"{angle_name[:12]}{suffix}",
            "pitch": _fit_pitch(f"{up_prefix}「{topic_s}」以「{angle_name}」做核心循环：{short_hint[:20]}。"),
            "card_role_hint": "rule_mutator" if is_wild else "main",
            "core_verb": f"核心交互循环（{angle_dim or '玩法'}）：{short_hint[:56]}",
            "tension_tradeoff": "博弈代价权衡：贪求高回报会不可逆推高失控风险，保守求稳则错失唯一破局窗口",
            "angle_hook": f"用「{angle_name}」打破常规玩法套路，上手即懂且具高复玩性",
        }

    # ---- Step 1B：集中算账（超体量 + 去伪玩法 + YELLOW 缩水改法 + 1 张 RED 演示销毁） ----
    def _handle_step1_screen_cards(self, data: Dict[str, Any]) -> Dict[str, Any]:
        cards = data.get("cards", [])
        scope = str(data.get("scope_tier", "indie_stylized_2d"))
        results: List[Dict[str, Any]] = []
        for idx, c in enumerate(cards):
            cid = c["card_id"]
            is_wild = bool(c.get("is_wildcard", False))
            # 当抽卡 >= 6 张时，将最后一张普通卡模拟判为 RED（伪玩法/超体量），让 $0 销毁护栏可见可测
            if len(cards) >= 6 and idx == len(cards) - 2:
                results.append(
                    {
                        "card_id": cid,
                        "feasibility": "RED",
                        "target_audience": "泛剧情玩家",
                        "ten_sec_hook": "概念有意思但交互链薄弱，易退化为单向点下一步播片。",
                        "screen_note": f"1B 拦截：核心交互接近纯播片且资产分支膨胀，超出 {scope} 实际可控边界。",
                        "yellow_shrink_plan": None,
                    }
                )
            elif is_wild or idx == 2:
                results.append(
                    {
                        "card_id": cid,
                        "feasibility": "YELLOW",
                        "target_audience": "独立策略/叙事核心受众",
                        "ten_sec_hook": f"「{c['title']}」反差极强，10 秒商店预告一眼抓人。",
                        "screen_note": "创意出彩，但全量展开状态分支略偏重，适合限定每局次数落地。",
                        "yellow_shrink_plan": "将该机制限定为每局最多触发 2 次的关键博弈底牌，即可零膨胀稳落 2D 切片。",
                    }
                )
            else:
                results.append(
                    {
                        "card_id": cid,
                        "feasibility": "GREEN",
                        "target_audience": "独立风格化游戏 / 策略叙事玩家",
                        "ten_sec_hook": f"「{c['title']}」动作直觉清晰，前 3 分钟即立住博弈钩子。",
                        "screen_note": f"动作与代价闭环扎实，完全契合 {scope} 资产复用与中小成本工期。",
                        "yellow_shrink_plan": None,
                    }
                )
        return {"screen_results": results}

    # ---- Step 1D：C(N,2) 两两融合三态判官 ----
    def _handle_step1_fusion_check(self, data: Dict[str, Any]) -> Dict[str, Any]:
        cards = data.get("selected_cards", [])
        pairs: List[Dict[str, Any]] = []
        for i in range(len(cards)):
            for j in range(i + 1, len(cards)):
                a, b = cards[i], cards[j]
                # 两张都是 WILD 或同时标了时间倒逼+留白攻心时返回 ADAPTABLE；若显式含冲突标签返回 INCOMPATIBLE
                if a.get("is_wildcard") and b.get("is_wildcard"):
                    pairs.append(
                        {
                            "pair": [a["card_id"], b["card_id"]],
                            "verdict": "INCOMPATIBLE",
                            "reason": "两张高反差野生突变同时叠加会撕裂核心节奏，导致玩家前 5 分钟认知过载。",
                            "adaptation_constraint": None,
                        }
                    )
                elif a.get("feasibility") == "YELLOW" or b.get("feasibility") == "YELLOW":
                    pairs.append(
                        {
                            "pair": [a["card_id"], b["card_id"]],
                            "verdict": "ADAPTABLE",
                            "reason": f"「{a['title']}」与「{b['title']}」基调一致，但需限定副卡触发频次避免数值与资产膨胀。",
                            "adaptation_constraint": f"将「{b['title']}」限定为关键节点每章最多 2 次的规则变体，不新增独立场景或子界面。",
                        }
                    )
                else:
                    cross = a.get("pillar") != b.get("pillar")
                    reason = (
                        f"「{a['title']}」与「{b['title']}」跨维度衔接顺畅，彼此补足体验层次。"
                        if cross
                        else f"「{a['title']}」与「{b['title']}」共享核心节奏，叠加后玩法张力倍增。"
                    )
                    pairs.append(
                        {
                            "pair": [a["card_id"], b["card_id"]],
                            "verdict": "COMPATIBLE",
                            "reason": reason,
                            "adaptation_constraint": None,
                        }
                    )
        pillar = str(data.get("pillar", "gameplay"))
        mode = str(data.get("fusion_mode", "primary_modifier"))
        primary_id = data.get("primary_card_id")
        role_map = {
            "gameplay": ("核心主玩法", "副机制插件"),
            "art": ("画风基底", "表现强化层"),
            "audio": ("声景底色", "听觉点缀层"),
        }
        roles: List[Dict[str, str]] = []
        if pillar in role_map:
            p_lbl, s_lbl = role_map[pillar]
            for idx, c in enumerate(cards):
                is_p = (c["card_id"] == primary_id) if primary_id else (idx == 0)
                roles.append({"card_id": c["card_id"], "title": c["title"], "role": p_lbl if is_p else s_lbl})
            pri = next((c for c in cards if c["card_id"] == primary_id), cards[0]) if cards else {"title": "", "pitch": ""}
            subs = [c["title"] for c in cards if c is not pri]
            synth_title = f"{pri['title']} × {'·'.join(s[:6] for s in subs)}"[:26] if subs else pri["title"]
            synth_pitch = (
                f"以「{pri['title']}」为核心{p_lbl}，挂载{'、'.join(f'「{s}」' for s in subs)}作为{s_lbl}，整体节奏紧凑不越界。"
                if subs
                else str(pri.get("pitch", ""))
            )
        else:
            for c in cards:
                roles.append({"card_id": c["card_id"], "title": c["title"], "role": c.get("dimension") or c.get("angle_name") or "叙事切面"})
            synth_title = " × ".join(c["title"][:7] for c in cards[:3])[:26]
            synth_pitch = "；".join(f"借「{c['title']}」承载{c.get('dimension') or '叙事层'}" for c in cards) + "，编织为基调统一的故事骨架。"
        directives = [str(x).strip() for x in (data.get("human_directives") or []) if str(x).strip()]
        if directives:
            raw_note = directives[-1]
            note_text = raw_note.split("]", 2)[-1].strip() if raw_note.count("]") >= 2 else raw_note
            note_text = note_text[:36]
            synth_pitch = f"{synth_pitch} 已按人类补充调整：{note_text}。"
        return {
            "pair_results": pairs,
            "synthesized_title": synth_title,
            "synthesized_pitch": synth_pitch,
            "role_breakdown": roles,
        }

    # ---- Step 2A-0：第一主导支柱开局定调备忘（3~5 句防锚定） ----
    def _handle_step2_pillar_brief(self, data: Dict[str, Any]) -> Dict[str, Any]:
        pillar = str(data.get("pillar", "narrative"))
        seed = str(data.get("seed_idea", ""))
        if _is_nverguo(seed, str(data.get("project_id", ""))):
            return {
                "pillar": pillar,
                "author_role": f"specialist:{pillar}",
                "statements": [
                    "核心情绪必须守住「体面礼法下的无声试探」，绝不滑向低俗猎奇或拔刀打怪。",
                    "女儿国国主是借势撬动旧礼法的冷静掌局者，台词克制古雅、留白有力。",
                    "所有机制（印记隐瞒、朱砂呈词）必须天然承载人物心理拉扯，而非孤立刷数值。",
                ],
            }
        topic = _short_topic(seed)
        return {
            "pillar": pillar,
            "author_role": f"specialist:{pillar}",
            "statements": [
                f"围绕「{topic}」守住第一支柱（{pillar}）的核心情绪记忆点，避免骨架滑向平庸通用系统表。",
                "开局 5 分钟必须立刻让玩家亲手体验核心动作与代价，严禁冗长世界观说明书。",
                "全局风格与资产复用优先，保证中小成本 2D 切片能做到极高完成度。",
            ],
        }

    # ---- Step 2A：主策起草唯一双主干树骨架 v0 ----
    def _handle_step2_draft_skeleton(self, data: Dict[str, Any]) -> Dict[str, Any]:
        boundary = data.get("boundary", {})
        seed = str(boundary.get("seed_idea", ""))
        project_id = str(boundary.get("project_id", ""))
        lead_pillars = boundary.get("lead_pillars", ["narrative", "gameplay"])
        p0 = lead_pillars[0] if lead_pillars else "narrative"
        p1 = lead_pillars[1] if len(lead_pillars) > 1 else "gameplay"

        if _is_nverguo(seed, project_id):
            return {
                "milestone_scope": "vertical_slice_act1",
                "core_loop_overview": "渡口误饮初染因果印记 → 昼间大殿呈词盖印与太师博弈控制疑心值 → 夜间宵禁搜证寻真落胎泉 → 七日内破咒或走向终局摊牌。",
                "root": {
                    "commercial_positioning": "中小成本水墨工笔 2D 宫廷博弈叙事切片（定价区间 28~42 元，核心游玩 45~90 分钟高复玩）",
                    "ten_sec_store_pitch": "误饮子母河水的七日朝堂问心局：一手遮掩体征异变，一手以朱砂呈词在冷静国主与太师间借礼破局。",
                    "core_experience_promise": "克制窒息的无声礼教博弈与孤注一掷的清醒抉择，绝非打怪掉血或低俗闹剧。",
                    "shared_entities": [
                        {"entity_id": "ENT_HERO", "name": "取经人代表", "role_summary": "玩家扮演的过境破局者"},
                        {"entity_id": "ENT_QUEEN", "name": "女儿国主", "role_summary": "借外来变数撬动旧礼法的冷静掌局者"},
                        {"entity_id": "ENT_PRECEPTOR", "name": "太师", "role_summary": "旧礼法秩序维护者，压迫感来源"},
                    ],
                    "system_global_constraints": {
                        "non_functional_targets": {
                            "target_frame_rate_hz": 60,
                            "input_to_feedback_max_ms": 80,
                            "deterministic_save_load": True,
                            "base_aspect_ratio": "16:9",
                            "min_supported_resolution": "1280x720",
                        },
                        "shared_entity_dictionary": [
                            {"entity_id": "ENT_HERO", "name": "取经人代表"},
                            {"entity_id": "ENT_QUEEN", "name": "女儿国主"},
                            {"entity_id": "ENT_PRECEPTOR", "name": "太师"},
                        ],
                        "architecture_boundaries": [
                            "所有状态迁移与数值判定必须纯数据驱动且可脱离画面独立回放验证。",
                            "禁止依赖任何联网服务器或外部云端存档服务，纯单机离线运行。",
                        ],
                    },
                    "narrative_global_constraints": {
                        "core_theme": "体面礼法之下的双向试探与清醒抉择",
                        "world_laws": [
                            "女儿国国主并非恋爱脑反派，而是借外来变数撬动太师旧礼法的冷静掌局者。",
                            "严禁将女儿国降格为低俗猎奇笑料，全文本保持克制古雅的试探张力。",
                        ],
                        "tone_samples": {
                            "good_examples": [
                                {"speaker": "女儿国主", "line": "子母河水映的从来不是身孕，是过境之人不敢落笔的真话。"}
                            ],
                            "forbidden_examples": [
                                {"line": "哈哈你个大男人怎么怀孕啦，快留下来当我的压寨夫君吧！", "reason": "违背克制博弈基调，滑向脸谱化低俗套路。"}
                            ],
                        },
                    },
                    "art_global_constraints": {
                        "visual_direction": "中小体量水墨工笔 2D 风格化（宣纸纹理底 + 简洁剪影分层 + 朱砂功能色聚焦）",
                        "camera_framing": "固定 2D 平面舞台剧透视，前景案台与中景立绘强图底分离",
                        "color_palette": {
                            "primary_bg": "#F3EDE0",
                            "ink_structural": "#1F2428",
                            "accent_signal": "#B83227",
                            "curse_tint": "#2E6F7E",
                        },
                        "visual_anti_rules": [
                            "严禁写实 PBR 质感、3D 写实骨骼模型与高饱和霓虹光污染。",
                            "严禁复杂逐帧长片过场动画，立绘情绪切换采用差分表情+轻度呼吸位移动效。",
                        ],
                    },
                    "audio_global_constraints": {
                        "sonic_identity": "极简古琴、箫与木鱼/石磬点缀；克制留白，绝不堆砌交响史诗铜管",
                        "loudness_hierarchy": [
                            "第一层（最清晰）：呈词盖印、暴露警报等交互反馈 SFX",
                            "第二层：环境底噪（微弱流水/殿堂风声）与极简古琴 BGM",
                        ],
                        "audio_anti_rules": [
                            "严禁全程密集打击乐或现代电子合成器音色。",
                            "严禁任何无触发事件的纯装饰长音频资产。",
                        ],
                    },
                },
                "symbol_registry": {
                    "states": [
                        {"id": "ST_WATER_CURSE_STAGE", "value_type": "enum_int(0..3)", "owner_sys": "SYS-001", "meaning": "子母河因果印记阶段：0未染 / 1微澜 / 2显相 / 3满溢"},
                        {"id": "ST_COURT_SUSPICION", "value_type": "int(0..100)", "owner_sys": "SYS-002", "meaning": "朝堂对取经人一行身份的实时疑心值"},
                    ],
                    "events": [
                        {"id": "EVT_DRINK_RIVER_WATER", "owner_sys": "SYS-001", "meaning": "角色误饮子母河水并初染印记"},
                        {"id": "EVT_BREAK_CURSE", "owner_sys": "SYS-001", "meaning": "成功以真品落胎泉破除因果印记"},
                        {"id": "EVT_DEBATE_EXPOSED", "owner_sys": "SYS-002", "meaning": "身份暴露或疑心值满溢触发的朝堂危机事件"},
                    ],
                    "inputs": [
                        {"id": "IN_CHOOSE_CONCEAL", "owner_sys": "SYS-001", "description": "玩家在朝议中选择「隐瞒/伪装」对话选项"},
                        {"id": "IN_USE_SPRING_SAMPLE", "owner_sys": "SYS-001", "description": "玩家在宵禁阶段使用「落胎泉试样」道具"},
                        {"id": "IN_SUBMIT_EVIDENCE", "owner_sys": "SYS-002", "description": "玩家向案台呈递证物卡并盖下朱砂印确认"},
                        {"id": "IN_ADVANCE_PHASE", "owner_sys": "SYS-002", "description": "昼夜阶段切换指令（第 1 日至第 7 日）"},
                    ],
                },
                "systems": [
                    {
                        "sys_id": "SYS-001",
                        "tree_path": "SYSTEMS/SYS-001",
                        "gdd_id": "GDD-M01",
                        "title": "子母河因果印记与体征隐瞒机制",
                        "pillar_origin": p0,
                        "priority": "P0",
                        "focus_tier": "FLOW",
                        "onboarding_phase": "first_5min",
                        "concept_count": 1,
                        "brief_goal": "3 阶段因果印记状态机，隐瞒升档、真品落胎泉清零锁定。",
                        "needs_common_ui_art": True,
                        "needs_common_sfx": True,
                    },
                    {
                        "sys_id": "SYS-002",
                        "tree_path": "SYSTEMS/SYS-002",
                        "gdd_id": "GDD-M02",
                        "title": "七日朝议质询与朱砂呈词循环",
                        "pillar_origin": p1,
                        "priority": "P0",
                        "focus_tier": "ANCHOR",
                        "onboarding_phase": "first_5min",
                        "concept_count": 1,
                        "brief_goal": "本作唯一高光记忆位：昼间呈递证物盖朱砂印博弈疑心值，夜间宵禁筹措。",
                        "needs_common_ui_art": False,
                        "needs_common_sfx": False,
                    },
                ],
                "world_regions": [
                    {
                        "region_id": "A_river_ferry",
                        "tree_path": "WORLD/A_river_ferry",
                        "title": "子母河渡口",
                        "shared_kit_summary": "熟宣淡墨河岸前景、水纹微动层",
                        "shared_npc_pool": ["ENT_HERO"],
                        "region_bgm_summary": "微弱流水底噪与零星古琴泛音",
                        "leaves": [
                            {
                                "scene_id": "A1_drink_water",
                                "tree_path": "WORLD/A_river_ferry/A1_drink_water",
                                "title": "渡口误饮与初染印记",
                                "linked_gdd_refs": ["GDD-M01"],
                                "lead_discipline": "narrative",
                                "onboarding_phase": "first_5min",
                                "needs": {"system": True, "narrative": True, "art": False, "audio": False},
                                "delta_brief": "承接初饮子母河水与三阶段异变心理独白组。",
                            }
                        ],
                    },
                    {
                        "region_id": "B_royal_court",
                        "tree_path": "WORLD/B_royal_court",
                        "title": "女儿国朝堂大殿",
                        "shared_kit_summary": "固定舞台透视前景案台、朱砂印盒与中景角色立绘位",
                        "shared_npc_pool": ["ENT_HERO", "ENT_QUEEN", "ENT_PRECEPTOR"],
                        "region_bgm_summary": "2 轨无缝古琴/箫循环（常态轨 + 高疑心紧绷弦音轨）",
                        "leaves": [
                            {
                                "scene_id": "B1_morning_debate",
                                "tree_path": "WORLD/B_royal_court/B1_morning_debate",
                                "title": "昼间朝议质询与摊牌对峙",
                                "linked_gdd_refs": ["GDD-M02"],
                                "lead_discipline": "narrative",
                                "onboarding_phase": "first_5min",
                                "needs": {"system": True, "narrative": True, "art": True, "audio": True},
                                "delta_brief": "承载高/中/低疑心太师质询剧本、国主与太师差分立绘及疑心音乐层。",
                            }
                        ],
                    },
                ],
            }

        # 通用项目动态骨架
        topic = _short_topic(seed)
        return {
            "milestone_scope": "vertical_slice_act1",
            "core_loop_overview": f"围绕「{topic}」：初遇触发核心代价印记 → 主舞台执行核心动作博弈控制危机值 → 倒计时内破局或触发终局分支。",
            "root": {
                "commercial_positioning": f"中小成本风格化 2D 独立切片（{topic}），聚焦强情绪钩子与高复玩循环。",
                "ten_sec_store_pitch": (
                    f"在「{topic}」的世界里，你只有一局几分钟的时间：一边做着看似稳妥的操作，一边在暗藏代价的冒险里押注。"
                    "每次选择都会立刻改写局面、把底牌亮给对手——你敢在危机满溢前抢先亮牌吗？"
                ),
                "core_experience_promise": "高密度抉择张力与克制风格化美学统一：每一局都能清楚说出自己赢在哪、输在哪，拒绝冗长注水与重资产堆料。",
                "shared_entities": [
                    {"entity_id": "ENT_PROTAGONIST", "name": "主角", "role_summary": "玩家操作核心"},
                    {"entity_id": "ENT_RIVAL", "name": "核心对手", "role_summary": "规则与压力施压方"},
                ],
                "system_global_constraints": {
                    "non_functional_targets": {
                        "target_frame_rate_hz": 60,
                        "input_to_feedback_max_ms": 80,
                        "deterministic_save_load": True,
                        "base_aspect_ratio": "16:9",
                        "min_supported_resolution": "1280x720",
                    },
                    "shared_entity_dictionary": [
                        {"entity_id": "ENT_PROTAGONIST", "name": "主角"},
                        {"entity_id": "ENT_RIVAL", "name": "核心对手"},
                    ],
                    "architecture_boundaries": [
                        "核心状态迁移纯数据驱动，可脱离画面独立回放验证。",
                        "纯单机离线运行，无外部服务器依赖。",
                    ],
                },
                "narrative_global_constraints": {
                    "core_theme": f"{topic}下的代价抉择与身份张力",
                    "world_laws": [f"所有角色台词必须贴合「{topic}」基调，严禁出戏网络烂梗。"],
                    "tone_samples": {
                        "good_examples": [{"speaker": "核心对手", "line": "你想藏住的，早已写在你的筹码上了。"}],
                        "forbidden_examples": [{"line": "哈哈你这波操作真下头！", "reason": "破坏沉浸感与克制基调。"}],
                    },
                },
                "art_global_constraints": {
                    "visual_direction": "中小体量 2D 风格化分层视觉（低饱和背景 + 强功能色聚焦）",
                    "camera_framing": "固定 2D 舞台透视，前景交互区与中景角色强图底分离",
                    "color_palette": {
                        "primary_bg": "#181A1F",
                        "ink_structural": "#EAE7DF",
                        "accent_signal": "#D4B475",
                        "curse_tint": "#4E8B82",
                    },
                    "visual_anti_rules": ["严禁 3A 写实 PBR 与重 3D 骨骼管线。", "严禁长篇逐帧过场动画。"],
                },
                "audio_global_constraints": {
                    "sonic_identity": "极简器乐与精准交互反馈音效，留白克制",
                    "loudness_hierarchy": ["第一层：核心交互与危机警报 SFX", "第二层：环境底噪与双层循环 BGM"],
                    "audio_anti_rules": ["严禁无触发事件的纯装饰长音频。"],
                },
            },
            "symbol_registry": {
                "states": [
                    {"id": "ST_COST_MARK", "value_type": "enum_int(0..3)", "owner_sys": "SYS-001", "meaning": "核心代价阶段 0..3"},
                    {"id": "ST_TENSION_METER", "value_type": "int(0..100)", "owner_sys": "SYS-002", "meaning": "局势危机值 0..100"},
                ],
                "events": [
                    {"id": "EVT_MARK_TRIGGERED", "owner_sys": "SYS-001", "meaning": "初染核心代价事件"},
                    {"id": "EVT_MARK_CLEARED", "owner_sys": "SYS-001", "meaning": "成功解除代价事件"},
                    {"id": "EVT_CRISIS_BURST", "owner_sys": "SYS-002", "meaning": "危机值满溢触发对峙事件"},
                ],
                "inputs": [
                    {"id": "IN_TAKE_RISK", "owner_sys": "SYS-001", "description": "玩家执行冒风险隐藏/借力操作"},
                    {"id": "IN_CLEAR_MARK", "owner_sys": "SYS-001", "description": "玩家消耗关键筹码清除代价"},
                    {"id": "IN_PLAY_MOVE", "owner_sys": "SYS-002", "description": "玩家在主舞台执行核心出招交互"},
                    {"id": "IN_END_TURN", "owner_sys": "SYS-002", "description": "结束当前回合推进局势阶段"},
                ],
            },
            "systems": [
                {
                    "sys_id": "SYS-001",
                    "tree_path": "SYSTEMS/SYS-001",
                    "gdd_id": "GDD-M01",
                    "title": "核心代价阶段状态机",
                    "pillar_origin": p0,
                    "priority": "P0",
                    "focus_tier": "FLOW",
                    "onboarding_phase": "first_5min",
                    "concept_count": 1,
                    "brief_goal": "管理 0..3 离散代价阶段与破除条件。",
                    "needs_common_ui_art": True,
                    "needs_common_sfx": True,
                },
                {
                    "sys_id": "SYS-002",
                    "tree_path": "SYSTEMS/SYS-002",
                    "gdd_id": "GDD-M02",
                    "title": "核心主舞台博弈循环",
                    "pillar_origin": p1,
                    "priority": "P0",
                    "focus_tier": "ANCHOR",
                    "onboarding_phase": "first_5min",
                    "concept_count": 1,
                    "brief_goal": "本作高光记忆位：围绕核心动作与危机值展开多轮博弈。",
                    "needs_common_ui_art": False,
                    "needs_common_sfx": False,
                },
            ],
            "world_regions": [
                {
                    "region_id": "A_opening",
                    "tree_path": "WORLD/A_opening",
                    "title": "序幕场景",
                    "shared_kit_summary": "极简分层序幕舞台",
                    "shared_npc_pool": ["ENT_PROTAGONIST"],
                    "region_bgm_summary": "低沉留白氛围底噪",
                    "leaves": [
                        {
                            "scene_id": "A1_trigger",
                            "tree_path": "WORLD/A_opening/A1_trigger",
                            "title": "初遇与代价触发",
                            "linked_gdd_refs": ["GDD-M01"],
                            "lead_discipline": "narrative",
                            "onboarding_phase": "first_5min",
                            "needs": {"system": True, "narrative": True, "art": False, "audio": False},
                            "delta_brief": "触发核心代价事件与三阶段心理反馈。",
                        }
                    ],
                },
                {
                    "region_id": "B_main_stage",
                    "tree_path": "WORLD/B_main_stage",
                    "title": "主博弈舞台",
                    "shared_kit_summary": "前景交互案台与中景对手立绘位",
                    "shared_npc_pool": ["ENT_PROTAGONIST", "ENT_RIVAL"],
                    "region_bgm_summary": "常态与高危双轨自适应循环",
                    "leaves": [
                        {
                            "scene_id": "B1_confrontation",
                            "tree_path": "WORLD/B_main_stage/B1_confrontation",
                            "title": "核心对峙局",
                            "linked_gdd_refs": ["GDD-M02"],
                            "lead_discipline": "narrative",
                            "onboarding_phase": "first_5min",
                            "needs": {"system": True, "narrative": True, "art": True, "audio": True},
                            "delta_brief": "承载高/中/低危机区间反馈、对手立绘差分与紧绷配乐层。",
                        }
                    ],
                },
            ],
        }

    # ---- Step 2B：四方常驻圆桌盲审 v0 ----
    def _handle_step2_review_v0(self, data: Dict[str, Any]) -> Dict[str, Any]:
        role = str(data.get("reviewer_role", "tech"))
        skel = data.get("skeleton", {})
        first_leaf = "WORLD/A_river_ferry/A1_drink_water"
        if skel.get("world_regions") and skel["world_regions"][0].get("leaves"):
            first_leaf = skel["world_regions"][0]["leaves"][0]["tree_path"]

        if role == "commercial_player":
            return {
                "verdict": "PROPOSE_CHANGES",
                "proposals": [
                    {
                        "proposal_id": "CP-COM-01",
                        "reviewer_role": "commercial_player",
                        "severity": "HARD_CONSTRAINT",
                        "target_tree_paths": [first_leaf],
                        "failure_reason": "开场若纯播剧情独白超过 2 分钟无交互，Steam 试玩前 5 分钟流失风险极高。",
                        "proposed_alternative": "在开场第 60 秒即插入一次微缩版核心抉择/试探交互，立刻立住爽感钩子。",
                    }
                ],
            }
        if role == "narrative":
            return {
                "verdict": "PROPOSE_CHANGES",
                "proposals": [
                    {
                        "proposal_id": "CP-NAR-01",
                        "reviewer_role": "narrative",
                        "severity": "HARD_CONSTRAINT",
                        "target_tree_paths": [first_leaf, "Root"],
                        "failure_reason": "开局若直接硬塞快餐式教程爽感会破坏克制试探的悬疑铺垫。",
                        "proposed_alternative": "保留 90 秒克制氛围铺垫，先用静默细节建立身份暴露危机再进交互。",
                    }
                ],
            }
        if role == "tech":
            return {
                "verdict": "PROPOSE_CHANGES",
                "proposals": [
                    {
                        "proposal_id": "CP-TECH-01",
                        "reviewer_role": "tech",
                        "severity": "HARD_CONSTRAINT",
                        "target_tree_paths": ["SYSTEMS/SYS-001", "SYSTEMS/SYS-002"],
                        "failure_reason": "「化解危机」与「暴露失败」可能在同一回合同时触发，若不提前定好先后规则会导致结算死锁。",
                        "proposed_alternative": "提前约定：同一回合同时触发时，优先按「化解危机」结算，并记入项目决策。",
                    }
                ],
            }
        # art
        return {
            "verdict": "PROPOSE_CHANGES",
            "proposals": [
                {
                    "proposal_id": "CP-ART-01",
                    "reviewer_role": "art",
                    "severity": "DESIGN_SUGGESTION",
                    "target_tree_paths": ["Root"],
                    "failure_reason": "若每个场景都重画完整人物全身动态，中小成本美术资产量会超标。",
                    "proposed_alternative": "所有立绘统一采用「基础体块复用 + 3 档神态差分 + 轻呼吸动效」，严格控量。",
                }
            ],
        }

    # ---- Step 2C：轻量语义冲突归类（捕获跨节点互斥） ----
    def _handle_step2_semantic_triage(self, data: Dict[str, Any]) -> Dict[str, Any]:
        proposals = data.get("proposals", [])
        by_role = {p["reviewer_role"]: p for p in proposals}
        clusters: List[Dict[str, Any]] = []
        if "commercial_player" in by_role and "narrative" in by_role:
            p_com = by_role["commercial_player"]
            p_nar = by_role["narrative"]
            clusters.append(
                {
                    "proposal_ids": [p_com["proposal_id"], p_nar["proposal_id"]],
                    "reason": "玩家视角希望开局 60 秒立刻给交互爽点，而叙事希望留 90 秒做悬疑铺垫，两者在开场节奏上冲突。",
                }
            )
        return {"semantic_conflicts": clusters}

    # ---- Step 2D：堆 B 迷你专场求解 ----
    def _handle_step2_pile_b_resolve(self, data: Dict[str, Any]) -> Dict[str, Any]:
        conflict = data.get("conflict", {})
        mode = str(data.get("preferred_exit", "COMPROMISE_THIRD_WAY"))
        if mode == "HUMAN_AB_CHOICE":
            return {
                "exit_type": "HUMAN_AB_CHOICE",
                "rounds_used": 2,
                "human_ab_options": [
                    {
                        "option_id": "A",
                        "label": "方案 A · 60 秒微缩抉择直入钩子（偏留存转化）",
                        "tradeoff": "前 3 分钟交互爽度极高，代价是序章慢热压抑感略减。",
                        "resulting_decision": "开场第 1 分钟直切 60 秒微缩版试探抉择局，用交互本身引出悬念。",
                    },
                    {
                        "option_id": "B",
                        "label": "方案 B · 90 秒克制静默铺垫（偏极致氛围）",
                        "tradeoff": "叙事基调极纯粹，代价是试玩前 2 分钟交互密度偏低。",
                        "resulting_decision": "保留 90 秒水墨留白氛围序幕，再切入首次核心呈证博弈。",
                    },
                ],
            }
        if mode == "PILLAR_WEIGHT_RULING":
            return {
                "exit_type": "PILLAR_WEIGHT_RULING",
                "rounds_used": 2,
                "final_decision": "按主导支柱权重排序裁决：优先守住第一支柱体验承诺，同时将开场非交互铺垫压缩至 ≤45 秒。",
                "all_parties_bottom_line_safe": True,
                "adr_rationale": "依据 lead_pillars[0] 权重主权拍板，未突破技术与体量硬红线。",
            }
        return {
            "exit_type": "COMPROMISE_THIRD_WAY",
            "rounds_used": 1,
            "final_decision": "开局第 1 分钟即切入一段 60 秒「克制试探微局」——既给玩家立刻上手的核心动作钩子，又自然埋下身份暴露悬念，双向满足底线。",
            "all_parties_bottom_line_safe": True,
            "adr_rationale": "",
        }

    # ---- Step 2E：主策合稿重写骨架 / 四方只验 Diff ----
    def _handle_step2_merge_skeleton(self, data: Dict[str, Any]) -> Dict[str, Any]:
        skel = dict(data.get("skeleton") or {})
        skel["version"] = str(data.get("to_version") or skel.get("version") or "v1")
        return skel

    def _handle_step2_verify_diff(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "verdict": "OK",
            "note": "所提硬红线已落实，且未在受影响子节点引发新副作用。",
        }

    # ---- Step 3A：系统节点填肉 ----
    def _handle_step3_fill_system(self, data: Dict[str, Any]) -> Dict[str, Any]:
        sys_node = data["system_node"]
        seed = str(data.get("seed_idea", ""))
        project_id = str(data.get("project_id", ""))
        sys_id = sys_node["sys_id"]
        gdd_id = sys_node["gdd_id"]
        symbols = data.get("symbol_registry", {})

        if _is_nverguo(seed, project_id) and sys_id == "SYS-001":
            return {
                "anchor_heading": "## 2.1 子母河因果印记与体征隐瞒",
                "entry_trigger": "渡口剧情误饮子母河水触发 EVT_DRINK_RIVER_WATER",
                "core_rules": "3阶段离散因果印记；每次隐瞒升1档，宵禁验真落胎泉清零锁定",
                "win_exit": "七日内以真品落胎泉清零印记并保留博弈筹码",
                "fail_exit": "印记升至3阶满溢，次日开场强制进入暴露危机 EVT_DEBATE_EXPOSED",
                "experience_intent": "克制窒息的体征隐瞒心理拉扯（绝非打怪掉血或低俗猎奇笑料）",
                "acceptance_oracle": "任意状态下误饮+2次隐瞒精确抵达3阶且无溢出",
                "anchor_polish_note": "",
                "system_deliverable": {
                    "req_id": "SYS-001",
                    "discipline": "system",
                    "tree_path": "SYSTEMS/SYS-001",
                    "title": "子母河因果印记状态机",
                    "linked_gdd_ref": "GDD-M01",
                    "priority": "P0",
                    "size_hint": "M",
                    "inputs": [
                        "[IN_CHOOSE_CONCEAL] 玩家在朝议中选择「隐瞒/伪装」对话选项",
                        "[IN_USE_SPRING_SAMPLE] 玩家在宵禁阶段使用「落胎泉试样」道具",
                    ],
                    "business_rules": [
                        "印记状态 ST_WATER_CURSE_STAGE 仅取离散整数 0（未染）、1（微澜）、2（显相）、3（满溢）。",
                        "触发 EVT_DRINK_RIVER_WATER 后，ST_WATER_CURSE_STAGE 从 0 立即升至 1。",
                        "每次选择伪装隐瞒且未被当场拆穿时，ST_WATER_CURSE_STAGE 递增 1（上限 3）。",
                        "当 ST_WATER_CURSE_STAGE 达到 3 且进入次日朝议开场前，必须触发终局暴露事件 EVT_DEBATE_EXPOSED。",
                        "在宵禁期成功核验真品落胎泉后触发 EVT_BREAK_CURSE，ST_WATER_CURSE_STAGE 立即归 0 并锁定不可再升。",
                    ],
                    "edge_cases": [
                        "若 ST_WATER_CURSE_STAGE 已为 3 时再次执行隐瞒动作，数值保持 3 不溢出，且立即转为触发 EVT_DEBATE_EXPOSED。",
                        "若同一结算帧内同时满足 EVT_BREAK_CURSE 与 EVT_DEBATE_EXPOSED，强制优先结算 EVT_BREAK_CURSE。",
                    ],
                    "exposed_state_ids": [
                        {"id": "ST_WATER_CURSE_STAGE", "value_type": "enum_int(0..3)", "meaning": "子母河因果印记阶段：0未染 / 1微澜 / 2显相 / 3满溢"}
                    ],
                    "emitted_event_ids": [
                        {"id": "EVT_DRINK_RIVER_WATER", "meaning": "角色误饮子母河水并初染印记"},
                        {"id": "EVT_BREAK_CURSE", "meaning": "成功以真品落胎泉破除因果印记"},
                    ],
                    "acceptance_criteria": [
                        "[SYS-001-AC1][HARD] 给定初始态 0，连续输入误饮 + 2次隐瞒后 ST_WATER_CURSE_STAGE 精确等于 3。",
                        "[SYS-001-AC2][HARD] 同帧并发 EVT_BREAK_CURSE 与 EVT_DEBATE_EXPOSED 时，最终状态为 0 且不进入暴露结局。",
                    ],
                },
                "common_deliverables": [
                    {
                        "req_id": "ART-001",
                        "discipline": "art",
                        "tree_path": "SYSTEMS/SYS-001",
                        "title": "因果印记四档水墨纹样与案台状态反馈套件",
                        "linked_gdd_ref": "GDD-M01",
                        "priority": "P0",
                        "size_hint": "S",
                        "linked_state_ids": ["ST_WATER_CURSE_STAGE"],
                        "trigger_event_ids": [],
                        "reuse_group": "UI_INK_SEAL_SET",
                        "deliverable_spec": "提供对应 ST_WATER_CURSE_STAGE 0/1/2/3 四档的水墨水纹叠加徽记与边缘染墨滤镜规格（2D 矢量/精灵图，共享同一底框复用）。",
                        "acceptance_criteria": [
                            "[ART-001-AC1][TARGET range=0.5s~1.0s target<=0.5s] 四档视觉差异在 1280x720 缩略尺度下初始目标 0.5s 内（授权最宽 1.0s）肉眼可区分，且仅用规定石青/焦墨色板。",
                            "[ART-001-AC2][HARD] 不遮挡核心对话字幕区与呈证交互热区。",
                        ],
                    },
                    {
                        "req_id": "AUD-001",
                        "discipline": "audio",
                        "tree_path": "SYSTEMS/SYS-001",
                        "title": "子母河异变与破咒音效套件",
                        "linked_gdd_ref": "GDD-M01",
                        "priority": "P0",
                        "size_hint": "S",
                        "linked_state_ids": ["ST_WATER_CURSE_STAGE"],
                        "trigger_event_ids": ["EVT_DRINK_RIVER_WATER", "EVT_BREAK_CURSE"],
                        "deliverable_spec": "提供初饮水声异响 SFX（1.2s）、印记每升一档的低频水滴余韵 SFX（复用变调 3 档）以及破咒清越石磬 SFX（2.0s）。",
                        "acceptance_criteria": [
                            "[AUD-001-AC1][HARD] EVT_DRINK_RIVER_WATER 与 EVT_BREAK_CURSE 触发反馈情绪反差鲜明，峰值不削波。"
                        ],
                    },
                ],
            }

        if _is_nverguo(seed, project_id) and sys_id == "SYS-002":
            return {
                "anchor_heading": "## 2.2 七日朝议质询与朱砂呈词",
                "entry_trigger": "每日昼间进入大殿朝议",
                "core_rules": "昼间呈递证物盖印增减疑心值(0..100)，夜间宵禁搜证筹措",
                "win_exit": "第7日昼间结束且疑心值<100进入终局分支判定",
                "fail_exit": "疑心值>=100当帧中止质询触发 EVT_DEBATE_EXPOSED",
                "experience_intent": "无声礼教凝视下的双向试探博弈（绝非拔刀追杀或跳吓恐怖片）",
                "acceptance_oracle": "疑心值严格钳位[0,100]，满100当帧触发暴露事件",
                "anchor_polish_note": "ANCHOR 微打磨：高疑心区间(>=80)落朱砂印时触发轻微手抖晕墨细节，零涨体量拉满窒息手感。",
                "system_deliverable": {
                    "req_id": "SYS-002",
                    "discipline": "system",
                    "tree_path": "SYSTEMS/SYS-002",
                    "title": "七日朝议质询与疑心值结算系统",
                    "linked_gdd_ref": "GDD-M02",
                    "priority": "P0",
                    "size_hint": "M",
                    "inputs": [
                        "[IN_SUBMIT_EVIDENCE] 玩家向案台呈递证物卡并盖下朱砂印确认",
                        "[IN_ADVANCE_PHASE] 昼夜阶段切换指令（第 1 日至第 7 日）",
                    ],
                    "business_rules": [
                        "朝堂疑心值 ST_COURT_SUSPICION 范围锁定为整数 0..100，初始值为 20。",
                        "呈递与当前质询矛盾的伪证导致 ST_COURT_SUSPICION 增加 25；呈递指向太师破绽的实证减少 15。",
                        "当 ST_COURT_SUSPICION >= 100 时立即中止当日质询并触发 EVT_DEBATE_EXPOSED。",
                    ],
                    "edge_cases": [
                        "ST_COURT_SUSPICION 增减后必须截断在 [0, 100] 闭区间内。",
                        "当第 7 日昼间质询结束且 ST_COURT_SUSPICION < 100 时，即使处于宵禁过渡点也不再触发常规递增，直接进入终局分支判定。",
                    ],
                    "exposed_state_ids": [
                        {"id": "ST_COURT_SUSPICION", "value_type": "int(0..100)", "meaning": "朝堂对取经人一行身份的实时疑心值"}
                    ],
                    "emitted_event_ids": [
                        {"id": "EVT_DEBATE_EXPOSED", "meaning": "身份暴露或疑心值满溢触发的朝堂危机事件"}
                    ],
                    "acceptance_criteria": [
                        "[SYS-002-AC1][HARD] 呈递实证使疑心值低于 0 时精确钳位为 0；达到或超过 100 时当帧触发 EVT_DEBATE_EXPOSED。",
                        "[SYS-002-AC2][HARD] 存读档还原任意一日质询现场时，ST_COURT_SUSPICION 与已呈递证物集合 100% 一致。",
                    ],
                },
                "common_deliverables": [],
            }

        # 通用项目系统节点填充
        own_states = [s for s in symbols.get("states", []) if s["owner_sys"] == sys_id]
        own_events = [e for e in symbols.get("events", []) if e["owner_sys"] == sys_id]
        own_inputs = [i for i in symbols.get("inputs", []) if i["owner_sys"] == sys_id]
        st_id = own_states[0]["id"] if own_states else "ST_CORE_VALUE"
        ev_id = own_events[0]["id"] if own_events else "EVT_CORE_TRIGGER"
        idx_num = sys_id.split("-")[-1]
        common: List[Dict[str, Any]] = []
        if sys_node.get("needs_common_ui_art"):
            common.append(
                {
                    "req_id": f"ART-{idx_num}",
                    "discipline": "art",
                    "tree_path": sys_node["tree_path"],
                    "title": f"{sys_node['title']} · 通用状态反馈套件",
                    "linked_gdd_ref": gdd_id,
                    "priority": "P0",
                    "size_hint": "S",
                    "linked_state_ids": [st_id],
                    "trigger_event_ids": [],
                    "reuse_group": "UI_STATUS_SET",
                    "deliverable_spec": f"提供与 {st_id} 绑定的清晰分层状态标识与反馈动效规格，复用统一底框。",
                    "acceptance_criteria": [f"[ART-{idx_num}-AC1][HARD] 1280x720 下 1 秒内可辨识状态档位变化且不遮挡交互区。"],
                }
            )
        if sys_node.get("needs_common_sfx"):
            common.append(
                {
                    "req_id": f"AUD-{idx_num}",
                    "discipline": "audio",
                    "tree_path": sys_node["tree_path"],
                    "title": f"{sys_node['title']} · 核心状态反馈音效",
                    "linked_gdd_ref": gdd_id,
                    "priority": "P0",
                    "size_hint": "S",
                    "linked_state_ids": [st_id],
                    "trigger_event_ids": [e["id"] for e in own_events],
                    "deliverable_spec": f"提供 {st_id} 阶段递增与 {ev_id} 触发时的清晰反馈 SFX。",
                    "acceptance_criteria": [f"[AUD-{idx_num}-AC1][TARGET range=40ms~80ms target<=40ms] 触发反馈鲜明、峰值不削波，初始目标延迟 <=40ms（授权最宽 <=80ms）。"],
                }
            )
        return {
            "anchor_heading": f"## 2.{int(idx_num)} {sys_node['title']}",
            "entry_trigger": f"进入对应阶段并触发 {ev_id}",
            "core_rules": f"围绕 {st_id} 执行离散/区间博弈结算，超过阈值立即触发终局或转折事件",
            "win_exit": f"在限定周期内将 {st_id} 控制在安全区间并完成破局目标",
            "fail_exit": f"{st_id} 抵达上限阈值时当帧中止并触发危机事件",
            "experience_intent": f"围绕「{sys_node['title']}」提供清晰即时的博弈拉扯感与可控代价反馈",
            "acceptance_oracle": f"{st_id} 严格钳位在合法值域内，临界状态 100% 确定性触发对应事件",
            "anchor_polish_note": "ANCHOR 微打磨：临近阈值时强化操作手感与微反馈，零涨体量提升记忆点。" if sys_node.get("focus_tier") == "ANCHOR" else "",
            "system_deliverable": {
                "req_id": sys_id,
                "discipline": "system",
                "tree_path": sys_node["tree_path"],
                "title": sys_node["title"],
                "linked_gdd_ref": gdd_id,
                "priority": sys_node.get("priority", "P0"),
                "size_hint": "M",
                "inputs": [f"[{i['id']}] {i['description']}" for i in own_inputs] or [f"[IN_ACT_{idx_num}] 核心玩家操作"],
                "business_rules": [
                    f"状态 {st_id} 严格受限于定义值域，所有增减必须在单帧内完成确定性结算。",
                    f"达到临界条件时当帧派发 {ev_id}。",
                ],
                "edge_cases": [f"{st_id} 达到边界后再次收到同向输入时保持钳位不溢出。"],
                "exposed_state_ids": [{"id": s["id"], "value_type": s["value_type"], "meaning": s["meaning"]} for s in own_states],
                "emitted_event_ids": [{"id": e["id"], "meaning": e["meaning"]} for e in own_events],
                "acceptance_criteria": [
                    f"[{sys_id}-AC1][HARD] 连续边界输入下 {st_id} 精确钳位且零溢出。",
                    f"[{sys_id}-AC2][HARD] 存读档恢复任意回合状态与事件历史 100% 一致。",
                ],
            },
            "common_deliverables": common,
        }

    # ---- Step 3A 收口：跨系统并发交互优先级矩阵 ----
    def _handle_step3_interaction_matrix(self, data: Dict[str, Any]) -> Dict[str, Any]:
        sys_ids = data.get("system_ids", [])
        symbols = data.get("symbol_registry", {})
        events = [e["id"] for e in symbols.get("events", [])]
        if len(sys_ids) >= 2 and len(events) >= 2:
            ev_good = events[1] if len(events) > 1 else events[0]
            ev_bad = events[-1]
            return {
                "rules": [
                    {
                        "pair": [sys_ids[0], sys_ids[1]],
                        "concurrent_trigger": f"同一结算帧内同时满足 {ev_good} 与 {ev_bad}",
                        "resolution_rule": f"强制优先结算 {ev_good}，状态归零锁定并取消当帧 {ev_bad} 暴露结算（见 ADR-001）",
                    }
                ]
            }
        return {"rules": []}

    # ---- Step 3B 第 1 拍：牵头方 5 行场景情绪节拍卡 ----
    def _handle_step3_scene_beats(self, data: Dict[str, Any]) -> Dict[str, Any]:
        leaf = data["leaf"]
        return {
            "emotion_beats": [
                f"1. 入场定调：{leaf['title']} 开场以 3 秒留白静景建立压迫或好奇氛围。",
                "2. 信息抛出：明确呈现当前筹码与隐藏破绽，不堆砌长段说明。",
                "3. 博弈拉扯：随着核心状态递增，语气、画面微光与声景同步收紧。",
                "4. 拐点落锤：玩家执行关键操作，瞬时触发明确视听与文本回响。",
                "5. 余韵消化：高压回合后留出 2 秒低负担缓冲，衔接下一阶段。",
            ]
        }

    # ---- Step 3B 第 2 拍：唤醒工种按节拍并行填场景绑定需求 ----
    def _handle_step3_fill_world_discipline(self, data: Dict[str, Any]) -> Dict[str, Any]:
        leaf = data["leaf"]
        disc = str(data["discipline"])
        seed = str(data.get("seed_idea", ""))
        project_id = str(data.get("project_id", ""))
        gdd_ref = leaf["linked_gdd_refs"][0] if leaf.get("linked_gdd_refs") else "GDD-M01"
        symbols = data.get("symbol_registry", {})
        all_states = [s["id"] for s in symbols.get("states", [])]
        all_events = [e["id"] for e in symbols.get("events", [])]

        if _is_nverguo(seed, project_id):
            if leaf["scene_id"] == "A1_drink_water" and disc == "narrative":
                return {
                    "deliverable": {
                        "req_id": "NAR-001",
                        "discipline": "narrative",
                        "tree_path": leaf["tree_path"],
                        "title": "初饮子母河水与三阶段异变心理独白组",
                        "linked_gdd_ref": "GDD-M01",
                        "priority": "P0",
                        "size_hint": "S",
                        "linked_state_ids": ["ST_WATER_CURSE_STAGE"],
                        "trigger_event_ids": ["EVT_DRINK_RIVER_WATER", "EVT_BREAK_CURSE"],
                        "canon_refs": ["CANON-LOC-01", "CANON-RULE-01"],
                        "deliverable_spec": "提供印记阶段 1/2/3 各 2 组短独白（每组 ≤60 字）及破咒后的 1 段收束对话（≤120 字），严格体现从侥幸隐瞒到直面抉择的语气递进。",
                        "acceptance_criteria": [
                            "[NAR-001-AC1][HARD] 所有台词均符合全局克制古雅语调，无任何禁用样张风格词汇。",
                            "[NAR-001-AC2][HARD] 覆盖 ST_WATER_CURSE_STAGE=1/2/3 与两个触发事件，无空文本分支。",
                        ],
                    }
                }
            if leaf["scene_id"] == "B1_morning_debate":
                if disc == "narrative":
                    return {
                        "deliverable": {
                            "req_id": "NAR-002",
                            "discipline": "narrative",
                            "tree_path": leaf["tree_path"],
                            "title": "太师质询与疑心满溢暴露对峙剧本",
                            "linked_gdd_ref": "GDD-M02",
                            "priority": "P0",
                            "size_hint": "M",
                            "linked_state_ids": ["ST_COURT_SUSPICION"],
                            "trigger_event_ids": ["EVT_DEBATE_EXPOSED"],
                            "canon_refs": ["CANON-CHAR-01", "CANON-CHAR-02"],
                            "deliverable_spec": "编写 3 组高低疑心区间（0-39 / 40-79 / 80-99）的太师压迫追问分支，以及 EVT_DEBATE_EXPOSED 触发时的朝堂摊牌对峙演出文本。",
                            "acceptance_criteria": [
                                "[NAR-002-AC1][HARD] 三个疑心区间语气梯度清晰可辨，且国主台词始终保持借势试探立场，不与 CANON-CHAR-01 吃书。"
                            ],
                        }
                    }
                if disc == "art":
                    return {
                        "deliverable": {
                            "req_id": "ART-002",
                            "discipline": "art",
                            "tree_path": leaf["tree_path"],
                            "title": "太师与国主朝议立绘差分及疑心高危视觉警示",
                            "linked_gdd_ref": "GDD-M02",
                            "priority": "P0",
                            "size_hint": "M",
                            "linked_state_ids": ["ST_COURT_SUSPICION"],
                            "trigger_event_ids": [],
                            "reuse_group": "CHAR_PORTRAIT_DIFF",
                            "deliverable_spec": "两位核心角色各 1 套基础工笔立绘 + 3 档神态差分（平静/试探/峻厉），配合高疑心区间（>=80）案台朱砂裂纹警示框。",
                            "acceptance_criteria": [
                                "[ART-002-AC1][HARD] 人物轮廓与背景明度差清晰，满足图底分离铁律；严格复用基础体块，不重画全身动态。"
                            ],
                        }
                    }
                if disc == "audio":
                    return {
                        "deliverable": {
                            "req_id": "AUD-002",
                            "discipline": "audio",
                            "tree_path": leaf["tree_path"],
                            "title": "朝堂疑心梯度配乐层与暴露惊堂音效",
                            "linked_gdd_ref": "GDD-M02",
                            "priority": "P0",
                            "size_hint": "M",
                            "linked_state_ids": ["ST_COURT_SUSPICION"],
                            "trigger_event_ids": ["EVT_DEBATE_EXPOSED"],
                            "deliverable_spec": "提供 2 轨无缝循环古琴/箫 BGM（常态平静轨 + 疑心>=60 叠入紧绷弦音轨）及 EVT_DEBATE_EXPOSED 骤停重击 SFX。",
                            "acceptance_criteria": [
                                "[AUD-002-AC1][TARGET range=80ms~150ms target<=80ms] 常态轨与紧绷轨同 BPM 可平滑淡入淡出，EVT_DEBATE_EXPOSED 触发时初始目标 80ms 内（授权最宽 150ms）压低 BGM 突出惊堂警示。"
                            ],
                        }
                    }

        # 通用场景需求生成
        prefix_map = {"narrative": "NAR", "art": "ART", "audio": "AUD"}
        seq = "001" if gdd_ref.endswith("01") else "002"
        req_id = f"{prefix_map[disc]}-{seq}"
        st_pick = [all_states[0 if seq == "001" else min(1, len(all_states) - 1)]] if all_states else []
        ev_pick = [all_events[0 if seq == "001" else -1]] if all_events else []
        canon_ids = [c["canon_id"] for c in data.get("canon_entries", [])[:1]]
        deliv: Dict[str, Any] = {
            "req_id": req_id,
            "discipline": disc,
            "tree_path": leaf["tree_path"],
            "title": f"{leaf['title']} · {disc.upper()} 场景交付",
            "linked_gdd_ref": gdd_ref,
            "priority": "P0",
            "size_hint": "M",
            "linked_state_ids": st_pick,
            "trigger_event_ids": ev_pick if disc != "art" else [],
            "deliverable_spec": f"严格紧扣场景 5 行情绪节拍，完成 {leaf['title']} 对应 {st_pick} 状态档位与触发反馈的纯业务交付规格。",
            "acceptance_criteria": [f"[{req_id}-AC1][HARD] 覆盖全部约定状态区间与触发事件，且与上栏全局风格锁一致。"],
        }
        if disc == "narrative":
            deliv["canon_refs"] = canon_ids
        if disc == "art":
            deliv["reuse_group"] = "CHAR_PORTRAIT_DIFF"
        return {"deliverable": deliv}

    # ---- Step 3D：四工种整表反向复述（understanding_echo） ----
    def _handle_step3_copywriting(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Step 3B+ 文案填充：在系统/美术/音频定稿后，按场景产出可用的角色名册、对白与界面文案。"""
        seed = str(data.get("seed_idea", ""))
        pid = str(data.get("project_id", ""))
        scenes = data.get("scenes", []) or []
        if _is_nverguo(seed, pid):
            characters = [
                {"name": "玄奘", "role": "入朝取经人", "voice": "克制、谨慎、少言"},
                {"name": "国主", "role": "女儿国主", "voice": "冷静、礼数周全、话中带锋"},
                {"name": "太师", "role": "朝堂礼法维护者", "voice": "古板、步步紧逼"},
            ]
            style_guide = "克制古雅的宫廷礼法口吻，短句藏锋，玩家可见文本不用系统术语。"
            lead_lines = [
                {"speaker": "玄奘", "line": "前头就是殿门了。"},
                {"speaker": "国主", "line": "入殿之后，少说多看。"},
            ]
            objective = "稳住心神，见机行事"
        else:
            characters = [
                {"name": "沈骁", "role": "主角 / 行动者", "voice": "短促、果断、少解释"},
                {"name": "老栓", "role": "同行同伴", "voice": "沉稳、口语化、带经验"},
                {"name": "霍恩", "role": "对手 / 守关者", "voice": "冷硬、命令式、短句"},
            ]
            style_guide = "短促有画面感的中文台词，少解释多行动；界面提示直白，不出现系统代号或现代术语。"
            lead_lines = [
                {"speaker": "沈骁", "line": "别回头，按计划走。"},
                {"speaker": "老栓", "line": "稳住，我压着后头。"},
            ]
            objective = "看清局势，完成目标"
        out_scenes: List[Dict[str, Any]] = []
        for idx, sc in enumerate(scenes):
            if not isinstance(sc, dict):
                continue
            sid = str(sc.get("scene_id") or f"SCN-{idx + 1:02d}")
            title = str(sc.get("title") or sid)
            beats = sc.get("emotion_beats") or []
            first_beat = str(beats[0]) if beats else ""
            narration = (
                f"{title}：稳住心神，先看清局势再动手。"
                if not _is_nverguo(seed, pid)
                else f"入殿前停在「{title}」，先稳住心神。"
            )
            dialogue = [dict(line) for line in lead_lines]
            if dialogue:
                dialogue[-1]["line"] = f"{dialogue[-1]['line']}"
            out_scenes.append(
                {
                    "scene_id": sid,
                    "scene_heading": title,
                    "narration": narration[:60],
                    "dialogue": dialogue,
                    "ui_copy": [
                        {"where": "场景标题", "text": title[:18]},
                        {"where": "目标提示", "text": objective},
                        {"where": "教学提示", "text": "按提示操作，留意时机"},
                    ],
                    "acceptance_criteria": [
                        "[HARD] 本场对白与旁白均为短句，说话人明确。",
                        "[HARD] 界面文案与玩家当前操作对应，不含系统代号与占位词。",
                    ],
                }
            )
        return {
            "style_guide": style_guide,
            "characters": characters,
            "scenes": out_scenes,
        }

    def _handle_step3_understanding_echo(self, data: Dict[str, Any]) -> Dict[str, Any]:
        disc = str(data["discipline"])
        seed = str(data.get("seed_idea", ""))
        project_id = str(data.get("project_id", ""))
        if _is_nverguo(seed, project_id):
            echoes = {
                "system": {
                    "summary": "本作是双轨状态博弈（因果印记0..3与朝堂疑心0..100）驱动的克制宫廷盘问循环，胜负取决于礼法试探与宵禁筹措。",
                    "anti_examples": ["绝不做成实时追逐战斗或视野锥拔刀追杀系统。", "绝不做成无脑刷数值升级或随机掉落装备系统。"],
                },
                "narrative": {
                    "summary": "以克制古雅的宫廷礼法话术承载双向试探与清醒抉择，突出国主借势破局的冷静张力。",
                    "anti_examples": ["绝不写成低俗猎奇的婚恋闹剧。", "绝不写成冗长说教式的无交互纯电子小说。"],
                },
                "art": {
                    "summary": "熟宣底色+焦墨留白+朱砂危机聚焦的2D工笔舞台视觉，靠神态差分与水墨纹样传达无声压迫。",
                    "anti_examples": ["绝不做写实3D渲染或高饱和荧光二次元光效。", "绝不做鬼屋流血跳吓式的恐怖片视觉。"],
                },
                "audio": {
                    "summary": "极简古琴、箫与石磬水滴构成的克制留白声景，用低频水滴与骤停弦音烘托礼法窒息感。",
                    "anti_examples": ["绝不使用热血交响铜管或高速BOSS战密集鼓点。", "绝不使用现代电子合成器或恐怖片刺耳尖叫。"],
                },
            }
            return echoes[disc]

        topic = _short_topic(seed)
        generic_echoes = {
            "system": {
                "summary": "紧凑回合博弈循环，高收益伴随清晰代价反馈。",
                "anti_examples": ["绝不做成无脑堆数值刷装备的系统。", "绝不做成规则冗长、前期要读满屏教程的复杂界面。"],
            },
            "narrative": {
                "summary": "克制带钩子的对话试探，用事件推进悬念。",
                "anti_examples": ["绝不写成只点「下一步」的无交互纯电子小说。", "绝不塞入喧宾夺主的冗长世界观百科。"],
            },
            "art": {
                "summary": "轻量风格化 2D 画面，靠表情差分与视觉警示传达张力。",
                "anti_examples": ["绝不做重资产写实 3D 或过度花哨的光效堆砌。", "绝不为过场动画消耗过多美术制作量。"],
            },
            "audio": {
                "summary": "留白式氛围配乐，关键抉择与危机迫近给干脆音效。",
                "anti_examples": ["绝不全程铺满喧闹密集的打击乐。", "绝不做无触发意义的装饰性长音频。"],
            },
        }
        return generic_echoes.get(
            disc,
            {
                "summary": f"围绕「{topic}」保持克制高张力的 2D 体验与清晰反馈。",
                "anti_examples": ["绝不做成重资产堆料或无交互播片。"],
            },
        )

    # ---- Step 4B：异构轻量体验与保真审计 ----
    def _handle_step4_experience_audit(self, data: Dict[str, Any]) -> Dict[str, Any]:
        seed = str(data.get("seed_idea", ""))
        spark_text = (
            "偏殿药房增加「知情老宫女的秘密交易」分支（代价：+1 次要 NPC 立绘差分与 1 条分支结局）。"
            if _is_nverguo(seed, str(data.get("project_id", "")))
            else "中段危机后追加「反派反向交易」隐藏分支。"
        )
        return {
            "issues": [],
            "auditor_notes": "上手门槛平滑、核心记忆点清晰，四部门设计方向完全对齐。",
            "golden_sparks": [
                {
                    "source_tag": "Step 4 / SYS-002",
                    "text": spark_text,
                    "scope_cost": "+1 次要立绘差分 / +1 分支结局",
                }
            ],
        }
