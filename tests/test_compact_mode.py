"""精简模式：候选/诊断/结论照常、复核依据持久化、排除明细按需且与完整报告一致。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.engine import exclusions_from_full_report
from app.main import create_app
from app.seed import build_seed, headline_inline_payload_full
from app.store import Store

RESOLVER = "resolver-shanghai-01"
INCIDENT = {"root_qname": "www.example.test", "wrong_values": ["203.0.113.66"]}


def compact_body(**extra) -> dict:
    body = {"title": "精简排查", "resolver_id": RESOLVER, "incident": INCIDENT, "report_mode": "compact"}
    body.update(extra)
    return body


def candidate_tuples(report: dict) -> list[tuple]:
    return [
        (s["segment_id"], g["generation_id"], e["instance_id"], e["version_id"], e["retrieval_time"])
        for s in report["segments"] for g in s["generations"] for e in g["explanations"]
    ]


# ---------------------------------------------------------------------------
# 精简首报：候选 / 诊断 / 结论照常，排除明细不内联
# ---------------------------------------------------------------------------

def test_compact_first_report_keeps_candidates_diagnostics_and_conclusion(seeded_client):
    r = seeded_client.post("/api/v1/investigations", json=compact_body())
    assert r.status_code == 200, r.text
    rep = r.json()

    assert rep["report_mode"] == "compact"
    assert rep["review_basis_id"].startswith("rb-")
    assert rep["exclusions"]["included"] is False
    assert rep["exclusions"]["excluded_version_count"] > 0
    assert rep["exclusions"]["exclusions_url"].endswith(f"/{rep['investigation_id']}/exclusions")

    # 匹配候选、段状态、诊断类型与中文结论照常给出
    assert candidate_tuples(rep)
    assert any(s["status"] == "explained" for s in rep["segments"])
    assert {"CROSS_INSTANCE_RETRIEVAL", "WRONG_ANSWER_ATTRIBUTED", "MISSING_INSTANCE_HISTORY",
            "HISTORY_RECORD_MISMATCH", "CAPTURE_CONFLICT_OVERLAPPING_GENERATIONS"} <= {
        f["code"] for f in rep["findings"]}
    assert "跨实例取回" in rep["conclusion"]
    # 排除明细（被排除版本及理由）不在首报中内联
    for seg in rep["segments"]:
        for gen in seg["generations"]:
            assert "rejected_candidates" not in gen
            assert "near_misses" not in gen
    assert all("closest_versions" not in f["details"] for f in rep["findings"])

    # 默认仍给完整报告：同样请求不指定 report_mode 时含排除明细
    full = seeded_client.post("/api/v1/investigations",
                              json={"resolver_id": RESOLVER, "incident": INCIDENT}).json()
    assert full["report_mode"] == "full"
    assert any(g["rejected_candidates"] for s in full["segments"] for g in s["generations"])


def test_compact_matches_full_report_on_same_data_and_options(seeded_client):
    full = seeded_client.post("/api/v1/investigations",
                              json={"resolver_id": RESOLVER, "incident": INCIDENT}).json()
    compact = seeded_client.post("/api/v1/investigations", json=compact_body()).json()

    assert compact["report_set_id"] == full["report_set_id"]
    assert compact["summary"] == full["summary"]
    assert compact["conclusion"] == full["conclusion"]
    assert compact["chains"] == full["chains"]
    assert candidate_tuples(compact) == candidate_tuples(full)
    assert {f["code"] for f in compact["findings"]} == {f["code"] for f in full["findings"]}
    assert [(f["code"], f["message"]) for f in compact["findings"]] == \
           [(f["code"], f["message"]) for f in full["findings"]]

    ex = seeded_client.get(compact["exclusions"]["exclusions_url"]).json()
    assert ex["generated_from"] == "review_basis"
    # 与同样资料、同样选项生成的完整报告逐行一致
    assert ex["exclusions"] == exclusions_from_full_report(full)


# ---------------------------------------------------------------------------
# 按报告号 / 缓存代 / 权威实例 / 时段端点查被排除版本与理由
# ---------------------------------------------------------------------------

def test_exclusions_filters_by_generation_instance_and_time_window(seeded_client):
    compact = seeded_client.post("/api/v1/investigations", json=compact_body()).json()
    url = compact["exclusions"]["exclusions_url"]

    by_gen = seeded_client.get(url, params={"generation_id": "seg-2-gen-1"}).json()
    assert by_gen["count"] >= 1
    assert all(row["generation_id"] == "seg-2-gen-1" for row in by_gen["exclusions"])
    assert all(row["failure_reasons"] for row in by_gen["exclusions"])
    assert all(row["reason_text"] for row in by_gen["exclusions"])

    by_inst = seeded_client.get(url, params={"instance_id": "auth-a-02"}).json()
    assert by_inst["count"] == 1
    row = by_inst["exclusions"][0]
    assert row["instance_id"] == "auth-a-02" and row["version_id"] == "a-bad-v1"
    assert "VALUE_MISMATCH" in row["failure_reasons"]

    # 时段端点：版本生效窗口与查询窗口不相交即剔除
    windowed = seeded_client.get(url, params={
        "effective_from": "2026-12-06T06:00:00Z",
        "effective_to": "2026-12-06T08:00:00Z",
    }).json()
    ids = {r["version_id"] for r in windowed["exclusions"]}
    assert "a-bad-v1" not in ids            # 01:00-05:00 已结束
    assert {"a-good-v1", "mm-v1", "c-backup-v1", "cf-v1"} <= ids  # 窗口延伸到 12:00 / 次日

    bad = seeded_client.get(url, params={"qtype": "TXT"})
    assert bad.status_code == 200 and bad.json()["count"] == 0


def test_exclusions_time_window_uses_half_open_boundary(seeded_client):
    compact = seeded_client.post("/api/v1/investigations", json=compact_body()).json()
    url = compact["exclusions"]["exclusions_url"]
    boundary = seeded_client.get(url).json()["window_boundary"]
    assert boundary == "half_open"
    # a-bad-v1 生效至 05:00Z；查询窗口从 05:00Z 起（半开）不应再相交
    at_end = seeded_client.get(url, params={"effective_from": "2026-12-06T05:00:00Z"}).json()
    assert "a-bad-v1" not in {r["version_id"] for r in at_end["exclusions"]}


def test_exclusions_for_missing_report_is_404(client):
    r = client.get("/api/v1/investigations/inv-nope/exclusions")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "INVESTIGATION_NOT_FOUND"


def test_inline_compact_report_supports_exclusions(client):
    payload = headline_inline_payload_full()
    payload["report_mode"] = "compact"
    rep = client.post("/api/v1/investigations", json=payload).json()
    assert rep["report_set_id"].startswith("rs-inline-")
    ex = client.get(rep["exclusions"]["exclusions_url"]).json()
    assert ex["count"] >= 1 and ex["report_set_inline"] is True
    assert all(r["qname"] in ("www.example.test", "cdn.example.net") for r in ex["exclusions"])


# ---------------------------------------------------------------------------
# 更正权威历史 / 替换抓包 / 重启后，仍按当次资料与口径追查
# ---------------------------------------------------------------------------

def test_correction_after_compact_keeps_original_exclusions(client):
    client.post("/api/v1/demo/load-seed")
    compact = client.post("/api/v1/investigations", json=compact_body()).json()
    url = compact["exclusions"]["exclusions_url"]
    before = client.get(url).json()
    assert before["report_set_id"] == compact["report_set_id"]
    old_bad = next(r for r in before["exclusions"] if r["version_id"] == "a-bad-v1")

    # 更正权威历史：错误版本 TTL 300 → 240（并调整生效时段）
    corr = {"qname": "cdn.example.net", "qtype": "A", "value": "203.0.113.66",
            "ttl": 240, "valid_from": "2026-12-06T01:00:00Z",
            "valid_to": "2026-12-06T05:00:00Z", "reason": "权威日志补证"}
    rc = client.put("/api/v1/history/auth-a-02/a-bad-v1", json=corr)
    assert rc.status_code == 200, rc.text

    # 旧精简报告的排除明细仍按当次资料（旧 TTL 与旧报告集合）
    after = client.get(url).json()
    assert after["exclusions"] == before["exclusions"]
    assert after["report_set_id"] == compact["report_set_id"]
    assert next(r for r in after["exclusions"] if r["version_id"] == "a-bad-v1")["ttl_original"] == 300

    # 新排查看得到更正后的 TTL（默认完整模式）
    newer = client.post("/api/v1/investigations", json={"resolver_id": RESOLVER, "incident": INCIDENT}).json()
    assert newer["report_set_id"] != compact["report_set_id"]
    new_bad = next(r for s in newer["segments"] for g in s["generations"]
                   for r in g["rejected_candidates"] if r["version_id"] == "a-bad-v1")
    assert new_bad["ttl_original"] == 240


def test_capture_replace_after_compact_keeps_original_exclusions(client):
    client.post("/api/v1/demo/load-seed")
    compact = client.post("/api/v1/investigations", json=compact_body()).json()
    url = compact["exclusions"]["exclusions_url"]
    before = client.get(url).json()

    # 替换抓包：只留主链路 CNAME 一条，当前解析器摘要整体改变
    client.post("/api/v1/captures", json={
        "resolver_id": RESOLVER, "mode": "replace",
        "observations": [{"observation_id": "only", "ts": "2026-12-06T02:01:00Z",
                          "qname": "www.example.test", "qtype": "CNAME",
                          "value": "cdn.example.net", "ttl_remaining": 540}]})
    after = client.get(url).json()
    assert after["exclusions"] == before["exclusions"]
    assert after["filters"]["instance_id"] is None

    # 新排查基于替换后的抓包（只剩 CNAME 段）
    newer = client.post("/api/v1/investigations", json={"resolver_id": RESOLVER}).json()
    assert newer["summary"]["observation_count"] == 1
    assert newer["summary"]["segment_count"] == 1


def test_restart_preserves_compact_basis_and_exclusions(tmp_path):
    state = tmp_path / "state.json"
    s1 = Store(state_file=state)
    s1.reset_with_seed(build_seed())
    app1 = create_app(store=s1, seed_on_start=False)
    with TestClient(app1) as c1:
        compact = c1.post("/api/v1/investigations", json=compact_body()).json()
        inv_id = compact["investigation_id"]
        rs_id = compact["report_set_id"]
        before = c1.get(compact["exclusions"]["exclusions_url"]).json()

        # 重启前先更正历史，确保重启后仍按当次快照而不是最新历史
        c1.put("/api/v1/history/auth-a-02/a-bad-v1", json={
            "qname": "cdn.example.net", "qtype": "A", "value": "203.0.113.66",
            "ttl": 240, "valid_from": "2026-12-06T01:00:00Z",
            "valid_to": "2026-12-06T05:00:00Z"})

    # 重新打开状态文件（模拟容器重启）
    s2 = Store(state_file=state)
    app2 = create_app(store=s2, seed_on_start=False)
    with TestClient(app2) as c2:
        assert s2.current_report_set().id != rs_id  # 当前集合已是更正后的
        after = c2.get(f"/api/v1/investigations/{inv_id}/exclusions").json()
        assert after["generated_from"] == "review_basis"
        assert after["exclusions"] == before["exclusions"]
        assert after["report_set_id"] == rs_id
        assert next(r for r in after["exclusions"]
                    if r["version_id"] == "a-bad-v1")["ttl_original"] == 300
        # 精简报告本身也可按 ID 取回，且已有完整报告照常查询
        assert c2.get(f"/api/v1/investigations/{inv_id}").json()["report_mode"] == "compact"
        state_payload = json.loads(state.read_text(encoding="utf-8"))
        assert compact["review_basis_id"] in state_payload["review_bases"]


def test_list_reports_filter_by_mode_and_full_reports_unchanged(seeded_client):
    full = seeded_client.post("/api/v1/investigations",
                              json={"resolver_id": RESOLVER, "incident": INCIDENT}).json()
    compact = seeded_client.post("/api/v1/investigations", json=compact_body()).json()

    modes = {r["investigation_id"]: r["report_mode"]
             for r in seeded_client.get("/api/v1/investigations").json()["investigations"]}
    assert modes[full["investigation_id"]] == "full"
    assert modes[compact["investigation_id"]] == "compact"

    only_compact = seeded_client.get("/api/v1/investigations", params={"report_mode": "compact"}).json()
    assert compact["investigation_id"] in {r["investigation_id"] for r in only_compact["investigations"]}
    assert full["investigation_id"] not in {r["investigation_id"] for r in only_compact["investigations"]}

    # 已有完整报告照常按 ID 查询，且其排除明细直接取自存储的完整报告
    old = seeded_client.get(f"/api/v1/investigations/{full['investigation_id']}").json()
    assert old["report_mode"] == "full"
    ex = seeded_client.get(f"/api/v1/investigations/{full['investigation_id']}/exclusions").json()
    assert ex["generated_from"] == "stored_full_report"
    assert ex["exclusions"] == exclusions_from_full_report(old)

    bad = seeded_client.get("/api/v1/investigations", params={"report_mode": "weird"})
    assert bad.status_code == 422
