"""A test's name must fit where Windows keeps it."""
import pytest

from tests.conftest import LONGEST_TEST_NAME, refuse_long_names


def test_only_a_name_over_the_limit_is_cut_and_fails(request):
    """On the installed pytest's own items: the name is cut through one of its private fields."""
    ran = []

    def case(length):
        module = request.node.parent
        name = "a" * (length - len(module.nodeid) - len("::"))
        return pytest.Function.from_parent(module, name=name, callobj=lambda: ran.append(length))

    fits, over = case(LONGEST_TEST_NAME), case(LONGEST_TEST_NAME + 1)
    refuse_long_names([fits, over])
    fits.runtest()
    assert ran == [LONGEST_TEST_NAME] and len(fits.nodeid) == LONGEST_TEST_NAME
    assert over.nodeid.endswith("...1") and len(over.nodeid) < 130 and len(over.location[2]) < 130
    with pytest.raises(pytest.fail.Exception, match=f"{LONGEST_TEST_NAME + 1} characters. Give its cases short ids"):
        over.runtest()
    assert ran == [LONGEST_TEST_NAME]
