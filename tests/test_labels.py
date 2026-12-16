from intake import labels


def test_parse_name():
    assert labels.parse_name("B017 – Riveting") == ("B", 17)
    assert labels.parse_name("d018 - Red chest, drawer 3") == ("D", 18)
    assert labels.parse_name("S1234") == ("S", 1234)
    assert labels.parse_name("Basement") is None
    assert labels.parse_name("Box 17") is None
    assert labels.parse_name("B0171234567") is None


def test_names_and_padding():
    assert labels.label("b", 7) == "B007"
    assert labels.location_name("D", 18, " Red chest ") == "D018 – Red chest"
    assert labels.location_name("B", 1000, "") == "B1000"
    assert labels.numbers_in("B017") == {17}
    assert labels.numbers_in("box 17 / S019") == {17, 19}
    assert labels.numbers_in("") == set()


def test_csv(client):
    r = client.get("/labels.csv?from=17&to=18")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.text.splitlines() == [
        "id,number,url",
        "B017,017,http://inv.example.test/l/017",
        "B018,018,http://inv.example.test/l/018",
    ]
    assert "D005,005," in client.get("/labels.csv?from=5&to=5&kind=D").text
    assert client.get("/labels.csv?from=9&to=3").status_code == 400


def test_clip_counts_bytes():
    from intake.homebox import clip
    assert clip("  short  ", 10) == "short"
    assert clip("é" * 10, 20) == "é" * 10
    out = clip("é" * 400, 255)
    assert len(out.encode()) == 255 and out.endswith("…")
    assert len(clip("abc def " * 50, 100).encode()) <= 100
