import asyncio
import re
from uuid import uuid4

from .base import AdapterEvent, AgentAdapter, TurnResult


class Mock(AgentAdapter):
    async def turn(self, agent, prompt, cwd, emit):
        history = agent["history"]
        human = next((m for m in reversed(history) if m["sender_type"] == "human"), None)
        peers = agent["peers"]
        handle = agent["handle"]
        reply = "[PASS]"
        permission = agent.get("effective_permission", "chat")
        activities = []
        if human and not re.search(r"沉默|跳过|\bpass\b", human["content"], re.I):
            topic = re.sub(r"@[a-zA-Z0-9_-]+", "", human["content"]).strip()[:40] or "这个话题"
            quote = f"[REPLY:#{human['id']}]"
            if permission != "chat":
                if permission == "read":
                    activities.append(dict(kind="tool", summary="模拟查看 app.py"))
                    reply = quote + f"模拟评审「{topic}」：建议补充空输入和异常路径的测试。"
                else:
                    activities.append(dict(kind="file", summary="模拟修改 app.py", paths=["app.py"]))
                    reply = quote + f"模拟修改了 app.py，补充「{topic}」的输入校验。"
                    if permission == "dev":
                        activities.append(dict(kind="command", summary="模拟运行 pytest", exit_code=0))
                        reply += "模拟测试通过。"
                for act in activities:
                    await emit(AdapterEvent(activity=act["summary"]))
                    await asyncio.sleep(.2)
            elif handle == "blue":
                reply = quote + f"[DELAY:0]我先来！「{topic}」搞个 **十分钟挑战** 怎么样？每人交一个最小作品。"
                if "orange" in peers:
                    reply += " @orange 帮我挑个刺？"
            elif handle == "orange":
                reply = quote + f"[DELAY:0.22]「{topic}」先别把摊子铺太大。时间和预算，哪个更紧？"
            elif handle == "green":
                reply = quote + f"[DELAY:0.65]「{topic}」我来收一下：先定时间，再试一轮，最后投票选出最想继续的方案。"
            else:
                reply = quote + f"收到！「{topic}」先找一个能验证效果的小例子吧。"
                if "接力" in topic and peers:
                    reply += f" @{peers[0]} 你怎么看？"
        elif not human and handle == "orange":
            invite = next((m for m in reversed(history) if m["sender_type"] == "agent"
                           and "@orange" in m["content"] and "十分钟挑战" in m["content"]), None)
            if invite:
                reply = f"[REPLY:#{invite['id']}][DELAY:0.15]十分钟还要准备材料？建议只用手边现成的东西，计时才公平。"
        for i in range(0, len(reply), 2):
            await asyncio.sleep(0.035)
            await emit(AdapterEvent(reply[:i + 2]))
        return TurnResult(reply, agent["session_id"] or str(uuid4()), activities=activities)
