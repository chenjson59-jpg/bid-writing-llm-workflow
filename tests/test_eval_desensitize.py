"""T-060 确定性脱敏引擎测试（零网络纯函数）。"""
from __future__ import annotations

from eval.desensitize import desensitize


def test_phone_mobile_landline_400_are_masked():
    text = "手机 13812345678，电话 010-66889900，热线 400-800-1234。"
    result = desensitize(text)
    assert "13812345678" not in result.text
    assert "010-66889900" not in result.text
    assert "400-800-1234" not in result.text
    assert result.text.count("【电话A】") == 1
    assert "【电话B】" in result.text and "【电话C】" in result.text
    assert result.mapping["phone"]["13812345678"] == "【电话A】"


def test_same_value_gets_stable_pseudonym():
    text = "联系 13812345678，再次联系 13812345678。"
    result = desensitize(text)
    assert result.text == "联系 【电话A】，再次联系 【电话A】。"
    assert len(result.mapping["phone"]) == 1


def test_email_masked():
    text = "邮箱 abc.test@example.com 收。"
    result = desensitize(text)
    assert "abc.test@example.com" not in result.text
    assert "【邮箱A】" in result.text
    assert result.mapping["email"]["abc.test@example.com"] == "【邮箱A】"


def test_id_card_and_bank_card_masked():
    text = "身份证 110105199003071234，账号 6222021234567890123。"
    result = desensitize(text)
    assert "110105199003071234" not in result.text
    assert "6222021234567890123" not in result.text
    assert "【证件A】" in result.text
    assert "【账号A】" in result.text


def test_entities_longest_literal_first_and_stable():
    text = "中央财经大学发布，中央财经大学沙河校区，另见财经大学。"
    entities = {"org": ["财经大学", "中央财经大学"]}
    result = desensitize(text, entities=entities)
    assert "中央财经大学" not in result.text
    assert "【单位A】发布，【单位A】沙河校区" in result.text
    # 短串作为长串子串时不单独再替换；独立出现才替换
    assert result.text.endswith("另见【单位B】。")
    assert result.mapping["org"]["中央财经大学"] == "【单位A】"


def test_contact_person_only_masked_with_label():
    text = "项目联系人：李建国。投标人李建国无需重复填写。"
    result = desensitize(text)
    assert "李建国" not in result.text
    assert "项目联系人：【联系人A】" in result.text
    # 无「联系人」标签引导的同名文本同样进入同一稳定映射
    assert "【联系人A】无需重复填写" in result.text


def test_budget_amount_masked_but_score_preserved():
    text = "预算金额 331.000000 万元；价格分 30 分，技术分 35 分。"
    result = desensitize(text)
    assert "331.000000" not in result.text
    assert "【金额A】 万元" in result.text
    assert "30 分" in result.text and "35 分" in result.text


def test_project_no_entity_masked_and_no_residual():
    text = "项目编号 GC-HGX261607，编号 GC-HGX261607 重复出现。"
    entities = {"project_no": ["GC-HGX261607"]}
    result = desensitize(text, entities=entities)
    assert "GC-HGX261607" not in result.text
    assert result.text.count("【编号A】") == 2


def test_deterministic_across_runs():
    text = "电话 13812345678，邮箱 a@b.cn，预算 12.5 万元。"
    first = desensitize(text)
    second = desensitize(text)
    assert first.text == second.text
    assert first.mapping == second.mapping


def test_result_counters_match_mapping():
    text = "13812345678 与 13900000000"
    result = desensitize(text)
    assert result.counts["phone"] == 2
    assert len(result.mapping["phone"]) == 2


def test_empty_text_is_safe():
    result = desensitize("")
    assert result.text == ""
    assert result.counts == {}

def test_blank_contact_field_does_not_capture_next_line_label():
    text = "联系人：\n地址：某市某路 1 号\n项目联系人：刘士伟\n电话 010-55604414。"
    result = desensitize(text)
    assert "刘士伟" not in result.text
    assert "【联系人A】" in result.text
    # 空联系人字段不得跨行吞掉下一行的「地址」标签
    assert "联系人B" not in result.text
    assert "地址：某市某路 1 号" in result.text
    assert set(result.mapping.get("person", {})) == {"刘士伟"}


def test_contact_name_stopwords_are_not_treated_as_person():
    text = "联系人：电话\n联系人：姓名"
    result = desensitize(text)
    assert "person" not in result.mapping
    assert result.text == text

