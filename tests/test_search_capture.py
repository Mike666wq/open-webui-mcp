from __future__ import annotations

import base64

import httpx

from conftest import make_env


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


def _note(nid, title, md, updated_at=10, tags=None):
    return {
        "id": nid,
        "title": title,
        "data": {"content": {"md": md}},
        "tags": tags or [],
        "created_at": 1,
        "updated_at": updated_at,
    }


def _all_sources_handler(calls_log=None):
    """Shared handler for search_everywhere tests covering notes/knowledge/recordings."""

    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/notes/search":
            assert rec.params["query"] == "三次握手"
            return json_resp(
                {
                    "items": [
                        _note(
                            "n1",
                            "握手笔记",
                            "三次握手为什么需要三次？因为要确认双方收发能力。",
                            updated_at=30,
                        )
                    ],
                    "total": 1,
                }
            )
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/":
            assert rec.params == {"page": "1"}
            return json_resp({"items": [{"id": "k1", "name": "计算机网络"}], "total": 1})
        if rec.method == "POST" and rec.path == "/api/v1/retrieval/query/collection":
            assert rec.json["collection_names"] == ["k1"]
            assert rec.json["query"] == "三次握手"
            return json_resp(
                {
                    "documents": [["三次握手为什么是三次而不是两次"]],
                    "metadatas": [
                        [
                            {
                                "file_id": "f1",
                                "source": "handshake.md",
                                "start_index": 0,
                                "_chunk_hash": "h1",
                            }
                        ]
                    ],
                    "distances": [[0.2]],
                }
            )
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/k1/files":
            return json_resp(
                {
                    "items": [
                        {
                            "id": "f1",
                            "filename": "handshake.md",
                            "meta": {"name": "handshake.md", "size": 10},
                        }
                    ],
                    "total": 1,
                    "directories": [],
                }
            )
        if rec.method == "GET" and rec.path == "/api/v1/files/f1":
            return json_resp(
                {
                    "id": "f1",
                    "filename": "handshake.md",
                    "meta": {
                        "name": "handshake.md",
                        "size": 10,
                        "content_type": "text/markdown",
                    },
                }
            )
        if rec.method == "GET" and rec.path == "/api/v1/files/f1/data/content":
            padding = "填充文字" * 20
            return json_resp(
                {"content": "三次握手为什么是三次而不是两次\n" + padding + "\n补充：三次握手的第三步"}
            )
        if rec.method == "GET" and rec.path == "/api/v1/recordings/":
            return json_resp(
                [
                    {
                        "id": "r1",
                        "title": "网络课录音.m4a",
                        "state": "completed",
                        "note_id": "n2",
                        "created_at": 2,
                        "updated_at": 3,
                    }
                ]
            )
        if rec.method == "GET" and rec.path == "/api/v1/notes/n2":
            return json_resp(_note("n2", "录音转写", "老师讲了三次握手的过程", updated_at=3))
        raise AssertionError((rec.method, rec.path, rec.params))

    return handler


