"""逐块流式与路径缓存：两条都只为「别让用户干等」。

1) claude 加 --include-partial-messages 后，正文先按增量流出去，随后那条完整
   assistant 快照不能再补一遍（否则每个字都会出现两次）。
2) 解析出来的 CLI 路径要记死，否则每过 TTL 就要整表重扫 3.5 秒。
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.agent_chat import AgentChatService, _TurnState, _adapter_args  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def make_service(scanner):
    tmp = Path(tempfile.mkdtemp())
    return AgentChatService(tmp, tmp / "sessions.json", scanner=scanner)


# ---------- 一、claude 参数：必须带部分消息开关 ----------
args = _adapter_args("claude", "claude.CMD", "")
check("claude 参数带 --include-partial-messages", "--include-partial-messages" in args, str(args))
check("claude 仍是 stream-json", "--output-format" in args and "stream-json" in args, str(args))
check("其他 CLI 不被塞这个参数", "--include-partial-messages" not in _adapter_args("doubao", "d.CMD", ""), "")


# ---------- 二、增量流出去，完整快照不重发 ----------
svc = make_service(None)
st = _TurnState()
lines = [
    '{"type":"stream_event","event":{"type":"message_start","message":{"id":"msg_1","type":"message"}}}',
    '{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"text"}}}',
    '{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"收到"}}}',
    '{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"明白"}}}',
    '{"type":"assistant","message":{"id":"msg_1","content":[{"type":"text","text":"收到明白"}]}}',
    '{"type":"result","result":"收到明白"}',
]
streamed = []
for line in lines:
    for ev in svc._consume_line(line, st):
        if ev.get("type") == "delta":
            streamed.append(ev["text"])

check("增量按块到达（不是收尾才一次）", streamed[:2] == ["收到", "明白"], str(streamed))
check("拼接结果正确", "".join(streamed) == "收到明白", str(streamed))
check("完整快照没有造成重复", "".join(streamed).count("收到明白") == 1, str(streamed))
check("chunks 里也只有一份", "".join(st.chunks) == "收到明白", str(st.chunks))
check("最后一条快照仍可作为终稿", st.last_full == "收到明白", st.last_full)


# ---------- 三、思考增量只进 reasoning，不进正文 ----------
st2 = _TurnState()
text_delta, reasoning = [], []
for line in [
    '{"type":"stream_event","event":{"type":"message_start","message":{"id":"msg_2"}}}',
    '{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"先看需求。"}}}',
    '{"type":"stream_event","event":{"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"结论如下"}}}',
    '{"type":"assistant","message":{"id":"msg_2","content":[{"type":"text","text":"结论如下"}]}}',
]:
    for ev in svc._consume_line(line, st2):
        if ev.get("type") == "delta":
            text_delta.append(ev["text"])
        elif ev.get("type") == "reasoning":
            reasoning.append(ev["text"])
check("思考增量不混进正文", text_delta == ["结论如下"], str(text_delta))
check("思考增量单独发", reasoning == ["先看需求。"], str(reasoning))
check("思考不与快照重复", "".join(reasoning) == "先看需求。", str(reasoning))


# ---------- 四、没开流式的 CLI 行为不变 ----------
st3 = _TurnState()
plain = []
for line in ["第一行", "", "第三行"]:
    for ev in svc._consume_line(line, st3, plain_lines=True):
        if ev.get("type") == "delta":
            plain.append(ev["text"])
check("纯文本 CLI 仍逐行输出", plain == ["第一行\n", "\n", "第三行\n"], str(plain))


# ---------- 五、路径缓存 ----------
class FakeScanner:
    def __init__(self, path):
        self.path = path
        self.calls = 0

    def find(self, cli_id):
        self.calls += 1
        return {"id": cli_id, "path": self.path, "ok": True}


tmp_exe = Path(tempfile.mkdtemp()) / "fake-cli.exe"
tmp_exe.write_text("x", encoding="utf-8")
scanner = FakeScanner(str(tmp_exe))
svc2 = make_service(scanner)

first = svc2.resolve_path("claude")
second = svc2.resolve_path("claude")
third = svc2.resolve_path("claude")
check("首次解析成功", first == str(tmp_exe), str(first))
check("后续命中缓存，不再扫盘", scanner.calls == 1, f"扫描了 {scanner.calls} 次")
check("缓存值一致", second == third == first, "")

tmp_exe.unlink()
after = svc2.resolve_path("claude")
check("文件没了会重新扫", scanner.calls == 2, f"calls={scanner.calls}")
svc2.resolve_path("claude")
check("扫回来的路径也不存在时不缓存（下次还重试）", scanner.calls == 3, f"calls={scanner.calls}")


# ---------- 六、扫描失败不缓存（下次还会重试） ----------
class DeadScanner:
    def __init__(self):
        self.calls = 0

    def find(self, cli_id):
        self.calls += 1
        return None


dead = DeadScanner()
svc3 = make_service(dead)
check("扫不到返回 None", svc3.resolve_path("claude") is None, "")
svc3.resolve_path("claude")
check("扫不到不缓存", dead.calls == 2, f"calls={dead.calls}")


print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")