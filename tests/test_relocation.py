"""择居条件校验与证据标准化：不合规的输入和引用必须被拦下。"""
import asyncio

import pytest
from pydantic import ValidationError

from relocation import MonthlyRecord, Normalization, RelocationRequest, normalize_evidence


REQUEST = RelocationRequest(cities=["上海", "成都"], job="AI算法工程师", experience="应届生")


class _Structured:
    def __init__(self, result):
        self._result = result

    async def ainvoke(self, messages):
        return self._result


class FakeModel:
    """只返回预置标准化结果，不发起真实模型调用。"""

    def __init__(self, records):
        self._result = Normalization(records=records)

    def with_structured_output(self, schema, method=None):
        return _Structured(self._result)


def local_row(identifier="1-1", city="上海", kind="rent", content="浦东新区某小区合租，月租 3000 元"):
    return {
        "id": identifier,
        "city": city,
        "kind": kind,
        "title": "合租挂牌",
        "content": content,
        "source": "本地历史档案",
        "archive_id": f"data/relocation_sources.json#{identifier}",
    }


def web_row(identifier="1-2", city="上海", kind="rent", content="该小区合租挂牌价 3200 元/月", url="https://example.com/a"):
    return {
        "id": identifier,
        "city": city,
        "kind": kind,
        "title": "合租挂牌",
        "content": content,
        "url": url,
        "source": "联网原文",
    }


def record(source_id, city="上海", quote="月租 3000 元", low=3000, high=3000):
    return MonthlyRecord(
        source_id=source_id,
        city=city,
        title="合租挂牌",
        quote=quote,
        period="2025-10",
        monthly_low=low,
        monthly_high=high,
    )


def normalize(evidence, records):
    return asyncio.run(normalize_evidence(FakeModel(records), REQUEST, evidence))


def test_empty_evidence_returns_empty():
    assert normalize([], [record("1-1")]) == []


def test_salary_reference_is_excluded():
    evidence = [{**local_row(kind="salary"), "source_type": "salary_reference"}]
    assert normalize(evidence, [record("1-1")]) == []


def test_valid_local_record_is_kept():
    result = normalize([local_row()], [record("1-1")])
    assert len(result) == 1
    # 本地档案的摘录直接取自保存的原文，不采用模型复述的 quote。
    assert result[0]["quote"] == "浦东新区某小区合租，月租 3000 元"
    assert result[0]["kind"] == "rent"


def test_web_quote_must_exist_in_content():
    assert normalize([web_row()], [record("1-2", quote="月租 9999 元")]) == []


def test_web_quote_matching_content_is_kept():
    result = normalize([web_row()], [record("1-2", quote="合租挂牌价 3200 元/月")])
    assert len(result) == 1
    assert result[0]["url"] == "https://example.com/a"


def test_inverted_range_is_dropped():
    assert normalize([local_row()], [record("1-1", low=5000, high=3000)]) == []


def test_city_outside_request_is_dropped():
    assert normalize([local_row()], [record("1-1", city="北京")]) == []


def test_source_city_mismatch_is_dropped():
    evidence = [local_row(city="成都")]
    assert normalize(evidence, [record("1-1", city="上海")]) == []


def test_same_source_counted_once():
    evidence = [web_row(identifier="1-2"), web_row(identifier="1-3")]
    result = normalize(evidence, [record("1-2", quote="合租挂牌价 3200 元/月")])
    assert len(result) == 1


class TestRelocationRequest:
    def test_valid_request(self):
        assert REQUEST.cities == ["上海", "成都"]

    def test_three_to_five_cities_allowed(self):
        three = RelocationRequest(cities=["上海", "成都", "杭州"], job="算法工程师", experience="应届生")
        assert len(three.cities) == 3
        five = RelocationRequest(cities=["上海", "成都", "杭州", "深圳", "南京"],
                                 job="算法工程师", experience="应届生")
        assert len(five.cities) == 5

    def test_strip_whitespace(self):
        request = RelocationRequest(cities=[" 上海 ", "成都"], job=" 算法工程师 ", experience="应届生")
        assert request.cities == ["上海", "成都"]
        assert request.job == "算法工程师"

    @pytest.mark.parametrize(
        "field, value",
        [("job", ""), ("experience", "   "), ("job", "x" * 81)],
    )
    def test_blank_or_too_long_field_rejected(self, field, value):
        payload = {"cities": ["上海", "成都"], "job": "算法工程师", "experience": "应届生"}
        payload[field] = value
        with pytest.raises(ValidationError):
            RelocationRequest(**payload)

    @pytest.mark.parametrize("cities", [
        [],
        ["上海"],
        ["上海", "成都", "杭州", "深圳", "南京", "北京"],
    ])
    def test_city_count_outside_2_to_5_rejected(self, cities):
        with pytest.raises(ValidationError):
            RelocationRequest(cities=cities, job="算法工程师", experience="应届生")

    def test_blank_and_too_long_city_rejected(self):
        with pytest.raises(ValidationError):
            RelocationRequest(cities=["上海", "  "], job="算法工程师", experience="应届生")
        with pytest.raises(ValidationError):
            RelocationRequest(cities=["上海", "x" * 81], job="算法工程师", experience="应届生")

    def test_duplicate_city_rejected_ignoring_suffix(self):
        with pytest.raises(ValidationError):
            RelocationRequest(cities=["上海", "上海市"], job="算法工程师", experience="应届生")

    def test_duplicate_city_rejected_among_three(self):
        with pytest.raises(ValidationError):
            RelocationRequest(cities=["上海", "成都", "成都"], job="算法工程师", experience="应届生")

    def test_length_limit_boundary(self):
        request = RelocationRequest(cities=["上海", "成都"], job="a" * 80, experience="应届生")
        assert len(request.job) == 80
