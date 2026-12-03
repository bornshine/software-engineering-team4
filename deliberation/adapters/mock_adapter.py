from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Dict, List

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
        # 自动判断是否需要发散：灵感已写清核心玩法、循环与边界（字数 >= 90 或 >= 4 句）走 refine，否则走 diverge 思维风暴
        ideation_mode = "refine" if (len(chunks) >= 4 or len(para) >= 95) else "diverge"
        return {
            "seed_idea": seed,
            "suggested_project_name": suggested_name,
            "negatives": negatives,
            "explicit_anchors": anchors,
            "open_slots_for_step1": ["核心玩法切入", "爽点与代价", "节奏钩子"],
            "recommended_ideation_mode": ideation_mode,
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
                "title": f"原意凝练 · {topic[:6]}",
                "card_role_hint": "main",
                "pitch": f"保留「{topic}」最原汁原味的设定，砍掉冗余枝节，浓缩成一个上手就会、每回合都有清晰回报与风险的核心循环。",
                "core_verb": f"围绕「{topic}」原有核心动作做高频即时反馈循环",
                "tension_tradeoff": "保守求稳会错过关键窗口，激进推进则直接放大失误风险",
                "angle_hook": "100% 忠于原始脑洞，把体验密度压到最高",
            }

        if _is_nverguo(seed, project_id):
            nverguo_bank: Dict[str, Dict[str, str]] = {
                "ANG-01": {
                    "title": "借礼反将",
                    "role": "main",
                    "pitch": "不扮被动逃跑的唐僧，反过来在朝堂上主动递呈词盖朱砂印，借旧礼法条款反咬太师破绽；但每次撒谎遮掩都会让子母河印记升阶，贪一步就当堂露馅。",
                    "verb": "朝堂呈递证物盖朱砂印，借旧礼法条款反扣太师破绽",
                    "cost": "每次伪装隐瞒都推高体征印记，贪一步便当堂暴露",
                    "hook": "西游过关翻转为克制宫廷权谋，国主是冷静借势掌局者",
                },
                "ANG-02": {
                    "title": "暗牌试探",
                    "role": "rule_mutator",
                    "pitch": "白天记下朝臣言辞破绽，夜里宵禁潜入偏殿核对物证，把双方各藏的底牌拼成杀招；真证甩太早会惊动对手改口，憋太晚疑心值先爆表。",
                    "verb": "比对昼间朝臣口供与夜间宵禁密探物证，抓话术缺口",
                    "cost": "真证出太早会惊动对手改口，留太晚疑心值先满溢",
                    "hook": "国主与取经人各藏底牌互相试探，无声礼教压迫感拉满",
                },
                "ANG-03": {
                    "title": "七日棋局",
                    "role": "main",
                    "pitch": "把滞留女儿国压成七天昼夜倒计时：每天只能选大殿应付质询或冒险出城找真落胎泉，出城越勤体征越难遮掩，守在宫里又等不到解药。",
                    "verb": "七日昼夜轮转中排布大殿应答与夜探落胎泉的有限行动点",
                    "cost": "出城越多次日体征越难掩，留守则错过真品解药窗口",
                    "hook": "把滞留女儿国压缩成高密度七日生存博弈，每日皆抉择",
                },
                "ANG-04": {
                    "title": "诅咒借力",
                    "role": "rule_mutator",
                    "pitch": "把河水异变反转成最上头的探案外挂——主动催动印记共鸣就能听见宫廷暗语偷到真证词，但越借诅咒破局，印记腐蚀越快、结局也越不可逆。",
                    "verb": "主动催动子母河印记共鸣，窥听宫廷暗语换取隐藏证词",
                    "cost": "越依赖异变破局，印记腐蚀越快且强锁终局走向",
                    "hook": "河水异变不再只是负面倒计时，而是最危险也最上头的探案工具",
                },
                "ANG-05": {
                    "title": "朱印案卷",
                    "role": "flavor_plugin",
                    "pitch": "整座女儿国浓缩在一方宣纸案台上：亲手批改通关文牒、划掉敏感字眼并按朱砂印，你的落印力道与手抖晕墨会直接被国主看在眼里。",
                    "verb": "在通关文牒与呈词折子上亲自落朱砂印、划删敏感字句",
                    "cost": "墨迹与手抖会直接暴露心虚程度，删改过多引太师起疑",
                    "hook": "全盘大事件浓缩于一方宣纸案台，笔触细节即博弈信息",
                },
                "ANG-06": {
                    "title": "礼法走绳",
                    "role": "main",
                    "pitch": "把女儿国死板的祖宗古礼当成规则漏洞来钻：故意援引严苛礼条逼保守派自相矛盾，只是每次把规矩抬高一寸，自己的退路也会被封死一寸。",
                    "verb": "利用古礼规矩的漏洞为同伴作保，在红线边缘撬动旧派阵营",
                    "cost": "援引严苛礼条会反噬自身退路，一步踏错满盘皆输",
                    "hook": "把死板礼法当武器反打保守派，每句古雅台词都是招式",
                },
                "ANG-07": {
                    "title": "筹码守衡",
                    "role": "rule_mutator",
                    "pitch": "同时端平太师疑心、国主试探和徒弟耐性三碗水，每次讨好一方必得罪另一方，任一指标冲顶或见底都会引爆次日朝堂突发风波。",
                    "verb": "在太师疑心、国主试探与徒弟隐忍三张筹码间动态调配",
                    "cost": "安抚一方必然冷落另一方，失衡即引发次日朝堂突发危机",
                    "hook": "极简三轨平衡盘，让每次对话选择都有沉甸甸的战略回响",
                },
                "ANG-08": {
                    "title": "起居注官",
                    "role": "main",
                    "pitch": "干脆不正面辩论，而是扮演暗中纂修宫廷起居注的笔吏——删改寥寥几字就能悄悄扭转次日满朝风向，一旦和实物对不上就会当庭穿帮。",
                    "verb": "改写宫廷起居注的寥寥数笔，间接扭转次日朝议风向",
                    "cost": "篡改记录一旦与实证对不上，直接触发当庭对质风暴",
                    "hook": "以记录者视角切入西游名篇，落笔改史即改命",
                },
                "ANG-09": {
                    "title": "将计就计",
                    "role": "flavor_plugin",
                    "pitch": "顺着满朝对外来男子的偏见装傻演戏，借软弱假象套出落胎泉暗线；演得太逼真会触发赐婚死局，演砸了当场被太师拿下。",
                    "verb": "顺着朝堂对取经人的偏见演戏示弱，暗中套取落胎泉下落",
                    "cost": "演得太真会触发国主赐婚锁定，演砸了直接被太师拿问",
                    "hook": "顺着误解走钢丝，爽点在于何时亲自掀桌亮出真意",
                },
                "ANG-10": {
                    "title": "风声多米诺",
                    "role": "flavor_plugin",
                    "pitch": "往偏殿、药房、仪门放出半真半假的只言片语，看流言像多米诺骨牌一样改变次日朝堂站队，提前埋好收口实证就能不战而胜。",
                    "verb": "向不同偏殿放出半真半假的消息，观察次日朝堂站队连锁反应",
                    "cost": "流言失控会反噬自身清白，必须提前埋好收口实证",
                    "hook": "轻操作撬动满朝风声，布子成局的成就感极强",
                },
                "WILD-01": {
                    "title": "谎言铜镜",
                    "role": "rule_mutator",
                    "pitch": "你最依赖的验真照妖铜镜本身会撒谎——疑心越高镜面越爱倒映假象，信镜子会被带进坑里，丢掉镜子又得靠肉眼硬赌真伪。",
                    "verb": "用照妖铜镜查验真伪，但镜面会随疑心升高开始倒映假象",
                    "cost": "越信工具越容易被它误导，弃镜盲判又缺少实锤依据",
                    "hook": "高反差突变：连验真工具都在对你撒谎，悬疑张力翻倍",
                },
                "WILD-02": {
                    "title": "太师暗护",
                    "role": "flavor_plugin",
                    "pitch": "把严厉太师的刁难反转成「带着杀气的保护」——她每次逼问里都藏着避开真正陷阱的暗号，读懂了能救命，信错了直接送人头。",
                    "verb": "解读太师严厉质询里藏着的反向提醒，借敌手压力避开真陷阱",
                    "cost": "误判善意与杀机都会直接掉血，信任谁本身就是最大赌局",
                    "hook": "打破脸谱化反派，老旧礼法守卫者也有深不可测的算盘",
                },
                "WILD-03": {
                    "title": "卖绽破局",
                    "role": "rule_mutator",
                    "pitch": "把吃瘪变成主动招式：故意卖出一处致命破绽诱太师扑上来，趁她亮出伪证的一瞬间反手锁喉；收不住口就会真把命搭进去。",
                    "verb": "主动暴露一处可控破绽引太师追击，借机反锁其核心伪证",
                    "cost": "卖出的破绽若没能在同回合收口，会直接升级为终局暴露",
                    "hook": "把吃瘪变成主动筹码，绝境反杀的手感最让人拍案",
                },
                "WILD-04": {
                    "title": "留白攻心",
                    "role": "rule_mutator",
                    "pitch": "把「什么都不说」做成最强底牌：面对压迫质询时递出空印白卷逼对方先开口，撞上实锤会双倍暴毙，猜中心虚则一击瓦解攻势。",
                    "verb": "质询时递出空印白卷故意不答，逼对方先亮底牌露出破绽",
                    "cost": "留白若撞上实锤疑心直接翻倍，猜中则一击瓦解攻势",
                    "hook": "「不说话」成为最高风险高回报主动技，极契合水墨留白",
                },
            }
            item = nverguo_bank.get(angle_id)
            if item:
                suffix = f"·改{reroll}" if reroll > 0 else ""
                return {
                    "title": f"{item['title']}{suffix}",
                    "pitch": item["pitch"],
                    "card_role_hint": item["role"],
                    "core_verb": item["verb"],
                    "tension_tradeoff": item["cost"],
                    "angle_hook": item["hook"],
                }

        # 通用题材思维风暴库：14 个角度各给截然不同的玩法品类、操控对象与自然口吻，绝不套公式复读！
        brainstorm_bank: Dict[str, Dict[str, str]] = {
            "ANG-01": {
                "title": "反坐庄家位",
                "role": "main",
                "pitch": f"不扮苦苦闯关的主角，干脆反过来坐上「{topic}」背后的庄家或守门人席位——你亲手布题、暗中放水或刁难来客，但放过错的人就会反噬你自己的位置。",
                "verb": f"在「{topic}」中反向扮演规则执行者/幕后考官，摆放障碍、审查来客并决定放行与否",
                "cost": "暗中帮人会留下违规把柄，完全冷血按规矩办事又会错失真正能改局的关键人物",
                "hook": "主角视角一键翻转成幕后操盘者，同一题材瞬间变出黑色幽默与掌控感",
            },
            "ANG-02": {
                "title": "双盲读牌局",
                "role": "rule_mutator",
                "pitch": "做成一场互相看不见底牌的心理博弈：每一轮靠抛出半真半假的试探去读对手微反应，亮牌太早会被反制，忍太久就会被对方先手收割。",
                "verb": "每回合向对手抛出诱饵信息、观察反应破绽并决定是否当场掀开底牌",
                "cost": "虚张声势被拆穿会瞬间崩盘，但一直打明牌又永远抢不到主动权",
                "hook": "核心乐趣不在拼数值，而在「我猜你以为我在骗你」的心理拉扯",
            },
            "ANG-03": {
                "title": "极限倒计循环",
                "role": "main",
                "pitch": f"把「{topic}」压进一场只有 7 天（或 120 秒）的死线循环：时间永远不够把事全做完，每格行动点都逼你在救眼前的火和埋长期翻盘线间割肉取舍。",
                "verb": "在严格倒计时/有限天数内拖拽分配行动点，带走上一轮情报重开破局",
                "cost": "每多查一条支线线索就少一次保命机会，拖到归零立刻强制结算残局",
                "hook": "极强紧迫感把平缓题材瞬间拧成高密度策略棋局，天然耐复玩",
            },
            "ANG-04": {
                "title": "把缺陷当大招",
                "role": "rule_mutator",
                "pitch": "把最致命的诅咒、创伤或短板反转成全游戏最爽的主动技能——越借用它越能暴力破关，但每按一次都会不可逆地吃掉你的记忆、界面或正常结局。",
                "verb": "主动透支自身的诅咒/缺陷槽发动破格能力，强行改写当下死局",
                "cost": "短时间爽感极高，但腐蚀条一旦过半便永久改写后续规则与关系网",
                "hook": "负状态不再是烦人 debuff，而是让人明知有毒还忍不住想按的诱惑按钮",
            },
            "ANG-05": {
                "title": "一方小桌窥世",
                "role": "main",
                "pitch": f"砍掉大地图跑图，把整个「{topic}」缩进一张特写工作台——你只需翻检桌上的票据、旧物、印章或录音带，靠盖章、拼接与删改细节悄悄改写窗外大世界。",
                "verb": "在固定 2D 特写桌面上亲手查验、拼接、批注或盖章处理每日送达的物件与文书",
                "cost": "看漏一个微小破绽就会引发连锁事故，逐字细查又会耗尽当日时限",
                "hook": "类似《请出示证件》的极简特写沉浸感，2D 美术资源极省却质感拉满",
            },
            "ANG-06": {
                "title": "规则漏洞猎手",
                "role": "main",
                "pitch": "定下几条看似死板荒诞的铁律，真正好玩的不是遵守它们，而是卡在条文边缘钻空子、拿规矩 A 去撞规矩 B，把体制漏洞连成骚操作连招。",
                "verb": "组合利用世界里的硬性规章相互抵消，在违规红线 1 毫米处套利破局",
                "cost": "漏洞用得太露骨会触发次日「打补丁」加严审查，把自己的后路彻底封死",
                "hook": "把枯燥设定变成可交互的规则解谜玩具，每次卡出骚操作都让人拍桌",
            },
            "ANG-07": {
                "title": "三碗水跷跷板",
                "role": "rule_mutator",
                "pitch": "把局势抽象成信任、资源、理智三股暗流，每次拍板都会同时抬高一项、压低另一项，冲顶或归零同样暴毙，全程在微妙平衡上走钢丝。",
                "verb": "每回合在两张带双向副作用的抉择卡中做取舍，维持三项核心指标不越上下限",
                "cost": "不存在完美最优解，救活最危险的短板往往会把另一项推向爆表",
                "hook": "上手零门槛却极度上头，每次选择都能立刻看见清晰因果回响",
            },
            "ANG-08": {
                "title": "只改记录不下手",
                "role": "main",
                "pitch": f"在「{topic}」里完全不能直接战斗或发号施令，只能像幽灵编剧一样偷改档案里的两个词、调换两件小物，靠制造巧合让角色自己走向新命运。",
                "verb": "在事件发生前微调场景物件位置或改写关键档案字词，间接诱导 NPC 行为链",
                "cost": "改动痕迹太明显会被角色察觉异常并锁死信任，改太轻又扭转不了悲剧",
                "hook": "从直接操控变成「蝴蝶效应造巧合」，推理与叙事爽感彻底拉满",
            },
            "ANG-09": {
                "title": "将错就错演戏",
                "role": "flavor_plugin",
                "pitch": "开局所有人都把你错认成另一个危险大人物——你可以顺着误解硬着头皮冒充套取机密，也可以挑最致命的瞬间主动掀桌亮出真身份。",
                "verb": "根据不同对象维护或故意露馅你的假身份人设，用错位威慑换取关键筹码",
                "cost": "撒一个谎就得用三个更夸张的谎去圆，穿帮前必须决定何时反手掀桌",
                "hook": "自带极强戏剧冲突与喜剧/悬疑双张力，每句台词都一语双关",
            },
            "ANG-10": {
                "title": "流言骨牌布子",
                "role": "flavor_plugin",
                "pitch": "每回合只做一件极轻的小动作——放一句风声或送错一封信，静看次日众人立场像多米诺骨牌一样连锁倾倒、不战而替你扫清障碍。",
                "verb": "向关键节点投放线索或微扰动，预判并串联多角色次日的连锁站队反应",
                "cost": "链式反应一旦失控会反向烧到你自己头上，必须提前预留阻断暗手",
                "hook": "轻操作撬动大格局，提前三步布子一朝引爆的策略成就感极强",
            },
            "WILD-01": {
                "title": "会撒谎的仪器",
                "role": "rule_mutator",
                "pitch": "你最依赖的核心探测工具（罗盘、测谎仪或旧账本）本身有私心、会随局势对你撒谎——你既要靠它干活，又得时刻反推它哪句话在骗你。",
                "verb": "交叉比对不可靠核心工具的读数与环境蛛丝马迹，反推工具何时在说谎",
                "cost": "盲信工具会被它亲手送进陷阱，完全弃用又失去最关键的探测手段",
                "hook": "把 UI 和工具本身变成有性格的博弈对手，玩家一秒就能记住这款游戏",
            },
            "WILD-02": {
                "title": "敌手的笨拙善意",
                "role": "flavor_plugin",
                "pitch": "把一路追杀或刁难你的最大反派暗中改写成「用极端方式保护你」——他每次逼迫都在替你挡开更恐怖的真相，你敢赌一次信任他吗？",
                "verb": "从对手充满敌意的压迫招式中逆向解读隐藏提醒，决定对抗还是顺势配合",
                "cost": "误把真杀意当提醒会当场翻车，一味反抗又会亲手撞进幕后大坑",
                "hook": "彻底反套路的角色关系反转，极容易在独立游戏圈引发自来水讨论",
            },
            "WILD-03": {
                "title": "故意输掉换筹码",
                "role": "rule_mutator",
                "pitch": "「赢」在这里不一定最好——你可以故意卖破绽吃瘪、主动认输让对手放松警惕，把这次失败打包成高倍率反杀底牌留到下一局掀翻全场。",
                "verb": "在常规对局中主动卖血或故意失手，换取对手松懈状态与高倍率反制底牌",
                "cost": "卖过头直接血线见底真输掉，必须把控好「假装崩溃」的精准刀口",
                "hook": "颠覆传统只求赢的直觉，绝境卖绽再一击翻盘的爽感令人上瘾",
            },
            "WILD-04": {
                "title": "沉默也是大招",
                "role": "rule_mutator",
                "pitch": "加入一个违背操作惯性的神技：高压节点主动「静默、空过、不点击」，用留白逼沉不住气的对手自己先开口露破绽，但碰上实锤会双倍暴毙。",
                "verb": "在高压倒计时或盘问节点选择主动空过与沉默，等待对手露出心理空档",
                "cost": "碰上铁石心肠或实锤攻势时沉默会吃双倍重击，纯靠读节奏硬赌",
                "hook": "「不操作」成为最高风险高回报的招式，极简克制又让人印象深刻",
            },
        }

        item = brainstorm_bank.get(angle_id)
        if item:
            suffix = f"·变式{reroll}" if reroll > 0 else ""
            return {
                "title": f"{item['title']}{suffix}",
                "pitch": item["pitch"],
                "card_role_hint": item["role"],
                "core_verb": item["verb"],
                "tension_tradeoff": item["cost"],
                "angle_hook": item["hook"],
            }

        return {
            "title": f"{angle_name[:6]}",
            "pitch": f"从「{angle_name}」切入「{topic}」，把原本单线的体验改造成每步都带取舍张力的可玩循环，在关键节点以小博大破局。",
            "card_role_hint": "rule_mutator" if is_wild else "main",
            "core_verb": f"以「{angle_name}」切入「{topic}」，围绕核心动作制造即时局势变动",
            "tension_tradeoff": "贪求高回报会不可逆推高风险，保守则错失唯一破局窗口",
            "angle_hook": f"用「{angle_name}」打破常规品类套路",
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
                    pairs.append(
                        {
                            "pair": [a["card_id"], b["card_id"]],
                            "verdict": "COMPATIBLE",
                            "reason": f"「{a['title']}」与「{b['title']}」共享同一核心博弈节奏与情绪气味，天然互补。",
                            "adaptation_constraint": None,
                        }
                    )
        return {"pair_results": pairs}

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
                "ten_sec_store_pitch": f"在「{topic}」的世界里，每一轮看似稳妥的操作都暗藏代价，你敢在危机满溢前亮底牌吗？",
                "core_experience_promise": "高密度抉择张力与克制风格化美学统一，拒绝冗长注水与重资产堆料。",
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

    # ---- Step 2E：四方只验 Diff ----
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
                        "[SYS-001-AC1] 给定初始态 0，连续输入误饮 + 2次隐瞒后 ST_WATER_CURSE_STAGE 精确等于 3。",
                        "[SYS-001-AC2] 同帧并发 EVT_BREAK_CURSE 与 EVT_DEBATE_EXPOSED 时，最终状态为 0 且不进入暴露结局。",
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
                            "[ART-001-AC1] 四档视觉差异在 1280x720 缩略尺度下 1 秒内肉眼可区分，且仅用规定石青/焦墨色板。",
                            "[ART-001-AC2] 不遮挡核心对话字幕区与呈证交互热区。",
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
                            "[AUD-001-AC1] EVT_DRINK_RIVER_WATER 与 EVT_BREAK_CURSE 触发反馈情绪反差鲜明，峰值不削波。"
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
                        "[SYS-002-AC1] 呈递实证使疑心值低于 0 时精确钳位为 0；达到或超过 100 时当帧触发 EVT_DEBATE_EXPOSED。",
                        "[SYS-002-AC2] 存读档还原任意一日质询现场时，ST_COURT_SUSPICION 与已呈递证物集合 100% 一致。",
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
                    "acceptance_criteria": [f"[ART-{idx_num}-AC1] 1280x720 下 1 秒内可辨识状态档位变化且不遮挡交互区。"],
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
                    "acceptance_criteria": [f"[AUD-{idx_num}-AC1] 触发反馈鲜明、峰值不削波且延迟 <=80ms。"],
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
                    f"[{sys_id}-AC1] 连续边界输入下 {st_id} 精确钳位且零溢出。",
                    f"[{sys_id}-AC2] 存读档恢复任意回合状态与事件历史 100% 一致。",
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
                            "[NAR-001-AC1] 所有台词均符合全局克制古雅语调，无任何禁用样张风格词汇。",
                            "[NAR-001-AC2] 覆盖 ST_WATER_CURSE_STAGE=1/2/3 与两个触发事件，无空文本分支。",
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
                                "[NAR-002-AC1] 三个疑心区间语气梯度清晰可辨，且国主台词始终保持借势试探立场，不与 CANON-CHAR-01 吃书。"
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
                                "[ART-002-AC1] 人物轮廓与背景明度差清晰，满足图底分离铁律；严格复用基础体块，不重画全身动态。"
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
                                "[AUD-002-AC1] 常态轨与紧绷轨同 BPM 可平滑淡入淡出，EVT_DEBATE_EXPOSED 触发时能在 150ms 内压低 BGM 突出惊堂警示。"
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
            "acceptance_criteria": [f"[{req_id}-AC1] 覆盖全部约定状态区间与触发事件，且与上栏全局风格锁一致。"],
        }
        if disc == "narrative":
            deliv["canon_refs"] = canon_ids
        if disc == "art":
            deliv["reuse_group"] = "CHAR_PORTRAIT_DIFF"
        return {"deliverable": deliv}

    # ---- Step 3D：四工种整表反向复述（understanding_echo） ----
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
                "summary": f"围绕「{topic}」搭建紧凑的回合博弈循环，每一步高收益操作都有直观的代价反馈，规则简单但值得反复琢磨。",
                "anti_examples": ["绝不做成无脑堆数值刷装备的系统。", "绝不做成规则冗长、前期要读满屏教程的复杂界面。"],
            },
            "narrative": {
                "summary": f"聚焦「{topic}」里人物之间克制而带钩子的对话试探，用具体事件推进悬念，避免空洞说教。",
                "anti_examples": ["绝不写成只点「下一步」的无交互纯电子小说。", "绝不塞入喧宾夺主的冗长世界观百科。"],
            },
            "art": {
                "summary": f"用轻量风格化 2D 画面突出「{topic}」的氛围与主次层次，靠表情差分和清晰视觉警示撑起表现力。",
                "anti_examples": ["绝不做重资产写实 3D 或过度花哨的光效堆砌。", "绝不为过场动画消耗过多美术制作量。"],
            },
            "audio": {
                "summary": f"以克制有留白的背景音衬托「{topic}」的情绪张力，在关键抉择和危机迫近时给出干脆利落的音效提示。",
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
            else "中段危机后追加一条「反派反向交易」隐藏分支（代价：+1 次要立绘差分与 1 条结局文本）。"
        )
        return {
            "issues": [],
            "auditor_notes": "前 5 分钟上手顺滑，核心玩法记忆点明确，程序、叙事、美术、音频四个部门的设计方向完全一致，且没有未填占位项或多余的代码细节。",
            "golden_sparks": [
                {
                    "source_tag": "Step 4 / SYS-002",
                    "text": spark_text,
                    "scope_cost": "+1 次要立绘差分 / +1 分支结局",
                }
            ],
        }
