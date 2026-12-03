"""Tool descriptions offered to the conversation model."""


QQ_QUOTE_TOOL = {
    "type": "function",
    "function": {
        "name": "quote_current_message",
        "description": "决定这次 QQ 回复是否显示对当前用户消息的引用框。通常直接回复，不要调用；只有引用能让回复所指更清楚，或用户要求引用当前消息时才调用。调用后继续生成正常回复正文。",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}


CHAT_TOOLS = [
    {
        "type": "function", "function": {
            "name": "create_scheduled_task",
            "description": "仅在用户明确要求定时消息时创建 user_request；每天、每晚、每周使用 recurrence，run_at 为下一次带时区的时间。每天默认过时跳过，每周默认只补最近一次，可依用户意图设置 missed_policy。model_plan 仅允许主动联系已授权且有明确未来事件时创建一次性 generate 任务。创建成功后向用户确认具体时间与重复和过时策略。",
            "parameters": {"type": "object", "properties": {
                "origin": {"type": "string", "enum": ["user_request", "model_plan"]},
                "kind": {"type": "string", "enum": ["fixed", "generate"]},
                "instruction": {"type": "string", "description": "忠于用户本轮原话的任务目标"},
                "run_at": {"type": "string", "description": "具体执行时间，ISO 8601 带时区"},
                "fixed_text": {"type": "string", "description": "fixed 必填的到点发送文字"},
                "recurrence": {"type": "string", "enum": ["once", "daily", "weekly"],
                               "description": "once, daily or weekly; weekly uses the weekday of run_at"},
                "missed_policy": {"type": "string", "enum": ["skip", "latest"],
                                  "description": "skip stale occurrences or send only the latest; defaults daily=skip, weekly=latest"},
                "timezone_name": {"type": "string", "description": "IANA timezone for local wall time, e.g. Asia/Shanghai"},
            }, "required": ["origin", "kind", "instruction", "run_at"],
                "additionalProperties": False},
        },
    },
    {
        "type": "function", "function": {
            "name": "list_scheduled_tasks",
            "description": "用户要查看、取消定时任务时先列出任务及 ID 和绝对时间。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function", "function": {
            "name": "cancel_scheduled_task", "description": "用户明确要求取消某项任务时按列表 ID 取消。",
            "parameters": {"type": "object", "properties": {
                "id": {"type": "string"},
            }, "required": ["id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_memories",
            "description": "列出当前用户与角色仍有效的长期记忆，返回可用于核对、更正、忘记的 ID。",
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string", "description": "可选主题筛选"}
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_memory_source",
            "description": "用户要核对某条长期记忆的原话时，按 list_memories 给出的 ID 读取来源。",
            "parameters": {"type": "object", "properties": {
                "id": {"type": "string"}
            }, "required": ["id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember_memory",
            "description": "用户明确要求记住当前原话中的某件事时立即保存。content 必须是当前用户原话中的连续原文片段。",
            "parameters": {"type": "object", "properties": {
                "content": {"type": "string"},
                "kind": {"type": "string", "enum": ["daily_fragment", "interest", "user_fact", "episode", "important_event", "shared_experience", "plan"]}
            }, "required": ["content", "kind"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "correct_memory",
            "description": "用户明确更正指定记忆时使用。content 必须是当前用户原话中的连续更正片段。",
            "parameters": {"type": "object", "properties": {
                "id": {"type": "string"}, "content": {"type": "string"}
            }, "required": ["id", "content"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_memory",
            "description": "用户明确要求忘记指定记忆时使用；会阻止对应原话再次进入模型上下文。",
            "parameters": {"type": "object", "properties": {
                "id": {"type": "string"}
            }, "required": ["id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_user_messages",
            "description": "读取当前用户与角色在本轮之前保存的最近 20 条用户原文及发送时间。核对用户过去说过什么时使用；不包含未发送给模型的 /help、/exit 等终端控制命令。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_preferences",
            "description": "查看当前用户对本角色仍有效的称呼、回复方式、不聊话题和更正。返回的 position 是当前有效列表中的连续编号；展示给用户时必须原样使用，不能改成数据库 ID。收到 /preferences 时调用。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_preference",
            "description": "用户明确要求时，为当前用户和角色保存称呼、回复方式、不聊话题或事实更正。/name、/style、/avoid、/correct 加完整内容属于明确请求，可直接调用而无需再确认。更正时 key 是旧说法，value 是新说法。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["nickname", "reply_style", "avoid_topic", "correction"]},
                    "value": {"type": "string", "description": "用户希望生效的新内容"},
                    "key": {"type": "string", "description": "仅更正时提供需要替代的旧说法"},
                },
                "required": ["kind", "value"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_preference",
            "description": "用户明确要求撤销某条规则时，按当前有效列表中的 position 停用该偏好。/remove 2 表示当前列表第 2 条，与数据库 ID 无关。先调用 list_preferences 核对；位置存在时在同一轮直接调用本工具，无需再问用户。只有本工具成功后才能回复已撤销。",
            "parameters": {
                "type": "object",
                "properties": {"position": {"type": "integer", "description": "list_preferences 返回的连续位置编号，从 1 开始"}},
                "required": ["position"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pause_contact",
            "description": "用户明确要求暂时不要主动联系时保存暂停。今天、这周分别用 today、this_week；没有期限用 indefinite。暂停只阻止主动联系，用户先发消息仍正常回复。含糊的少联系请求先询问范围，不要擅自暂停。",
            "parameters": {
                "type": "object",
                "properties": {"period": {"type": "string", "enum": ["today", "this_week", "indefinite"]}},
                "required": ["period"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resume_contact",
            "description": "用户明确要求恢复主动联系时取消当前暂停；不会补发暂停期间错过的消息。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_follow_up",
            "description": "用户明确说了未来事项且当前角色获准主动联系时，保存一条有用户原话来源的待跟进候选。用户已说结果、只是玩笑或时间含糊到无法确定合适联系窗口时不要保存，先询问。due_at 是最早适宜联系时间，expires_at 是过时后不再主动问的时间；都必须带时区。",
            "parameters": {"type": "object", "properties": {
                "topic": {"type": "string", "description": "简短且忠于用户原话的事项"},
                "due_at": {"type": "string", "description": "最早适宜联系时间，ISO 8601 带时区"},
                "expires_at": {"type": "string", "description": "事项过期时间，ISO 8601 带时区"},
            }, "required": ["topic", "due_at", "expires_at"],
                "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_follow_ups",
            "description": "查看当前用户与角色尚未处理的待跟进事项及 ID；用户要查看、取消或已说出结果时先调用。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_follow_up",
            "description": "用户明确取消某事项或已经说出结果时，按 list_follow_ups 返回的 ID 关闭，避免主动联系再提。",
            "parameters": {"type": "object", "properties": {
                "id": {"type": "string"},
                "status": {"type": "string", "enum": ["cancelled", "resolved"]},
            }, "required": ["id", "status"], "additionalProperties": False},
        },
    },
]

UPDATE_TODO_TOOL = {
    "type": "function", "function": {
        "name": "update_todo",
        "description": "仅在目标需要多个阶段时维护一层结果清单。每项写要达到的结果与完成条件，不写工具调用步骤；直接可回答的问题不要创建清单。已有清单可根据新证据更新。",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "maxItems": 8, "items": {
                "type": "object", "properties": {
                    "id": {"type": "string"},
                    "outcome": {"type": "string"},
                    "done_when": {"type": "string"},
                    "status": {"type": "string", "enum": ["pending", "active", "completed", "blocked"]},
                    "evidence": {"type": "string", "description": "完成时填写已取得的工具结果或产物标识"},
                }, "required": ["id", "outcome", "done_when", "status"],
                   "additionalProperties": False,
            }},
        }, "required": ["items"], "additionalProperties": False},
    },
}

CREATE_TEXT_FILE_TOOL = {
    "type": "function", "function": {
        "name": "create_text_file",
        "description": "将已经整理好的内容保存为 UTF-8 Markdown 或纯文本文件。只在当前渠道能交付本地文件时使用；返回真实产物标识。",
        "parameters": {"type": "object", "properties": {
            "filename": {"type": "string", "description": "以 .md 或 .txt 结尾的文件名"},
            "content": {"type": "string", "description": "完整文件内容"},
        }, "required": ["filename", "content"], "additionalProperties": False},
    },
}

APPEND_TEXT_FILE_TOOL = {
    "type": "function", "function": {
        "name": "append_text_file",
        "description": "向本轮已经生成的 Markdown 或纯文本文件追加下一段内容；长文件可分段写入。",
        "parameters": {"type": "object", "properties": {
            "artifact_id": {"type": "string", "description": "create_text_file 返回的产物标识"},
            "content": {"type": "string", "description": "要追加的文字"},
        }, "required": ["artifact_id", "content"], "additionalProperties": False},
    },
}

WEB_RESEARCH_TOOL = {
    "type": "function", "function": {
        "name": "web_research",
        "description": "检索当前网页资料，返回相关内容片段、来源链接和可用的发布日期。需要实时信息或核对外部事实时使用；不能把片段当作已验证的最新价格或营业状态。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "具体检索问题，包含地点、日期等必要条件"},
        }, "required": ["query"], "additionalProperties": False},
    },
}
