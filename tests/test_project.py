import json
import os
import tempfile
from types import SimpleNamespace

import pytest

import config
import main
import propagation
import map_paths
import qrz_lookup
import telegram_bot
from fetch_ng3k_dxpeditions import parse_ng3k_date
from project_utils import atomic_json_dump
from locators import (
    extract_locator,
    maidenhead_to_latlon,
    normalize_locator,
    save_callsign_locator,
)


@pytest.fixture(autouse=True)
def isolate_qrz_lookup(monkeypatch, tmp_path):
    monkeypatch.setenv("QRZ_USERNAME", "")
    monkeypatch.setenv("QRZ_PASSWORD", "")
    monkeypatch.setattr(qrz_lookup, "_SESSION_KEY", None)
    monkeypatch.setattr(qrz_lookup, "_LOCATOR_CACHE", {})
    monkeypatch.setattr(telegram_bot, "ACCESS_LOG_FILE", str(tmp_path / "bot_accesses.json"))


def test_normalize_frequency():
    assert main.normalize_freq_khz("14.200") == "14200.0"
    assert main.normalize_freq_khz("14200") == "14200.0"
    assert main.normalize_freq_khz("invalid") == "invalid"


def test_dedup_key_with_band():
    spot = {"dx_call": "k1abc", "band": "20m", "freq": "14200"}
    assert main._build_spot_dedup_key(spot) == "K1ABC|20M"


def test_dedup_key_frequency_bucket():
    spot = {"dx_call": "K1ABC", "band": "", "freq": "14203"}
    assert main._build_spot_dedup_key(spot) == "K1ABC|~14204kHz"


def test_dxpedition_alias_and_date_match():
    entries = [{
        "callsign": "3B9",
        "aliases": ["3B9/M0CFW", "3B9KW"],
        "start_date": "2026-10-20",
        "end_date": "2026-11-28",
    }]
    assert main.match_dxpedition("3B9KW", "1141 2026-11-22", entries) == entries[0]
    assert main.match_dxpedition("3B9KW", "1141 2026-12-01", entries) is None


def test_ng3k_date():
    assert parse_ng3k_date("2026 Oct20") == "2026-10-20"
    assert parse_ng3k_date("2026 Oct 20") == "2026-10-20"
    assert parse_ng3k_date("invalid") is None


def test_config_rejects_invalid_mode(monkeypatch):
    monkeypatch.setenv("TELEGRAM_NOTIFY_MODE", "LOW")
    with pytest.raises(ValueError, match="TELEGRAM_NOTIFY_MODE"):
        config.load_config()


def test_config_coordinates(monkeypatch):
    monkeypatch.setenv("MY_LAT", "44.5")
    monkeypatch.delenv("MY_LON", raising=False)
    with pytest.raises(ValueError, match="MY_LAT and MY_LON"):
        config.load_config()


def test_config_continent_chat_ids(monkeypatch):
    for continent in config.CONTINENTS:
        monkeypatch.setenv(f"TELEGRAM_{continent}_CHAT_ID", "")
    monkeypatch.setenv("TELEGRAM_EU_CHAT_ID", " -100123 ")

    app_config = config.load_config()

    assert app_config.telegram_continent_chat_ids == {"EU": "-100123"}


def test_every_continent_has_valid_reference_coordinates():
    assert set(propagation.CONTINENT_REFERENCE_COORDS) == set(config.CONTINENTS)
    for latitude, longitude in propagation.CONTINENT_REFERENCE_COORDS.values():
        assert -90 <= latitude <= 90
        assert -180 <= longitude <= 180


