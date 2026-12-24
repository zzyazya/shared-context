"""Fictional projects, never backed by Broker or local member state."""


MEMBERS = [
    ("林知夏", "系统策划", "负责探索节奏、地图引导与新手体验。"),
    ("陈屿", "客户端开发", "负责场景交互、建造工具和客户端性能。"),
    ("苏晴", "场景美术", "负责环境氛围、光照与场景材质。"),
    ("周远", "服务端开发", "负责房间同步、持久化与断线恢复。"),
    ("许言", "交互设计", "负责界面信息层级、图标与交互反馈。"),
    ("陆川", "测试工程师", "负责联机稳定性、设备兼容与版本回归。"),
    ("沈月", "动作设计", "负责伙伴动作、交互过渡与表情演出。"),
    ("顾辰", "制作人", "负责里程碑规划与跨模块协调。"),
]


def module(name, icon, owner, completed, tasks, *notes):
    return dict(name=name, icon=icon, owner=owner, completed=completed, tasks=tasks, notes=notes)


def knowledge(resource_type, title, author, text, availability=""):
    return ("docs", title, author, text, availability, resource_type)


def handbook_card(key, owner, resource_type, date, title, context, text, advice, boundary, *, inferred=False):
    return dict(id=f"h-{key}", kind="methods", owner=f"m{owner}", resource_type=resource_type,
                date=f"2026-12-{date:02d}", title=title, context=context, text=text,
                advice=advice, boundary=boundary, inferred=inferred)


TEAM_CARDS = [
    handbook_card("waypoint", 0, "user_lexicon_entry", 18, "「给玩家一个落点」是什么意思？", "关卡评审",
                  "林知夏说的落点，是玩家完成一个动作后，第一眼能看见、愿意走过去的下一个目标。",
                  "截取动作结束时的画面，请试玩者直接指出下一步想去哪。如果需要转动镜头寻找目标，先调整构图。",
                  "讨论跳跃距离时，先确认说的是角色实际着陆位置，还是视线引导。"),
    handbook_card("snap", 1, "user_judgment_lens", 18, "吸附手感和精度怎么取舍", "交互调优",
                  "陈屿先看玩家能否稳定选中想要的接口，再比较几何误差。出现来回跳选时优先稳住当前候选。",
                  "慢速划过两个相邻接口，记录第一次切换和反向切换的位置。两点重合时先拉开切换阈值，再调整半径。",
                  "批量放置需要严格对齐时，优先保证间距和坐标准确。"),
    handbook_card("feedback", 2, "user_collaboration_protocol", 17, "如何反馈环境光偏色", "美术走查",
                  "和苏晴讨论偏色时，先给同机位的对照图，再标出要保留的颜色和希望改变的区域。",
                  "附上游戏时间、曝光值和对照图，明确这轮只确认天空、地表还是角色肤色。",
                  "如果设备色彩模式不同，先对齐显示条件再讨论调色。"),
    handbook_card("guide", 0, "user_judgment_lens", 16, "什么时候需要加引导", "新手体验",
                  "林知夏把主动探索和迷路分开看。玩家能复述目标，即使绕路，也会先保留探索空间。",
                  "观察第一次折返，询问玩家想去哪。知道目标但找不到路就加强地标，连目标也说不出时再改任务提示。",
                  "倒计时或失败代价高的操作需要提前提示。", inferred=True),
    handbook_card("repro", 5, "user_collaboration_protocol", 15, "联机问题怎么交给测试复现", "缺陷复查",
                  "陆川习惯先对齐两端看到的第一处差异，再复查后续表现。反馈时附上主客双方的操作顺序。",
                  "先给最短步骤和两端版本，再标注分歧出现的时刻。仅一端有录像时，注明另一端哪些信息尚未确认。",
                  "单机也能复现时，直接提交单机路径即可。"),
    handbook_card("breath", 4, "user_lexicon_entry", 14, "界面里的「呼吸感」", "界面评审",
                  "许言说的呼吸感，通常指视线能在两组信息之间停顿，主操作能从次要内容中凸显出来。",
                  "把页面缩小到四分之一，检查能否一眼区分主操作和补充信息。先调整组间留白，再考虑组内间距。",
                  "涉及动效时，需要确认是否指动画的停顿时长。", inferred=True),
    handbook_card("scope", 0, "user_collaboration_protocol", 13, "玩法评审前先对齐一个问题", "方案评审",
                  "与林知夏评审原型时，先说明这次想验证的玩家行为，再演示最短的可玩路径。",
                  "开场用一句话说明预期行为，请评审先体验一遍。把反馈分成影响验证结果和后续打磨两组。",
                  "已进入验收阶段时，按确认过的验收项逐条复查。"),
    handbook_card("cut", 7, "user_judgment_lens", 12, "里程碑延期时先保留什么", "范围评估",
                  "顾辰先保留能让试玩者走完核心体验的工作，再根据联调成本安排表现优化。",
                  "画出从进入到达成目标的最短路径。逐项移除候选功能，记录会中断路径的第一步。",
                  "涉及存档兼容和数据恢复的工作需要单独评估风险。", inferred=True),
]


