"""S15. Only synthetic, local study state and normalized proposals."""
from types import SimpleNamespace


from app.tally.contracts import digest
from app.tally.host.learn_decision import executable_choices
from app.tally.host.learn_knowledge import Knowledge, offered_choices
from app.tally.host.learn_review import differing, effects
from app.tally.host.learn_sources import Sources
from app.tally.tsm.knowledge import Proposal


def atom(field, op, *values):
    return dict(field=field, op=op, values=list(values))


def offer(field="温度", threshold=6, *, name="冷藏箱件数"):
    question = f"第一输入的{field}按哪个条件计入？"
    return Proposal(name=name, unit="件", axes={}, question=question,
                    fact=dict(table="T1", keys=["编号"], day="日期"),
                    variants=[dict(meaning=f"{field} {symbol} {threshold}", quote=f"{field}限值",
                                   left=dict(op="count", where=[[atom(field, op, threshold)]]))
                              for op, symbol in (("ge", ">="), ("gt", ">"))]).wire()


def turn(state, revision, **incoming):
    info = SimpleNamespace(uid="local-study", actor="local-owner", revision=revision, incoming=incoming)
    return Knowledge(state, info, Sources(state))


def save(memory, state):
    review = SimpleNamespace(gaps=[], claims=[], restricted=[], exempt=set())
    memory.save(state, review)
    return state


def asked(prop, materials=None):
    field = prop["variants"][0]["left"]["where"][0][0]["field"]
    state = dict(materials=materials or f"{field}限值待确认。", object="local-object",
                 tables={"T1": {"columns": {"编号": "TEXT", "日期": "DATE", field: "INT"}}})
    memory = turn(state, 1)
    plans = effects(prop)
    item = memory.issue("left." + field, "decision", prop["question"], paths=differing(plans), options=plans)
    memory.asked(item, prop["question"])
    state.update(proposal=prop, question=prop["question"], progress={"issue_id": item["id"]})
    return save(memory, state)


def test_original_display_survives_draft_reordering_and_rejects_damaged_event():
    prop = offer()
    state = asked(prop)
    original = executable_choices(prop)
    for i, variant in enumerate(prop["variants"]):
        variant["meaning"] = "错误说明"
        assert original[i]["id"] == digest(effects(prop)[i])
        assert original[i]["paths"] == ["left.温度"]
    assert executable_choices(prop) == original
    prop["variants"].reverse()
    uid = state["progress"]["issue_id"]
    display = offered_choices(state, uid)
    assert display["revision"] == 1 and display["question"] == prop["question"]
    assert display["execution"] == original
    assert [x["number"] for x in original] == [1, 2]
    assert "≥ 6" in original[0]["summary"] and "> 6" in original[1]["summary"]
    event = next(e for e in state["knowledge"]["events"] if e["kind"] == "options")
    event["value"]["variants"].reverse()
    assert offered_choices(state, uid) is None


def test_readable_ratio_includes_common_scope_full_values_and_branch_relationship():
    prop = offer("航程", 31, name="航运燃料分摊率")
    for option in prop["variants"]:
        option["population"] = [[atom("港区", "in", "A", "A，B", "旧港 ")],
                                [atom("航线", "ne", "B"), atom("舱号", "present")]]
        option["left"].update(op="sum", field="燃料")
        option["right"] = dict(op="sum", field="里程", where=[[atom("取消", "is_null")]])
    choice = executable_choices(prop)[0]
    assert choice["paths"] == ["left.航程"]
    assert '总体 （"港区" 属于 ["A","A，B","旧港 "]） 或 （"航线" ≠ "B" 且 "舱号" 非空）' in choice["summary"]
    assert '分子 对 "燃料" 求和（条件 "航程" ≥ 31）' in choice["summary"]
    assert '分母 对 "里程" 求和（条件 "取消" 为空）' in choice["summary"]


def test_same_atoms_different_logic_and_no_op_text_edits():
    prop = offer()
    first, second = prop["variants"]
    a, b = atom("温度", "lt", 2), atom("批次", "not_in", "D", "F")
    first["left"]["where"] = [[a, b]]
    second["left"]["where"] = [[a], [b]]
    choices = executable_choices(prop)
    assert choices[0]["paths"] == choices[1]["paths"] == ["left.$logic"]
    assert choices[0]["id"] != choices[1]["id"]
    assert " 且 " in choices[0]["summary"] and " 或 " in choices[1]["summary"]
    second["left"]["where"] = [[b, a]]
    choices = executable_choices(prop)
    assert choices[0]["paths"] == [] and choices[0]["id"] == choices[1]["id"]