async def test_search_everywhere_all_sources_and_dedupe():
    tools, router, _ = make_env(_all_sources_handler())
    res = await tools["search_everywhere"]("三次握手", top_k=10)
    assert res["query"] == "三次握手"
    assert res["sources_requested"] == ["notes", "knowledge", "recordings"]
    kinds = [r["kind"] for r in res["results"]]
    assert "note" in kinds and "knowledge_chunk" in kinds and "recording" in kinds

    # every result carries the unified fields
    for r in res["results"]:
        assert r["id"] and r["title"] is not None and "url" in r
        assert "snippet" in r

    note = next(r for r in res["results"] if r["kind"] == "note")
    assert note["id"] == "n1"
    assert note["url"].endswith("/notes/n1")
    assert "三次握手" in note["snippet"]

    chunks = [r for r in res["results"] if r["kind"] == "knowledge_chunk"]
    via = sorted(c["via"] for c in chunks)
    # semantic chunk deduped the keyword hit inside its span -> 1 semantic + 1 keyword
    assert via == ["keyword", "semantic"]
    sem = next(c for c in chunks if c["via"] == "semantic")
    assert sem["score"] == 0.8
    assert sem["knowledge_id"] == "k1" and sem["file_id"] == "f1"
    assert sem["id"] == "h1"
    assert sem["url"] == "http://192.168.31.60:3000/workspace/knowledge/k1"

    rec_item = next(r for r in res["results"] if r["kind"] == "recording")
    assert rec_item["id"] == "r1"
    assert rec_item["note_id"] == "n2"
    assert rec_item["url"].endswith("/notes/recordings?id=r1")
    assert "三次握手" in rec_item["snippet"]

    status = res["source_status"]
    assert set(status) == {"notes", "knowledge", "recordings"}
    assert all(isinstance(status[s]["ms"], int) for s in status)
    assert status["notes"]["count"] == 1 and status["notes"]["total"] == 1
    assert status["knowledge"]["detail"]["semantic"]["count"] == 1
    assert status["knowledge"]["detail"]["keyword"]["count"] == 2
    assert status["recordings"]["count"] == 1
    assert "error" not in status


async def test_semantic_scores_preserve_knowledge_pages_and_rank_unified_hits():
    def handler(rec):
        assert rec.path == "/api/v1/retrieval/query/collection"
        return json_resp(
            {
                "documents": [["zero", "high", "legacy", "unknown"]],
                "metadatas": [[{"score": 0}, {"score": 0.92345}, {"score": "bad"}, None]],
                "distances": [[0, 0.92345, 0.2]],
            }
        )

    tools, _, _ = make_env(handler)
    page = await tools["search_knowledge"]("q", knowledge_ids=["k1"], top_k=2)
    assert [(r["score"], r["distance"]) for r in page["results"]] == [(0, 0), (0.9234, 0.92345)]
    assert page["has_more"] and page["next_offset"] == 2
    last = await tools["search_knowledge"]("q", knowledge_ids=["k1"], top_k=2, offset=2)
    assert [r["score"] for r in last["results"]] == [0.8, None]
    assert not last["has_more"] and last["next_offset"] is None

    unified = await tools["search_everywhere"]("q", sources="knowledge", knowledge_ids=["k1"], top_k=4)
    assert [(r["snippet"], r["score"]) for r in unified["results"]] == [
        ("high", 0.9234), ("legacy", 0.8), ("zero", 0), ("unknown", None)
    ]


async def test_hybrid_mode_uses_metadata_score_without_inverting_and_keeps_fields():
    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/k1/files":
            return json_resp(
                {
                    "items": [
                        {
                            "id": "f1",
                            "filename": "a.md",
                            "meta": {"name": "a.md", "size": 8},
                        }
                    ],
                    "total": 1,
                    "directories": [],
                }
            )
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/k1/documents/f1":
            return json_resp(
                {
                    "file_id": "f1",
                    "filename": "a.md",
                    "content": "plain text",
                    "version": "v1",
                    "attachments": [],
                    "index_state": "ready",
                }
            )
        if rec.method == "GET" and rec.path == "/api/v1/files/f1":
            return json_resp(
                {
                    "id": "f1",
                    "filename": "a.md",
                    "meta": {"name": "a.md", "size": 8, "content_type": "text/markdown"},
                }
            )
        if rec.method == "GET" and rec.path == "/api/v1/files/f1/data/content":
            return json_resp({"content": "plain text"})
        assert rec.method == "POST" and rec.path == "/api/v1/retrieval/query/collection"
        return json_resp(
            {
                "documents": [["hybrid chunk"]],
                "metadatas": [[{"score": 0.91, "file_id": "f1", "source": "a.md", "collection_name": "k1"}]],
                "distances": [[0.09]],
            }
        )

    tools, _, _ = make_env(handler)
    res = await tools["search_knowledge"]("q", knowledge_ids=["k1"], mode="hybrid", top_k=5)
    assert res["mode"] == "hybrid" and res["count"] == 1
    hit = res["results"][0]
    assert hit["via"] == "semantic" and hit["score"] == 0.91 and hit["distance"] == 0.09