def playbook(title, owner, text, advice, boundary):
    return ("methods", title, owner, text, "", "user_method_playbook", advice, boundary)


ISLAND = [
    module("地图探索", "map", 0, 8, [
        "岛屿地形白盒", "起始区域解锁", "地图视野遮罩", "地标发现反馈", "探索记录存档",
        "传送点交互", "路线引导标记", "小地图缩放适配", "隐藏区域提示", "首次登岛回归",
    ],
        ("designs", "探索迷雾与地图解锁机制", 0, "玩家抵达观景台后点亮所属区域的地形，宝箱和采集点仍需靠近后发现。这样既能帮助辨认方向，也能留下探索空间。", "最初按行走轨迹逐格揭开迷雾。试玩中，玩家频繁折返清理零碎的暗区。"),
        knowledge("project_rule", "地图标记与图例规范", 4, "主线目的地使用菱形，观景台使用空心圆。相邻标记不足 24 像素时合并显示，缩放后按优先级逐一展开。"),
        ("designs", "首岛路线引导强度调整", 4, "第一座桥之后收起连续箭头，改用远处的风车作为参照。超过 30 秒没有移动时再提示打开地图。", "持续显示路线曾遮挡路边支线入口。"),
        knowledge("unknown", "新手探索测试记录", 5, "观察玩家离开码头后首次查看地图的位置，记录经过第一个岔路的耗时与折返次数。", "摘要"),
        playbook("用无提示试玩验证引导", 0, "先让试玩者口述目标，不解释按钮。记录第一处停顿和当时的视线方向，结束后再请对方复述路径。",
                 "能复述目标但反复走错时，优先调整场景地标。改完后换一位首次接触的玩家再试。", "已经走过这段路线的成员不适合验证初见体验。"),
    ),
    module("营地建造", "box", 1, 6, [
        "建造网格坐标", "基础地板拼接", "放置预览材质", "旋转与回收", "营地边界检查",
        "建造模式快捷栏", "建筑吸附手感调优", "多人放置冲突处理", "营地存档恢复", "跨端放置验证",
    ],
        knowledge("project_skill", "建筑组件接入检查", 1, "检查组件原点、连接点方向与接口类型，在 1 米网格验证直连、转角和连续旋转，列出接入异常。"),
        ("designs", "自由建造与网格吸附规则", 1, "默认优先吸附距离小于 0.3 米的同类接口。长按切换到自由放置，松开恢复自动吸附。", "只按物体中心吸附时，窄墙和地板的接缝会错位。"),
        knowledge("document", "营地交互状态对照表", 4, "可放置显示青色轮廓。地形不平时提示调整位置，材料不足时保留预览并展示缺失清单。"),
        knowledge("project_rule", "建造资源性能预算", 1, "普通家具使用单材质。超过 15 米切换远景模型，室内小物件按房间分组剔除。"),
        ("designs", "误拆建筑的恢复窗口", 0, "回收后保留一次撤销机会，下一次放置后清除。涉及其他成员正在使用的设施时禁止回收。", "二次确认打断了批量调整布局的流程。"),
        playbook("定位吸附点偏差", 1, "在空场景画出局部坐标轴和候选连接点。固定相机，依次旋转 90 度，分别检查位置、法线和父节点缩放。",
                 "仅旋转后偏移就排查局部坐标转换。每个角度都偏移就核对资源原点。", "运行时才出现抖动时还要检查同步时序。"),
    ),
    module("环境与天气", "sun", 2, 6, [
        "昼夜时间轴", "海岸日落色板", "天气切换曲线", "风向与草地联动", "雨天路面反射", "晨雾密度分区",
        "夜间可读性测试", "低配设备雨雾降级",
    ],
        ("designs", "昼夜光照过渡方案", 2, "日落前后分别设置两个过渡关键帧。天空先变暖，场景补光延后淡出，保留小路与角色轮廓。", "第一轮只在正午和午夜之间线性插值，黄昏时角色面部过暗。"),
        knowledge("document", "天气参数与美术基准", 2, "以海岸、林地、营地三个固定机位作为对照组。每个机位保存晴、雨、雾三种状态的标准截图。"),
        knowledge("document", "低配设备画质分级表", 5, "优先保留轮廓光和关键地标。低档关闭屏幕空间反射，雾效改为高度雾。", "离线"),
        playbook("固定机位对比环境色", 2, "锁定曝光、焦距和游戏时间，每次只修改一组光照参数。缩小截图检查亮度分区，再回到原图检查材质。",
                 "如果缩略图里的角色轮廓已经不清楚，先调整明暗对比，再做材质细化。", "动态曝光过渡需要另录连续画面。"),
    ),
    module("伙伴交互", "paw", 6, 4, [
        "伙伴待机动作", "靠近触发问候", "伙伴跟随路径", "互动表情面板", "伙伴跟随避障", "喂食动画衔接",
        "联机动作表现", "伙伴交互回归",
    ],
        ("designs", "伙伴跟随距离与避障策略", 6, "常态保持两到四米距离。玩家进入建造模式后，伙伴停在预览区外。长时间被地形卡住时在镜头外重定位。", "固定距离跟随使伙伴经常挡在建造预览前。"),
        knowledge("project_rule", "伙伴动作命名约定", 6, "按动作类别、姿态、阶段命名。循环动作单独导出起始和结束片段，交接时附带帧率与根运动设置。"),
        knowledge("unknown", "表情面板交互说明", 4, "轻点打开最近使用，长按展示完整轮盘。指针移回中心取消，松开后播放确认反馈。"),
        playbook("检查循环动画的接缝", 6, "连续播放三遍并叠加首尾帧轮廓。先看脚底是否滑动，再检查呼吸和尾部运动的速度变化。",
                 "轮廓重合仍有顿挫时，对比首尾前后两帧的位移增量，校正曲线切线。", "单次演出的动作应按实际衔接片段检查。"),
    ),
    module("多人协作", "users", 3, 3, [
        "房间创建与加入", "队伍成员列表", "共享地图标记", "营地协作权限", "断线重连状态恢复",
        "跨区邀请", "弱网压力测试", "联机试玩验收",
    ],
        ("designs", "多人营地权限与物品归属", 3, "访客默认只能参观，营地主人可授予建造权限。公共仓库独立授权，离队时回收临时访问权。", "共用单一访客开关时，参观者也能移动仓库物品。"),
        knowledge("project_skill", "断线重连状态核对", 3, "对比断网前后的队伍、背包和营地版本，定位丢失的增量记录与重复发放的物品。"),
        knowledge("project_workflow", "多人试玩回归流程", 5, "依次模拟房主离线、两人同时放置和访客权限变更。记录主客两端操作顺序，汇总回归结果。"),
        ("designs", "共享标记的过期时间", 0, "临时集合点两分钟后淡出，任务标记在队伍目标完成后移除。相同位置只保留最近一次标记。", "无限期保留标记会遮盖传送点。"),
        playbook("复现多人交互时序问题", 3, "在两个客户端同步录屏，用同一房间事件对齐起点。把本地预测、服务端确认和界面刷新分别标在时间线上。",
                 "找到首次分歧后只回放之前的三个事件，逐个移除操作，直到留下最短复现路径。", "缺少共同时间基准时，先补齐事件标记。"),
    ),
]

