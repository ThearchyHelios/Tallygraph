from io import BytesIO

from docx import Document

from tests.test_attribution_plans import PATH, api, prepare
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def test_word_text_and_offline_manual_edit(iso_env):
    _, client, _ = iso_env
    key, draft = await prepare(client)
    doc = Document()
    doc.add_paragraph("按月核对新增会员，推荐渠道用于排查。")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "不计体验账号"
    data = BytesIO()
    doc.save(data)
    extracted = await api(client, "POST", PATH + "/document", files={"file": (
        "运营手册.docx", data.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    assert "新增会员" in extracted["text"] and "不计体验账号" in extracted["text"]
    assert (await client.post(PATH + "/document", files={"file": ("错误.docx", b"oops")})).status_code == 422
    r = await client.post(PATH + "/assist", json={"metric_key": key, "mode": "extract", "draft": draft,
                                                  "document": extracted["text"]})
    assert r.status_code == 503 and "模型" in r.text
    assert (await api(client, "GET", PATH))["plans"] == []
    saved = await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    assert saved["draft"]["title"] == draft["title"]


async def test_incomplete_model_answer_preserves_business_mappings():
    from types import SimpleNamespace
    from app.modeling.analyzer import _run_modeling_llm_assist

    class Incomplete:
        async def ainvoke(self, messages):
            return SimpleNamespace(content='{"terms":[')

    result, audit = await _run_modeling_llm_assist(
        chat_model=Incomplete(), model_meta={}, authorized_tables={"sales": ["total"]},
        docs=[SimpleNamespace(title="经营规范", raw_text="按支付日结算", version_label="一版")],
    )
    assert not result["metric_proposals"]
    assert audit["status"] == "llm_failed_fallback" and audit["fallback_reason"] == "invalid_json_output"