def test_semantic_score_finite_edge_cases_and_fallback():
    from openwebui_mcp.tools.knowledge import _semantic_score

    assert _semantic_score({"score": 0}, 0.9) == 0.0
    assert _semantic_score({"score": 0.8}, 0.1) == 0.8
    assert _semantic_score({"score": True}, 0.25) == 0.75
    assert _semantic_score({"score": "0.8"}, 0.25) == 0.75
    assert _semantic_score({"score": float("nan")}, 0.25) == 0.75
    assert _semantic_score({"score": float("inf")}, 0.25) == 0.75
    assert _semantic_score({}, 0.25) == 0.75
    assert _semantic_score({}, bool(True)) is None
    assert _semantic_score({}, float("nan")) is None
    assert _semantic_score({}, None) is None
    assert _semantic_score(None, 0.25) == 0.75


async def test_search_everywhere_source_filter_and_snippets():
    tools, router, _ = make_env(_all_sources_handler())
    res = await tools["search_everywhere"]("三次握手", sources="notes", include_snippets=False)
    assert res["sources_requested"] == ["notes"]
    assert set(res["source_status"]) == {"notes"}
    assert res["results"] and all(r["kind"] == "note" for r in res["results"])
    assert all("snippet" not in r for r in res["results"])
    assert not any(c.path == "/api/v1/recordings/" for c in router.calls)
    assert not any(c.path.endswith("/query/collection") for c in router.calls)

    res2 = await tools["search_everywhere"]("三次握手", sources="notes|knowledge")
    assert res2["sources_requested"] == ["notes", "knowledge"]
    assert "recordings" not in res2["source_status"]

    for bad in ("", "  "):
        try:
            await tools["search_everywhere"](bad)
            raise AssertionError("expected ValueError")
        except ValueError:
            pass
    try:
        await tools["search_everywhere"]("x", sources="twitter")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "notes, knowledge, recordings" in str(exc)


async def test_search_everywhere_partial_failure_is_tolerated():
    def handler(rec):
        if rec.path == "/api/v1/notes/search":
            return json_resp({"detail": "db down"}, status=500)
        if rec.path == "/api/v1/knowledge/":
            return json_resp({"items": [{"id": "k1", "name": "KB"}], "total": 1})
        if rec.path == "/api/v1/retrieval/query/collection":
            return json_resp({"documents": [[]], "metadatas": [[]], "distances": [[]]})
        if rec.path == "/api/v1/knowledge/k1/files":
            return json_resp({"items": [], "total": 0, "directories": []})
        if rec.path == "/api/v1/recordings/":
            return json_resp(
                [{"id": "r1", "title": "报告录音", "created_at": 1, "updated_at": 1}]
            )
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["search_everywhere"]("报告", sources="notes,knowledge,recordings")
    status = res["source_status"]
    assert "error" in status["notes"]
    assert "db down" in status["notes"]["error"]
    assert status["knowledge"]["count"] == 0
    assert res["results"] and res["results"][0]["kind"] == "recording"