def test_continent_dedup_is_independent():
    spots = [
        {
            "spotter": "DL1ABC",
            "dx_call": "K1ABC",
            "dx_continent": "NA",
            "comment": "UP 5",
            "utc": "",
            "band": "20M",
            "freq": "14200",
            "dxcc_entity": "",
        },
        {
            "spotter": "W1ABC",
            "dx_call": "K1ABC",
            "dx_continent": "NA",
            "comment": "UP 5",
            "utc": "",
            "band": "20M",
            "freq": "14200",
            "dxcc_entity": "",
        },
    ]
    seen = {}

    eu_matches, eu_duplicates = main._collect_new_matches(
        spots, [], "EU", seen, 1000, dedup_scope="EU"
    )
    na_matches, na_duplicates = main._collect_new_matches(
        spots, [], "NA", seen, 1000, dedup_scope="NA"
    )
    repeated_eu_matches, repeated_eu_duplicates = main._collect_new_matches(
        spots, [], "EU", seen, 1001, dedup_scope="EU"
    )

    assert len(eu_matches) == 1
    assert eu_duplicates == 0
    assert len(na_matches) == 1
    assert na_duplicates == 0
    assert repeated_eu_matches == []
    assert repeated_eu_duplicates == 1


def test_main_fetches_spots_once_and_routes_by_continent(monkeypatch, tmp_path):
    spots = [
        {
            "spotter": "DL1ABC",
            "dx_call": "K1ABC",
            "dx_continent": "NA",
            "comment": "UP 5",
            "utc": "",
            "band": "20M",
            "freq": "14200",
            "dxcc_entity": "",
        },
        {
            "spotter": "W1ABC",
            "dx_call": "K1ABC",
            "dx_continent": "NA",
            "comment": "UP 5",
            "utc": "",
            "band": "20M",
            "freq": "14200",
            "dxcc_entity": "",
        },
    ]
    fetch_calls = []
    deliveries = []
    map_coordinates = []

    def fake_fetch(callsign):
        fetch_calls.append(callsign)
        return spots

    def fake_send(matches, callsign, continent, **kwargs):
        destination = kwargs.get("chat_id", main.TELEGRAM_CHAT_ID)
        reference_coords = kwargs.get("reference_coords")
        deliveries.extend(
            (match[0]["spotter"], destination, reference_coords)
            for match in matches
        )

    def fake_map(*args, **kwargs):
        map_coordinates.append(kwargs.get("reference_coords"))
        return None

    monkeypatch.setattr(
        main,
        "parse_args",
        lambda: SimpleNamespace(
            callsign=None,
            no_telegram=False,
            test_telegram=False,
            send_map=True,
        ),
    )
    monkeypatch.setattr(main, "DEFAULT_CALLSIGN", "IU4TRM")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "personal")
    monkeypatch.setattr(
        main,
        "TELEGRAM_CONTINENT_CHAT_IDS",
        {"EU": "channel-eu", "NA": "channel-na"},
    )
    monkeypatch.setattr(main, "SEEN_SPOTS_FILE", str(tmp_path / "personal-seen.json"))
    monkeypatch.setattr(
        main,
        "SEEN_CONTINENT_SPOTS_FILE",
        str(tmp_path / "continent-seen.json"),
    )
    monkeypatch.setattr(main, "get_propagation_summary", lambda: None)
    monkeypatch.setattr(main, "load_dxpeditions", lambda: ([], "test"))
    monkeypatch.setattr(main, "fetch_dxc_spots", fake_fetch)
    monkeypatch.setattr(main, "_update_local_map", fake_map)
    monkeypatch.setattr(main, "send_telegram_alerts", fake_send)

    main.main()

    assert len(fetch_calls) == 1
    assert deliveries == [
        ("DL1ABC", "personal", None),
        ("DL1ABC", "channel-eu", main.CONTINENT_REFERENCE_COORDS["EU"]),
        ("W1ABC", "channel-na", main.CONTINENT_REFERENCE_COORDS["NA"]),
    ]
    assert map_coordinates == [
        None,
        main.CONTINENT_REFERENCE_COORDS["EU"],
        main.CONTINENT_REFERENCE_COORDS["NA"],
    ]


