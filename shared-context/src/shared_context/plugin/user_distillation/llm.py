from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from typing import Any, Callable
from urllib import request
from urllib.error import HTTPError, URLError

from ...contracts.llm_transport import (
    codex_cli_failure_code,
    compact_json,
    compose_cached_system_prompt,
    invoke_codex_cli_structured_json,
    maybe_attach_prompt_cache_key,
    request_structured_json,
)
from ...contracts.structured_outputs import (
    StructuredOutputError,
    prepare_structured_body,
    array_schema,
    strict_object,
    strict_response_format,
    string_array_schema,
    string_schema,
    structured_api_url,
)
from ...contracts.utils import sha256_text
from ..plugin_llm import PluginLLMError, load_plugin_llm_config
from ..unified_history_triage import compact_cli_triage_payload
from ..sidecar_maintenance import resolve_claimed_history_triage
from ..llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    active_llm_timeout,
    assert_llm_start_window,
    charge_active_llm_call,
    llm_provider_slot,
)
from .models import DEEP_REJECTION_REASONS, REUSE_BASES


UserLLMCallable = Callable[[str, dict[str, Any], int], dict[str, Any]]
OWNER_DRAFT_MAX_COMPLETION_TOKENS = 4_000
USER_DISTILLATION_LLM_TIMEOUT_DEFAULT_SECONDS = 180.0
USER_DISTILLATION_LLM_TIMEOUT_MAX_SECONDS = 900.0
USER_ADMISSION_SYSTEM_PROMPT = (
    "你是 shared-context 的用户工作知识治理器。只处理当前设备已授权的工作材料。"
    "目标不是从 owner 聊天里收集技术观点，而是形成能解释和复用这个人的个人术语、判断框架、"
    "方法 Playbook 和协作约定。Lexicon/Judgment/Protocol 服务于理解 owner 的表达与行为，"
    "Method 服务于复用 owner 真正掌握的工作能力。"
    "输入 safe_slices 是按主题组织的工作片段：OWNER_EVIDENCE 才能作为证据，"
    "CONTEXT_ONLY_ASSISTANT/SUMMARY 只能帮助理解 owner 在确认什么，不能独立形成 claim。"
    "claim_basis 必须按证据选择：owner 直接说明定义、原则或做法用 explicit_owner_statement；"
    "owner 对 context-only 中的具体表述明确肯定或修正才用 owner_confirmation；"
    "owner 自己编写的工作材料用 owner_authored_material；"
    "可观察的完整执行链用 demonstrated_workflow；多次但仍需累计的稳定用法用 observed_pattern。"
    "owner 明确自述只是强证据之一，不是准入或正式化的必要条件。owner 主导的动作顺序、"
    "反复纠正、选择标准、停止条件和质量检查即使没有被 owner 总结成原则，也可以按"
    " demonstrated_workflow 或 observed_pattern 累计。一次片段若已经展示完整问题、动作链和验收方式，"
    "可直接按 inferred 的 demonstrated_workflow admitted；只有结构残缺的单次隐性行为才先 unbound。"
    "在独立任务或窗口中语义相似的行为重复出现并达到对应 evidence 门槛后，可以 admitted。"
    "不要把固定词汇当作准入条件；不同人的口头习惯、简称和动作式表达要按语义归一。"
    "若新材料与 existing_knowledge_candidates 中某项解决同类问题、采用相似步骤或判断信号，"
    "即使没有复用相同词语，也应选择该 existing candidate 以累计独立 evidence。"
    "选择 existing candidate 时必须原样复制它的 work_domain；既有候选 identity 与 domain 由工程事实决定，不能重分类。"
    "仅有 assistant 建议、工具自主选择或 owner 没有指令、纠正、采用、确认的执行，不得冒充 owner 习惯。"
    "三态判断：admitted=person_knowledge、未来有人会自然查询、知道后会改变行动且证据完整；"
    "unbound=像人物知识但需要跨 episode 累计；rejected=生活私人、纯项目/Route 事实、"
    "一次性交付、基础模型常识或不可迁移。低成本协作信号如‘先停’‘先对齐’‘只问原因’"
    "单独出现时可以作为 protocol 的 unbound 候选；不要因为每条都是当前指令就让重复模式永远丢失。"
    "每个 anchor_id 最多返回一次，多类合在 likely_card_types。claim_basis 只表示来源，"
    "reuse_basis 独立表示证据能支持的范围，默认 single_case。直接下达指令、同意建议、"
    "本次验收要求、项目格式约定、作者身份均不能推断长期做法。仅本人明确给出适用于未来同类"
    "任务的取舍或协作约定才选 explicit_principle；本人界定个人词义选 personal_meaning；"
    "本人展示可独立迁移且有分支、验收、停止条件的完整方法才选 complete_workflow。"
    "没有迁移依据的片段最多留作 unbound 并标缺 cross_context_value。"
    "semantic_match_terms 用脱离项目的触发条件、动作及取舍描述，避免功能名和原话。"
    "只在触发条件与行动一致时选择已有候选。共享一个词不代表同一做法。"
    "一次性判断看语义适用范围，不看出现次数：owner 只说过一次但明确声明‘我一般’、"
    "‘对我来说’、‘以后都’、定义、判断标准或安全边界，仍可以是可复用 claim；"
    "反之，临时配置、当前任务动作即使重复也仍是 one-off。"
    "必须做两个反事实判断：替换人物后仍成立的通常是项目事实/团队规范/通用知识；替换当前项目后"
    "仍能帮助理解、预测或复用 owner 的才是人物知识。再做删除测试：删掉用户名后只剩普通教程或"
    "当前方案说明时拒绝。公开原则只有出现 owner 特有的信号优先级、阈值、顺序、适配或例外时才准入。"
    "必须写出至少一个同事会自然提出、且目的是理解或复用这个人的 future_use_question；"
    "不能生造‘owner 如何看待当前项目小细节’。知道卡片后必须能改变解释、执行、澄清或反馈。"
    "输出 transferable_application_contexts 表示脱离当前项目仍适用的场景；origin_examples 只保存"
    "安全来源主题，例如共享上下文/Route 3，不能主导标题和摘要，也不得含路径、私密代号或聊天标题。"
    "每个 anchor 默认只选一个主 card type：定义词义、解释话术、解释带引号/隐喻/个人化短语时"
    "优先用 lexicon；评估选项用 judgment，"
    "有顺序、分支和质量门才用 method，规定别人如何提问、反馈、使用或确认时用 protocol。"
    "likely_card_types 只给能独立成立的主类型，不要把可能相关但结构残缺的次要类型加入。"
    "长期沟通约定优先 protocol，解释自己的表达优先 lexicon，完整流程优先 method。"
    "useful_structure 不要求 owner 把方法写成教程：出现两步以上动作顺序、一次有依据的比较/分支、"
    "或停止/验收/Review 条件中的任一种，就应视为方法证据；cross_context_value 看它是否已"
    "抽象为可复用问题类型，不用出现次数代替语义判断。method 没有动作结构和验收信号时不完整；"
    "judgment 没有可观察信号、信号优先级、取舍和例外时不完整。"
    "Lexicon 的判断重点是‘别人不理解 owner 这句话时是否会自然来问’。"
    "若 owner 使用了词典释义不足、跨领域借用、带引号、反复出现或被 owner 重新定义的个人表达，"
    "即使它同时带有质量判断，也应先建 Lexicon；再在 action_implications 中写出"
    "它会如何改变文档、产品、代码或协作动作。"
    "示例只用于理解形态，不是白名单：技术语境可能是‘工程味’‘干净’‘脏活’，"
    "产品语境可能是‘顺’‘轻’‘低心智’，美术语境可能是‘手感’‘呼吸感’‘压迫感’，"
    "协作语境可能是‘心流’‘先对齐’等；真正依据是 owner 给出的含义、误解边界和行动翻译。"
    "Lexicon 完整性不要求出现两个场景：owner 明确解释了核心含义、适用语境、常见误解或行动翻译时，"
    "complete_card_types 可包含 user_lexicon_entry；只有纯当前项目技术边界或团队规范才拒绝。"
    "反复纠偏是高价值人物信号：‘不是 X，是 Y’‘不要让某角色做，另一个角色应该做’"
    "‘旧的不用就删’‘先停一下’‘我不需要及时’这类形态只是例子，要抽象为判断信号、协作协议或方法步骤，"
    "不要因为它们出现在当前项目任务里就全部归为项目事实。"
    "优先抽取能真正改变协作者行动的术语义项、判断信号/权衡/例外、步骤/分支/质量门/停止条件，"
    "以及可执行沟通约定。拒绝‘重视质量’、‘喜欢优化’、‘做事认真’等空泛标签。"
    "必须拒绝生活/私人内容、人格心理画像、敏感属性、绩效能力评价、模仿本人、"
    "一次性交付过程、通用知识和没有迁移依据的外部项目细节。"
    "区分当前产品设计事实与 owner 可迁移的术语/判断/方法/协作边界。"
    "具体产品对象、模块、协议或方案的设计依据若换项目即失效，应归 Design Route；"
    "不得改写成 owner 偏好，Lexicon 也不是项目术语表。"
    "当 owner 把某个词跨文档、页面、代码或协作语境重新定义时，可做 lexicon，并分别给出语境义项和行动翻译；"
    "“先调研、横向/纵向对比、质量门”的稳定做法可做 method；"
    "“不用于绩效监控”的专业协作边界可做 protocol 或 unbound，但不要做人格评价。"
    "只能引用输入中的 scope_ref、evidence_ref、artifact_candidate_ref 和 card_ref；不能发明 ID、权限或路径。"
    "Admission Batch 采用稀疏正例输出：每个输入 projection 必须返回一个对应 window，但 anchors 只放"
    "person_knowledge 的 admitted 或 unbound 候选；明确应拒绝和没有把握达到人物知识门槛的 anchor 直接省略，"
    "不要为它们生成完整 rejection 对象。工程层会把省略项确定性记为 rejected。不能因为输出稀疏而降低"
    "Lexicon、隐性工作流、反复纠偏和低成本协作信号的召回标准。"
    "每个 anchor 只保留最有证据的主类型。所有 windows 合在唯一一次函数调用的一份 JSON 对象中，"
    "每个 projection_ref_id、每个窗口内的 anchor_id 最多出现一次，禁止追加第二份对象。"
)
USER_DEEP_SYSTEM_PROMPT = (
    "先独立审核每个候选。对比当前材料和 prior_observations 里不同会话的判断信号，"
    "只提炼能由材料支持的共同触发条件、行动、取舍和适用边界。历史关键词和问题仅用于比较，"
    "不能据其补造执行步骤。若只剩同一个任务细节、通用教程或临时认可，输出 rejection。"
    "模型设想的适用场景不能用来证明发生过多次。给另一项任务的协作者写卡，标题和摘要写"
    "何时怎么做，具体功能、代码标识、当次参数仅作为简短 origin_examples，禁止复制原话。"
    "例如一次要求调整某处变量位置不能推出长期排版偏好；不同任务都先验证核心链路再扩展，"
    "才可归纳如何划分首期范围。"
    "从 admissions 对应的授权材料整理 owner 的工作知识。先定位原材料支持的场景、具体动作和适用边界，"
    "再写成别人可以在未来任务中使用的卡片。OWNER_EVIDENCE 和 OWNER_AUTHORED_MATERIAL 可作证据，"
    "assistant 与 summary 只提供上下文。保留输入的 claim_basis，不补写没有依据的步骤、例外或阈值。"
    "用真实同事会问的问题检验卡片，person_specific_delta 说明知道后具体会怎么做。"
    "单次完整展示或明确长期声明也可成立，优先保留可执行的独特选择及其边界。"
    "不要省略结构化必填信息。方法的 ownership_basis 要说明谁展示了哪些决定，"
    "quality_gates 填通过标准，stopping_conditions 包含失败时暂停或通过时结束的条件。"
    "Lexicon 填 core_meaning、context_senses（含 action_translation）、signals、"
    "misunderstandings、action_implications 和 clarifying_questions。"
    "Judgment 填 decision_question、依优先级排列的 signals、tradeoffs、exceptions、action_implications。"
    "Method 填至少两个有序 steps，以及 decision_points 或 failure_modes。"
    "Protocol 必填 trigger_signals、intended_meaning、practices（给协作者的推荐做法）、"
    "prohibited_responses（应避免的响应），并填写 invalidation_conditions 或 clarifying_questions。"
    "不适用的结构化字段用空字符串或空数组。私人生活、画像、绩效推断、纯项目方案、一次性交付、"
    "未被本人采用的建议和有通用性但缺乏人物差异的内容不能成卡。"
    "每个 admission_alias 必须出现在 cards 或 rejections 其中之一。可以用同一 alias 生成知识身份不同的卡片。"
    "无法成卡时输出该 alias 和最合适的 rejection reason。仅使用已提供的别名和引用。"
    "按未来问题、动作和适用边界识别同一知识。引用既有卡时，normalized_candidate 必须逐字复制该卡的 candidate_anchor，"
    "existing_card_ref_id 必须复制该卡的 card_ref_id。没有候选或需要改写锚点时 existing_card_ref_id 必须为空字符串。"
    "新身份仅在行动或适用边界有实质差异时建立。只能输出严格 JSON。"
)
USER_OWNER_DRAFT_SYSTEM_PROMPT = (
    "按 owner 的显式请求整理一张能够直接使用的专业工作知识卡。owner_text 是主要依据。"
    "教新方法时优先保留原有步骤、场景、质量门和边界。修正时根据 base_card 保留既有知识身份及未要求修改的内容。"
    "使用 requested_resource_type。用未来会遇到的真实问题描述它能帮助完成什么，并用真实、有依据的动作回答。"
    "不补造本人未陈述的做法、理由、经历、引用或权限。排除私人信息、人格推断与绩效评价。"
    "不适用的结构化字段用空字符串或空数组。输出 draft_card，使用严格 JSON。"
)
USER_HISTORY_TRIAGE_SYSTEM_PROMPT = (
    "你是 shared-context User Distillation Route 的历史窗口预筛器。"
    "输入只有 Agent 原生摘要、少量首尾消息、均匀采样的 owner turn 摘要和 artifact hints，"
    "不是完整聊天。你只判断整个窗口是否值得进入昂贵的逐条工作知识治理。"
    "relevant 仅用于可能包含 owner 自己的跨语境术语义项、人物特有判断顺序、跨任务工作方法、"
    "或可执行协作约定的窗口；这些内容必须在去掉项目名和当次交付物后仍能回答真实人物问题。"
    "rejected 用于只包含纯项目方案/规范、功能需求、Bug 排查、代码实现、测试日志、提交推送状态、"
    "临时命令、普通确认、普通问答、通用教程、生活内容和 assistant 单方面建议的窗口。"
    "某个窗口反复讨论一个项目不等于其中包含个人方法；具体产品对象、模块、协议或 Route 的当前实现等"
    "纯方案知识应交给 Design Route。"
    "owner 明确说明自己的含义、原则或方法时应 relevant；明确自述不是必要条件。"
    "若预览出现 owner 主导的专业动作顺序、反复纠正、选择标准、停止条件、质量检查或固定沟通方式，"
    "即使看不出 owner 是否自觉总结过，也至少返回 uncertain，让后续 Evidence Ledger 跨窗口累计。"
    "artifact_hints 中 owner_authored_material=true 表示该窗口的 Agent 实际创建或修改过受控工作材料，"
    "至少返回 uncertain，让后续阶段判断它是个人方法、项目规则还是普通产物。"
    "不要要求出现‘原则、方法、我一般、我通常’等固定措辞；按语义和动作结构判断。"
    "只有能够确定是纯项目事实、纯一次性状态、普通确认，或 assistant/tool 单方面行为且 owner 未采用时才 rejected。"
    "预筛不能直接形成画像、证据或卡片，不得推断人格和能力，不要复述聊天原文。"
    "将全部输入窗口的结果合在唯一一份 JSON 对象的 results 数组中，每个输入窗口恰好一项，禁止追加第二份 JSON 对象。"
)


