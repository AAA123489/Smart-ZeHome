"""受限解释器：允许的语法能算出结果，其余一律拒绝。"""
from statistics import median

import pytest

from python_subset import MAX_CODE, run_python


def run(code, values=None, functions=None):
    return run_python(code, values or {}, functions or {})


def test_assignment_and_arithmetic():
    scope = run("result = 1 + 2 * 3")
    assert scope["result"] == 7


def test_list_comprehension_and_index():
    scope = run("result = [x * 2 for x in nums][1]", {"nums": [1, 2, 3]})
    assert scope["result"] == 4


def test_conditional_expression():
    scope = run("result = a if a > b else b", {"a": 3, "b": 8})
    assert scope["result"] == 8


def test_comparison_operators():
    assert run("result = a > b", {"a": 3, "b": 8})["result"] is False
    assert run("result = a <= b", {"a": 3, "b": 3})["result"] is True
    assert run("result = a == b", {"a": "x", "b": "x"})["result"] is True
    assert run("result = a != b", {"a": 1, "b": 2})["result"] is True


def test_chained_comparison():
    assert run("result = 1 < x < 10", {"x": 5})["result"] is True
    assert run("result = 1 < x < 3", {"x": 5})["result"] is False


def test_membership_comparison():
    assert run('result = "rent" in kinds', {"kinds": ["rent", "living"]})["result"] is True
    assert run('result = "salary" not in kinds', {"kinds": ["rent", "living"]})["result"] is True


def test_comparison_inside_comprehension():
    scope = run("result = [x if x > 2 else 0 for x in nums]", {"nums": [1, 3]})
    assert scope["result"] == [0, 3]


def test_whitelisted_function():
    scope = run("result = median(records)", {"records": [1, 3, 9]}, {"median": median})
    assert scope["result"] == 3


def test_input_values_are_not_mutated():
    values = {"a": 1}
    run("result = a + 1", values)
    assert values == {"a": 1}


@pytest.mark.parametrize(
    "code",
    [
        "a = 2",              # 覆盖输入变量
        "a = b = 1",          # 多目标赋值
        "1 + 1",              # 非赋值语句
        "import os",          # 导入
        "result = open('x')", # 非白名单函数
        "result = (1).__class__",  # 属性访问
        "result = a is a",    # is 不在比较白名单
        "result = 'a' + 'b'", # 字符串拼接
        "result = 2000000000000 + 1",  # 超出数值上限
        "result = [x for x in nums if x]",  # 带条件的推导
        "result = [x for x in nums]",  # 推导长度超过 30
    ],
)
def test_rejected_syntax(code):
    values = {"a": 1, "nums": list(range(31))}
    with pytest.raises(ValueError):
        run(code, values)


def test_boolean_is_not_number():
    with pytest.raises(ValueError):
        run("result = flag + 1", {"flag": True})


def test_runtime_errors_surface():
    with pytest.raises(ZeroDivisionError):
        run("result = 1 / 0")
    with pytest.raises(IndexError):
        run("result = rows[5]", {"rows": [1]})
    with pytest.raises(KeyError):
        run("result = missing + 1")


def test_code_length_limit():
    with pytest.raises(ValueError, match="代码太长"):
        run("result = 1" + " " * MAX_CODE)
