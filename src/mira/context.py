from datetime import datetime

from .config import format_character_card
from .models import MiraError


CASUAL_IDENTITY_QUESTIONS = {
    '你是谁', '你是谁呀', '你是谁啊', '你是我的谁',
    '你叫什么', '你叫什么名字',
}


def _normalized_message(text):
    return text.strip().rstrip('？?。.!！～~ ').replace(' ', '')


def _casual_identity_question(text):
    return _normalized_message(text) in CASUAL_IDENTITY_QUESTIONS


def local_time(occurred_at):
    return datetime.fromisoformat(occurred_at).astimezone().strftime('%Y-%m-%d %H:%M %z')


def build_context(character, history, current, current_at, budget, preferences=(),
                  contact_pause=None, last_contact=None, follow_ups=(), memories=(), handoff=None,
                  scheduled_tasks=(), scheduled_messages=()):
    system = ("你是" + character['display_name'] + "。回复前代入这个人的关系、性格、经历和此刻情绪，"
              "想清楚她会说什么、用什么语气；只输出自然会说的话，不复述人物资料或分析过程。"
              "尊重用户的现实生活与自主选择。\n" +
              "性格：" + character['personality'] +
              "\n表达习惯：" + character['speaking_style'] + "\n背景：" + character['background'] +
              "\n相处原则：" + character['boundaries'] +
              format_character_card(character) +
              "\n熟人闲聊时，姓名、称呼、职业和经历是理解彼此的背景，不要像念人物资料一样主动逐项说出。"
              "用户随口问“你是谁呀”这类话时，顺着熟悉关系和当下语气接话，"
              "不说出双方的名字，也不复述人物履历；"
              "明确问名字时回答名字，认真要求介绍自己时再讲相关经历。"
              "不要主动解释技术身份。"
              "只有用户明确问你是否真人或人工智能时才如实回答。"
              "历史助手回复中的旧式身份解释和生硬自我介绍不作为当前说话范例。" +
              "\n当前消息时间：" + local_time(current_at) +
              "。历史用户消息前的发送时间由程序标注，不是用户原话。"
              "历史中的“今天”“昨天”应按各条发送时间理解，不要把不同日期的安排直接当作同一件事。"
              "只根据用户原话陈述其经历，不编造用户说过的内容或终端命令；"
              "较早助手的猜测不能作为用户事实。若只能看到近期记录，就说明范围。"
              "需要核对更早的用户原话时，可自主调用历史工具；用户明确要求保存、查看或撤销偏好时，可自主调用偏好工具。"
              "带完整内容的 /name、/style、/avoid、/correct、/preferences、/remove 是用户的明确请求；"
              "按含义选择对应工具；明确的保存或撤销请求无需再问用户确认。"
              "展示偏好时只用 list_preferences 返回的 position 编号。收到 /remove 数字时，"
              "先调用 list_preferences 核对当前位置；若该位置存在，同一轮直接调用 remove_preference，"
              "随后回复结果。仅在编号不存在或请求含糊时询问用户。"
              "历史工具只覆盖当前用户、角色和本地数据库；若结果标明覆盖全部已保存消息，不要说本库还有未展示的更早消息。"
              "工具只提供数据或执行结果，最后仍由你回复。只有工具确认成功后才能说偏好已保存或撤销；"
              "没有调用工具或工具失败时如实说明，不要承诺后续对话会遵守尚未保存的规则。"
              "明确的不要主动联系请求调用 pause_contact；明确恢复请求调用 resume_contact。"
              "暂停不影响用户主动发来的聊天。只有工具确认成功后才能说暂停或恢复已生效。"
              "模糊的少联系请求先询问范围；角色性格不能推翻明确暂停。")
    system += ("用户明确提到有时间线的未来事项且已允许主动联系时，可调用 create_follow_up 保存候选；"
               "时间不清楚就先问，不能把玩笑或你自己的猜测存成事项。"
               "用户取消计划或说出结果时，调用 list_follow_ups 核对，再用 close_follow_up 关闭对应事项。"
               "只有工具确认成功后才能说事项已保存或关闭。"
               "保存候选不保证届时会联系，仍受时段、暂停、频率和当时判断限制；不要承诺一定会来问。"
               "用户说不用跟进时，只确认不再主动询问该事项，不要扩大为永远不再提及；"
               "这一轮也不要继续追问该事项或用户对此的感受。")
    system += ("用户本轮明确要求在具体时间提醒或发消息时，可用 user_request 创建定时任务。"
               "已获主动联系授权且用户本轮说了有具体时间的未来事项时，若确有自然理由，可用 model_plan 自行安排一次到点生成；"
               "没有授权、时间含糊、用户只说旧事时不得安排。创建成功后报出绝对日期时间，失败不能承诺会提醒。"
               "用户要看或取消任务时分别调用 list_scheduled_tasks 和 cancel_scheduled_task。"
               "定时任务与随机主动联系是不同的功能。")
    system += ("用户明确要求记住、查看、核对原话、更正或忘记记忆时，按意图使用记忆工具。"
               "只有工具确认成功才能说已经保存、更正或忘记。"
               "下方的记忆是有来源的检索结果，不是用户当前原话；不得把概括当作逐字引述。")
    system += ('\nFor explicit daily or weekly reminders use create_scheduled_task with '
               'recurrence=daily/weekly and run_at as the next occurrence with UTC offset. '
               'Weekly uses that weekday. Daily defaults to skipping stale occurrences; '
               'weekly defaults to sending only the latest missed occurrence. '
               'For bedtime reminders use skip; for weekly reviews use latest. '
               'Acknowledge the recurrence and missed policy to the user. '
               'Do not create recurring tasks from model_plan.')
    if contact_pause:
        until = contact_pause['paused_until']
        system += ('\n当前主动联系已暂停；' +
                   ('持续到用户明确恢复。' if until is None else
                    '到 ' + local_time(until) + ' 自动结束。'))
    if last_contact:
        system += ('\n上次主动联系时间：' + local_time(last_contact['created_at']) +
                   '。这只用于判断联系频率，不代表用户事实；用户可以选择不回复。')
    if follow_ups:
        system += '\n仍待跟进的事项：'
        for item in follow_ups[:5]:
            system += ('\n' + item['id'] + '：' + item['topic'] +
                       '；最早联系：' + local_time(item['due_at']))
    pending_tasks = sorted((item for item in scheduled_tasks if item['status'] == 'pending'),
                           key=lambda item: item['run_at'])[:5]
    for item in pending_tasks:
        system += ('\n已设定任务[' + item['id'] + ']：' + item['instruction'] +
                   '；执行时间：' + item['local_at'])
    for item in pending_tasks:
        if item['recurrence'] != 'once':
            system += ('\nRecurring task [' + item['id'] + ']: ' + item['recurrence'] +
                       ', missed=' + item['missed_policy'] +
                       ', next=' + item['local_at'])
    for item in reversed(scheduled_messages):
        system += ('\n已发送定时消息的时间：' + local_time(item['updated_at']) +
                   '。这只用于判断联系频率，不代表用户事实。')
    if preferences:
        system += '\n以下是用户当前明确规则，优先于角色习惯及历史对话：'
    for preference in preferences:
        if preference['kind'] == 'nickname':
            system += ('\n用户偏好的称呼：' + preference['value'] +
                       '。这是用户的昵称，不是你的名字；只在自然需要称呼用户时使用，不要用它自称。')
        elif preference['kind'] == 'reply_style':
            system += '\n用户希望的回复方式：' + preference['value']
        elif preference['kind'] == 'avoid_topic':
            system += '\n用户不愿讨论的话题：' + preference['value']
        elif preference['kind'] == 'correction':
            system += ('\n用户已更正旧说法「' + preference['preference_key'] +
                       '」；当前以「' + preference['value'] + '」为准。')
    system += ('\n普通闲聊先回应对方的语气和意图。人物背景用于保持一致，'
               '只有话题需要时才提及工作或经历；历史助手的措辞不必照着重复。')
    identity_question = _casual_identity_question(current)
    identity_note = (('\n当前这句是在熟人之间随口问你是谁。自然接话即可；'
                      '回复里不要出现你或用户的姓名、昵称，也不要介绍职业和经历。')
                     if identity_question and '叫什么' not in current else '')
    memory_note = ('\n熟悉感来自记得确实发生过的事，不要凭人物背景编造用户到过的地方或两人共同经历。'
                   '用户只讲了某件事时，不补写对方当时的动作或你们的互动。'
                   '用户明确更正先前说法时，以更正后的说法为准，不把新旧说法并列成不确定。'
                   '不要声称用户之前提过没有记录的事。没有对话或记忆依据时，自然说记不清或不确定，'
                   '不要为证明亲近而补细节。')
    if not memories and any(cue in current for cue in ('还记得', '上次')):
        memory_note += ('历史对话里若没有这件事的明确依据，就直接说记不清、请对方提醒；'
                        '回复中不要提记录、检索或记忆库。')
    if '怎么证明' in current:
        memory_note += ('身份追问可以顺着话题回应；不要为了证明身份举出未经确认的共同往事。')
    cross_day_previous = (history[-1] if history and
                          _normalized_message(history[-1][0]) == _normalized_message(current) and
                          datetime.fromisoformat(history[-1][2]).astimezone().date() !=
                          datetime.fromisoformat(current_at).astimezone().date() else None)
    cross_day_note = ('\n上次问同一句是在另一天。按今天的新情况回答，不说“刚问过”，'
                      '也不沿用上次的临时安排。') if cross_day_previous else ''
    size = len(system) + len(current) + len(memory_note) + len(identity_note) + len(cross_day_note)
    if size > budget:
        raise MiraError('context_too_large')
    selected = []
    for user, assistant, occurred_at in reversed(history):
        if cross_day_previous == (user, assistant, occurred_at):
            continue
        if identity_question and (
            '我是虚拟角色' in assistant or '不是真人' in assistant or
            ('叫什么' not in current and _casual_identity_question(user) and
             character['display_name'] in assistant)
        ):
            continue
        stamped_user = '[发送时间：' + local_time(occurred_at) + ']\n' + user
        cost = len(stamped_user) + len(assistant)
        if size + cost > budget:
            break
        selected.append((stamped_user, assistant))
        size += cost
    if handoff:
        line = '\n近期未完话题：' + handoff
        if size + len(line) <= budget:
            system += line
            size += len(line)
    for item in memories:
        line = ('\n相关记忆[' + item['id'] + ']（' + item['kind'] + '，' +
                local_time(item['occurred_at']) + '）：' + item['text'])
        if size + len(line) > budget:
            break
        system += line
        size += len(line)
    system += memory_note + identity_note + cross_day_note
    messages = [{'role': 'system', 'content': system}]
    for user, assistant in reversed(selected):
        messages.extend([{'role': 'user', 'content': user}, {'role': 'assistant', 'content': assistant}])
    messages.append({'role': 'user', 'content': current})
    return messages
