from harness.vm_feed import format_feed_line


def test_project_phase_feed_line():
    event = {"kind": "project_phase", "at": 0,
             "payload": {"phase": "writer", "task": "/tmp/task", "writer_base": "checkpoint-3"}}
    assert format_feed_line(event).startswith("phase writer")
    assert "task=task" in format_feed_line(event)


def test_tool_result_feed_line():
    event = {"kind": "tool_result", "at": 0, "payload": {
        "name": "run_cmd",
        "receipt": {"is_error": False, "value": {"command_id": "wheel", "status": "done"}}}}
    assert format_feed_line(event) == "action run_cmd wheel done"


def test_detail_only_events_are_omitted():
    event = {"kind": "message", "at": 0, "payload": {"session": "w", "message": {"role": "user"}}}
    assert format_feed_line(event) is None


def test_research_review_feed_line_accepts_string_result():
    event = {"kind": "research_review", "at": 0, "payload": {"result": "approve", "verdict": "approve"}}
    assert format_feed_line(event) == "subphase research_review verdict=approve"
    event = {"kind": "research_review", "at": 0, "payload": {"result": "legacy string only"}}
    assert format_feed_line(event) == "subphase research_review verdict=?"
