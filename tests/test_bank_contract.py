"""Bank resolution + contract parsing, exercised without Hermes or dsh."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import bank  # noqa: E402
import contract  # noqa: E402


class TempConfig:
    """A Hindsight coding-agent config pointing at throw-away directories."""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        self.repo = self.project / "demo-repo"
        self.other = self.root / "elsewhere"
        self.no_bank = self.root / "no_bank"
        for path in (self.repo, self.other, self.no_bank, self.project / "shop-api"):
            path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.config = {
            "optInOnly": True,
            "optInPaths": [str(self.project)],
            "mapPathToBank": {
                str(self.root / "home"): "hermes",
                str(self.project): "",
                str(self.project / "shop-api"): "coding-agent::shop",
            },
            "paths": {str(self.no_bank): {"disabled": True}},
            "banks": {"hermes": {"autoSeed": False}},
        }
        self.path = self.root / "coding-agent.json"
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        self._old = {k: os.environ.get(k) for k in
                     ("HINDSIGHT_CODING_AGENT_CONFIG", "HERMES_DSH_SHARED_BANK")}
        os.environ["HINDSIGHT_CODING_AGENT_CONFIG"] = str(self.path)
        os.environ["HERMES_DSH_SHARED_BANK"] = "hermes"

    def close(self) -> None:
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()


class BankTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = TempConfig()

    def tearDown(self) -> None:
        self.cfg.close()

    def test_git_repo_gets_project_bank(self) -> None:
        res = bank.resolve(str(self.cfg.repo))
        self.assertFalse(res.disabled)
        self.assertEqual(res.bank, "coding-agent::demo-repo")
        self.assertTrue(res.is_project)

    def test_subdirectory_of_repo_keeps_project_bank(self) -> None:
        nested = self.cfg.repo / "src" / "pkg"
        nested.mkdir(parents=True)
        res = bank.resolve(str(nested))
        self.assertEqual(res.bank, "coding-agent::demo-repo")

    def test_explicit_mapping_wins(self) -> None:
        res = bank.resolve(str(self.cfg.project / "shop-api"))
        self.assertEqual(res.bank, "coding-agent::shop")

    def test_empty_mapping_falls_back_to_template(self) -> None:
        plain = self.cfg.project / "plain"
        plain.mkdir()
        self.assertEqual(bank.resolve(str(plain)).bank, "coding-agent::plain")

    def test_outside_opt_in_is_disabled(self) -> None:
        res = bank.resolve(str(self.cfg.other))
        self.assertTrue(res.disabled)
        self.assertFalse(res.is_project)
        self.assertIn("not opted in", res.reason)

    def test_paths_disabled_wins(self) -> None:
        cfg = json.loads(json.dumps(self.cfg.config))
        cfg["optInPaths"] = [str(self.cfg.project), str(self.cfg.no_bank)]
        res = bank.resolve(str(self.cfg.no_bank), cfg)
        self.assertTrue(res.disabled)
        self.assertIn("disabled by paths", res.reason)

    def test_shared_bank_is_not_a_project_bank(self) -> None:
        shared_dir = self.cfg.root / "home" / "notes"
        shared_dir.mkdir(parents=True)
        cfg = dict(self.cfg.config)
        cfg["optInPaths"] = [str(self.cfg.root)]
        res = bank.resolve(str(shared_dir), cfg)
        self.assertEqual(res.bank, "hermes")
        self.assertFalse(res.is_project)

    def test_missing_config_means_no_guard(self) -> None:
        os.environ["HINDSIGHT_CODING_AGENT_CONFIG"] = str(self.cfg.root / "absent.json")
        needed, res = bank.guard_needed(str(self.cfg.repo))
        self.assertFalse(needed)
        self.assertTrue(res.disabled)
        self.assertIn("config not found", res.reason)

    def test_git_worktree_resolves_to_main_repo(self) -> None:
        wt = self.cfg.project / "demo-wt"
        subprocess.run(["git", "-C", str(self.cfg.repo), "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(self.cfg.repo), "worktree", "add", "-q", str(wt)], check=True)
        self.assertEqual(bank.resolve(str(wt)).bank, "coding-agent::demo-repo")


class ContractTest(unittest.TestCase):
    def test_sections_detected(self) -> None:
        task = "改 bug\n【派活说明】用 uv 装依赖\n【验收】uv run pytest"
        self.assertEqual(contract.missing_prompt_sections(task), [])

    def test_empty_section_does_not_borrow_next_section(self) -> None:
        task = "【派活说明】\n【验收】pytest"
        self.assertEqual(contract.missing_prompt_sections(task), ["【派活说明】"])

    def test_missing_both(self) -> None:
        self.assertEqual(contract.missing_prompt_sections("just do it"), ["【派活说明】", "【验收】"])

    def test_append_receipt_is_idempotent(self) -> None:
        once, changed = contract.append_receipt_request("task")
        self.assertTrue(changed)
        twice, changed_again = contract.append_receipt_request(once)
        self.assertFalse(changed_again)
        self.assertEqual(once, twice)
        self.assertIn(contract.RECEIPT_OPEN, once)

    def test_parse_complete_receipt(self) -> None:
        text = (
            "done\n【收工回执】\n改动：修了超时判断\n项目记忆：已存 1 条\n"
            "通用结论：无\n未确认：没跑集成测试\n【/收工回执】"
        )
        receipt = contract.parse_receipt(text)
        self.assertTrue(receipt.present)
        self.assertTrue(receipt.complete)
        self.assertEqual(receipt.fields["改动"], "修了超时判断")
        self.assertIn("修了超时判断", receipt.summary())

    def test_parse_partial_receipt(self) -> None:
        text = "【收工回执】\n改动：只改了文件\n【/收工回执】"
        receipt = contract.parse_receipt(text)
        self.assertTrue(receipt.present)
        self.assertFalse(receipt.complete)
        self.assertEqual(set(receipt.missing_fields), {"项目记忆", "通用结论", "未确认"})

    def test_missing_receipt_guidance_names_session(self) -> None:
        note = contract.guidance_block(contract.parse_receipt("done, no receipt"), "session-123")
        self.assertIn("【收工回执】", note)
        self.assertIn("session-123", note)
        self.assertIn(contract.receipt_followup_task(), note)

    def test_receipt_without_closing_marker_still_parses(self) -> None:
        # observed in a real run: the agent opened the block and never closed it
        text = (
            "改完了\n【收工回执】\n改动：把标题改了\n项目记忆：已存 2 条\n"
            "通用结论：无\n未确认：没有跑测试\n```"
        )
        receipt = contract.parse_receipt(text)
        self.assertTrue(receipt.present)
        self.assertTrue(receipt.complete, receipt.missing_fields)
        self.assertEqual(receipt.fields["改动"], "把标题改了")

    def test_fullwidth_slash_tolerated(self) -> None:
        receipt = contract.parse_receipt("【收工回执】\n改动：a\n项目记忆：b\n通用结论：c\n未确认：d\n【／收工回执】")
        self.assertTrue(receipt.complete)

    def test_bold_and_bulleted_field_names_are_tolerated(self) -> None:
        # observed: the agent bolds field names or prefixes them with list markers
        text = (
            "结果如下\n【收工回执】\n- **改动**：追加一行\n1. 项目记忆：无\n"
            "* 通用结论：无\n- 未确认：无\n【/收工回执】"
        )
        receipt = contract.parse_receipt(text)
        self.assertTrue(receipt.complete, receipt.missing_fields)
        self.assertEqual(receipt.fields["改动"], "追加一行")

    def test_headerless_receipt_still_parses(self) -> None:
        # observed in a real run: a fenced block with the four fields, no header
        text = (
            "done.\n```text\n改动：追加了一行\n项目记忆：无\n"
            "通用结论：用 printf 追加更稳\n未确认：没提交\n```\n验收结果：ok"
        )
        receipt = contract.parse_receipt(text)
        self.assertTrue(receipt.present)
        self.assertTrue(receipt.complete, receipt.missing_fields)
        self.assertEqual(receipt.fields["项目记忆"], "无")

    def test_escaped_newlines_are_unescaped(self) -> None:
        # a tool result can carry the answer as an escaped string: literal \n instead of newlines
        text = ("OK\n\n【收工回执】\n改动：无\n项目记忆：无\n"
                "通用结论：dsh 运行时 的 bash 默认在会话工作区执行\n未确认：无\n【/收工回执】")
        receipt = contract.parse_receipt(text)
        self.assertTrue(receipt.complete, receipt.missing_fields)
        self.assertEqual(receipt.fields["改动"], "无")

    def test_appended_note_does_not_shadow_the_receipt(self) -> None:
        # our own footnote quotes 【收工回执】…【/收工回执】 with an empty body; the real
        # block above it must still be the one that is read
        text = (
            "done\n【收工回执】\n改动：a\n项目记忆：b\n通用结论：dsh 运行时 c\n未确认：d\n【/收工回执】"
            "\n\n[contract] 本轮没有【收工回执】。task 原样写：补交回执：只输出【收工回执】…【/收工回执】这一块。"
        )
        receipt = contract.parse_receipt(text)
        self.assertTrue(receipt.complete, receipt.missing_fields)
        self.assertEqual(receipt.fields["改动"], "a")

    def test_plain_text_is_not_a_receipt(self) -> None:
        self.assertFalse(contract.parse_receipt("改完了，跑过测试，没什么问题。").present)

    def test_template_states_the_general_criterion(self) -> None:
        template = contract.RECEIPT_TEMPLATE
        self.assertIn("格式要求", template)
        self.assertIn("执行环境", template)
        self.assertIn("交付前自查", template)
        self.assertIn(contract.RECEIPT_OPEN, template)
        self.assertIn(contract.RECEIPT_CLOSE, template)

    def test_template_is_six_lines_of_plain_text(self) -> None:
        block = [
            line for line in contract.RECEIPT_TEMPLATE.splitlines()
            if contract.RECEIPT_OPEN == line or contract.RECEIPT_CLOSE == line
            or line.split("：", 1)[0] in contract.RECEIPT_FIELDS
        ]
        self.assertEqual(len(block), 6)
        self.assertTrue(all("：" in line for line in block[1:-1]))

    def test_env_annotation_check(self) -> None:
        items = ["dsh 运行时里 python3 是 3.14.9", "系统级 nvidia 驱动是 550", "默认 python3 是 3.14.9"]
        self.assertEqual(contract.missing_env_annotation(items), ["默认 python3 是 3.14.9"])
        self.assertEqual(contract.missing_env_annotation([]), [])

    def test_project_scoped_filter(self) -> None:
        self.assertTrue(contract.project_scoped("本仓库用 unittest", "/home/dev/project/demo-repo"))
        self.assertTrue(contract.project_scoped("README 是中文文档", "/home/dev/project/demo-repo"))
        self.assertTrue(contract.project_scoped("改动集中在 /home/dev/project/demo-repo/src", "/home/dev/project/demo-repo"))
        self.assertFalse(contract.project_scoped("本机 node 在 nvm 下，PATH 需手动加", "/home/dev/project/demo-repo"))
        self.assertFalse(contract.project_scoped("同一目录并发跑 dsh headless 会返回空正文", "/home/dev/project/demo-repo"))

    def test_env_labelled_items_keep_their_paths(self) -> None:
        # real receipt from a run: labelled environment facts mentioning absolute
        # paths were demoted before; a label makes the path evidence, not leakage
        cwd = "/home/dev/project/demo-repo"
        for item in (
            "Hermes shell: PATH 里的 python3 指向 ~/.hermes/tools 下 Hermes 托管的工具链 (本次 3.14.9), 与 /usr/bin/python3 (3.13.5) 不同",
            "系统: /usr/bin/python3 软链到 python3.13 且为 3.13.5",
            "dsh 运行时: bash 工具默认在会话 workspace 执行",
        ):
            self.assertTrue(contract.env_labelled(item), item)
            self.assertFalse(contract.project_scoped(item, cwd), item)
        # naming the repository still wins over a label
        self.assertTrue(contract.project_scoped("Hermes shell: 在 demo-repo 下用 unittest", cwd))

    def test_generalizable_split_separates_items(self) -> None:
        receipt = contract.parse_receipt(
            "【收工回执】\n改动：a\n项目记忆：b\n"
            "通用结论：本仓库用 unittest；本机 node 在 nvm 下；本次改了 README\n未确认：d\n【/收工回执】"
        )
        kept, demoted = contract.generalizable_split(receipt, "/home/dev/project/demo-repo")
        self.assertEqual(kept, ["本机 node 在 nvm 下"])
        self.assertEqual(len(demoted), 2)

    def test_receipt_only_followup_detected(self) -> None:
        self.assertTrue(contract.is_receipt_only(contract.receipt_followup_task()))
        self.assertTrue(contract.is_receipt_only("只补【收工回执】，不要重做"))
        self.assertFalse(contract.is_receipt_only("改 bug\n【派活说明】x\n【验收】y"))
        self.assertFalse(contract.is_receipt_only("改 bug 并把回执写上"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