HARBOR = [
    module("航线规划", "map", 0, 3, ["航线节点", "码头连接", "航线编辑", "潮汐影响", "首航验证"],
        ("designs", "基于潮汐的航线选择", 0, "涨潮时开放浅滩捷径，退潮前在航线预览中提醒绕行。", "固定航线缺少时间上的选择。"),
        knowledge("project_rule", "港口地图绘制约定", 2, "地图按北向上绘制。以虚线标注临时航路，实线保留给常规航路。"),
        playbook("用纸面推演检查航路", 0, "将码头、补给和潮位分成三套卡片。随机抽取起点和潮位，检查是否始终存在一条可行航线。",
                 "发现死路后先固定起点，只替换潮位卡，比较哪些通道失效。", "纸面推演只能验证连通性，实际耗时需实机测试。"),
    ),
    module("灯塔信号", "sun", 2, 2, ["信号灯建模", "灯光节奏", "港口信号同步", "能见度验证"],
        knowledge("document", "灯塔信号样式", 2, "每座灯塔有独立的闪烁节奏。用明暗间隔区分信号，保留一致的暖白色。"),
        ("designs", "海雾中的引航提示", 1, "浓雾时降低远处背景对比度，并以方向音效辅助辨别码头位置。", "仅靠灯光引导无法覆盖侧向视野。"),
    ),
]


