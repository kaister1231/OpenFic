import json
from unittest.mock import patch

import pytest


def _make_state() -> dict:
    return {
        "session_id": "s1",
        "project_id": "proj-1",
        "model_config": {},
        "active_agent": None,
        "is_completed": False,
        "error": None,
        "retry_count": 0,
        "message_checkpoints": [],
        "user_request": "",
    }


def _valid_input() -> dict:
    return {
        "questions": [
            {
                "title": "风格选择",
                "description": "你希望用什么风格？",
                "options": [
                    {"label": "正式", "description": "正式严肃的风格"},
                    {"label": "轻松", "description": "轻松幽默的风格"},
                ],
            }
        ]
    }


class TestAskUser:
    async def test_ask_user_rejects_empty_questions(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            result = await tool.ainvoke({"questions": []})

        assert "参数校验失败" in result
        mock_interrupt.assert_not_called()

    async def test_ask_user_triggers_interrupt(self):
        from langgraph.errors import GraphInterrupt
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.side_effect = GraphInterrupt(())
            with pytest.raises(GraphInterrupt):
                await tool.ainvoke(_valid_input())

        mock_interrupt.assert_called_once()
        payload = mock_interrupt.call_args[0][0]
        assert payload["type"] == "ask_user"
        assert len(payload["questions"]) == 1
        serialized_payload = json.loads(json.dumps(payload))
        assert serialized_payload["questions"] == _valid_input()["questions"]

    async def test_ask_user_returns_response_after_resume(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        interrupt_response = {
            "action_type": "clarification",
            "action_id": "question-1",
            "answer": [{"question": "风格选择", "answer": "正式"}],
        }

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = interrupt_response
            result = await tool.ainvoke(_valid_input())

        data = json.loads(result)
        assert data == interrupt_response["answer"]

    async def test_ask_user_returns_user_skipped_result(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = {
                "action_type": "clarification",
                "action_id": "question-1",
                "answer": [],
                "skipped": True,
            }
            result = await tool.ainvoke(_valid_input())

        assert json.loads(result) == {
            "type": "control",
            "success": False,
            "status": "user_skipped",
            "message": "用户忽略了提问",
        }

    async def test_ask_user_accepts_more_than_five_questions(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        tool_input = {
            "questions": [
                {
                    "title": f"Q{i}",
                    "description": "desc",
                    "options": [
                        {"label": "A", "description": "a"},
                        {"label": "B", "description": "b"},
                    ],
                }
                for i in range(6)
            ]
        }
        interrupt_response = {
            "action_type": "clarification",
            "action_id": "question-1",
            "answer": [{"question": "Q0", "answer": "A"}],
        }

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = interrupt_response
            result = await tool.ainvoke(tool_input)

        assert json.loads(result) == interrupt_response["answer"]
        assert len(mock_interrupt.call_args[0][0]["questions"]) == 6

    async def test_ask_user_accepts_more_than_three_options(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        tool_input = {
            "questions": [
                {
                    "title": "Q",
                    "description": "desc",
                    "options": [
                        {"label": "A", "description": "a"},
                        {"label": "B", "description": "b"},
                        {"label": "C", "description": "c"},
                        {"label": "D", "description": "d"},
                    ],
                }
            ]
        }
        interrupt_response = {
            "action_type": "clarification",
            "action_id": "question-1",
            "answer": [{"question": "Q", "answer": "D"}],
        }

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = interrupt_response
            result = await tool.ainvoke(tool_input)

        assert json.loads(result) == interrupt_response["answer"]
        assert len(mock_interrupt.call_args[0][0]["questions"][0]["options"]) == 4

    async def test_ask_user_filters_blank_and_marker_only_options(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        tool_input = {
            "questions": [
                {
                    "title": "叙事视角",
                    "description": "请选择叙事视角",
                    "options": [
                        {"label": "", "description": ""},
                        {"label": "   ", "description": "空白"},
                        {"label": "(推荐)", "description": ""},
                        {"label": "（推荐）", "description": ""},
                        {"label": "[推荐]", "description": "仅标记"},
                        {"label": "【推荐】", "description": ""},
                        {"label": "(Recommended)", "description": ""},
                        {"label": " (推荐) (Recommended) ", "description": ""},
                        {"label": "  第一人称 (推荐)  ", "description": "  代入感更强  "},
                    ],
                }
            ]
        }

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = {
                "answer": [{"question": "叙事视角", "answer": "第一人称 (推荐)"}]
            }
            await tool.ainvoke(tool_input)

        payload_options = mock_interrupt.call_args[0][0]["questions"][0]["options"]
        assert payload_options == [
            {"label": "第一人称 (推荐)", "description": "代入感更强"},
        ]

    async def test_ask_user_deduplicates_options_and_prefers_description(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        tool_input = {
            "questions": [
                {
                    "title": "文风选择",
                    "description": "你希望用什么文风？",
                    "options": [
                        {"label": "正式", "description": ""},
                        {"label": "轻松 (推荐)", "description": "轻松幽默"},
                        {"label": "正式 (推荐)", "description": "正式严肃的风格"},
                        {"label": "轻松（推荐）", "description": "另一段描述"},
                        {"label": "  正式  ", "description": "更晚的描述"},
                    ],
                }
            ]
        }

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = {
                "answer": [{"question": "文风选择", "answer": "正式 (推荐)"}]
            }
            await tool.ainvoke(tool_input)

        payload_options = mock_interrupt.call_args[0][0]["questions"][0]["options"]
        assert payload_options == [
            {"label": "正式 (推荐)", "description": "正式严肃的风格"},
            {"label": "轻松 (推荐)", "description": "轻松幽默"},
        ]

    async def test_ask_user_allows_empty_options_after_sanitization(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        tool_input = {
            "questions": [
                {
                    "title": "开放问题",
                    "description": "请描述主角背景",
                    "options": [
                        {"label": "(推荐)", "description": ""},
                        {"label": "(推荐)", "description": ""},
                    ],
                }
            ]
        }

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = {
                "answer": [{"question": "开放问题", "answer": "自定义输入"}]
            }
            await tool.ainvoke(tool_input)

        payload_options = mock_interrupt.call_args[0][0]["questions"][0]["options"]
        assert payload_options == []

    async def test_ask_user_keeps_distinct_unicode_spellings(self):
        from app.agent_runtime.tools.impls.interaction.ask_user import AskUserTool

        tool = AskUserTool(_state=_make_state())
        tool_input = {
            "questions": [
                {
                    "title": "姓名拼写",
                    "description": "请选择角色姓氏拼写",
                    "options": [
                        {"label": "Weiß", "description": "德语原拼写"},
                        {"label": "Weiss", "description": "ASCII 拼写"},
                    ],
                }
            ]
        }

        with patch("app.agent_runtime.tools.impls.interaction.ask_user.interrupt") as mock_interrupt:
            mock_interrupt.return_value = {
                "answer": [{"question": "姓名拼写", "answer": "Weiß"}]
            }
            await tool.ainvoke(tool_input)

        payload_options = mock_interrupt.call_args[0][0]["questions"][0]["options"]
        assert payload_options == [
            {"label": "Weiß", "description": "德语原拼写"},
            {"label": "Weiss", "description": "ASCII 拼写"},
        ]