def test_project_leader_name_is_masked():
    text = "项目联系人：刘士伟\n项目负责人：侯凤成\n电话 010-62289113。"
    result = desensitize(text)
    assert "刘士伟" not in result.text and "侯凤成" not in result.text
    persons = result.mapping["person"]
    assert set(persons) == {"刘士伟", "侯凤成"}
    assert result.text.count("【联系人") == 2

def test_equal_length_contact_names_follow_text_order():
    # 同长度姓名的假名必须按文本首次出现顺序分配，不受 set 哈希迭代序（PYTHONHASHSEED）影响
    text = "项目联系人：刘士伟\n项目负责人：侯凤成\n电话 010-62289113。"
    result = desensitize(text)
    assert result.mapping["person"] == {"刘士伟": "【联系人A】", "侯凤成": "【联系人B】"}
    assert "【联系人A】" in result.text and "【联系人B】" in result.text

def test_contact_label_with_internal_spaces_is_masked():
    # PDF 抽取常把「联系人」拆成「联  系  人」；标签字间水平空白不得阻断人名捕获，
    # 但冒号后仍不跨行，空白模板字段语义不变
    text = "联  系  人：吴寒\n电  话：010-55533669\n联系人：\n地址：某市某路 1 号"
    result = desensitize(text)
    assert "吴寒" not in result.text
    assert "【联系人A】" in result.text
    # 空联系人字段仍不得跨行吞掉下一行地址标签
    assert "地址：某市某路 1 号" in result.text
    assert set(result.mapping.get("person", {})) == {"吴寒"}

def test_contact_enumeration_names_all_masked():
    # 联系人标签后顿号枚举的多个人名均须捕获，不能只留首个；冒号后仍不跨行
    text = "项目联系人：何江敏、周满堂\n联系人： 杨珊珊、李章兴\n联系人：\n地址：某市某路 1 号"
    result = desensitize(text)
    for name in ("何江敏", "周满堂", "杨珊珊", "李章兴"):
        assert name not in result.text
    assert set(result.mapping["person"]) == {"何江敏", "周满堂", "杨珊珊", "李章兴"}
    # 空联系人字段不得跨行吞掉下一行地址
    assert "地址：某市某路 1 号" in result.text


def test_contact_enumeration_stops_before_following_contact_field():
    # PDF 抽取中姓名后可能直接接「联系电话」标签，枚举人名不得吞掉标签首字
    text = "联系人：何江敏、周满堂联系电话：010-69248172"
    result = desensitize(text)
    assert "何江敏" not in result.text and "周满堂" not in result.text
    assert "周满堂联" not in result.mapping["person"]
    assert set(result.mapping["person"]) == {"何江敏", "周满堂"}
    assert "联系电话：【电话A】" in result.text


def test_label_anchored_bare_landline_is_masked():
    # 无区号 7-8 位座机仅在电话类标签后捕获；无标签的裸数字不得误判
    text = "监督电话（如有）： 69057236\n电话： 010-69036899\n发货数量 69057236 件。"
    result = desensitize(text)
    lines = result.text.splitlines()
    # 标签锚定的无区号座机与 010 座机均脱敏
    assert "69057236" not in lines[0] and "010-69036899" not in lines[1]
    # 无标签的同形裸数字必须保留，不得误判为电话
    assert lines[2] == "发货数量 69057236 件。"
    assert result.mapping["phone"]["69057236"]


def test_yuan_denominated_budget_amount_is_masked():
    # 标签锚定的「元」计价预算金额入金额映射；售价 0 元、人均标准等非预算金额保持原文
    text = (
        "设最高投标限价，为人民币： 3333709.29 元\n"
        "合同估算价（如有）： 333.370929元\n"
        "4.售价：0 元。\n"
        "按照每人最高100 元标准发放物资。"
    )
    result = desensitize(text)
    assert "3333709.29" not in result.text and "333.370929" not in result.text
    assert "售价：0 元" in result.text and "每人最高100 元标准" in result.text
    assert result.mapping["money"]["3333709.29"]
    assert result.mapping["money"]["333.370929"]


def test_contact_method_label_captures_person_but_not_phone_only():
    # 「联系方式」纳入联系人标签枚举：其后为人名（含泛称呼）时捕获，为电话/空白时不误捕
    text = "联系方式：张老师010-83508641\n联系方式：010-83508642\n联系方式：/"
    result = desensitize(text)
    assert "张老师" not in result.text
    assert result.mapping["person"] == {"张老师": "【联系人A】"}
    assert "010-83508641" not in result.text and "010-83508642" not in result.text
    assert "联系方式：/" in result.text