async def test_capture_to_note_with_tags_and_source():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/notes/create":
            return json_resp({"id": "n9", **rec.json, "created_at": 5, "updated_at": 6})
        if rec.method == "POST" and rec.path == "/api/v1/notes/n9/tags":
            return json_resp([{"id": "t", "name": rec.json["name"], "user_id": "u"}])
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    res = await tools["capture"](
        "第一行标题\n正文内容在这里",
        target="note",
        tags="a, b|a",
        source="alma",
    )
    assert res["target"] == "note"
    assert res["id"] == "n9" and res["note_id"] == "n9"
    assert res["title"] == "第一行标题"
    assert res["url"] == "http://192.168.31.60:3000/notes/n9"
    assert res["tags"] == ["a", "b"]
    assert res["meta"] == {"tags": ["a", "b"], "source": "alma"}

    create_call = next(c for c in router.calls if c.path == "/api/v1/notes/create")
    assert create_call.json["data"]["content"]["md"] == "第一行标题\n正文内容在这里"
    assert create_call.json["meta"]["tags"] == ["a", "b"]
    tag_calls = [c for c in router.calls if c.path == "/api/v1/notes/n9/tags"]
    assert [c.json["name"] for c in tag_calls] == ["a", "b"]

    # explicit title + serde of tags as list
    res2 = await tools["capture"]("正文", title="自定义标题", target="notes", tags=["x"])
    assert res2["title"] == "自定义标题"
    assert res2["tags"] == ["x"]


async def test_capture_to_note_tag_failure_is_nonfatal_and_validation():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/notes/create":
            return json_resp({"id": "n1", **rec.json, "created_at": 1, "updated_at": 2})
        if rec.method == "POST" and rec.path == "/api/v1/notes/n1/tags":
            return json_resp({"detail": "tag rejected"}, status=400)
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["capture"]("内容", target="note", tags=["bad"])
    assert res["note_id"] == "n1"
    assert res["tags"] == []
    assert res["tag_errors"] and res["tag_errors"][0]["tag"] == "bad"

    for kwargs in (
        {"text": "   ", "target": "note"},
        {"text": "x", "target": "knowledge"},
        {"text": "x", "target": "chat"},
    ):
        try:
            await tools["capture"](**kwargs)
            raise AssertionError(f"expected ValueError for {kwargs}")
        except ValueError:
            pass


async def test_capture_to_knowledge_uploads_and_waits_for_index():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/files/":
            assert rec.params["process"] == "true"
            return json_resp({"id": "f9", "filename": "我的笔记.md"})
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/file/add":
            assert rec.json["file_id"] == "f9" and rec.json["process"] is True
            assert rec.json["directory_id"] in ("d1", None)
            return json_resp({"name": "我的笔记.md"})
        if rec.method == "GET" and rec.path == "/api/v1/files/f9":
            return json_resp(
                {
                    "id": "f9",
                    "meta": {
                        "index_state": {"k1": {"state": "completed"}},
                        "status": "completed",
                        "collection_name": "k1",
                    },
                }
            )
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    res = await tools["capture"](
        "内容-2026 测试标记",
        title="我的笔记",
        target="knowledge",
        knowledge_id="k1",
        directory_id="d1",
        tags=["tag1"],
        wait_seconds=5,
    )
    assert res["target"] == "knowledge"
    assert res["id"] == "f9" and res["file_id"] == "f9"
    assert res["filename"] == "我的笔记.md"
    assert res["indexed"] is True and res["state"] == "completed"
    assert res["url"] == "http://192.168.31.60:3000/workspace/knowledge/k1"
    assert res["tags"] == [] and res["tags_supported"] is False
    assert "tags_note" in res
    upload = next(c for c in router.calls if c.path == "/api/v1/files/")
    assert "内容-2026 测试标记".encode("utf-8") in upload.content

    # no title -> generated text-<hex>.md file name
    res2 = await tools["capture"]("另一段", target="knowledge", knowledge_id="k1", wait_seconds=0)
    assert res2["filename"].startswith("text-") and res2["filename"].endswith(".md")