def make_project(key, name, milestone, dates, modules, member_ids, blockers, updates):
    members = [
        dict(id=f"m{index}", kind="members", title=MEMBERS[index][0],
             role=MEMBERS[index][1], text=MEMBERS[index][2], avatar=index)
        for index in member_ids
    ]
    items = []
    groups = []
    for position, group in enumerate(modules):
        group_id = f"g{position}"
        owner = f"m{group['owner']}"
        groups.append(dict(id=group_id, name=group["name"], icon=group["icon"], owner=owner))
        for index, title in enumerate(group["tasks"]):
            remaining = index - group["completed"]
            status = "已完成" if remaining < 0 else "待验证" if remaining == 0 and position % 2 == 0 else "进行中" if remaining < 2 else "待开始"
            reason = blockers.get(title, "")
            items.append(dict(id=f"w{position}-{index}", kind="work", title=title, owner=owner,
                              group=group_id, status="已阻塞" if reason else status, text=reason))
        for index, (kind, title, author, text, extra, *metadata) in enumerate(group["notes"]):
            note = dict(id=f"n{position}-{index}", kind=kind, title=title,
                        owner=f"m{author}", group=group_id, text=text, extra=extra)
            if kind == "docs":
                note["resource_type"] = metadata[0] if metadata else "unknown"
            elif kind == "methods":
                resource_type, advice, boundary = metadata
                note.update(resource_type=resource_type, context=group["name"], advice=advice,
                            boundary=boundary, inferred=False)
            items.append(note)
    for index, item in enumerate(items):
        item["date"] = f"2026-12-{1 + (index * 7 + index // 4) % 16:02d}"
    by_id = {item["id"]: item for item in items}
    for item_id, date, action in updates:
        by_id[item_id].update(date="2026-12-" + date, action=action)
    owners = {person["id"] for person in members}
    items.extend(card for card in TEAM_CARDS if card["owner"] in owners)
    return dict(id=key, name=name, milestone=milestone, dates=dates, groups=groups,
                members=members, items=sorted(items, key=lambda item: item["date"], reverse=True))


def feedback(key, sender, module, design, date, intent_type, title, problem, goal, next_action):
    return dict(id=f"feedback-{key}", revision=1, kind="feedback", owner=sender, group=module,
                design=design, date=f"2026-12-{date}", intent_type=intent_type, title=title,
                text=problem, goal=goal, next_action=next_action)