def test_telegram_delivery_error_is_reported_without_raising(monkeypatch, capsys):
    monkeypatch.setattr(main, "TELEGRAM_NOTIFY_MODE", "HIGH_AND_NORMAL")
    monkeypatch.setattr(main, "_format_telegram_message", lambda *args, **kwargs: "test")

    def fail_send(*args, **kwargs):
        raise main.requests.RequestException("network unavailable")

    monkeypatch.setattr(main, "_send_telegram_text", fail_send)

    main.send_telegram_alerts(
        [({}, "NORMAL", "test")],
        "",
        "EU",
        bot_token="token",
        chat_id="channel-eu",
    )

    assert "Avviso Telegram (sendMessage) verso channel-eu" in capsys.readouterr().out


def test_continent_telegram_message_uses_english_labels(monkeypatch):
    monkeypatch.setattr(main, "_format_notification_timestamp", lambda: "2026-12-06")
    monkeypatch.setattr(main, "_render_prop_telegram", lambda *args, **kwargs: "")

    message = main._format_telegram_message(
        [],
        "",
        "NA",
        "2026-12-06",
    )

    assert "DX Cluster Alert</b> (NA)" in message
    assert "Sent:" in message
    assert "Inviato:" not in message


def test_private_reports_are_independent_and_use_continent_fallback(monkeypatch):
    spot = {
        "spotter": "DL1ABC", "dx_call": "K1ABC", "dx_continent": "NA",
        "comment": "UP", "utc": "", "band": "20M", "freq": "14200",
        "dxcc_entity": "",
    }
    responses = []
    reports = []
    fetches = []
    maps = []
    monkeypatch.setattr(telegram_bot, "_send", lambda text, chat_id: responses.append((chat_id, text)))
    for name in (
        "MY_QTH_LOCATOR",
        "MY_LOCATOR",
        "MY_LAT",
        "MY_LON",
        "CALLSIGN_LOCATORS_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "fetch_dxc_spots", lambda call: fetches.append(call) or [spot])
    monkeypatch.setattr(main, "load_dxpeditions", lambda: ([], "local-file"))
    monkeypatch.setattr(main, "get_propagation_summary", lambda: None)
    monkeypatch.setattr(main, "REQUIRE_HOME_CONTINENT_SPOTTER", True)
    monkeypatch.setattr(main, "TELEGRAM_NOTIFY_MODE", "HIGH_AND_NORMAL")
    monkeypatch.setattr(
        main, "send_telegram_alerts",
        lambda matches, callsign, continent, **kwargs: reports.append((matches, callsign, continent, kwargs)),
    )
    def fake_map(matches, continent, out_path, reference_coords):
        with open(out_path, "wb") as handle:
            handle.write(b"map")
        return out_path

    def fake_photo(**kwargs):
        maps.append(kwargs)
        assert os.path.exists(kwargs["image_path"])
        return True

    monkeypatch.setattr(main, "_update_local_map", fake_map)
    monkeypatch.setattr(main, "send_photo_to_chats", fake_photo)

    telegram_bot.handle_message({"chat": {"id": 101, "type": "private"}, "text": "iu4trm"})
    telegram_bot.handle_message({"chat": {"id": 202, "type": "private"}, "text": "dl1abc"})
    telegram_bot.handle_message({"chat": {"id": 303, "type": "group"}, "text": "IU4TRM"})

    assert fetches == ["DXReport", "DXReport"]
    assert [entry[0] for entry in responses] == [101, 202]
    assert [entry[3]["chat_id"] for entry in reports] == ["101", "202"]
    assert all(len(entry[0]) == 1 for entry in reports)
    assert all(entry[3]["reference_coords"] == main.CONTINENT_REFERENCE_COORDS["EU"] for entry in reports)
    assert all("approximate continental reference" in entry[1] for entry in responses)
    assert [entry["chat_ids"] for entry in maps] == [["101"], ["202"]]
    assert maps[0]["image_path"] != maps[1]["image_path"]
    assert all(not os.path.exists(entry["image_path"]) for entry in maps)


@pytest.mark.parametrize(
    ("mapped_locator", "qrz_locator", "expected_locator", "expected_label"),
    [
        ("", "", "JN45AB", "configured station location"),
        ("FN31PR", "", "FN31PR", "location associated with your callsign"),
        ("JN45AB", "FN31PR", "FN31PR", "location associated with your callsign"),
        ("", "FN31PR", "FN31PR", "location associated with your callsign"),
    ],
)
def test_private_report_uses_call_mapping_or_configured_location_for_map(
    monkeypatch, tmp_path, mapped_locator, qrz_locator, expected_locator, expected_label
):
    spot = {
        "spotter": "DL1ABC", "dx_call": "K1ABC", "dx_continent": "NA",
        "dx_locator": "FN31PR", "comment": "UP", "utc": "", "band": "20M",
        "freq": "14200", "dxcc_entity": "",
    }
    rendered = []
    photos = []
    responses = []
    report_coordinates = []
    real_render = main.render_paths_map
    assert real_render is not None

    def render(*args, **kwargs):
        rendered.append(kwargs)
        return real_render(*args, **kwargs)

    def send_photo(**kwargs):
        with open(kwargs["image_path"], "rb") as handle:
            assert handle.read(8) == b"\x89PNG\r\n\x1a\n"
        photos.append(kwargs)
        return True

    monkeypatch.setenv("MY_QTH_LOCATOR", "JN45AB")
    monkeypatch.delenv("MY_LOCATOR", raising=False)
    monkeypatch.delenv("MY_LAT", raising=False)
    monkeypatch.delenv("MY_LON", raising=False)
    locator_map_path = tmp_path / "call-locators.json"
    locator_map_path.write_text(
        json.dumps({"IU4TRM": mapped_locator} if mapped_locator else {}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CALLSIGN_LOCATORS_FILE", str(locator_map_path))
    qrz_lookups = []
    def fake_qrz_lookup(callsign):
        qrz_lookups.append(callsign)
        return qrz_locator

    monkeypatch.setattr(telegram_bot, "resolve_qrz_locator", fake_qrz_lookup)
    monkeypatch.setattr(
        telegram_bot, "_send",
        lambda text, chat_id: responses.append((text, chat_id)),
    )
    monkeypatch.setattr(main, "fetch_dxc_spots", lambda _: [spot])
    monkeypatch.setattr(main, "load_dxpeditions", lambda: ([], "local-file"))
    monkeypatch.setattr(main, "get_propagation_summary", lambda: None)
    monkeypatch.setattr(main, "REQUIRE_HOME_CONTINENT_SPOTTER", True)
    monkeypatch.setattr(main, "TELEGRAM_NOTIFY_MODE", "HIGH_AND_NORMAL")
    monkeypatch.setattr(
        main, "send_telegram_alerts",
        lambda *args, **kwargs: report_coordinates.append(kwargs["reference_coords"]),
    )
    monkeypatch.setattr(main, "render_paths_map", render)
    monkeypatch.setattr(main, "send_photo_to_chats", send_photo)

    telegram_bot.handle_message({"chat": {"id": 101, "type": "private"}, "text": "IU4TRM"})

    expected_coords = maidenhead_to_latlon(expected_locator)
    assert rendered[0]["home_coords"] == expected_coords
    assert rendered[0]["home_locator"] == ""
    assert report_coordinates == [expected_coords]
    assert expected_label in responses[0][0]
    assert "approximate continental reference" not in responses[0][0]
    assert expected_label in photos[0]["caption"]
    assert qrz_lookups == ["IU4TRM"]
    with open(locator_map_path, "r", encoding="utf-8") as handle:
        saved_mapping = json.load(handle)
    assert saved_mapping.get("IU4TRM") == (qrz_locator or mapped_locator or None)
    assert photos[0]["chat_ids"] == ["101"]
    assert not os.path.exists(photos[0]["image_path"])


def test_qrz_lookup_logs_in_posts_callsign_and_caches_result(monkeypatch):
    monkeypatch.setenv("QRZ_USERNAME", "radio-user")
    monkeypatch.setenv("QRZ_PASSWORD", "test-password")
    monkeypatch.setattr(qrz_lookup, "_SESSION_KEY", None)
    monkeypatch.setattr(qrz_lookup, "_LOCATOR_CACHE", {})
    requests_made = []

    class FakeResponse:
        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            return None

    def fake_post(url, *, data, headers, timeout):
        requests_made.append((url, dict(data), headers, timeout))
        if "username" in data:
            return FakeResponse(
                b"<QRZDatabase><Session><Key>session-key</Key></Session></QRZDatabase>"
            )
        return FakeResponse(
            b"<QRZDatabase><Callsign><grid>jn54et</grid></Callsign></QRZDatabase>"
        )

    monkeypatch.setattr(qrz_lookup.requests, "post", fake_post)

    assert qrz_lookup.resolve_qrz_locator("iu4trm") == "JN54ET"
    assert qrz_lookup.resolve_qrz_locator("IU4TRM") == "JN54ET"
    assert len(requests_made) == 2
    assert requests_made[0][1]["password"] == "test-password"
    assert requests_made[1][1] == {"s": "session-key", "callsign": "IU4TRM"}


def test_save_callsign_locator_preserves_existing_entries(tmp_path):
    mapping_path = tmp_path / "callsigns.json"
    mapping_path.write_text(json.dumps({"IU4TRM": "JN54ET"}), encoding="utf-8")

    save_callsign_locator("iu4abc", "jn54et", str(mapping_path))

    assert json.loads(mapping_path.read_text(encoding="utf-8")) == {
        "IU4TRM": "JN54ET",
        "IU4ABC": "JN54ET",
    }


def test_save_callsign_locator_rejects_invalid_locator(tmp_path):
    mapping_path = tmp_path / "callsigns.json"

    with pytest.raises(ValueError, match="valid callsign"):
        save_callsign_locator("IU4ABC", "not-a-locator", str(mapping_path))

    assert not mapping_path.exists()


@pytest.mark.parametrize("map_available", [False, True])
def test_private_report_notifies_map_failure(monkeypatch, map_available):
    responses = []
    monkeypatch.setattr(telegram_bot, "_send", lambda text, chat_id: responses.append(text))
    monkeypatch.setattr(main, "fetch_dxc_spots", lambda _: [])
    monkeypatch.setattr(main, "load_dxpeditions", lambda: ([], "local-file"))
    monkeypatch.setattr(main, "get_propagation_summary", lambda: None)
    monkeypatch.setattr(main, "_collect_new_matches", lambda *args: ([({}, "HIGH", "")], 0))
    monkeypatch.setattr(main, "send_telegram_alerts", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "_update_local_map", lambda *args, **kwargs: "map.png" if map_available else None)
    monkeypatch.setattr(main, "send_photo_to_chats", lambda **kwargs: False)

    telegram_bot.handle_message({"chat": {"id": 1, "type": "private"}, "text": "IU4TRM"})

    assert "map" in responses[-1].lower()
    assert "unavailable" in responses[-1] if not map_available else "could not be sent" in responses[-1]


def test_send_photo_retries_with_complete_file(monkeypatch, tmp_path):
    path = tmp_path / "map.png"
    path.write_bytes(b"map content")
    attempts = []

    def post(url, *, data, files, timeout):
        attempts.append(files["photo"][1].read())
        if len(attempts) == 1:
            raise main.requests.ConnectionError("offline")
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(map_paths.requests, "post", post)
    monkeypatch.setattr("project_utils.time.sleep", lambda _: None)
    assert map_paths.send_photo_to_chats(str(path), "caption", "token", ["1"])
    assert attempts == [b"map content", b"map content"]


@pytest.mark.parametrize("text", ["hello", "Q1ZZ"])
def test_private_report_rejects_invalid_or_unknown_callsign(monkeypatch, text):
    responses = []
    monkeypatch.setattr(telegram_bot, "_send", lambda message, chat_id: responses.append(message))
    monkeypatch.setattr(main, "fetch_dxc_spots", lambda _: pytest.fail("unexpected feed request"))

    telegram_bot.handle_message({"chat": {"id": 1, "type": "private"}, "text": text})

    assert len(responses) == 1
    assert "callsign" in responses[0].lower() or "continent" in responses[0].lower()


def test_private_report_empty_and_feed_error(monkeypatch):
    responses = []
    monkeypatch.setattr(telegram_bot, "_send", lambda text, chat_id: responses.append(text))
    monkeypatch.setattr(main, "fetch_dxc_spots", lambda _: [])
    monkeypatch.setattr(main, "load_dxpeditions", lambda: ([], "local-file"))
    monkeypatch.setattr(main, "get_propagation_summary", lambda: None)
    message = {"chat": {"id": 1, "type": "private"}, "text": "IU4TRM"}

    telegram_bot.handle_message(message)
    assert "No matching" in responses[-1]

    def fail_fetch(_):
        raise main.requests.RequestException("offline")

    monkeypatch.setattr(main, "fetch_dxc_spots", fail_fetch)
    telegram_bot.handle_message(message)
    assert "unavailable" in responses[-1]


def test_access_log_keeps_last_ten_requests_and_admin_only(monkeypatch):
    responses = []
    monkeypatch.setenv("TELEGRAM_ADMIN_USER_ID", "101")
    monkeypatch.setattr(telegram_bot, "_send", lambda text, chat_id: responses.append((chat_id, text)))
    monkeypatch.setattr(main, "get_call_continent", lambda _: "")
    monkeypatch.setattr(telegram_bot, "resolve_qrz_locator", lambda _: "")
    monkeypatch.setattr(main, "resolve_callsign_locator", lambda _: "")

    for number in range(12):
        telegram_bot.handle_message({"chat": {"id": 202, "type": "private"}, "text": f"K{number}ABC"})
    telegram_bot.handle_message({"chat": {"id": 202, "type": "private"}, "text": "invalid"})

    with open(telegram_bot.ACCESS_LOG_FILE, encoding="utf-8") as handle:
        accesses = json.load(handle)
    assert [entry["callsign"] for entry in accesses] == [f"K{number}ABC" for number in range(2, 12)]
    assert all(set(entry) == {"time", "callsign"} for entry in accesses)

    telegram_bot.handle_message({"chat": {"id": 202, "type": "private"}, "from": {"id": 202}, "text": "/accessi"})
    assert "Access denied" in responses[-1][1]
    assert "K11ABC" not in responses[-1][1]
    telegram_bot.handle_message({"chat": {"id": 101, "type": "private"}, "from": {"id": 202}, "text": "/accessi"})
    assert "Access denied" in responses[-1][1]
    telegram_bot.handle_message({"chat": {"id": 101, "type": "private"}, "from": {"id": 101}, "text": "/accessi"})
    result = responses[-1][1]
    assert "UTC" in result
    assert result.index("K11ABC") < result.index("K2ABC")
    assert "K1ABC" not in result
    with open(telegram_bot.ACCESS_LOG_FILE, encoding="utf-8") as handle:
        assert len(json.load(handle)) == 10


def test_access_command_disabled_without_admin_and_ignores_groups(monkeypatch):
    responses = []
    monkeypatch.delenv("TELEGRAM_ADMIN_USER_ID", raising=False)
    monkeypatch.setattr(telegram_bot, "_send", lambda text, chat_id: responses.append(text))

    telegram_bot.handle_message({"chat": {"id": 101, "type": "private"}, "from": {"id": 101}, "text": "/accessi"})
    assert "Access denied" in responses[-1]
    assert "101" in responses[-1]
    telegram_bot.handle_message({"chat": {"id": 101, "type": "group"}, "from": {"id": 101}, "text": "/accessi"})
    assert len(responses) == 1


def test_access_log_failure_is_reported_without_overwriting(monkeypatch, capsys):
    responses = []
    monkeypatch.setenv("TELEGRAM_ADMIN_USER_ID", "101")
    monkeypatch.setattr(telegram_bot, "_send", lambda text, chat_id: responses.append(text))
    with open(telegram_bot.ACCESS_LOG_FILE, "w", encoding="utf-8") as handle:
        handle.write("{broken")

    telegram_bot._record_access("IU4TRM")
    telegram_bot.handle_message({"chat": {"id": 101, "type": "private"}, "from": {"id": 101}, "text": "/accessi"})

    assert "could not record" in capsys.readouterr().out
    assert "unavailable" in responses[-1]
    with open(telegram_bot.ACCESS_LOG_FILE, encoding="utf-8") as handle:
        assert handle.read() == "{broken"


def test_bot_polls_and_acknowledges_updates(monkeypatch):
    offsets = []
    messages = []
    monkeypatch.setattr(main, "TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(telegram_bot, "handle_message", lambda message: messages.append(message))

    def fake_post(url, *, json, timeout):
        offsets.append(json["offset"])
        if len(offsets) == 1:
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"ok": True, "result": [
                    {"update_id": 42, "message": {"text": "IU4TRM"}},
                ]},
            )
        raise KeyboardInterrupt

    monkeypatch.setattr(telegram_bot.requests, "post", fake_post)
    with pytest.raises(KeyboardInterrupt):
        telegram_bot.run()
    assert offsets == [None, 43]
    assert messages == [{"text": "IU4TRM"}]


def test_atomic_json_dump():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "state.json")
        atomic_json_dump({"ok": True}, path)
        with open(path, "r", encoding="utf-8") as handle:
            assert json.load(handle) == {"ok": True}


def test_seen_spots_prune(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text(json.dumps({"OLD|20M": 1, "FRESH|20M": 9999999999}), encoding="utf-8")
    seen = main.load_seen_spots(str(path), window_minutes=30)
    assert "OLD|20M" not in seen


def test_solar_classification():
    assert propagation.classify_conditions({"k_index": 4, "a_index": 5, "sfi": 200}) == "Disturbed (K>=4)"
    assert propagation.classify_conditions({"k_index": 2, "a_index": 5, "sfi": 160}) == "Good HF / High bands"


def test_maidenhead_to_latlon():
    lat, lon = maidenhead_to_latlon("FN31pr")
    assert round(lat, 2) == 41.73
    assert round(lon, 2) == -72.71
    assert maidenhead_to_latlon("invalid") is None


def test_normalize_locator():
    assert normalize_locator("FN31pr") == "FN31PR"
    assert normalize_locator("fn31pr") == "FN31PR"
    assert normalize_locator("invalid") is None


def test_maidenhead_conversion():
    assert normalize_locator("jn45") == "JN45"
    assert normalize_locator("invalid") is None
    lat, lon = maidenhead_to_latlon("JN45")
    assert round(lat, 1) == 45.5
    assert round(lon, 1) == 9.0


def test_extract_locator():
    assert extract_locator("QSO from JN45AB, 20m") == "JN45AB"
    assert extract_locator("no grid here") == ""


def test_spot_locator_field(monkeypatch):
    monkeypatch.setenv("MY_QTH_LOCATOR", "JN45AB")
    config.load_config()


def test_locator_priority(monkeypatch):
    """The locator is preferred when valid; lat/lon remain fallbacks."""
    monkeypatch.setenv("MY_QTH_LOCATOR", "JN45AB")
    monkeypatch.setenv("MY_LAT", "44.5")
    monkeypatch.setenv("MY_LON", "-75.0")

    app_config = config.load_config()
    assert app_config.qth_locator == "JN45AB"

    monkeypatch.setenv("MY_QTH_LOCATOR", "FN31PR")
    app_config = config.load_config()
    assert app_config.qth_locator == "FN31PR"


def test_map_resolves_dx_locator_first():
    spot = {"dx_call": "K1ABC", "dx_locator": "FN31PR", "dxcc_entity": "United States"}
    lat, lon = map_paths._resolve_dx_coords(spot)
    assert round(lat, 2) == 41.73
    assert round(lon, 2) == -72.71