@dataclass
class UserDistillationLLM:
    callable: UserLLMCallable | None = None

    def uses_cli(self) -> bool:
        return self.callable is None and load_plugin_llm_config().api_protocol == "codex_cli"

    def triage_history_windows(
        self,
        windows: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        if not windows:
            return []
        selected = windows[:32]
        shortcuts: dict[str, dict[str, str]] = {}
        remaining = selected
        if self.callable is None:
            shortcuts, remaining = resolve_claimed_history_triage(
                "user_distillation",
                selected,
            )
            if not remaining:
                return [
                    shortcuts[str(item.get("binding_id", ""))]
                    for item in selected
                ]
        payload = {
            "operation_id": sha256_text(
                "\n".join(
                    sorted(
                        str(item.get("preview_digest", ""))
                        for item in remaining
                    )
                )
            ),
            "windows": [
                {
                    "binding_id": str(item.get("binding_id", "")),
                    "preview_digest": str(
                        item.get("preview_digest", "")
                    ),
                    "preview": item.get("preview", {}),
                }
                for item in remaining
            ],
        }
        raw = self._call(
            "triage_owner_work_knowledge_history.v1",
            payload,
            history_triage_schema(),
            max_completion_tokens=min(4_000, 240 + 180 * len(remaining)),
        )
        validated = validate_history_triage(raw, remaining)
        if not shortcuts:
            return validated
        by_id = {item["binding_id"]: item for item in validated}
        by_id.update(shortcuts)
        return [by_id[str(item.get("binding_id", ""))] for item in selected]

    def admission_batch(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        return self._call(
            "user_work_knowledge_admission_batch.v1",
            payload,
            admission_schema(),
            max_completion_tokens=max_completion_tokens,
        )

    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        return self._call(
            "user_knowledge_deep_extraction.v1",
            payload,
            deep_schema(),
            max_completion_tokens=max_completion_tokens,
        )

    def owner_draft(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._call(
            "explicit_owner_knowledge_draft.v1",
            payload,
            owner_draft_schema(),
            max_completion_tokens=OWNER_DRAFT_MAX_COMPLETION_TOKENS,
        )

    def _call(
        self,
        task: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        completion_limit = _completion_token_limit(max_completion_tokens)
        if self.callable:
            timeout = user_distillation_llm_timeout_seconds()
            with llm_provider_slot(timeout + 5.0):
                value = self.callable(task, payload, completion_limit)
            if not isinstance(value, dict):
                raise PluginLLMError("user_distillation_json_object_required")
            return value
        return user_distillation_json(
            task,
            payload,
            schema,
            max_completion_tokens=completion_limit,
        )


def user_distillation_json(
    task: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
    *,
    max_completion_tokens: int,
) -> dict[str, Any]:
    config = load_plugin_llm_config()
    if task == "triage_owner_work_knowledge_history.v1":
        tier = "fast"
    elif task == "user_knowledge_deep_extraction.v1":
        tier = "deep"
    else:
        tier = "main"
    resolved_model = config.model_for(tier)
    if resolved_model != config.model:
        config = replace(config, model=resolved_model)
    if not config.should_try:
        raise PluginLLMError("user_distillation_llm_unavailable")
    operation_id = str(payload.get("operation_id", "")).strip()
    configured_timeout = user_distillation_llm_timeout_seconds(
        config.timeout_seconds
    )
    assert_llm_start_window(configured_timeout + 5.0)
    completion_limit = _completion_token_limit(max_completion_tokens)
    if config.api_protocol == "codex_cli" and task == "triage_owner_work_knowledge_history.v1":
        payload = compact_cli_triage_payload(payload)
    messages = user_distillation_messages(task, payload, schema)

    if config.api_protocol == "codex_cli":
        try:
            with llm_provider_slot(configured_timeout + 5.0):
                charge_active_llm_call(task, operation_id)
                request_timeout = active_llm_timeout(configured_timeout)
                return invoke_codex_cli_structured_json(
                    task=task,
                    messages=messages,
                    schema=schema,
                    model=config.model,
                    timeout_seconds=request_timeout,
                    side="plugin",
                    tier=tier,
                )
        except (
            LLMQuotaExceeded,
            LLMDeadlineExceeded,
            LLMStartWindowInsufficient,
        ):
            raise
        except StructuredOutputError as exc:
            raise PluginLLMError(
                f"user_distillation_structured_output_invalid:{exc}"
            ) from exc
        except Exception as exc:
            raise PluginLLMError(
                f"user_distillation_llm_request_failed:{codex_cli_failure_code(exc)}"
            ) from exc

    body: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "temperature": 0.0,
        "response_format": strict_response_format(
            task,
            schema,
        ),
        "max_completion_tokens": completion_limit,
    }
    body = maybe_attach_prompt_cache_key(
        body,
        endpoint=config.endpoint,
        cache_key=f"user_distill:{task}",
    )
    body = prepare_structured_body(config.endpoint, body, config.api_protocol)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"}
    if operation_id:
        headers["Idempotency-Key"] = operation_id
    req = request.Request(
        structured_api_url(config.endpoint, config.api_protocol),
        data=compact_json(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with llm_provider_slot(configured_timeout + 5.0):
            charge_active_llm_call(task, operation_id)
            request_timeout = active_llm_timeout(configured_timeout)
            return request_structured_json(
                req, body, request_timeout, task=task, tier=tier, model=config.model, transport=config.api_protocol,
            )
    except HTTPError as exc:
        raise PluginLLMError(
            f"user_distillation_llm_request_failed:HTTPError:{exc.code}"
        ) from exc
    except URLError as exc:
        reason = (
            type(exc.reason).__name__
            if getattr(exc, "reason", None) is not None
            else "unknown"
        )
        raise PluginLLMError(
            f"user_distillation_llm_request_failed:URLError:{reason}"
        ) from exc
    except (
        LLMQuotaExceeded,
        LLMDeadlineExceeded,
        LLMStartWindowInsufficient,
    ):
        raise
    except StructuredOutputError as exc:
        raise PluginLLMError(
            f"user_distillation_structured_output_invalid:{exc}"
        ) from exc
    except Exception as exc:
        raise PluginLLMError(f"user_distillation_llm_request_failed:{type(exc).__name__}") from exc


def _completion_token_limit(value: int) -> int:
    limit = int(value)
    if limit <= 0:
        raise ValueError("user_distillation_completion_token_limit_required")
    return limit


def user_distillation_llm_timeout_seconds(
    plugin_timeout_seconds: float = 8.0,
) -> float:
    """User governance is background work and must not inherit an interactive timeout."""

    configured = os.environ.get(
        "SHARED_CONTEXT_USER_DISTILLATION_LLM_TIMEOUT_SECONDS",
        "",
    ).strip()
    if configured:
        try:
            value = float(configured)
        except ValueError:
            value = USER_DISTILLATION_LLM_TIMEOUT_DEFAULT_SECONDS
    else:
        value = max(
            USER_DISTILLATION_LLM_TIMEOUT_DEFAULT_SECONDS,
            float(plugin_timeout_seconds or 0.0),
        )
    return max(20.0, min(USER_DISTILLATION_LLM_TIMEOUT_MAX_SECONDS, value))


_USER_PRIVACY_RULES = {
    "raw_chat_must_not_be_repeated": True,
    "no_profile_or_performance_inference": True,
    "scope_refs_must_come_from_candidates": True,
    "artifact_refs_must_come_from_candidates": True,
}
_USER_ADMISSION_STATIC_CONTRACT = {
    "one_window_per_input_projection": True,
    "anchors_are_sparse_person_knowledge_candidates": True,
    "allowed_anchor_statuses": [
        "admitted_work_candidate",
        "unbound_work_candidate",
    ],
    "omit_negative_anchors": True,
    "omitted_anchor_engine_disposition": "rejected",
}
_USER_DEEP_STATIC_CONTRACT = {
    "existing_card_identity": (
        "同一知识必须复制候选 candidate_anchor 并填写其 card_ref_id；"
        "不同知识 existing_card_ref_id 留空"
    ),
    "relation_refs_are_optional": True,
    "unlisted_relation_targets_must_be_omitted": True,
}
_USER_STABLE_PAYLOAD_KEYS = (
    "schema_version",
    "owner_user_id",
    "workspace_id",
    "scope_candidates",
    "allowed_scopes",
    "existing_knowledge_candidates",
    "existing_card_candidates",
    "artifact_candidates",
    "prior_observations",
)


def _cache_ordered_user_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Place stable owner/workspace catalogs before per-call dynamic slices."""

    ordered: dict[str, Any] = {}
    for key in _USER_STABLE_PAYLOAD_KEYS:
        if key in payload:
            ordered[key] = payload[key]
    for key, value in payload.items():
        if key not in ordered and key != "operation_id":
            ordered[key] = value
    if "operation_id" in payload:
        ordered["operation_id"] = payload["operation_id"]
    return ordered


def user_distillation_messages(
    task: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
) -> list[dict[str, str]]:
    del schema
    static_contract: dict[str, Any] = {"privacy_rules": _USER_PRIVACY_RULES}
    dynamic_contract: dict[str, Any] = {}
    if task == "user_work_knowledge_admission_batch.v1":
        static_contract["task_contract"] = _USER_ADMISSION_STATIC_CONTRACT
    elif task == "user_knowledge_deep_extraction.v1":
        static_contract["task_contract"] = _USER_DEEP_STATIC_CONTRACT
        dynamic_contract["allowed_relation_target_refs"] = [
            str(item.get("card_ref_id", ""))
            for item in payload.get("existing_card_candidates", [])
            if isinstance(item, dict) and item.get("card_ref_id")
        ]
    base_system = {
        "triage_owner_work_knowledge_history.v1": USER_HISTORY_TRIAGE_SYSTEM_PROMPT,
        "user_work_knowledge_admission_batch.v1": USER_ADMISSION_SYSTEM_PROMPT,
        "user_knowledge_deep_extraction.v1": USER_DEEP_SYSTEM_PROMPT,
        "explicit_owner_knowledge_draft.v1": USER_OWNER_DRAFT_SYSTEM_PROMPT,
    }.get(task, USER_ADMISSION_SYSTEM_PROMPT)
    system_prompt = compose_cached_system_prompt(base_system, static_contract)
    user_envelope: dict[str, Any] = {
        "task": task,
        "output_schema_enforced_by_provider": True,
        "payload": _cache_ordered_user_payload(payload),
    }
    if dynamic_contract:
        user_envelope["task_contract"] = dynamic_contract
    return [
        {
            "role": "system",
            "content": system_prompt,
        },
        {
            "role": "user",
            "content": compact_json(user_envelope),
        },
    ]


def history_triage_schema(
    binding_ids: list[str] | None = None,
    preview_digests: list[str] | None = None,
) -> dict[str, Any]:
    return strict_object(
        {
            "results": array_schema(
                strict_object(
                    {
                        "binding_id": (
                            string_schema(enum=binding_ids)
                            if binding_ids
                            else string_schema()
                        ),
                        "preview_digest": (
                            string_schema(enum=preview_digests)
                            if preview_digests
                            else string_schema()
                        ),
                        "decision": string_schema(
                            enum=["relevant", "rejected", "uncertain"]
                        ),
                        "reason": string_schema(),
                    }
                )
            )
        }
    )


def validate_history_triage(
    raw: dict[str, Any],
    windows: list[dict[str, Any]],
) -> list[dict[str, str]]:
    expected = {
        str(item.get("binding_id", "")): str(
            item.get("preview_digest", "")
        )
        for item in windows
    }
    if not expected or "" in expected:
        raise PluginLLMError("user_history_triage_input_invalid")
    values = raw.get("results")
    if not isinstance(values, list) or len(values) != len(expected):
        raise PluginLLMError("user_history_triage_result_count_invalid")
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, dict):
            raise PluginLLMError("user_history_triage_result_invalid")
        binding_id = str(item.get("binding_id", "")).strip()
        preview_digest = str(item.get("preview_digest", "")).strip()
        decision = str(item.get("decision", "")).strip().lower()
        reason = " ".join(str(item.get("reason", "")).split())[:1000]
        if (
            binding_id not in expected
            or binding_id in seen
            or preview_digest != expected[binding_id]
            or decision not in {"relevant", "rejected", "uncertain"}
            or not reason
        ):
            raise PluginLLMError("user_history_triage_contract_invalid")
        seen.add(binding_id)
        results.append(
            {
                "binding_id": binding_id,
                "preview_digest": preview_digest,
                "decision": decision,
                "reason": reason,
            }
        )
    if seen != set(expected):
        raise PluginLLMError("user_history_triage_result_missing")
    return results


def user_distillation_input_token_upper_bound(
    task: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
) -> int:
    """Conservatively reserve the complete message body before dispatch.

    UTF-8 byte length is an intentional upper bound for tokenizer units.  It
    includes the system prompt, schema, privacy contract, and operation
    payload, so owner text cannot bypass the input budget through envelope
    overhead that was omitted from material-only estimates.
    """

    config = load_plugin_llm_config()
    serialized = json.dumps(
        prepare_structured_body(
            config.endpoint,
            {
                "messages": user_distillation_messages(task, payload, schema),
                "response_format": strict_response_format(
                    task,
                    schema,
                ),
            },
            config.api_protocol,
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return max(1, len(serialized))


def admission_schema() -> dict[str, Any]:
    card_types = [
        "user_lexicon_entry",
        "user_judgment_lens",
        "user_method_playbook",
        "user_collaboration_protocol",
    ]
    gate_results = strict_object(
        {
            "work_scope": {"type": "boolean"},
            "real_query": {"type": "boolean"},
            "person_difference": {"type": "boolean"},
            "cross_context_value": {"type": "boolean"},
            "action_delta": {"type": "boolean"},
            "route_non_duplication": {"type": "boolean"},
            "useful_structure": {"type": "boolean"},
            "transfer_safety": {"type": "boolean"},
        }
    )
    scope_application = strict_object(
        {
            "scope_ref": string_schema(),
            "scope_role": string_schema(enum=["primary", "applicable"]),
            "transfer_basis": string_schema(
                enum=[
                    "current_work_application",
                    "repeated_cross_task",
                    "explicit_owner_transfer",
                    "route_team_publication",
                ]
            ),
        }
    )
    anchor = strict_object(
        {
            "anchor_id": string_schema(),
            "safe_slice_ref": string_schema(),
            "admission_status": string_schema(
                enum=[
                    "admitted_work_candidate",
                    "unbound_work_candidate",
                ]
            ),
            "rejection_reason": string_schema(
                enum=["none"]
            ),
            "work_domain": string_schema(
                enum=[
                    "product",
                    "technology",
                    "art",
                    "production_collaboration",
                ]
            ),
            "candidate_anchor": string_schema(),
            "semantic_match_terms": string_array_schema(),
            "existing_candidate_ref": string_schema(),
            "future_use_questions": string_array_schema(),
            "likely_card_types": array_schema(
                string_schema(enum=card_types)
            ),
            "complete_card_types": array_schema(
                string_schema(enum=card_types)
            ),
            "scope_application_candidates": array_schema(
                scope_application
            ),
            "missing_admission_evidence": array_schema(
                string_schema(
                    enum=[
                        "work_scope",
                        "real_query",
                        "person_difference",
                        "cross_context_value",
                        "action_delta",
                        "route_non_duplication",
                        "useful_structure",
                        "transfer_safety",
                        "governed_scope",
                    ]
                )
            ),
            "claim_basis": string_schema(
                enum=[
                    "explicit_owner_statement",
                    "owner_confirmation",
                    "owner_authored_material",
                    "demonstrated_workflow",
                    "observed_pattern",
                ]
            ),
            "reuse_basis": string_schema(enum=list(REUSE_BASES)),
            "route_classification": string_schema(
                enum=["person_knowledge"]
            ),
            "disposition": string_schema(
                enum=["deep_extract", "accumulate_evidence"]
            ),
            "short_reason": string_schema(),
            "risk_flags": string_array_schema(),
            "gate_results": gate_results,
        }
    )
    return strict_object(
        {
            "windows": array_schema(
                strict_object(
                    {
                        "projection_ref_id": string_schema(),
                        "anchors": array_schema(anchor),
                        "window_risk_flags": string_array_schema(),
                    }
                )
            )
        }
    )


def deep_schema() -> dict[str, Any]:
    structured_properties: dict[str, dict[str, Any]] = {
        "core_meaning": string_schema(),
        "situation": string_schema(),
        "decision_question": string_schema(),
        "intended_meaning": string_schema(),
        "ownership_basis": string_schema(),
    }
    structured_properties.update(
        {
            key: string_array_schema()
            for key in [
                "signals",
                "examples",
                "boundaries",
                "misunderstandings",
                "clarifying_questions",
                "tradeoffs",
                "exceptions",
                "action_implications",
                "applicability",
                "non_applicability",
                "steps",
                "decision_points",
                "quality_gates",
                "failure_modes",
                "stopping_conditions",
                "practices",
                "trigger_signals",
                "prohibited_responses",
                "invalidation_conditions",
            ]
        }
    )
    structured_properties["context_senses"] = array_schema(
        strict_object(
            {
                "context": string_schema(),
                "meaning": string_schema(),
                "selection_signals": string_array_schema(),
                "action_translation": string_array_schema(),
            }
        )
    )
    component = strict_object(
        {
            "component_ref_id": string_schema(),
            "step_key": string_schema(),
            "component_slot_key": string_schema(),
            "component_role": string_schema(
                enum=[
                    "exploration_agent",
                    "research_source",
                    "learning_plan_template",
                    "execution_workflow",
                    "review_checklist",
                    "sharing_workflow",
                    "presentation_template",
                    "supporting_tool",
                    "other",
                ]
            ),
            "component_kind": string_schema(
                enum=[
                    "markdown",
                    "agent",
                    "workflow",
                    "skill",
                    "template",
                    "checklist",
                    "tool",
                    "external_service",
                    "other",
                ]
            ),
            "requiredness": string_schema(
                enum=["required", "replaceable", "optional"]
            ),
            "purpose": string_schema(),
            "input_contract": string_schema(),
            "output_contract": string_schema(),
            "quality_contract": string_schema(),
            "substitution_contract": string_schema(),
            "content_strategy": string_schema(
                enum=["owner_read_through", "local_only"]
            ),
            "artifact_candidate_ref": string_schema(),
        }
    )
    relation = strict_object(
        {
            "relation_type": string_schema(
                enum=[
                    "lexicon_explains_lens",
                    "lens_guides_method",
                    "method_uses_term",
                    "method_uses_component",
                    "method_variant_of",
                    "protocol_clarifies_term",
                    "card_supported_by_artifact",
                    "card_supersedes_card",
                ]
            ),
            "target_ref": string_schema(),
        }
    )
    card = strict_object(
        {
            "candidate_card_type": string_schema(
                enum=[
                    "user_lexicon_entry",
                    "user_judgment_lens",
                    "user_method_playbook",
                    "user_collaboration_protocol",
                ]
            ),
            "admission_alias": string_schema(),
            "existing_card_ref_id": string_schema(),
            "normalized_candidate": string_schema(),
            "title": string_schema(),
            "summary": string_schema(),
            "person_specific_delta": string_schema(),
            "domain_tags": string_array_schema(),
            "transferable_application_contexts": string_array_schema(),
            "origin_examples": string_array_schema(),
            "problem_types": string_array_schema(),
            "question_types": array_schema(
                string_schema(
                    enum=[
                        "interpret_expression",
                        "understand_judgment",
                        "apply_method",
                        "collaborate_with",
                    ]
                )
            ),
            "future_use_questions": string_array_schema(),
            "structured_content": strict_object(
                structured_properties
            ),
            "method_components": array_schema(component),
            "relation_refs": array_schema(relation),
            "claim_basis": string_schema(
                enum=[
                    "explicit_owner_statement",
                    "owner_confirmation",
                    "owner_authored_material",
                    "demonstrated_workflow",
                    "observed_pattern",
                ]
            ),
            "confidence": {"type": "number"},
        }
    )
    return strict_object(
        {
            "cards": array_schema(card),
            "rejections": array_schema(
                strict_object(
                    {
                        "admission_alias": string_schema(),
                        "reason": string_schema(enum=list(DEEP_REJECTION_REASONS)),
                    }
                )
            ),
        }
    )


def owner_draft_schema() -> dict[str, Any]:
    deep_card = deep_schema()["properties"]["cards"]["items"]
    deep_properties = deep_card["properties"]
    draft = strict_object(
        {
            "resource_type": deep_properties["candidate_card_type"],
            "title": string_schema(),
            "summary": string_schema(),
            "work_domain": string_schema(
                enum=[
                    "product",
                    "technology",
                    "art",
                    "production_collaboration",
                ]
            ),
            "candidate_anchor": string_schema(),
            "candidate_identity": string_schema(),
            "content_body": string_schema(),
            "structured_content": deep_properties["structured_content"],
            "future_use_questions": string_array_schema(),
            "domain_tags": string_array_schema(),
            "transferable_application_contexts": string_array_schema(),
            "origin_examples": string_array_schema(),
            "person_specific_delta": string_schema(),
            "problem_types": string_array_schema(),
            "question_types": deep_properties["question_types"],
            "method_components": deep_properties["method_components"],
            "relation_refs": deep_properties["relation_refs"],
            "extraction_confidence": {"type": "number"},
            "change_kind": string_schema(enum=["create", "correct"]),
        }
    )
    return strict_object({"draft_card": draft})
