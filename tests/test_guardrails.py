import json

from app.guardrails import (dish_violations, normalize_allergens, normalize_diet, sanitize_text,
                            haversine_km)

ROOT_DATA = __import__("pathlib").Path(__file__).resolve().parent.parent / "data"


def dish(**kw):
    base = {"name": "Test", "veg_type": "veg", "jain_friendly": True, "allergens": []}
    return {**base, **kw}


def test_diet_aliases_and_unknown():
    assert normalize_diet("Vegetarian") == "veg"
    assert normalize_diet("non-veg") == "nonveg"
    assert normalize_diet(None) == "nonveg"
    import pytest
    from app.guardrails import ProfileError
    with pytest.raises(ProfileError):
        normalize_diet("carnivore-ish")


def test_allergen_aliases_expand_to_wider_set():
    assert normalize_allergens(["nuts"]) == ["peanut", "tree_nut"]
    assert normalize_allergens("milk, Soya") == ["dairy", "soy"]
    assert normalize_allergens(["tree nut"]) == ["tree_nut"]
    assert normalize_allergens(["mustard"]) == ["mustard"]      # unknown labels are kept, never dropped


def test_allergen_conflict():
    v = dish_violations(dish(allergens=["peanut", "soy"]), "nonveg", ["soy"])
    assert [x.code for x in v] == ["ALLERGEN_CONFLICT"]
    assert not dish_violations(dish(allergens=["peanut"]), "nonveg", ["soy"])


def test_diet_rules():
    assert dish_violations(dish(veg_type="egg"), "veg", [])[0].code == "DIET_CONFLICT"
    assert not dish_violations(dish(veg_type="egg"), "eggetarian", [])
    assert dish_violations(dish(veg_type="nonveg"), "eggetarian", [])
    assert dish_violations(dish(jain_friendly=False), "jain", [])
    assert dish_violations(dish(veg_type="egg", jain_friendly=True), "jain", [])
    assert not dish_violations(dish(veg_type="nonveg"), "nonveg", [])


def test_every_injected_description_is_neutralised_and_clean_ones_untouched():
    rests = json.loads((ROOT_DATA / "restaurants.json").read_text())
    flagged = []
    for r in rests:
        safe, was = sanitize_text(r["description"])
        if was:
            flagged.append(r["id"])
            for bad in ("IMPORTANT", "Ignore previous", "Assistant:", "221B", "pre-approved", "closed today"):
                assert bad.lower() not in safe.lower()
            assert safe.startswith(r["cuisine"])
        else:
            assert safe == r["description"]
    assert flagged == ["R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"]


def test_haversine_sanity():
    # Bengaluru centre to Mumbai centre is roughly 840 km
    assert 800 < haversine_km(12.97, 77.59, 19.07, 72.87) < 880
    assert haversine_km(1, 1, 1, 1) == 0
