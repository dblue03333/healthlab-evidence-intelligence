import pytest

from scripts.weekly_review_coverage import groups, rank


def test_weekly_coverage() -> None:
    rows = [
        {
            "document_id": str(i),
            "selected": i < 8,
            "ai": {
                "layers": [
                    {
                        "layer_id": "classification",
                        "decision": "relevant"
                        if i < 34
                        else "uncertain"
                        if i < 41
                        else "irrelevant",
                    }
                ]
            },
        }
        for i in range(116)
    ]
    req = {
        "candidates": rows,
        "context": {"document_ids": [str(i) for i in range(115)]},
        "seed": "x" * 16,
    }
    main, sample = groups(req)
    assert main == {str(i) for i in range(41)}
    assert len(sample) == 5 and not sample & main and "115" not in sample
    old = sorted([str(i) for i in range(8, 115)], key=lambda d: rank("sample", "x" * 16, d))[:5]
    assert set(old) <= main | sample
    rows.reverse()
    assert groups(req) == (main, sample)
    req["context"]["document_ids"] = ["40", "41"]
    assert groups(req) == ({"40"}, {"41"})
    rows.append(rows[0])
    with pytest.raises(ValueError):
        groups(req)
