"""多 Bot 协作系统 · 内核。

这里只放与业务无关的东西：驱动本机 Agent CLI、Bot 配置与家目录、会话日志。
具体某个 Bot 干什么，写在它自己的 SOUL.md 里，不写进代码。
"""

__all__ = ["agent_bots", "agent_chat", "agent_cli", "agent_options", "bot_home", "chat_journal"]