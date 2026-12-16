import pytest

from leadbot.inventory import MIN_SCORE, score_link


@pytest.mark.parametrize("text,href,region", [
    ("New Inventory", "https://x.com/new-inventory/index.htm", "nav"),
    ("Shop New", "https://x.com/searchnew.aspx", "header"),
    ("New Vehicles", "https://x.com/new-vehicles/", "footer"),
    ("New Cars", "https://x.com/inventory/new", "body"),
])
def test_positive(text, href, region):
    assert score_link(text, href, region)[0] >= MIN_SCORE


@pytest.mark.parametrize("text,href", [
    ("Used Inventory", "https://x.com/used-inventory/index.htm"),
    ("Certified Pre-Owned", "https://x.com/certified-inventory/"),
    ("New Car Service Specials", "https://x.com/service-specials/"),
    ("Finance New Vehicles", "https://x.com/finance/new-vehicles"),
    ("Home", "https://x.com/"),
    ("Call", "tel:+18476543210"),
])
def test_negative(text, href):
    assert score_link(text, href, "nav")[0] < MIN_SCORE


# URLs seen on lenzenchevrolet.com: the clean page must outrank filtered/deep variants.
LENZEN_CLEAN = "https://www.lenzenchevrolet.com/searchnew.aspx"
LENZEN_FILTERED = ("https://www.lenzenchevrolet.com/searchnew.aspx?Year=2027,2026&Make=Chevrolet"
                   "&ModelAndTrim=Silverado%201500!Equinox:LT!Trax:LT,2RS")
EDEN_CLEAN = "https://www.edenprairienissan.com/inventory/new"
EDEN_DEEP = "https://www.edenprairienissan.com/inventory/new/nissan/frontier?years=2026&paymenttype=cash"


def test_query_string_penalised_lenzen():
    clean, _ = score_link("New Vehicles", LENZEN_CLEAN, "nav")
    filt, why = score_link("New Vehicles", LENZEN_FILTERED, "nav")
    assert clean - filt >= 5
    assert any(w.startswith("query-penalty") for w in why)


def test_deep_path_penalised_eden():
    clean, _ = score_link("Shop New", EDEN_CLEAN)
    deep, why = score_link("Shop New", EDEN_DEEP)
    assert clean - deep >= 4
    assert any(w.startswith("depth-penalty") for w in why)


def test_condition_param_not_penalised():
    base, _ = score_link("New Inventory", "https://x.com/inventory?type=new", "nav")
    assert base >= MIN_SCORE