async def test_capture_url_fetches_and_saves():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/retrieval/process/url":
            assert rec.params == {"process": "false"}
            assert rec.json == {"url": "https://example.com/a"}
            return json_resp(
                {
                    "status": True,
                    "type": "web",
                    "name": "https://example.com/a",
                    "url": "https://example.com/a",
                    "content": "Example Domain\nThis domain is for use in examples.",
                }
            )
        if rec.method == "POST" and rec.path == "/api/v1/notes/create":
            return json_resp({"id": "n3", **rec.json, "created_at": 1, "updated_at": 2})
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    res = await tools["capture_url"]("https://example.com/a", target="note")
    assert res["note_id"] == "n3"
    assert res["source_url"] == "https://example.com/a"
    assert res["fetch_type"] == "web"
    assert res["meta"]["source"] == "url"
    create = next(c for c in router.calls if c.path == "/api/v1/notes/create")
    assert "Example Domain" in create.json["data"]["content"]["md"]

    try:
        await tools["capture_url"]("ftp://example.com")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


async def test_capture_audio_transcribes_then_saves_note():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/audio/transcriptions":
            return json_resp({"text": "你好，今天天气不错"})
        if rec.method == "POST" and rec.path == "/api/v1/notes/create":
            return json_resp({"id": "n4", **rec.json, "created_at": 1, "updated_at": 2})
        if rec.method == "POST" and rec.path == "/api/v1/notes/n4/tags":
            return json_resp([{"name": rec.json["name"]}])
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    b64 = base64.b64encode(b"RIFFfakewav").decode()
    res = await tools["capture_audio"](
        content_base64=b64,
        filename="memo.wav",
        language="zh",
        tags="语音",
    )
    assert res["transcription"] == "你好，今天天气不错"
    assert res["target"] == "note" and res["note_id"] == "n4"
    assert res["title"] == "你好，今天天气不错"
    assert res["audio"]["filename"] == "memo.wav"
    assert res["tags"] == ["语音"]
    create = next(c for c in router.calls if c.path == "/api/v1/notes/create")
    assert create.json["data"]["content"]["md"] == "你好，今天天气不错"
    assert b"memo.wav" in next(
        c for c in router.calls if c.path == "/api/v1/audio/transcriptions"
    ).content

    try:
        await tools["capture_audio"](content_base64="")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


async def test_list_recent_merges_and_sorts():
    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/notes/":
            return json_resp(
                [
                    _note("n1", "最新笔记", "内容1", updated_at=50),
                    _note("n2", "旧笔记", "内容2", updated_at=10),
                ]
            )
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/":
            return json_resp(
                {
                    "items": [
                        {"id": "k1", "name": "KB1"},
                        {"id": "k2", "name": "KB2"},
                    ],
                    "total": 2,
                }
            )
        if rec.path == "/api/v1/knowledge/k1/files":
            assert rec.params["order_by"] == "updated_at"
            assert rec.params["direction"] == "desc"
            return json_resp(
                {
                    "items": [
                        {
                            "id": "f1",
                            "filename": "a.md",
                            "meta": {"name": "a.md"},
                            "created_at": 1,
                            "updated_at": 100,
                        }
                    ],
                    "total": 1,
                }
            )
        if rec.path == "/api/v1/knowledge/k2/files":
            return json_resp(
                {
                    "items": [
                        {
                            "id": "f2",
                            "filename": "b.md",
                            "meta": {"name": "b.md"},
                            "created_at": 1,
                            "updated_at": 60,
                        }
                    ],
                    "total": 1,
                }
            )
        if rec.path == "/api/v1/recordings/":
            return json_resp(
                [
                    {
                        "id": "r1",
                        "title": "录音1",
                        "state": "completed",
                        "created_at": 80,
                        "updated_at": 80,
                    }
                ]
            )
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["list_recent"](limit=10)
    ids = [i["id"] for i in res["items"]]
    assert ids == ["f1", "r1", "f2", "n1", "n2"]
    assert res["count"] == 5
    assert res["per_kind"] == {"note": 2, "knowledge_file": 2, "recording": 1}
    assert res["items"][0]["kind"] == "knowledge_file"
    assert res["items"][0]["content_url"].endswith("/api/v1/files/f1/content")
    assert res["items"][1]["url"].endswith("/notes/recordings?id=r1")

    limited = await tools["list_recent"](limit=2, kinds="recording")
    assert len(limited["items"]) == 1 and limited["items"][0]["kind"] == "recording"

    only_notes = await tools["list_recent"](kinds="note")
    assert {i["kind"] for i in only_notes["items"]} == {"note"}

    try:
        await tools["list_recent"](kinds="chat")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


