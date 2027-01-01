"""The offers library: which campaign may use which offer."""

import pytest
import yaml

from core import config

LOAD = config.load_campaign  # before the shared test settings replace it


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A business with two campaigns, copied from the real one."""
    real = config.CAMPAIGNS_DIR / "gohire"
    (tmp_path / "acme").mkdir()
    for name, source in (("business", "business"), ("franchise", "franchise"), ("startup", "franchise")):
        (tmp_path / "acme" / f"{name}.yaml").write_text((real / f"{source}.yaml").read_text())
    monkeypatch.setattr(config, "CAMPAIGNS_DIR", tmp_path)
    return tmp_path / "acme"


def offer(**changes):
    return {"what": "A demo", "audience": "Anyone", "when": "Later", "campaigns": "all", **changes}


def save(folder, offers):
    (folder / "offers.yaml").write_text(yaml.safe_dump(offers))


def test_each_campaign_only_gets_its_own_offers(folder):
    save(folder, {"big_demo": offer(campaigns=["franchise"]), "quick_demo": offer(campaigns=["startup"]), "ideas": offer()})
    assert set(LOAD("acme/franchise")[1].offers) == {"big_demo", "ideas"}
    assert set(LOAD("acme/startup")[1].offers) == {"quick_demo", "ideas"}


@pytest.mark.parametrize("offers", [
    {"demo": offer(campaigns=["francise"])}, {"demo": offer(link="http://a.com")}, {"demo": offer(link="a.com")},
    {"first_name": offer()}, {"Book Demo": offer()}, {"demo": {"what": "A demo"}}])
def test_mistakes_in_the_library_are_refused(folder, offers):
    save(folder, offers)
    with pytest.raises(ValueError):
        LOAD("acme/franchise")


def test_the_library_is_optional_and_never_a_campaign(folder):
    assert LOAD("acme/franchise")[1].offers == {}


def test_real_files_load():
    for path in config.CAMPAIGNS_DIR.glob("*/*.yaml"):
        if path.stem not in config.NOT_CAMPAIGNS:
            assert LOAD(f"{path.parent.name}/{path.stem}")[1].offers
