# -*- coding: utf-8 -*-
"""bot 产出的图要能到主人眼前：块 → 附件 → 事件 → 落库 → 挂到当前轮。

这条路以前是断的：``_assistant_text`` 只认 text 块，image / image_url 块被当成
噪声丢掉，前端那边就只剩一个空行；``/ai/uploads`` 又要求 Bearer，``<img>`` 带不上
头，所以主人自己发的图也是破图。这里把四段逐段钉住。
"""
import base64
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core.agent_chat as ac  # noqa: E402
from core.agent_chat import AgentChatService, _TurnState  # noqa: E402
from core.chat_journal import ChatJournal  # noqa: E402

FAILS = []

# 1x1 的 png，够小又真的是图
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def check(name, cond, extra=""):
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    svc = AgentChatService(tmp, tmp / "sessions.json", scanner=None, journal=ChatJournal(tmp / "j.db"))
    st = _TurnState()

    # ---- 1. 图片块要被认出来（text / thinking 不能被误认）----
    snapshot = {
        "type": "assistant",
        "message": {
            "id": "m1",
            "content": [
                {"type": "text", "text": "两张图："},
                {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
                {"type": "image_url", "image_url": {"url": "https://example.com/b.png"}},
                {"type": "thinking", "thinking": "不该被当成图"},
            ],
        },
    }
    blocks = ac._image_blocks(snapshot)
    check("两张图块都认出来了", len(blocks) == 2, str(len(blocks)))
    check("text 块不算图", all(b["type"] in ("image", "image_url") for b in blocks), "")

    # ---- 2. 外链原样给前端（浏览器自己去取，不落盘）----
    row = svc._image_attachment(blocks[0])
    check("外链图给 url", bool(row) and row.get("url") == "https://example.com/a.png", str(row))
    check("外链图不落 id", not (row or {}).get("id"), str(row))

    # ---- 3. base64 要真落成文件（前端只认 /ai/uploads/<id>）----
    b64_block = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG_1PX).decode()},
    }
    saved = svc._image_attachment(b64_block)
    check("base64 落成附件 id", bool(saved and len(saved.get("id") or "") == 12), str(saved))
    check("落盘文件真的在", bool(saved) and Path(svc.uploads_dir).joinpath(
        f"{saved['id']}__{saved['name']}").is_file(), str(saved))

    # ---- 4. 本机路径要被读进来（以前这正是写进正文、页面上换成空行的那种）----
    local = tmp / "out" / "frame-01.png"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(PNG_1PX)
    by_path = svc._image_attachment({"type": "image", "path": str(local)})
    check("本机路径图被收了", bool(by_path and by_path.get("id")), str(by_path))

    # ---- 5. 同一张图重复到不能落两遍 ----
    seen_again = svc._turn_images(st, snapshot)
    check("一轮收到两张", len(seen_again) == 2, str(seen_again))
    svc._turn_images(st, snapshot)  # 同一条快照再来一遍
    check("重复快照不重复收", len(st.attachments) == 2, str(len(st.attachments)))

    # ---- 6. 收流时真的发 attachment 事件，并写进这一轮 ----
    st2 = _TurnState()
    events = svc._consume_line(
        '{"type":"assistant","message":{"id":"m2","content":['
        '{"type":"text","text":"给你看："},'
        '{"type":"image","source":{"type":"base64","media_type":"image/png","data":"'
        + base64.b64encode(PNG_1PX).decode()
        + '"}}]}}',
        st2,
    )
    atts = [e for e in events if e.get("type") == "attachment"]
    check("收流发了 attachment 事件", len(atts) == 1, str([e.get("type") for e in events]))
    check("事件里带 id", bool(atts and atts[0]["attachments"][0].get("id")), str(atts))
    check("正文没被图挤掉", "".join(st2.chunks) == "给你看：", repr("".join(st2.chunks)))

    # ---- 7. `multibot attach` 那条路：按 chatId 挂到正在跑的那一轮 ----
    chat_id = "chat-test-1"
    svc._turns[chat_id] = st2
    mounted = svc.attach_to_turn(chat_id, saved["id"])
    check("图挂到了当前轮", bool(mounted), str(mounted))
    check("这一轮的附件里有了它", any(a["id"] == saved["id"] for a in st2.attachments), str(st2.attachments))
    check("这一轮收尾了就说没挂上", svc.attach_to_turn("chat-已经结束", saved["id"]) is None, "")

    # ---- 8. 只读图片路由：允许 ?t= 带票，写接口仍然不放 ----
    # 这里只用到 method / url.path，不引 starlette（本机没装后端依赖也能跑）
    class _Url:
        def __init__(self, path):
            self.path = path

    class _Req:
        def __init__(self, method, path):
            self.method = method
            self.url = _Url(path)

    def req(method: str, path: str) -> _Req:
        return _Req(method, path)

    from core.auth import _media_request

    check("GET /ai/uploads/<id> 算只读图片", _media_request(req("GET", "/ai/uploads/abc123abc123")), "")
    check("GET /ai/assets/<id>/thumb 算", _media_request(req("GET", "/ai/assets/a_8c65/thumb")), "")
    check("GET /ai/assets/<id>/raw 算", _media_request(req("GET", "/ai/assets/a_8c65/raw")), "")
    check("POST 上传不算（写接口只认头）", not _media_request(req("POST", "/ai/chat/upload")), "")
    check("别的接口不算", not _media_request(req("GET", "/ai/sessions")), "")
    check("资产列表不算", not _media_request(req("GET", "/ai/assets")), "")

    # ---- 9. 真的走一遍中间件：票挂在 ?t= 上图片能取到，没票还是 401 ----
    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse
    from fastapi.testclient import TestClient

    from core.auth import install_auth_gate

    class _StubAuth:
        """只要能证明「票被认过」，其余按真实服务的最小面写。"""

        _offline = False

        async def verify(self, token):
            from core.auth import AuthError

            if token != "good-token":
                raise AuthError("token_invalid", detail="令牌无效")
            return {"sub": "u1"}

        def recall(self, token):
            return None

    app = FastAPI()
    install_auth_gate(app, _StubAuth(), worker_token="")

    @app.get("/ai/uploads/{aid}")
    def _up(aid: str):
        return PlainTextResponse("img")

    @app.post("/ai/chat/upload")
    def _post():
        return {"ok": True}

    @app.get("/ai/sessions")
    def _sess():
        return {"messages": []}

    client = TestClient(app)
    check("?t= 能取图", client.get("/ai/uploads/x?t=good-token").status_code == 200,
          str(client.get("/ai/uploads/x?t=good-token").status_code))
    check("没票还是 401", client.get("/ai/uploads/x").status_code == 401,
          str(client.get("/ai/uploads/x").status_code))
    check("坏票还是 401", client.get("/ai/uploads/x?t=bad").status_code == 401,
          str(client.get("/ai/uploads/x?t=bad").status_code))
    check("写接口不吃 ?t=", client.post("/ai/chat/upload?t=good-token").status_code == 401,
          str(client.post("/ai/chat/upload?t=good-token").status_code))
    check("普通接口不吃 ?t=", client.get("/ai/sessions?t=good-token").status_code == 401,
          str(client.get("/ai/sessions?t=good-token").status_code))
    check("普通接口认头", client.get("/ai/sessions", headers={"Authorization": "Bearer good-token"}).status_code == 200,
          "")

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {'; '.join(FAILS)}")
        raise SystemExit(1)
    print("ALL OK")


if __name__ == "__main__":
    main()
