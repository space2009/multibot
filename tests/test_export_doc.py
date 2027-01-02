"""「转为飞书云文档」纯函数：只测解析与失败分支，不碰网络、不碰真 lark-cli。

跑法：py tests/test_export_doc.py
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AUTH_HUB_BASE", "http://127.0.0.1:9/auth-hub")
os.environ.setdefault("AUTH_AUD", "multibot")
os.environ.setdefault("AUTH_ISS", "auth-hub")

import core.agent_chat as ac  # noqa: E402

PASS = 0
FAIL = 0


def check(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL:", label)


def fake_cli(dirpath: Path) -> str:
    """造一个「存在」的假 CLI 路径：只走 find_lark_cli 的存在性判断，不真执行。"""
    p = dirpath / "lark-cli.cmd"
    p.write_text("@echo off\n", encoding="utf-8")
    return str(p)


def run_ok(payload_obj, *, stdout=None):
    """把 subprocess.run 换掉：记下调用参数，回一份指定输出。"""
    calls = {}

    def fake_run(cmd, **kw):
        calls["cmd"] = cmd
        calls["kw"] = kw
        draft = Path(kw["cwd"]) / "draft.md"
        calls["draft_exists"] = draft.exists()
        calls["draft_text"] = draft.read_text(encoding="utf-8") if draft.exists() else ""
        out = stdout if stdout is not None else json.dumps(payload_obj, ensure_ascii=False)
        return mock.Mock(returncode=0, stdout=out, stderr="")

    return fake_run, calls


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)

        print("[1] 找不到 lark-cli 时明确报错")
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": "", "MULTIBOT_DATA": str(tmpdir / "nodata")}, clear=False):
            with mock.patch.object(ac.shutil, "which", return_value=None):
                check(ac.find_lark_cli() == "", "find_lark_cli 应为空串")
                try:
                    ac.export_markdown_to_lark("t", "正文")
                    check(False, "缺 CLI 应抛 FileNotFoundError")
                except FileNotFoundError as exc:
                    check("lark-cli" in str(exc), "报错里要点名 lark-cli")

        print("[1b] MULTIBOT_DATA 为空时回落到仓库 data 目录，不崩")
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": "", "MULTIBOT_DATA": ""}, clear=False):
            with mock.patch.object(ac.shutil, "which", return_value=None):
                check(isinstance(ac.find_lark_cli(), str), "空 MULTIBOT_DATA 不崩")

        print("[2] 空正文直接拒绝，不去调 CLI")
        cli = fake_cli(tmpdir)
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": cli}, clear=False):
            check(ac.find_lark_cli() == cli, "显式配置优先")
            try:
                ac.export_markdown_to_lark("t", "   ")
                check(False, "空正文应抛 ValueError")
            except ValueError:
                check(True, "空正文 ValueError")

        print("[3] 正常：原样导入，拿回链接")
        body = "# 标题\n\n正文一行\n```py\nprint(1)\n```\n"
        payload = {"ok": True, "data": {"document": {"document_id": "docx_1", "url": "https://x.feishu.cn/docx/docx_1"}}}
        fake_run, calls = run_ok(payload)
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": cli}, clear=False):
            with mock.patch.object(ac.subprocess, "run", fake_run):
                out = ac.export_markdown_to_lark("  多 行   标题  ", body)
        check(out["url"].endswith("docx_1"), "返回 url")
        check(out["documentId"] == "docx_1", "返回 document_id")
        check("多 行 标题" == out["title"], "标题空白折叠")
        cmd = calls["cmd"]
        check("docs" in cmd and "+create" in cmd, "调的是 docs +create")
        check(cmd[cmd.index("--doc-format") + 1] == "markdown", "原样导入用 markdown")
        check("--as" in cmd and cmd[cmd.index("--as") + 1] == "user", "以用户身份建文档")
        check(cmd[cmd.index("--content") + 1] == "@draft.md", "正文走 CWD 相对文件")
        check(calls["draft_exists"], "草稿文件建在 CWD 里")
        check(calls["draft_text"] == body.strip(), "草稿正文逐字一致（含代码块）")
        check(not Path(calls["kw"]["cwd"]).exists(), "临时目录用完就删")

        print("[4] 标题超长截断到 120 字")
        fake_run, calls = run_ok(payload)
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": cli}, clear=False):
            with mock.patch.object(ac.subprocess, "run", fake_run):
                ac.export_markdown_to_lark("长" * 300, body)
        got = calls["cmd"][calls["cmd"].index("--title") + 1]
        check(len(got) == 120, "标题截到 120 字")

        print("[5] CLI 报 ok=false：把原因带出去")
        fake_run, _ = run_ok({"ok": False, "error": "登录态过期，先 lark-cli auth login"})
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": cli}, clear=False):
            with mock.patch.object(ac.subprocess, "run", fake_run):
                try:
                    ac.export_markdown_to_lark("t", body)
                    check(False, "ok=false 应抛 RuntimeError")
                except RuntimeError as exc:
                    check("登录态过期" in str(exc), "原因要原样透出")

        print("[6] 输出不是 JSON：报可读的失败，不是静默成功")
        fake_run, _ = run_ok(None, stdout="boom: command not found\n")
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": cli}, clear=False):
            with mock.patch.object(ac.subprocess, "run", fake_run):
                try:
                    ac.export_markdown_to_lark("t", body)
                    check(False, "非 JSON 应抛 RuntimeError")
                except RuntimeError as exc:
                    check("可解析" in str(exc) and "boom" in str(exc), "带上 stderr 摘要")

        print("[7] ok=true 但没有链接：不能假装成功")
        fake_run, _ = run_ok({"ok": True, "data": {"document": {}}})
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": cli}, clear=False):
            with mock.patch.object(ac.subprocess, "run", fake_run):
                try:
                    ac.export_markdown_to_lark("t", body)
                    check(False, "无 url 应抛 RuntimeError")
                except RuntimeError as exc:
                    check("没拿到链接" in str(exc), "说明没拿到链接")

        print("[8] 超时归成可读原因")
        def boom_timeout(cmd, **kw):
            raise ac.subprocess.TimeoutExpired(cmd, kw.get("timeout", 1))
        with mock.patch.dict(os.environ, {"MULTIBOT_LARK_CLI": cli}, clear=False):
            with mock.patch.object(ac.subprocess, "run", boom_timeout):
                try:
                    ac.export_markdown_to_lark("t", body)
                    check(False, "超时应抛 RuntimeError")
                except RuntimeError as exc:
                    check("超时" in str(exc), "超时要说超时")

    print(f"\n{'OK' if not FAIL else 'FAILED'}  {PASS} passed, {FAIL} failed")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