async def test_list_recent_normalizes_mixed_timestamps():
    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/notes/":
            # nanosecond epoch (seen on real notes updated by open-webui) = 1797390048.9s
            return json_resp(
                [
                    {
                        "id": "n_ns",
                        "title": "纳秒时间戳笔记",
                        "data": {"content": {"md": "x"}},
                        "created_at": 1797390048941748394,
                        "updated_at": 1797390048941748394,
                    }
                ]
            )
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/":
            return json_resp({"items": [{"id": "k1", "name": "KB"}], "total": 1})
        if rec.path == "/api/v1/knowledge/k1/files":
            # newer (1797390100s) but a much smaller raw integer than the ns note
            return json_resp(
                {
                    "items": [
                        {
                            "id": "f_new",
                            "filename": "new.md",
                            "meta": {"name": "new.md"},
                            "created_at": 1,
                            "updated_at": 1797390100,
                        }
                    ],
                    "total": 1,
                }
            )
        if rec.path == "/api/v1/recordings/":
            return json_resp([])
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["list_recent"](limit=10)
    assert [i["id"] for i in res["items"]] == ["f_new", "n_ns"]


async def test_get_note_fetches_note_tags():
    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/notes/n1":
            return json_resp(_note("n1", "笔记", "内容"))
        if rec.method == "GET" and rec.path == "/api/v1/notes/n1/tags":
            return json_resp([{"id": "t1", "name": "标签A"}, {"id": "t2", "name": "x"}])
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    got = await tools["get_note"]("n1")
    assert got["tags"] == ["标签A", "x"]


async def test_get_overview_counts_and_partial_error():
    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/":
            return json_resp(
                {
                    "items": [
                        {"id": "k1", "name": "KB1", "file_count": 3, "updated_at": 20},
                        {"id": "k2", "name": "KB2", "file_count": 4, "updated_at": 30},
                    ],
                    "total": 2,
                }
            )
        if rec.path == "/api/v1/notes/search":
            assert rec.params == {"page": "1"}
            return json_resp(
                {
                    "items": [_note("n1", "最新", "内容", updated_at=99)],
                    "total": 66,
                }
            )
        if rec.path == "/api/v1/recordings/":
            return json_resp(
                [
                    {
                        "id": "r1",
                        "title": "录音1",
                        "state": "completed",
                        "created_at": 70,
                        "updated_at": 70,
                    },
                    {"id": "r0", "title": "录音0", "state": "completed"},
                ]
            )
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    ov = await tools["get_overview"]()
    assert ov["knowledge"]["count"] == 2
    assert ov["knowledge"]["total_files"] == 7
    assert ov["knowledge"]["bases"][0]["url"].endswith("/workspace/knowledge/k1")
    assert ov["notes"]["count"] == 66
    assert ov["notes"]["latest"]["id"] == "n1"
    assert ov["recordings"]["count"] == 2 and ov["recordings"]["capped"] is False
    assert ov["recordings"]["latest"]["id"] == "r1"
    assert ov["totals"] == {
        "knowledge_bases": 2,
        "knowledge_files": 7,
        "notes": 66,
        "recordings": 2,
    }
    assert "errors" not in ov

    def failing_notes(rec):
        if rec.path == "/api/v1/notes/search":
            return json_resp({"detail": "boom"}, status=500)
        return handler(rec)

    tools2, _, _ = make_env(failing_notes)
    ov2 = await tools2["get_overview"]()
    assert "notes" in ov2["errors"]
    assert ov2["knowledge"]["count"] == 2
    assert ov2["notes"] is None
    assert ov2["totals"]["notes"] is None