def demo_inbox():
    return {"viewer": "m0", "projects": {
        "island": [
            feedback("fog", "m4", "g0", "n0-0", "18 17:26", "experience_optimization", "开雾后保留当前追踪目标",
                     "观景台解锁区域时，地图自动居中，玩家很难找回刚才追踪的目标。",
                     "解锁动画结束后恢复原来的追踪状态。第一次解锁时仍然展示整片区域。",
                     "请确认首次和后续解锁的镜头行为，补充两种状态下的验收条件。"),
            feedback("camp", "m5", "g1", "n1-1", "18 15:38", "bug_diagnosis", "旋转墙体后吸附预览跳到对侧",
                     "墙体贴近两个相邻接口时，连续旋转两次，预览会跳到另一块地板。",
                     "旋转后仍优先选择当前地板上最近的有效接口。",
                     "请在双地板场景复查，确认同一接口与最近接口的优先顺序。"),
            feedback("waypoint", "m1", "g0", "n0-0", "18 14:10", "new_feature_design", "新增灯塔追踪与路线预览",
                     "解锁远方地标后，玩家需要反复打开地图确认目标方向。",
                     "在地图上选择灯塔后显示前往目标的虚线和方位，抵达时自动结束追踪。",
                     "请确认引导路径、目标切换规则和中途取消行为。"),
            feedback("mist", "m2", "g2", "n2-0", "17 18:30", "feasibility_validation", "验证低配设备的动态晨雾效果",
                     "晨雾移动时远处地标偶尔被完全遮住，目前缺少低配机的帧耗时对比。",
                     "验证能否在保留地标可见性的同时，将额外渲染耗时控制在 2 毫秒以内。",
                     "请在固定机位对照两种雾效，记录耗时和可见距离。"),
            feedback("companion", "m6", "g3", "n3-0", "17 16:21", "experience_optimization", "让伙伴提前避开建造区域",
                     "进入建造模式后伙伴还会继续跟随一小段，容易遮住放置预览。",
                     "进入建造模式时直接引导伙伴绕到预览区域外，保留正在播放的互动动作。",
                     "请评估避让触发时机，确认动作未结束时的处理方式。"),
            feedback("marker", "m3", "g4", "n4-3", "16 10:05", "bug_diagnosis", "重连后集合标记重新开始计时",
                     "断线前只剩十秒的集合标记，重连后又显示两分钟。",
                     "所有成员看到相同的过期时间，重连不会延长标记寿命。",
                     "请确认过期时间的计算基准，并补充跨区重连用例。"),
            feedback("local-env", "m1", "g0", "n0-0", "18 17:05", "general_intent", "协助核对本机联调配置并回传",
                     "当前分支已更新服务端联调端口，需要确认本地客户端配置是否同步。",
                     "帮忙检查本机配置中的联调端口和最近启动日志，确认无报错后把结果回传。",
                     "核对配置与日志并回传本阶段结论。"),
        ],
        "harbor": [
            feedback("tide", "m1", "g0", "n0-0", "18 16:05", "experience_optimization", "出港前提示捷径剩余开放时间",
                     "航线预览只显示浅滩是否开放，玩家出港后才发现赶不上潮汐窗口。",
                     "选中捷径时同时显示预计通过时间与距离退潮的剩余时间。",
                     "请确认何时提醒玩家改走外海航路，以及提示文案。"),
            feedback("light", "m5", "g1", "n1-1", "18 11:42", "bug_diagnosis", "大雾中相邻灯塔的提示音重叠",
                     "从两个灯塔之间驶过时，两处引航音效会同时触发，难以辨别方向。",
                     "优先播放当前航路的引航声，切换航线后同步切换提示。",
                     "请复查航道交界处的提示优先级，确认未选航线时的默认行为。"),
            feedback("favorite", "m2", "g0", "n0-0", "17 17:10", "new_feature_design", "收藏常用航线",
                     "往返同一港口的玩家每次出港都要重新选点。",
                     "允许保存常用的起终点组合，下次按最新潮位重新规划。",
                     "请确认保存上限和港口关闭时的提示。"),
            feedback("audio", "m1", "g1", "n1-1", "17 10:25", "feasibility_validation", "验证单声道设备的引航提示",
                     "单声道模式无法借助左右声道辨识方向。",
                     "比较节奏和音高两种提示方式能否帮助识别转向。",
                     "请准备两组试听片段，记录首次判断正确率。"),
            feedback("sync-check", "m2", "g0", "n0-0", "18 16:45", "general_intent", "同步最新资源表并确认本地构建",
                     "航线配置表刚提交了字段调整。",
                     "请在本地拉取最新配置并跑一次校验脚本，确认结果后同步回当前线程。",
                     "更新本地配置并回传校验结果。"),
        ],
    }}


def workspace():
    return {"mode": "demo", "projects": [
        make_project("island", "星屿计划", "M3 · 核心玩法联调", "12.01 – 12.31", ISLAND, range(8), {
            "多人放置冲突处理": "依赖服务端营地锁定接口。接口完成联调后，双端同时提交同一位置，验证仅保留一次放置结果。",
            "断线重连状态恢复": "测试反馈重连后会丢失队伍标记。等待房间快照补齐标记版本，再进行弱网回归。",
        }, [
            ("n0-0", "18 16:42", "更新了设计"),
            ("n1-0", "18 15:20", "发布了 Skill"),
            ("w2-5", "18 14:08", "完成了工作项"),
            ("n4-4", "18 11:32", "分享了方法"),
            ("n3-0", "18 10:15", "更新了设计"),
            ("n0-1", "17 18:20", "更新了规则"),
            ("w4-4", "17 16:34", "报告了阻塞"),
            ("n2-0", "17 14:48", "更新了设计"),
            ("n4-2", "17 10:30", "补充了流程"),
        ]),
        make_project("harbor", "雾港航线", "M1 · 玩法原型", "12.08 – 12.28", HARBOR, [0, 1, 2, 5],
                     {"港口信号同步": "等待港口时钟接口支持潮汐周期。"}, [
            ("n1-1", "18 14:10", "更新了设计"),
            ("n0-1", "18 12:00", "发布了规则"),
            ("w0-2", "17 16:18", "完成了工作项"),
            ("n0-2", "17 11:06", "分享了方法"),
        ]),
    ]}
